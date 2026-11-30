"""Export gating tests: hard-fail rows never export, even when confirmation is skipped."""

from __future__ import annotations

import re
import tempfile
import unittest
from pathlib import Path

from tests.helpers import (
    CANDIDATES,
    GOOD_TAGS,
    GOOD_TITLE,
    make_batch,
    prepare_candidates,
    process_good,
    product_row,
    read_export,
)

from shelfcheck.errors import ExportError, WorkflowError
from shelfcheck.workflow import Batch


class ExportGateTests(unittest.TestCase):
    def _hard_fail_row(self, batch: Batch, index: int = 2) -> None:
        prepare_candidates(batch, index, CANDIDATES)
        batch.submit_draft(
            index,
            "Eco-friendly waterproof hiking shoes",
            "eco-friendly, hiking shoes",
        )

    def test_review_rows_must_be_confirmed_or_explicitly_skipped(self):
        with tempfile.TemporaryDirectory() as directory:
            rows = [product_row("A1"), product_row("A2", country="FR")]
            batch = make_batch(Path(directory), rows, max_retries=0)
            process_good(batch, 1)
            prepare_candidates(batch, 2, CANDIDATES)
            batch.submit_draft(2, "Schuhe", "schuhe")
            self.assertEqual(batch.row(2)["status"], "awaiting_review")
            # Row 1 is queued, but the unresolved review row blocks a full export.
            with self.assertRaises(WorkflowError):
                batch.export()

    def test_explicit_skip_never_releases_hard_fail_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            rows = [product_row("A1"), product_row("A2")]
            batch = make_batch(Path(directory), rows, max_retries=0)
            process_good(batch, 1)
            self._hard_fail_row(batch, 2)
            self.assertEqual(batch.row(2)["status"], "awaiting_review")
            self.assertIsNone(batch.row(2)["score"])
            skipped = batch.skip_review_confirmation(reason="user explicitly skipped")
            self.assertEqual(skipped["review_status"], "skipped")
            self.assertEqual(skipped["exportable_rows"], [1])
            exported = batch.export()
            rows_out = read_export(Path(exported["path"]))
            self.assertEqual([row["sku"] for row in rows_out], ["A1"])
            self.assertNotIn("eco-friendly", " ".join(row["title"] for row in rows_out).lower())
            self.assertNotIn("A2", [row["sku"] for row in rows_out])

    def test_approving_a_hard_fail_row_through_conversation_still_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), [product_row()], max_retries=0)
            prepare_candidates(batch)
            batch.submit_draft(
                1, "Eco-friendly waterproof hiking shoes", "eco-friendly, hiking shoes"
            )
            result = batch.apply_review_result({
                "rows": [{
                    "index": 1,
                    "action": "approve",
                    "title": "Eco-friendly waterproof hiking shoes",
                    "tags": "eco-friendly, hiking shoes",
                    "review_ack": True,
                }]
            })
            self.assertFalse(result["applied"][0]["ok"])
            self.assertEqual(batch.row(1)["status"], "awaiting_review")
            self.assertEqual(batch._exportable_rows(), [])
            with self.assertRaises((ExportError, WorkflowError)):
                batch.export()

    def test_human_can_fix_listing_information_on_the_confirmation_path(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row()
            row["LUCID"] = ""
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            self.assertEqual(batch.row(1)["status"], "awaiting_review")
            result = batch.apply_review_result({
                "rows": [{
                    "index": 1,
                    "action": "approve",
                    "title": GOOD_TITLE,
                    "tags": GOOD_TAGS,
                    "listing": {"lucid_packaging_registration_number": "DE1234567890123"},
                }]
            })
            self.assertTrue(result["applied"][0]["ok"])
            self.assertEqual(batch.row(1)["status"], "queued")
            exported = batch.export()
            rows_out = read_export(Path(exported["path"]))
            self.assertEqual(rows_out[0]["status"], "human_approved")
            self.assertEqual(rows_out[0]["lucid_packaging_registration_number"], "DE1234567890123")


    def test_auto_queue_can_be_disabled_for_the_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), [product_row()], auto_queue=False)
            process_good(batch)
            state = batch.row(1)
            self.assertEqual(state["status"], "awaiting_review")
            self.assertIn("manual_queue", [gap["code"] for gap in state["gaps"]])
            batch.prepare_review()
            result = batch.apply_review_result({
                "rows": [{
                    "index": 1,
                    "action": "approve",
                    "title": GOOD_TITLE,
                    "tags": GOOD_TAGS,
                }]
            })
            self.assertTrue(result["applied"][0]["ok"])
            self.assertEqual(batch.row(1)["status"], "queued")


    def test_warning_word_in_a_draft_needs_an_explicit_human_ack(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), [product_row()], max_retries=0)
            prepare_candidates(batch)
            batch.submit_draft(
                1,
                "Wanderhalbschuhe Herren alkohol outdoor Trail Sneaker",
                GOOD_TAGS,
            )
            state = batch.row(1)
            self.assertEqual(state["status"], "awaiting_review")
            self.assertIn("review_words", [gap["code"] for gap in state["gaps"]])
            first = batch.apply_review_result({
                "rows": [{
                    "index": 1,
                    "action": "approve",
                    "title": state["draft"]["title"],
                    "tags": state["draft"]["tags"],
                }]
            })
            self.assertFalse(first["applied"][0]["ok"])
            self.assertEqual(batch.row(1)["status"], "awaiting_review")

            second = batch.apply_review_result({
                "rows": [{
                    "index": 1,
                    "action": "approve",
                    "title": state["draft"]["title"],
                    "tags": state["draft"]["tags"],
                    "review_ack": True,
                }]
            })
            self.assertTrue(second["applied"][0]["ok"])
            self.assertEqual(batch.row(1)["status"], "queued")
            exported = batch.export()
            rows_out = read_export(Path(exported["path"]))
            self.assertEqual(rows_out[0]["sku"], "A1")

    def test_export_filename_contains_a_timestamp_and_old_files_are_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), [product_row()])
            process_good(batch)
            first = batch.export()
            first_path = Path(first["path"])
            self.assertRegex(first_path.name, r"shelfcheck_sku_\d{8}-\d{6}")
            self.assertTrue(first_path.exists())

            second = batch.export()
            second_path = Path(second["path"])
            self.assertNotEqual(first_path, second_path)
            self.assertTrue(first_path.exists())
            self.assertTrue(second_path.exists())
            self.assertEqual(len(list((Path(directory) / "run" / "exports").iterdir())), 2)


if __name__ == "__main__":
    unittest.main()
