import asyncio
import unittest
from types import SimpleNamespace

try:
    from apps.worker.mcp_client import ExpenseMCPClient

    HAS_MCP_CLIENT = True
except ImportError:
    HAS_MCP_CLIENT = False


class _FakeSession:
    def __init__(self, *, tools=None, call_result=None, delay: float = 0.0) -> None:
        self._tools = tools or []
        self._call_result = call_result
        self._delay = delay

    async def list_tools(self):
        return SimpleNamespace(tools=self._tools)

    async def call_tool(self, name: str, arguments: dict):
        if self._delay:
            await asyncio.sleep(self._delay)
        return self._call_result


@unittest.skipUnless(HAS_MCP_CLIENT, "MCP client dependencies not installed")
class MCPClientTests(unittest.TestCase):
    def test_requires_context_manager(self) -> None:
        client = ExpenseMCPClient(session=_FakeSession(), timeout_seconds=1.0)
        with self.assertRaises(RuntimeError):
            asyncio.run(client.list_tools_for_llm())

    def test_list_tools_for_llm_formats_schema(self) -> None:
        fake_tool = SimpleNamespace(
            name="get_claim_details",
            description="Fetch claim details",
            inputSchema={"type": "object", "properties": {"claim_id": {"type": "integer"}}},
        )
        session = _FakeSession(tools=[fake_tool])

        async def run():
            async with ExpenseMCPClient(session=session, timeout_seconds=1.0) as client:
                return await client.list_tools_for_llm()

        tools = asyncio.run(run())
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["name"], "get_claim_details")
        self.assertIn("claim_id", tools[0]["parameters"]["properties"])

    def test_call_tool_structured_and_error_handling(self) -> None:
        ok_result = SimpleNamespace(
            isError=False,
            structuredContent={"claim_id": 101, "status": "draft"},
            content=[],
        )
        err_result = SimpleNamespace(
            isError=True,
            structuredContent=None,
            content=[SimpleNamespace(text="ScopeViolationError: denied")],
        )

        async def run():
            async with ExpenseMCPClient(session=_FakeSession(call_result=ok_result), timeout_seconds=1.0) as c1:
                r1 = await c1.call_tool("get_claim_details", {"claim_id": 101})
            async with ExpenseMCPClient(session=_FakeSession(call_result=err_result), timeout_seconds=1.0) as c2:
                r2 = await c2.call_tool("get_claim_details", {"claim_id": 999})
            return r1, r2

        r1, r2 = asyncio.run(run())
        self.assertTrue(r1.ok)
        self.assertEqual(r1.data["status"], "draft")
        self.assertFalse(r2.ok)
        self.assertIn("denied", r2.error or "")

    def test_call_tool_timeout_returns_structured_error(self) -> None:
        slow_session = _FakeSession(
            call_result=SimpleNamespace(isError=False, structuredContent={}, content=[]),
            delay=0.5,
        )

        async def run():
            async with ExpenseMCPClient(session=slow_session, timeout_seconds=0.05) as client:
                return await client.call_tool("get_claim_status", {"claim_id": 101})

        res = asyncio.run(run())
        self.assertFalse(res.ok)
        self.assertIn("timed out", res.error or "")
