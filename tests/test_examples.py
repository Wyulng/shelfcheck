"""Regression tests for the conversation-confirmation examples."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import (
    GOOD_TAGS,
    GOOD_TITLE,
    PROJECT_ROOT,
    make_batch,
    prepare_candidates,
    product_row,
)

EXAMPLES = PROJECT_ROOT / "assets"


class ConfirmationExampleTests(unittest.TestCase):
    def test_setup_example_is_accepted_by_apply_setup_result(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), setup="pending")
            example = json.loads(
                (EXAMPLES / "setup.confirmed.example.json").read_text(encoding="utf-8")
            )

            result = batch.apply_setup_result(example)

            self.assertEqual(result["setup_status"], "confirmed")
            self.assertEqual(batch.state["threshold"], 70)
            self.assertEqual(batch.state["max_retries"], 2)
            self.assertTrue(batch.state["auto_queue"])
            self.assertEqual(batch.state["export_format"], "xlsx")

    def test_review_example_is_accepted_by_apply_review_result(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row()
            row["LUCID"] = ""
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            self.assertEqual(batch.row(1)["status"], "awaiting_review")

            example = json.loads(
                (EXAMPLES / "review.confirmed.example.json").read_text(encoding="utf-8")
            )
            result = batch.apply_review_result(example)

            self.assertTrue(result["applied"][0]["ok"], result["applied"])
            self.assertEqual(batch.row(1)["status"], "queued")
            self.assertEqual(
                batch.row(1)["product"]["lucid_packaging_registration_number"],
                "DE1234567890123",
            )


if __name__ == "__main__":
    unittest.main()
