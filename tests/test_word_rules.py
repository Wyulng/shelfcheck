"""Rule screening tests: hard blocks, review-only words, separate findings."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import (  # noqa: E402
    CANDIDATES,
    GOOD_TAGS,
    GOOD_TITLE,
    make_batch,
    prepare_candidates,
)

from shelfcheck import compliance, screening  # noqa: E402


class WordRuleScreeningTests(unittest.TestCase):
    def test_prohibited_word_is_blocked_and_dropped_from_passed(self):
        result = compliance.screen_words(
            ["eco-friendly hiking shoes", "wasserdichte wanderschuhe herren"], "DE"
        )
        self.assertEqual(result["counts"]["blocked"], 1)
        self.assertEqual(result["counts"]["passed"], 1)
        blocked = result["blocked"][0]
        self.assertTrue(blocked["blocked"])
        self.assertFalse(blocked["reusable"])
        self.assertIn("eco-friendly", blocked["rule_findings"][0]["word"])
        self.assertEqual(
            [entry["word"] for entry in result["passed"]],
            ["wasserdichte wanderschuhe herren"],
        )

    def test_age_and_warning_words_require_review_and_are_not_reusable(self):
        age = compliance.screen_word("alkohol", "DE")
        self.assertTrue(age["requires_human_review"])
        self.assertFalse(age["reusable"])
        self.assertFalse(age["blocked"])
        self.assertEqual(age["classification"], "age_restricted")

        warning = compliance.screen_word("alcool", "FR")
        self.assertTrue(warning["requires_human_review"])
        self.assertFalse(warning["reusable"])
        self.assertEqual(warning["classification"], "warning_required")
        self.assertTrue(warning["rule_findings"][0]["required_warning"])

    def test_review_words_do_not_enter_the_auto_reusable_pool(self):
        result = compliance.screen_words(["alkohol", "wasserdichte wanderschuhe"], "DE")
        self.assertEqual(result["counts"]["review"], 1)
        self.assertEqual(result["counts"]["passed"], 1)
        self.assertNotIn("alkohol", [item["word"] for item in result["passed"]])

    def test_competitor_and_source_words_are_screened_again(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            batch.record_competitors(
                1,
                [{"title": "eco-friendly hiking shoes for men"}],
            )
            batch.record_word_sources(
                1,
                [*CANDIDATES, "eco-friendly outdoor shoes"],
            )
            row = batch.row(1)
            blocked_words = {item["word"] for item in row["screening"]["blocked"]}
            passed_words = {item["word"] for item in row["screening"]["passed"]}
            self.assertIn("eco-friendly outdoor shoes", blocked_words)
            self.assertNotIn("eco-friendly outdoor shoes", passed_words)
            self.assertTrue(row["screening"]["rule_findings"])

    def test_draft_is_rescreened_and_prohibited_text_is_not_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), max_retries=0)
            prepare_candidates(batch)
            result = batch.submit_draft(
                1,
                "Eco-friendly waterproof hiking shoes",
                "eco-friendly, hiking shoes",
            )
            row = batch.row(1)
            self.assertEqual(result["action"], "review_required")
            self.assertEqual(row["status"], "awaiting_review")
            self.assertEqual(row["draft"]["title"], "")
            self.assertTrue(row["draft_screen"]["blocked"])
            self.assertEqual(row["score"], None)
            self.assertIn("prohibited_words", [gap["code"] for gap in row["gaps"]])

    def test_model_findings_are_recorded_separately_and_cannot_allow_a_block(self):
        screened = compliance.screen_words(["eco-friendly", "wasserdichte schuhe"], "DE")
        merged = screening.attach_model_findings(
            screened,
            [{"word": "eco-friendly", "decision": "allow", "reason": "model says ok"}],
        )
        self.assertTrue(merged["rule_findings"])
        self.assertTrue(merged["model_findings"])
        # The rule finding still blocks; the model cannot override it.
        blocked = {item["word"] for item in screened["blocked"]}
        self.assertIn("eco-friendly", blocked)
        self.assertEqual(merged["model_findings"][0]["effective_decision"], "block")
        self.assertNotEqual(merged["rule_findings"], merged["model_findings"])

    def test_external_words_with_no_rule_hit_are_rule_clear_not_manual_allow(self):
        result = compliance.screen_word("wanderhalbschuhe", "DE")
        self.assertEqual(result["decision"], "none")
        self.assertTrue(result["rule_clear"])
        self.assertTrue(result["reusable"])
        self.assertFalse(result["allowed"])


if __name__ == "__main__":
    unittest.main()
