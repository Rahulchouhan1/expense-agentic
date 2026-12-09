"""Resilient async MCP Client connecting the Expense Agent to apps/mcp."""
from __future__ import annotations

import asyncio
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
