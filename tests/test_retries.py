"""Retry tests: below-threshold drafts get exactly the agreed extra tries."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.helpers import make_batch, prepare_candidates

from shelfcheck.errors import WorkflowError


LOW_TITLE = "Schuhe"
LOW_TAGS = "schuhe"


class RetryLimitTests(unittest.TestCase):
    def test_default_max_extra_tries_is_two(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), max_retries=2)
            prepare_candidates(batch)
            first = batch.submit_draft(1, LOW_TITLE, LOW_TAGS)
            self.assertEqual(first["action"], "optimize")
            self.assertEqual(first["retries_left"], 2)
            self.assertEqual(batch.row(1)["status"], "needs_retry")

            second = batch.submit_draft(1, LOW_TITLE, LOW_TAGS)
            self.assertEqual(second["action"], "optimize")
            self.assertEqual(second["retries_left"], 1)
            self.assertEqual(batch.row(1)["status"], "needs_retry")

            third = batch.submit_draft(1, LOW_TITLE, LOW_TAGS)
            self.assertEqual(third["action"], "review_required")
            self.assertEqual(batch.row(1)["status"], "awaiting_review")
            self.assertEqual(batch.row(1)["attempts"], 3)
            self.assertEqual(
                [gap["code"] for gap in batch.row(1)["gaps"]],
                ["low_score"],
            )
            with self.assertRaises(WorkflowError):
                batch.submit_draft(1, LOW_TITLE, LOW_TAGS)


    def test_prohibited_draft_retries_are_also_capped(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), max_retries=1)
            prepare_candidates(batch)
            first = batch.submit_draft(1, "Eco-friendly shoes", "eco-friendly")
            self.assertEqual(first["action"], "optimize")
            self.assertEqual(first["retries_left"], 1)
            second = batch.submit_draft(1, "Eco-friendly shoes", "eco-friendly")
            self.assertEqual(second["action"], "review_required")
            self.assertEqual(batch.row(1)["attempts"], 2)
            self.assertEqual(batch.row(1)["draft"]["title"], "")
            self.assertIn("prohibited_words", [gap["code"] for gap in batch.row(1)["gaps"]])

    def test_zero_extra_tries_stops_after_the_first_draft(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), max_retries=0)
            prepare_candidates(batch)
            result = batch.submit_draft(1, LOW_TITLE, LOW_TAGS)
            self.assertEqual(result["action"], "review_required")
            self.assertEqual(batch.row(1)["attempts"], 1)
            self.assertEqual(batch.row(1)["status"], "awaiting_review")

    def test_retry_count_never_exceeds_the_configured_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), max_retries=1)
            prepare_candidates(batch)
            outcomes = [
                batch.submit_draft(1, LOW_TITLE, LOW_TAGS)["action"],
                batch.submit_draft(1, LOW_TITLE, LOW_TAGS)["action"],
            ]
            self.assertEqual(outcomes, ["optimize", "review_required"])
            self.assertEqual(batch.row(1)["attempts"], 2)
            self.assertLessEqual(batch.row(1)["attempts"], 1 + 1)

    def test_a_later_passing_draft_is_queued(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), max_retries=2)
            prepare_candidates(batch)
            batch.submit_draft(1, LOW_TITLE, LOW_TAGS)
            from tests.helpers import GOOD_TAGS, GOOD_TITLE

            result = batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            self.assertEqual(result["action"], "next")
            self.assertEqual(batch.row(1)["status"], "queued")
            self.assertGreaterEqual(batch.row(1)["score"]["total"], 70)


if __name__ == "__main__":
    unittest.main()
