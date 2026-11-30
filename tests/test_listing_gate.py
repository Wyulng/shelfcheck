"""Listing-information gate tests: missing/wrong fails closed, score cannot override."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.helpers import (  # noqa: E402
    GOOD_TAGS,
    GOOD_TITLE,
    make_batch,
    prepare_candidates,
    product_row,
)

from shelfcheck import compliance  # noqa: E402


class ListingGateTests(unittest.TestCase):
    def _score_high_with_missing_lucid(self, batch) -> dict:
        prepare_candidates(batch)
        return batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)

    def test_missing_required_listing_info_blocks_a_high_score(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            row = product_row()
            row["LUCID"] = ""
            batch = make_batch(path, [row])
            result = self._score_high_with_missing_lucid(batch)
            state = batch.row(1)
            self.assertGreaterEqual(state["score"]["total"], 70)
            self.assertTrue(state["score"]["passed"])
            self.assertEqual(state["status"], "awaiting_review")
            self.assertEqual(state["listing"]["status"], "human_review_required")
            self.assertIn(
                "lucid_packaging_registration_number",
                [item["field"] for item in state["listing"]["missing"]],
            )
            self.assertEqual(result["action"], "review_required")
            self.assertIn(
                "listing_compliance", [gap["code"] for gap in state["gaps"]]
            )
            self.assertEqual(batch._exportable_rows(), [])

    def test_wrong_prescribed_ce_text_fails_closed_and_keeps_fixed_wording(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row(country="FR", product_type="toy")
            row["CE Declaration"] = "Model rewritten declaration: our toy is safe."
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            state = batch.row(1)
            self.assertFalse(state["listing"]["approved"])
            missing = state["listing"]["missing"]
            self.assertTrue(any(item["id"] == "eu_ce_declaration" for item in missing))
            prescribed = state["listing"]["prescribed_text"]
            self.assertEqual(len(prescribed), 1)
            self.assertIn("EU DECLARATION OF CONFORMITY", prescribed[0]["text"])
            self.assertNotIn("Model rewritten", prescribed[0]["text"])
            self.assertEqual(state["status"], "awaiting_review")

    def test_missing_product_type_is_a_listing_gap(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row()
            row["Product Type"] = ""
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            state = batch.row(1)
            self.assertIn("product_type", [item["field"] for item in state["listing"]["missing"]])
            self.assertEqual(state["status"], "awaiting_review")

    def test_title_text_is_never_treated_as_listing_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row()
            row["LUCID"] = ""
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            # A LUCID-looking value in the title must not satisfy the field.
            batch.submit_draft(
                1,
                "Wasserdichte Wanderschuhe DE1234567890123 Herren Trail Sneaker outdoor",
                GOOD_TAGS,
            )
            state = batch.row(1)
            self.assertEqual(state["listing"]["status"], "human_review_required")
            self.assertFalse(state["listing"]["approved"])

    def test_complete_listing_allows_auto_queue_when_score_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            result = self._score_high_with_missing_lucid(batch)
            state = batch.row(1)
            self.assertTrue(state["listing"]["approved"])
            self.assertGreaterEqual(state["score"]["total"], 70)
            self.assertEqual(state["status"], "queued")
            self.assertEqual(result["action"], "next")
            self.assertEqual([row["index"] for row in batch._exportable_rows()], [1])

    def test_plugin_listing_bridge_matches_existing_layer(self):
        complete = {
            "product_type": "other",
            "responsible_person": "ACME GmbH",
            "batch_traceability": "LOT-1",
            "hs_code": "620342",
            "lucid_packaging_registration_number": "DE1234567890123",
        }
        result = compliance.check_listing("DE", complete)
        self.assertTrue(result["approved"])
        self.assertEqual(result["status"], "approved")
        broken = dict(complete, hs_code="not-a-code")
        result = compliance.check_listing("DE", broken)
        self.assertFalse(result["approved"])
        self.assertEqual(result["missing"][0]["code"], "invalid")


if __name__ == "__main__":
    unittest.main()
