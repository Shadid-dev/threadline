"""Run from the repository root:  python3 -m unittest service.test_a2a"""
import os
import tempfile
import unittest

os.environ["GEMINI_API_KEY"] = ""          # tests never call Gemini
os.environ["SLACK_WEBHOOK_URL"] = ""       # tests never post to Slack
os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "test.db"))

from fastapi.testclient import TestClient

from service import app as service

CRASH = {"signal_id": "SIG-CN-080000-A2A1", "source": "cartnow", "service": "checkout",
         "timestamp": "2026-11-21T08:00:00-05:00", "content": "500 on /cart: ZeroDivisionError: division by zero"}


def ask(client, text):
    body = {"jsonrpc": "2.0", "id": 7, "method": "message/send",
            "params": {"message": {"role": "user", "messageId": "m1", "parts": [{"kind": "text", "text": text}]}}}
    return client.post("/a2a", json=body).json()


class A2aTests(unittest.TestCase):
    def setUp(self):
        service.STORE.threads.clear()
        service.DB.put("threads", [])
        self.client = TestClient(service.app)

    def test_agent_card_is_published_where_agents_look(self):
        card = self.client.get("/.well-known/agent-card.json").json()
        self.assertEqual(card["name"], "ThreadLine")
        self.assertTrue(card["url"].endswith("/a2a"))
        self.assertEqual({s["id"] for s in card["skills"]}, {"incident-summary", "pending-decisions"})

    def test_another_agent_can_ask_about_an_incident(self):
        result = self.client.post("/signals", json=CRASH).json()
        reply = ask(self.client, f"What happened in {result['correlation']['thread_id'].lower()}?")
        self.assertEqual(reply["id"], 7)
        text = reply["result"]["parts"][0]["text"]
        self.assertIn(CRASH["content"], text)
        self.assertIn(result["approval_id"], text)
        self.assertIn(result["approval_id"], ask(self.client, "What is waiting for a decision?")["result"]["parts"][0]["text"])

    def test_unknown_incident_and_other_methods(self):
        self.assertIn("No incident called THR-999", ask(self.client, "THR-999")["result"]["parts"][0]["text"])
        wrong = self.client.post("/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "tasks/cancel"}).json()
        self.assertEqual(wrong["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
