"""Run from the repository root:  python3 -m unittest service.test_mcp"""
import asyncio
import os
import tempfile
import unittest

os.environ["GEMINI_API_KEY"] = ""          # tests never call Gemini
os.environ["SLACK_WEBHOOK_URL"] = ""       # tests never post to Slack
os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "test.db"))

from fastapi.testclient import TestClient
from mcp import Client

from service import app as service
from service import mcp_server

CRASH = {"signal_id": "SIG-CN-090000-MCP1", "source": "cartnow", "service": "checkout",
         "timestamp": "2026-11-20T09:00:00-05:00", "content": "500 on /cart: ZeroDivisionError: division by zero"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}}


def call(tool, arguments=None):
    """Talk to the MCP server the way Claude would, in memory (no network needed)."""
    async def run():
        async with Client(mcp_server.mcp) as client:
            return await client.call_tool(tool, arguments or {})
    return asyncio.run(run())


class McpServerTests(unittest.TestCase):
    def setUp(self):
        service.STORE.threads.clear()
        service.DB.put("threads", [])
        self.client = TestClient(service.app)

    def test_only_reading_tools_are_offered(self):
        async def names():
            async with Client(mcp_server.mcp) as client:
                return {t.name for t in (await client.list_tools()).tools}
        tools = asyncio.run(names())
        self.assertEqual(tools, {"list_incidents", "get_incident", "pending_decisions"})
        self.assertFalse(any(word in name for name in tools for word in ("approve", "reject", "delete", "service")))

    def test_an_ai_client_sees_what_the_dashboard_sees(self):
        result = self.client.post("/signals", json=CRASH).json()
        thread_id, approval_id = result["correlation"]["thread_id"], result["approval_id"]
        incidents = call("list_incidents").structured_content["result"]
        self.assertEqual([(i["thread_id"], i["sources"]) for i in incidents], [(thread_id, ["cartnow"])])
        incident = call("get_incident", {"thread_id": thread_id.lower()}).structured_content
        self.assertEqual(incident["signals"][0]["words"], CRASH["content"])           # exact words, never edited
        self.assertEqual(incident["waiting_for_decision"]["proposal_id"], approval_id)
        waiting = call("pending_decisions").structured_content["result"]
        self.assertIn(approval_id, [p["proposal_id"] for p in waiting])

    def test_older_proposals_without_text_still_list(self):
        # Proposals saved before Dec 11 have a kind but no written proposal (live data, Dec 13).
        thread_id = self.client.post("/signals", json=dict(CRASH, signal_id="SIG-CN-090100-MCP2")).json()["correlation"]["thread_id"]
        old = service.QUEUE.submit(thread_id, {"kind": "inspect_evidence", "cited_signals": ["SIG-CN-090100-MCP2"],
                                               "requires_human_approval": True}, {})
        waiting = {p["proposal_id"]: p for p in call("pending_decisions").structured_content["result"]}
        self.assertEqual(waiting[old]["proposal"], "inspect evidence")
        self.assertEqual(call("get_incident", {"thread_id": thread_id}).structured_content["waiting_for_decision"]["proposal_id"], old)

    def test_unknown_incident_is_a_clear_error(self):
        result = call("get_incident", {"thread_id": "THR-999"})
        self.assertTrue(result.is_error)
        self.assertIn("No incident called THR-999", result.content[0].text)

    def test_mounted_at_mcp_and_refuses_unknown_hosts(self):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        with TestClient(service.app, base_url="http://localhost:8000") as local:      # runs the lifespan
            self.assertEqual(local.post("/mcp/", json=INIT, headers=headers).status_code, 200)
            direct = local.post("/mcp", json=INIT, headers=headers, follow_redirects=False)
            self.assertEqual(direct.status_code, 200)                                # no 307 redirect
            evil = local.post("/mcp/", json=INIT, headers={**headers, "Host": "evil.example.com"})
            self.assertEqual(evil.status_code, 421)                                  # DNS rebinding protection


if __name__ == "__main__":
    unittest.main()
