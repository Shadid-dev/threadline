"""Run from the repository root:  python3 -m unittest service.test_sources"""
import hashlib
import hmac
import json
import os
import tempfile
import unittest

os.environ["GEMINI_API_KEY"] = ""          # tests never call Gemini
os.environ["GITHUB_WEBHOOK_SECRET"] = "test-secret"
os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "test.db"))

from fastapi.testclient import TestClient

from service import app as service
from service.sources import github_push_signal, verify_github_signature

PUSH = {"ref": "refs/heads/main",
        "repository": {"name": "cartnow", "pushed_at": 1797009000},
        "pusher": {"name": "Shadid-dev"},
        "head_commit": {"id": "3d20028abcdef0123456789", "message": "Simplify discount calculation\n\nmore text",
                        "timestamp": "2026-12-11T11:49:00-05:00"}}


def signed(body: bytes, secret="test-secret"):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class GitHubSourceTests(unittest.TestCase):
    def test_push_to_main_becomes_a_signal(self):
        signal = github_push_signal(PUSH)
        self.assertEqual(signal["signal_id"], "SIG-GH-3d20028")
        self.assertEqual(signal["service"], "checkout")
        self.assertEqual(signal["timestamp"], "2026-12-11T17:10:00+00:00")
        self.assertEqual(signal["content"], "Push to cartnow main by Shadid-dev: Simplify discount calculation (3d20028)")

    def test_other_branch_or_unknown_repo_is_ignored(self):
        self.assertIsNone(github_push_signal(dict(PUSH, ref="refs/heads/feature/x")))
        self.assertIsNone(github_push_signal(dict(PUSH, repository={"name": "other", "pushed_at": 1})))

    def test_signature_must_match_the_secret(self):
        body = json.dumps(PUSH).encode()
        self.assertTrue(verify_github_signature("test-secret", body, signed(body)))
        self.assertFalse(verify_github_signature("test-secret", body, signed(body, "wrong-secret")))
        self.assertFalse(verify_github_signature("test-secret", body, None))

    def test_webhook_endpoint_rejects_unsigned_and_accepts_signed_push(self):
        client = TestClient(service.app)
        body = json.dumps(PUSH).encode()
        unsigned = client.post("/ingest/github", content=body, headers={"X-GitHub-Event": "push"})
        self.assertEqual(unsigned.status_code, 401)
        ok = client.post("/ingest/github", content=body,
                         headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": signed(body),
                                  "Content-Type": "application/json"})
        self.assertEqual(ok.status_code, 202)
        self.assertEqual(ok.json()["accepted"], "SIG-GH-3d20028")
        # The test client waits for background work, so the push is already in a thread.
        holders = [t for t in client.get("/threads").json() if "SIG-GH-3d20028" in t["signals"]]
        self.assertEqual(len(holders), 1)
        detail = client.get(f"/threads/{holders[0]['thread_id']}").json()
        run = next(r for r in detail["runs"] if r["signal_id"] == "SIG-GH-3d20028")
        self.assertEqual(run["status"], "context_only")      # a push alone asks nobody for approval
        # GitHub's Redeliver button sends the same push again: still exactly one copy.
        again = client.post("/ingest/github", content=body,
                            headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": signed(body),
                                     "Content-Type": "application/json"})
        self.assertEqual(again.status_code, 202)
        holders = [t for t in client.get("/threads").json() if "SIG-GH-3d20028" in t["signals"]]
        self.assertEqual(len(holders), 1)

    def test_ping_is_answered(self):
        client = TestClient(service.app)
        body = b'{"zen": "Keep it simple."}'
        reply = client.post("/ingest/github", content=body,
                            headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": signed(body)})
        self.assertEqual(reply.json()["message"], "pong")


if __name__ == "__main__":
    unittest.main()