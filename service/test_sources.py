"""Run from the repository root:  python3 -m unittest service.test_sources"""
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from unittest import mock

os.environ["GEMINI_API_KEY"] = ""          # tests never call Gemini
os.environ["GITHUB_WEBHOOK_SECRET"] = "test-secret"
os.environ["SLACK_SIGNING_SECRET"] = "slack-secret"
os.environ["JIRA_WEBHOOK_SECRET"] = "jira-secret"
os.environ["SLACK_WEBHOOK_URL"] = ""       # tests never post to Slack
os.environ.setdefault("DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "test.db"))

from fastapi.testclient import TestClient

from service import app as service
from service.sources import (fallback_link, github_push_link, github_push_signal, jira_issue_link, jira_issue_signal,
                             slack_message_link, slack_message_signal, verify_github_signature, verify_slack_signature)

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


def slack_headers(body: bytes, secret="slack-secret", when=None):
    timestamp = str(int(when or time.time()))
    digest = hmac.new(secret.encode(), b"v0:" + timestamp.encode() + b":" + body, hashlib.sha256).hexdigest()
    return {"X-Slack-Request-Timestamp": timestamp, "X-Slack-Signature": "v0=" + digest, "Content-Type": "application/json"}


MESSAGE = {"type": "event_callback", "event": {"type": "message", "channel": "C1", "user": "U1",
                                               "text": "Is checkout down for anyone else?", "ts": "1797012345.678900"}}
TICKET = {"webhookEvent": "jira:issue_created", "timestamp": 1797012400000,
          "issue": {"key": "SUP-12", "fields": {"summary": "Customer cannot pay at checkout",
                                                "description": "The cart page shows an error after adding a product."}}}


class SlackSourceTests(unittest.TestCase):
    def test_message_from_a_person_becomes_a_signal(self):
        signal = slack_message_signal(MESSAGE)
        self.assertEqual(signal["signal_id"], "SIG-SL-1797012345-678900")
        self.assertEqual(signal["service"], "checkout")
        self.assertEqual(signal["content"], "Is checkout down for anyone else?")

    def test_bot_posts_edits_and_joins_are_ignored(self):
        bot = {"type": "event_callback", "event": dict(MESSAGE["event"], bot_id="B1")}
        edit = {"type": "event_callback", "event": dict(MESSAGE["event"], subtype="message_changed")}
        self.assertIsNone(slack_message_signal(bot))        # ThreadLine's own posts must never loop back
        self.assertIsNone(slack_message_signal(edit))

    def test_posts_from_an_accepted_app_become_signals_but_never_our_own(self):
        text = 'New support ticket KAN-7 (Paying or checkout) from a CartNow customer: "I cannot pay"'
        cartnow = {"type": "event_callback", "api_app_id": "A-THREADLINE",
                   "event": {"type": "message", "subtype": "bot_message", "bot_id": "B-CN", "text": text,
                             "ts": "1797012400.000100", "bot_profile": {"id": "B-CN", "app_id": "A-CARTNOW"}}}
        signal = slack_message_signal(cartnow, {"A-CARTNOW"})
        self.assertEqual((signal["source"], signal["service"]), ("slack", "checkout"))
        self.assertIsNone(slack_message_signal(cartnow))                       # not on the list: ignored
        self.assertIsNotNone(slack_message_signal(cartnow, {"B-CN"}))         # the bot id works as well
        ours = {**cartnow, "api_app_id": "A-CARTNOW"}                          # ThreadLine's own app id
        self.assertIsNone(slack_message_signal(ours, {"A-CARTNOW"}))         # never, even if listed by mistake
        notice = {**cartnow, "event": {**cartnow["event"], "text": "THR-012, checkout incident: 2 signals from Jira and Slack."}}
        self.assertIsNone(slack_message_signal(notice, {"A-CARTNOW"}))       # ThreadLine's own words never loop back

    def test_signature_must_match_and_be_recent(self):
        body = json.dumps(MESSAGE).encode()
        h = slack_headers(body)
        self.assertTrue(verify_slack_signature("slack-secret", body, h["X-Slack-Request-Timestamp"], h["X-Slack-Signature"]))
        old = slack_headers(body, when=time.time() - 600)
        self.assertFalse(verify_slack_signature("slack-secret", body, old["X-Slack-Request-Timestamp"], old["X-Slack-Signature"]))
        wrong = slack_headers(body, secret="other")
        self.assertFalse(verify_slack_signature("slack-secret", body, wrong["X-Slack-Request-Timestamp"], wrong["X-Slack-Signature"]))

    def test_endpoint_answers_slacks_check_and_accepts_messages(self):
        client = TestClient(service.app)
        check = json.dumps({"type": "url_verification", "challenge": "abc123"}).encode()
        self.assertEqual(client.post("/ingest/slack", content=check, headers=slack_headers(check)).json()["challenge"], "abc123")
        body = json.dumps(MESSAGE).encode()
        self.assertEqual(client.post("/ingest/slack", content=body).status_code, 401)
        ok = client.post("/ingest/slack", content=body, headers=slack_headers(body))
        self.assertEqual(ok.json()["accepted"], "SIG-SL-1797012345-678900")
        self.assertTrue(any("SIG-SL-1797012345-678900" in t["signals"] for t in client.get("/threads").json()))

    def test_endpoint_lists_ignored_apps_and_accepts_listed_ones(self):
        client = TestClient(service.app)
        post = {"type": "event_callback", "api_app_id": "A-THREADLINE",
                "event": {"type": "message", "subtype": "bot_message", "bot_id": "B-CN", "ts": "1797012500.000200",
                          "text": "New support ticket KAN-9 (Paying or checkout)", "bot_profile": {"name": "CartNow Support"}}}
        body = json.dumps(post).encode()
        with mock.patch.dict(os.environ, {"SLACK_ACCEPT_BOTS": ""}):
            self.assertIn("ignored", client.post("/ingest/slack", content=body, headers=slack_headers(body)).json())
        self.assertEqual(client.get("/health").json()["slack_bots_ignored"].get("B-CN"), "CartNow Support")
        with mock.patch.dict(os.environ, {"SLACK_ACCEPT_BOTS": "A-OTHER, B-CN"}):
            ok = client.post("/ingest/slack", content=body, headers=slack_headers(body)).json()
        self.assertEqual(ok["accepted"], "SIG-SL-1797012500-000200")


class JiraSourceTests(unittest.TestCase):
    def test_new_ticket_becomes_a_signal(self):
        signal = jira_issue_signal(TICKET)
        self.assertEqual(signal["signal_id"], "SIG-JR-SUP-12")
        self.assertEqual(signal["source"], "jira")
        self.assertEqual(signal["service"], "checkout")
        self.assertTrue(signal["content"].startswith("Ticket SUP-12: Customer cannot pay at checkout."))

    def test_document_format_description_and_other_events(self):
        tree = {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Blank page"}]}]}
        signal = jira_issue_signal({**TICKET, "issue": {"key": "SUP-13", "fields": {"summary": "Help", "description": tree}}})
        self.assertEqual(signal["content"], "Ticket SUP-13: Help. Blank page")
        self.assertIsNone(signal["service"])                          # no service named: missing_service review
        self.assertIsNone(jira_issue_signal(dict(TICKET, webhookEvent="jira:issue_updated")))

    def test_service_label_from_cartnow_help_form_wins(self):
        labelled = {**TICKET, "issue": {"key": "KAN-7", "fields": {"summary": "An order I placed: no email yet",
                                                                   "labels": ["cartnow-support", "Checkout"]}}}
        self.assertEqual(jira_issue_signal(labelled)["service"], "checkout")

    def test_endpoint_rejects_unsigned_and_accepts_signed_tickets(self):
        client = TestClient(service.app)
        body = json.dumps(TICKET).encode()
        self.assertEqual(client.post("/ingest/jira", content=body).status_code, 401)
        ok = client.post("/ingest/jira", content=body, headers={"X-Hub-Signature": signed(body, "jira-secret"),
                                                                "Content-Type": "application/json"})
        self.assertEqual(ok.status_code, 202)
        self.assertEqual(ok.json()["accepted"], "SIG-JR-SUP-12")


class SourceLinkTests(unittest.TestCase):
    """Where the dashboard sends a person who selects a dot."""

    def test_commit_ticket_and_message_links(self):
        push = dict(PUSH, head_commit=dict(PUSH["head_commit"], url="https://github.com/Shadid-dev/cartnow/commit/3d20028"))
        self.assertEqual(github_push_link(push), "https://github.com/Shadid-dev/cartnow/commit/3d20028")
        ticket = {**TICKET, "issue": {**TICKET["issue"], "self": "https://site.atlassian.net/rest/api/2/issue/10012"}}
        self.assertEqual(jira_issue_link(ticket), "https://site.atlassian.net/browse/SUP-12")
        message = {**MESSAGE, "team_id": "T1", "event": {**MESSAGE["event"], "channel": "C9"}}
        with mock.patch.dict(os.environ, {"SLACK_WORKSPACE_URL": ""}):
            self.assertEqual(slack_message_link(message), "https://app.slack.com/client/T1/C9")       # the channel
        with mock.patch.dict(os.environ, {"SLACK_WORKSPACE_URL": "https://team.slack.com/"}):
            self.assertEqual(slack_message_link(message), "https://team.slack.com/archives/C9/p1797012345678900")

    def test_old_pushes_are_found_from_their_text(self):
        old = {"source": "github", "content": "Push to cartnow main by Shadid-dev: testing (7b4a903)"}
        self.assertEqual(fallback_link(old), "https://github.com/Shadid-dev/cartnow/commit/7b4a903")
        self.assertIsNone(fallback_link({"source": "cartnow", "content": "500 on /cart"}))


if __name__ == "__main__":
    unittest.main()
