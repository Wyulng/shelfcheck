"""Rerun tests: only selected rows are reset, and old exports survive."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.helpers import (
    GOOD_TAGS,
    GOOD_TITLE,
    make_batch,
    prepare_candidates,
    process_good,
    product_row,
    read_export,
)


class RerunTests(unittest.TestCase):
    def test_rerun_only_selected_rows_and_keep_old_exports(self):
        with tempfile.TemporaryDirectory() as directory:
            rows = [product_row("A1"), product_row("A2")]
            batch = make_batch(Path(directory), rows)
            process_good(batch, 1)
            process_good(batch, 2)
            first_export = batch.export()
            first_path = Path(first_export["path"])
            row1_before = batch.row(1)
            row2_before = batch.row(2)

            rerun = batch.rerun([2], from_step="draft")
            self.assertEqual(rerun["rerun"], [2])
            self.assertEqual(batch.row(2)["status"], "pending")
            self.assertEqual(batch.row(2)["step"], "draft")
            self.assertEqual(batch.row(1)["status"], "exported")
            self.assertEqual(batch.row(1)["draft"], row1_before["draft"])
            self.assertNotEqual(batch.row(2)["draft"], row2_before["draft"])

            # Only row 2 goes through drafting again; row 1 is untouched.
            batch.submit_draft(2, GOOD_TITLE, GOOD_TAGS)
            self.assertEqual(batch.row(2)["status"], "queued")
            self.assertEqual(batch.row(1)["status"], "exported")

            second_export = batch.export()
            second_path = Path(second_export["path"])
            self.assertTrue(first_path.exists())
            self.assertTrue(second_path.exists())
            self.assertNotEqual(first_path, second_path)
            self.assertEqual(len(list((Path(directory) / "run" / "exports").iterdir())), 2)
            exported_rows = read_export(second_path)
            self.assertEqual({row["sku"] for row in exported_rows}, {"A1", "A2"})
            self.assertEqual(batch.row(1).get("run_generation", 1), row1_before.get("run_generation", 1))

    def test_rerun_from_word_sources_reloads_only_that_row(self):
        with tempfile.TemporaryDirectory() as directory:
            rows = [product_row("A1"), product_row("A2")]
            batch = make_batch(Path(directory), rows)
            process_good(batch, 1)
            process_good(batch, 2)
            row1_before = batch.row(1)
            batch.rerun([2], from_step="word_sources")
            self.assertEqual(batch.row(1)["status"], "queued")
            self.assertEqual(batch.row(2)["step"], "word_sources")
            self.assertEqual(batch.row(2)["word_sources"]["candidates"], [])
            self.assertEqual(batch.row(2)["competitors"]["status"], "ok")
            self.assertEqual(batch.row(1)["updated_at"], row1_before["updated_at"])

            batch.record_word_sources(2, ["wasserdichte wanderschuhe herren", "trekking schuhe"])
            batch.submit_draft(2, GOOD_TITLE, GOOD_TAGS)
            self.assertEqual(batch.row(2)["status"], "queued")

    def test_rerun_rejects_unknown_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            with self.assertRaises(Exception):
                batch.rerun([99])
            with self.assertRaises(Exception):
                batch.rerun([])


if __name__ == "__main__":
    unittest.main()
