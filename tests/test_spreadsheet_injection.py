"""Export tests: human-editable text must never become a spreadsheet formula."""

from __future__ import annotations

import csv
import tempfile
import unittest
from pathlib import Path

from shelfcheck.table import neutralize_spreadsheet_value, write_rows

DANGEROUS = [
    "=1+1",
    '=HYPERLINK("http://example.com","click")',
    "+SUM(1,2)",
    "-1+2",
    "@SUM(1,2)",
    "line\tbreak",
    "line\nbreak",
    "line\rbreak",
]


class SpreadsheetInjectionTests(unittest.TestCase):
    def test_neutralizer_prefixes_formula_like_and_control_values(self):
        for value in DANGEROUS:
            with self.subTest(value=value):
                self.assertTrue(str(neutralize_spreadsheet_value(value)).startswith("'"))
        self.assertEqual(neutralize_spreadsheet_value("normal title"), "normal title")
        self.assertEqual(neutralize_spreadsheet_value(70), 70)

    def test_excel_cells_are_plain_strings_not_formulas(self):
        try:
            from openpyxl import load_workbook
        except ImportError:  # pragma: no cover
            self.skipTest("openpyxl not installed")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "out.xlsx"
            values = {"title": DANGEROUS[0], "tags": DANGEROUS[1], "epr_syderep_number": "FR123456_02ABCD"}
            for index, value in enumerate(DANGEROUS[2:], start=1):
                values[f"extra_{index}"] = value
            headers = list(values)
            write_rows(path, headers, [values])
            workbook = load_workbook(path, data_only=False)
            worksheet = workbook.active
            seen: dict[str, str] = {}
            for header_cell, value_cell in zip(worksheet[1], worksheet[2]):
                seen[str(header_cell.value)] = value_cell
            for header, cell in seen.items():
                if header.startswith("extra_") or header in ("title", "tags"):
                    self.assertNotEqual(cell.data_type, "f", header)
                    expected = values[header].replace("\r\n", "\n").replace("\r", "\n")
                    self.assertEqual(cell.value, expected, header)
            workbook.close()

    def test_csv_dangerous_values_are_prefixed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "out.csv"
            values = {"title": DANGEROUS[1], "tags": DANGEROUS[4]}
            write_rows(path, list(values), [values])
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertTrue(rows[0]["title"].startswith("'"))
            self.assertTrue(rows[0]["tags"].startswith("'"))

    def test_newline_values_stay_text_in_csv(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "out.csv"
            write_rows(path, ["title"], [{"title": "line\nbreak"}])
            with path.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.reader(handle))
            self.assertEqual(rows[1][0], "'line\nbreak")


if __name__ == "__main__":
    unittest.main()
