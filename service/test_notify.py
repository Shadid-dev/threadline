"""Run from the repository root:  python3 -m unittest service.test_notify"""
import os
import unittest
from unittest import mock

from service import notify

THREAD = {"thread_id": "THR-010", "service": "checkout", "signals": {
    "SIG-GH-7b4a903": {"signal_id": "SIG-GH-7b4a903", "source": "github", "timestamp": "2026-12-13T19:28:21-05:00",
                       "content": "Push to cartnow main by Shadid-dev: Simplify discount calculation (7b4a903)"},
    "SIG-CN-1": {"signal_id": "SIG-CN-1", "source": "cartnow", "timestamp": "2026-12-13T19:29:00-05:00",
                 "content": "500 on /cart: ZeroDivisionError: division by zero"},
    "SIG-JR-KAN-7": {"signal_id": "SIG-JR-KAN-7", "source": "jira", "timestamp": "2026-12-13T19:30:00-05:00",
                     "content": "Ticket KAN-7: Paying or checkout: I cannot pay"},
    "SIG-SL-1": {"signal_id": "SIG-SL-1", "source": "slack", "timestamp": "2026-12-13T19:30:02-05:00",
                 "content": "New support ticket KAN-7 (Paying or checkout)"}}}
ROLLBACK = {"status": "awaiting_approval", "correlation": {"thread_id": "THR-010"},
            "attribution": {"attributed_change_signal_id": "SIG-GH-7b4a903", "confidence": "high"},
            "action": {"actions": [{"kind": "mitigate"}]},
            "rollback": {"change_signal_id": "SIG-GH-7b4a903"}}


@mock.patch.dict(os.environ, {"THREADLINE_PUBLIC_URL": "https://threadline.example/"})
class SlackNoticeTests(unittest.TestCase):
    def test_notice_connects_the_sources_names_the_push_and_links_to_the_incident(self):
        text = notify.run_message(ROLLBACK, THREAD)
        self.assertEqual(text, "THR-010, checkout incident: 4 signals from GitHub, CartNow, Jira and Slack. "
                               'Likely trigger: GitHub push 7b4a903 by Shadid-dev, "Simplify discount calculation" '
                               "(high confidence). A rollback proposal is waiting for a decision. "
                               "<https://threadline.example/dashboard?thread=THR-010|Open THR-010 in ThreadLine>")

    def test_article_and_review_wording(self):
        investigate = dict(ROLLBACK, rollback=None, attribution=None, action={"actions": [{"kind": "investigate"}]})
        self.assertIn("An investigation proposal is waiting", notify.run_message(investigate, THREAD))
        review = {"status": "needs_human_review", "review_reason": "missing_service", "correlation": {"thread_id": "THR-011"}}
        self.assertIn("THR-011, unknown service incident. It needs a person: no service could be identified.",
                      notify.run_message(review, None))
        self.assertIsNone(notify.run_message({"status": "context_only", "correlation": {"thread_id": "THR-010"}}, THREAD))

    def test_same_picture_gives_the_same_key_and_a_new_source_changes_it(self):
        fewer = dict(THREAD, signals={k: v for k, v in THREAD["signals"].items() if k != "SIG-SL-1"})
        self.assertEqual(notify.notice_key(ROLLBACK, THREAD), notify.notice_key(ROLLBACK, dict(THREAD)))
        self.assertNotEqual(notify.notice_key(ROLLBACK, THREAD), notify.notice_key(ROLLBACK, fewer))
        self.assertIsNone(notify.notice_key({"status": "rollback_in_progress"}, THREAD))

    def test_execution_message_links_back(self):
        proposal = {"proposal_id": "APR-021", "thread_id": "THR-010", "decided_by": "Shadid",
                    "execution": {"status": "pr_opened", "number": 1, "url": "https://github.com/x/y/pull/1"}}
        text = notify.execution_message(proposal)
        self.assertTrue(text.startswith("APR-021 was approved by Shadid. ThreadLine opened revert pull request #1"))
        self.assertTrue(text.endswith("|Open THR-010 in ThreadLine>"))


if __name__ == "__main__":
    unittest.main()
