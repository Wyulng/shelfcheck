"""French EPR/SYDEREP format gate and human-edit audit marker tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import (
    GOOD_TAGS,
    GOOD_TITLE,
    make_batch,
    prepare_candidates,
    product_row,
    read_export,
)

from shelfcheck import compliance


def _fr_product(epr: str) -> dict:
    return {
        "product_type": "other",
        "responsible_person": "ACME SARL, Paris",
        "batch_traceability": "LOT-FR-1",
        "hs_code": "620342",
        "epr_syderep_number": epr,
    }


class FrenchEprFormatTests(unittest.TestCase):
    def test_short_numeric_value_is_invalid_and_fails_closed(self):
        result = compliance.check_listing("FR", _fr_product("123456"))
        self.assertFalse(result["approved"])
        self.assertEqual(result["missing"][0]["code"], "invalid")
        self.assertEqual(result["missing"][0]["field"], "epr_syderep_number")

    def test_valid_idu_passes_and_is_case_insensitive_with_whitespace(self):
        result = compliance.check_listing("FR", _fr_product("  fr123456_02abcd  "))
        self.assertTrue(result["approved"], result["missing"])

    def test_malformed_idu_variants_are_rejected(self):
        invalid = [
            "",
            "FR123456",
            "FR123456_02ABC",
            "FR123456_02ABCDE",
            "FR12345_02ABCD",
            "FR1234567_02ABCD",
            "EN123456_02ABCD",
            "FR123456-02ABCD",
            "FR123456_0AABCD",
            "FR123456_02ABC-",
            "FR 123456_02ABCD",
            "FR123456_02 ABCD",
        ]
        for value in invalid:
            with self.subTest(value=value):
                result = compliance.check_listing("FR", _fr_product(value))
                self.assertFalse(result["approved"], value)


class HumanEditProvenanceTests(unittest.TestCase):
    def test_invalid_human_epr_cannot_be_approved_or_exported(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row(country="FR")
            row["EPR"] = ""
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            self.assertEqual(batch.row(1)["status"], "awaiting_review")

            rejected = batch.apply_review_result({
                "rows": [{
                    "index": 1,
                    "action": "approve",
                    "title": GOOD_TITLE,
                    "tags": GOOD_TAGS,
                    "listing": {"epr_syderep_number": "123456"},
                }]
            })
            self.assertFalse(rejected["applied"][0]["ok"])
            self.assertEqual(batch.row(1)["status"], "awaiting_review")
            with self.assertRaises(Exception):
                batch.export()

    def test_valid_human_edit_is_written_to_export_with_source_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row(country="FR")
            row["EPR"] = ""
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)

            approved = batch.apply_review_result({
                "rows": [{
                    "index": 1,
                    "action": "approve",
                    "title": GOOD_TITLE,
                    "tags": GOOD_TAGS,
                    "listing": {"epr_syderep_number": "FR123456_02ABCD"},
                }]
            })
            self.assertTrue(approved["applied"][0]["ok"])
            exported = batch.export()
            rows_out = read_export(Path(exported["path"]))
            provenance = json.loads(rows_out[0]["human_edited_fields"])
            self.assertEqual(provenance["epr_syderep_number"]["source"], "human")
            self.assertEqual(
                provenance["epr_syderep_number"]["value"], "FR123456_02ABCD"
            )
            self.assertEqual(rows_out[0]["epr_syderep_number"], "FR123456_02ABCD")


if __name__ == "__main__":
    unittest.main()
