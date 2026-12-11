"""Run from the repository root:  python3 -m unittest agents.change_attributor.test_adapter"""
import unittest

from agents.change_attributor.adapter import attribute


def thread(*signals):
    return {"thread_id": "THR-001", "service": "checkout",
            "signals": {s["signal_id"]: s for s in signals}}


PUSH = {"signal_id": "SIG-GH-1", "source": "github", "service": "checkout",
        "timestamp": "2026-12-10T19:14:00-05:00", "content": "Push to cartnow main: Simplify discount calculation"}
CRASH = {"signal_id": "SIG-CN-1", "source": "cartnow", "service": "checkout",
         "timestamp": "2026-12-10T19:17:02-05:00", "content": "500 on /cart: ZeroDivisionError: division by zero"}


class ChangeAttributorAdapterTests(unittest.TestCase):
    def test_push_three_minutes_before_crash_is_attributed_with_high_confidence(self):
        decision = attribute(thread(PUSH, CRASH))
        self.assertEqual(decision["attributed_change_signal_id"], "SIG-GH-1")
        self.assertEqual(decision["confidence"], "high")
        self.assertTrue(decision["validation"]["valid"], decision["validation"]["errors"])

    def test_no_code_change_means_no_attribution(self):
        decision = attribute(thread(CRASH))
        self.assertIsNone(decision["attributed_change_signal_id"])
        self.assertIn("code-change signal", decision["missing_information"])

    def test_push_more_than_30_minutes_earlier_is_not_high_confidence(self):
        old_push = dict(PUSH, timestamp="2026-12-10T18:30:00-05:00")
        decision = attribute(thread(old_push, CRASH))
        self.assertNotEqual(decision["confidence"], "high")


if __name__ == "__main__":
    unittest.main()