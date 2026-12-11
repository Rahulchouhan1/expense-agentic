"""Resilient async MCP Client connecting the Expense Agent to apps/mcp.

Where this sits in the flow:
  - agent_turn.py calls get_shared_mcp_pool() (SharedMCPPool) so the main FastAPI server keeps one
    reusable MCP subprocess/connection per event loop instead of spawning Python on every chat turn.
  - policy_review.py uses `async with ExpenseMCPClient()` for direct policy/duplicate calls.
  - Supports stdio (default: spawns `python -m apps.mcp.server`) or streamable-http (`http://127.0.0.1:8002/mcp`).
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack
import json
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, Field

from apps.worker.config import WorkerMCPSettings, get_worker_mcp_settings


class MCPToolResponse(BaseModel):
    """Normalized MCP tool result ready for LLM consumption."""

    ok: bool = Field(..., description="True if the tool executed without error")
    tool_name: str = Field(..., description="Name of the MCP tool invoked")
    data: Any = Field(default=None, description="Parsed structured output or text content")
    error: str | None = Field(default=None, description="Error message when ok=False")


class ExpenseMCPClient:
    """Async context-managed MCP Client supporting stdio and streamable-http transports."""

    def __init__(
        self,
        settings: WorkerMCPSettings | None = None,
        *,
        session: ClientSession | Any | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self._settings = settings
        self._injected_session = session
        self._timeout_seconds = timeout_seconds
        self._exit_stack: AsyncExitStack | None = None
        self._session: ClientSession | Any | None = None

    def _resolve_timeout(self) -> float:
        if self._timeout_seconds is not None:
            return self._timeout_seconds
        settings = self._settings or get_worker_mcp_settings()
        return settings.MCP_CLIENT_TIMEOUT_SECONDS

    # Opens the MCP transport (stdio subprocess or HTTP) and completes the MCP handshake
    async def __aenter__(self) -> "ExpenseMCPClient":
        if self._injected_session is not None:
            self._session = self._injected_session
            return self

        settings = self._settings or get_worker_mcp_settings()
        timeout = self._resolve_timeout()
        self._exit_stack = AsyncExitStack()

        if settings.MCP_TRANSPORT == "stdio":
            params = StdioServerParameters(
                command=settings.MCP_SERVER_COMMAND,
                args=settings.parsed_server_args(),
            )
            read_stream, write_stream = await self._exit_stack.enter_async_context(
                stdio_client(params)
            )
        elif settings.MCP_TRANSPORT == "streamable-http":
            read_stream, write_stream, _ = await self._exit_stack.enter_async_context(
                streamable_http_client(settings.MCP_SERVER_URL)
            )
        else:
            await self._exit_stack.aclose()
            raise ValueError(f"Unsupported MCP_TRANSPORT: {settings.MCP_TRANSPORT!r}")

        session = await self._exit_stack.enter_async_context(
            ClientSession(read_stream, write_stream)
        )
        await asyncio.wait_for(session.initialize(), timeout=timeout)
        self._session = session
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self._session = None
        if self._exit_stack is not None:
            await self._exit_stack.aclose()
            self._exit_stack = None

    def _require_session(self) -> Any:
        if self._session is None:
            raise RuntimeError("ExpenseMCPClient must be used inside 'async with ExpenseMCPClient()'.")
        return self._session

    async def list_tools_for_llm(self) -> list[dict[str, Any]]:
        """Return MCP tool definitions formatted for LLM tool-calling APIs."""
        session = self._require_session()
        result = await asyncio.wait_for(session.list_tools(), timeout=self._resolve_timeout())
        return [
            {
                "name": tool.name,
                "description": tool.description or "",
                "parameters": getattr(tool, "input_schema", None) or getattr(tool, "inputSchema", None) or {},
            }
            for tool in result.tools
        ]

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> MCPToolResponse:
        """Invoke an MCP tool with timeout protection and normalized output."""
        session = self._require_session()
        try:
            result = await asyncio.wait_for(
                session.call_tool(tool_name, arguments=arguments or {}),
                timeout=self._resolve_timeout(),
            )
        except asyncio.TimeoutError:
            return MCPToolResponse(
                ok=False,
                tool_name=tool_name,
                error=f"MCP tool '{tool_name}' timed out after {self._resolve_timeout()}s.",
            )
        except Exception as exc:
            return MCPToolResponse(
                ok=False,
                tool_name=tool_name,
                error=f"MCP tool '{tool_name}' failed: {exc}",
            )

        data = self._extract_payload(result)
        if getattr(result, "isError", False):
            return MCPToolResponse(
                ok=False,
                tool_name=tool_name,
                data=data,
                error=str(data) if data is not None else f"Tool '{tool_name}' returned an error.",
            )
        return MCPToolResponse(ok=True, tool_name=tool_name, data=data)

    @staticmethod
    def _extract_payload(result: Any) -> Any:
        structured = getattr(result, "structuredContent", None)
        if structured is not None:
            return structured
        content = getattr(result, "content", None) or []
        texts = [getattr(item, "text", None) for item in content if getattr(item, "text", None)]
        if not texts:
            return None
        joined = "\n".join(texts)
        try:
            return json.loads(joined)
        except json.JSONDecodeError:
            return joined


class _LoopMCPWorker:
    """Owns one ExpenseMCPClient inside a single dedicated asyncio.Task to satisfy AnyIO task affinity."""

    def __init__(self, client_factory: Callable[[], ExpenseMCPClient]) -> None:
        self._client_factory = client_factory
        self._queue: asyncio.Queue[tuple[str, str, dict[str, Any] | None, asyncio.Future[Any]] | None] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None

    def ensure_started(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def request(self, op: str, tool_name: str = "", arguments: dict[str, Any] | None = None) -> Any:
        self.ensure_started()
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        await self._queue.put((op, tool_name, arguments, fut))
        return await fut

    async def close(self) -> None:
        if self._task is not None and not self._task.done():
            await self._queue.put(None)
            try:
                await self._task
            except Exception:
                pass
        self._task = None

    # Dedicated background task loop holding one live MCP client + cached tool list;
    # auto-reconnects if the MCP stdio pipe or stream closes unexpectedly.
    async def _run(self) -> None:
        client: ExpenseMCPClient | None = None
        tools_cache: list[dict[str, Any]] | None = None
        try:
            while True:
                item = await self._queue.get()
                if item is None:
                    break
                op, tool_name, arguments, fut = item
                try:
                    if client is None or client._session is None:
                        client = self._client_factory()
                        await client.__aenter__()
                        tools_cache = await client.list_tools_for_llm()
                    if op == "list_tools":
                        res: Any = list(tools_cache or [])
                    else:
                        res = await client.call_tool(tool_name, arguments)
                        if not res.ok and res.error and (
                            "closed" in res.error.lower() or "stream" in res.error.lower()
                        ):
                            await client.__aexit__(None, None, None)
                            client = self._client_factory()
                            await client.__aenter__()
                            tools_cache = await client.list_tools_for_llm()
                            res = await client.call_tool(tool_name, arguments)
                    if not fut.done():
                        fut.set_result(res)
                except BaseException as exc:
                    if client is not None:
                        try:
                            await client.__aexit__(type(exc), exc, exc.__traceback__)
                        except Exception:
                            pass
                        client = None
                        tools_cache = None
                    if not fut.done():
                        fut.set_exception(exc)
        finally:
            if client is not None:
                try:
                    await client.__aexit__(None, None, None)
                except Exception:
                    pass


class SharedMCPPool:
    """Lazy, auto-reconnecting pooled MCP client per event loop via a dedicated owner task."""

    def __init__(self, client_factory: Callable[[], ExpenseMCPClient] = ExpenseMCPClient) -> None:
        self._client_factory = client_factory
        self._by_loop: dict[int, _LoopMCPWorker] = {}

    def _worker(self) -> _LoopMCPWorker:
        loop_id = id(asyncio.get_running_loop())
        worker = self._by_loop.get(loop_id)
        if worker is None:
            worker = _LoopMCPWorker(self._client_factory)
            self._by_loop[loop_id] = worker
        return worker

    async def list_tools_for_llm(self) -> list[dict[str, Any]]:
        return await self._worker().request("list_tools")

    async def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> MCPToolResponse:
        return await self._worker().request("call_tool", tool_name, arguments)

    async def close(self) -> None:
        loop_id = id(asyncio.get_running_loop())
        worker = self._by_loop.pop(loop_id, None)
        if worker is not None:
            await worker.close()


_SHARED_POOL = SharedMCPPool()


def get_shared_mcp_pool() -> SharedMCPPool:
    """Return the shared auto-reconnecting MCP pool."""
    return _SHARED_POOL
