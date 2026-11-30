"""SKU table read/write tests, including the hard-stop behavior."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from tests.helpers import HEADERS, make_batch, product_row, read_export, write_csv

from shelfcheck import cli, table
from shelfcheck.errors import TableReadError
from shelfcheck.state import Workspace
from shelfcheck.table import read_sku_table, write_rows


class TableReadTests(unittest.TestCase):
    def test_reads_excel_with_chinese_headers_and_target_markets(self):
        try:
            from openpyxl import Workbook
        except ImportError:  # pragma: no cover
            self.skipTest("openpyxl not installed")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sku.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["货号", "商品描述", "目标市场", "标题", "标签", "产品类型"])
            sheet.append(["A1", "防水轻量登山鞋", "德国", "", "", "other"])
            sheet.append(["A2", "木制堆叠玩具", "法国", "Jouet", "bois", "toy"])
            workbook.save(path)
            result = read_sku_table(path)
            self.assertEqual(result.format, "xlsx")
            self.assertEqual(result.mapping["sku"], "货号")
            self.assertEqual(result.mapping["country"], "目标市场")
            self.assertEqual([row.sku for row in result.rows], ["A1", "A2"])
            self.assertEqual([row.country for row in result.rows], ["DE", "FR"])
            self.assertEqual(result.rows[1].tags, ["bois"])

    def test_reads_brief_headers_shangpin_shuoming_and_shiyong_duixiang(self):
        """The 13-step brief uses 商品说明 and 适用对象; those must map without --mapping."""
        try:
            from openpyxl import Workbook
        except ImportError:  # pragma: no cover
            self.skipTest("openpyxl not installed")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sku.xlsx"
            workbook = Workbook()
            sheet = workbook.active
            sheet.append(["货号", "商品说明", "目标市场", "标题", "标签", "规格", "材质", "适用对象"])
            sheet.append(["A1", "防水轻量登山鞋", "德国", "Wanderschuhe", "wandern", "42", "mesh", "男士"])
            workbook.save(path)
            result = read_sku_table(path)
            self.assertEqual(result.mapping["description"], "商品说明")
            self.assertEqual(result.mapping["audience"], "适用对象")
            self.assertEqual(result.rows[0].description, "防水轻量登山鞋")
            self.assertEqual(result.rows[0].key_info["audience"], "男士")
            self.assertEqual(result.rows[0].key_info["specs"], "42")
            self.assertEqual(result.rows[0].key_info["material"], "mesh")

    def test_reads_gb18030_csv(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sku.csv"
            path.write_bytes(
                "货号,商品描述,目标市场\nA1,防水轻量登山鞋,德国\n".encode("gb18030")
            )
            result = read_sku_table(path)
            self.assertEqual(result.rows[0].sku, "A1")
            self.assertEqual(result.rows[0].country, "DE")

    def test_explicit_mapping_resolves_ambiguous_headers(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sku.csv"
            write_csv(
                path,
                [{"SKU": "A1", "Description": "Shoes", "Market": "Germany"}],
                headers=["SKU", "Description", "Market"],
            )
            result = read_sku_table(path, mapping={"sku": "SKU", "description": "Description", "country": "Market"})
            self.assertEqual(result.rows[0].country, "DE")

    def test_unknown_market_stops_before_any_batch_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sku.csv"
            write_csv(
                path,
                [{"SKU": "A1", "Description": "Shoes", "Country": "US"}],
                headers=["SKU", "Description", "Country"],
            )
            workspace = Path(directory) / "run"
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = cli.main(["init", "--file", str(path), "--workspace", str(workspace)])
            self.assertEqual(code, 2)
            payload = json.loads(output.getvalue())
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "table_read_error")
            self.assertFalse(workspace.exists())

    def test_missing_required_column_stops_immediately(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sku.csv"
            write_csv(
                path,
                [{"SKU": "A1", "Description": "Shoes"}],
                headers=["SKU", "Description"],
            )
            with self.assertRaises(TableReadError) as context:
                read_sku_table(path)
            self.assertIn("country", context.exception.details["missing_fields"])

    def test_empty_description_stops_immediately(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sku.csv"
            write_csv(
                path,
                [{"SKU": "A1", "Description": "", "Country": "DE"}],
                headers=["SKU", "Description", "Country"],
            )
            with self.assertRaises(TableReadError) as context:
                read_sku_table(path)
            self.assertIn("缺少商品描述", context.exception.message)


    def test_duplicate_sku_stops_immediately(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sku.csv"
            write_csv(
                path,
                [
                    {"SKU": "A1", "Description": "Shoes one", "Country": "DE"},
                    {"SKU": "A1", "Description": "Shoes two", "Country": "DE"},
                ],
                headers=["SKU", "Description", "Country"],
            )
            with self.assertRaises(TableReadError) as context:
                read_sku_table(path)
            self.assertIn("重复", context.exception.message)

    def test_corrupt_excel_stops_with_explanation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sku.xlsx"
            path.write_bytes(b"this is not an xlsx file")
            with self.assertRaises(TableReadError) as context:
                read_sku_table(path)
            self.assertIn("Excel 文件无法读取", context.exception.message)

    def test_unsupported_xls_stops_with_explanation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sku.xls"
            path.write_bytes(b"\xd0\xcf\x11\xe0")
            with self.assertRaises(TableReadError) as context:
                read_sku_table(path)
            self.assertIn(".xls", context.exception.message)

    def test_empty_table_with_only_headers_stops(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sku.csv"
            write_csv(path, [], headers=HEADERS)
            with self.assertRaises(TableReadError):
                read_sku_table(path)


class TableWriteTests(unittest.TestCase):
    def test_write_csv_and_xlsx_refuse_to_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            csv_path = base / "out.csv"
            write_rows(csv_path, ["sku", "title"], [{"sku": "A1", "title": "Test"}])
            self.assertTrue(csv_path.exists())
            with self.assertRaises(TableReadError):
                write_rows(csv_path, ["sku"], [{"sku": "A2"}])

            xlsx_path = base / "out.xlsx"
            write_rows(xlsx_path, ["sku", "tags"], [{"sku": "A1", "tags": ["a", "b"]}])
            self.assertTrue(xlsx_path.exists())
            self.assertTrue(xlsx_path.stat().st_size > 0)

    def test_batch_export_csv_keeps_original_extra_columns(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            source = write_csv(
                path / "sku.csv",
                [{**product_row(), "Internal Note": "keep-me"}],
                headers=[*HEADERS, "Internal Note"],
            )
            from shelfcheck.table import read_sku_table
            from shelfcheck.workflow import Batch

            batch = Batch.create(path / "run", read_sku_table(source), export_format="csv")
            batch.skip_setup(reason="test")
            from tests.helpers import process_good

            process_good(batch)
            exported = batch.export()
            rows = read_export(Path(exported["path"]))
            self.assertEqual(rows[0]["Internal Note"], "keep-me")
            self.assertEqual(rows[0]["sku"], "A1")


if __name__ == "__main__":
    unittest.main()
