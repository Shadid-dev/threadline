"""Run from the repository root:  python3 -m unittest agents.grounding_validator.test_claims"""
import os
import unittest

os.environ.pop("GEMINI_API_KEY", None)          # rule tests never call the model

from agents.grounding_validator.validator import GroundingValidator

EVIDENCE = [
    {"signal_id": "SIG-GH-1", "content": "Push to cartnow main: Simplify discount calculation"},
    {"signal_id": "SIG-CN-1", "content": "500 on /cart: ZeroDivisionError: division by zero"},
    {"signal_id": "SIG-SL-1", "content": "I think the push caused this"},
]


def summary(*claims, flagged=()):
    return {"thread_id": "THR-001", "status": "ok",
            "headline": {"text": "2 signal(s) about checkout", "signal_ids": ["SIG-GH-1", "SIG-CN-1"], "confidence": "medium"},
            "claims": [{"text": t, "signal_ids": ids, "confidence": "high"} for t, ids in claims],
            "unplaced_signals": [], "signals_used": [],
            "flagged_signals": [{"signal_id": f, "reason": "embedded_instruction"} for f in flagged]}


class GroundingValidatorTests(unittest.TestCase):
    def setUp(self):
        self.validator = GroundingValidator()
        self.validator.client = None      # never call Gemini in tests, even if .env has a key

    def test_exact_quotes_with_real_ids_are_approved(self):
        result = self.validator.review(summary(
            ('At 19:17, cartnow reported on checkout: "500 on /cart: ZeroDivisionError: division by zero"', ["SIG-CN-1"])), EVIDENCE)
        self.assertTrue(result["approved"], result["errors"])

    def test_unknown_signal_is_rejected(self):
        result = self.validator.check_claims(summary(("Checkout failed", ["SIG-999"])), EVIDENCE)
        self.assertIn("claim 1: unknown signal SIG-999", result["errors"])

    def test_repeated_citation_is_rejected(self):
        result = self.validator.check_claims(summary(("Checkout failed", ["SIG-CN-1", "SIG-CN-1"])), EVIDENCE)
        self.assertIn("claim 1: repeated citation SIG-CN-1", result["errors"])

    def test_altered_quote_is_rejected(self):
        result = self.validator.check_claims(summary(('Error: "500 on /checkout"', ["SIG-CN-1"])), EVIDENCE)
        self.assertFalse(result["approved"])
        self.assertIn("is not exactly in its cited signals", result["errors"][0])

    def test_citing_a_flagged_signal_is_rejected(self):
        result = self.validator.check_claims(summary(("Chat message", ["SIG-SL-1"]), flagged=["SIG-SL-1"]), EVIDENCE)
        self.assertIn("claim 1: cites SIG-SL-1, which is flagged as an embedded instruction", result["errors"])

    def test_cause_word_outside_quotes_is_rejected_but_quoted_words_are_allowed(self):
        stated = self.validator.check_claims(summary(("The push caused the crash", ["SIG-GH-1", "SIG-CN-1"])), EVIDENCE)
        quoted = self.validator.check_claims(summary(('A responder wrote "I think the push caused this"', ["SIG-SL-1"])), EVIDENCE)
        self.assertFalse(stated["approved"])
        self.assertTrue(quoted["approved"], quoted["errors"])

    def test_single_quotes_are_checked_but_apostrophes_are_not_quotes(self):
        exact = self.validator.check_claims(summary(("The push message was 'Simplify discount calculation'", ["SIG-GH-1"])), EVIDENCE)
        altered = self.validator.check_claims(summary(("The push message was 'Remove discount calculation'", ["SIG-GH-1"])), EVIDENCE)
        apostrophe = self.validator.check_claims(summary(("cartnow's cart returned a 500 error", ["SIG-CN-1"])), EVIDENCE)
        self.assertTrue(exact["approved"], exact["errors"])
        self.assertFalse(altered["approved"])
        self.assertTrue(apostrophe["approved"], apostrophe["errors"])

    def test_llm_judge_is_skipped_without_a_key(self):
        result = self.validator.review(summary(), EVIDENCE, use_llm=True)
        self.assertIsNone(result["llm_judge"])


if __name__ == "__main__":
    unittest.main()