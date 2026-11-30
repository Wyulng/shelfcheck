"""Empty-rule markets must be labelled as 'rule not hit', not 'reviewed'."""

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

from shelfcheck import confirmation


class EmptyRuleMarketTests(unittest.TestCase):
    def test_es_it_nl_are_marked_no_market_rules_in_pending_and_export(self):
        for country in ("ES", "IT", "NL"):
            with self.subTest(country=country), tempfile.TemporaryDirectory() as directory:
                batch = make_batch(
                    Path(directory), [product_row(country=country)], auto_queue=False
                )
                prepare_candidates(batch)
                batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
                row = batch.row(1)
                self.assertEqual(row["status"], "awaiting_review")
                self.assertEqual(row["rule_coverage"]["status"], "no_market_rules")
                self.assertIn("该市场无规则，仅为规则未命中", row["rule_coverage"]["note"])
                self.assertGreater(row["screening"]["decisions"]["none"], 0)
                self.assertEqual(row["screening"]["decisions"]["allow"], 0)

                pending = batch.prepare_review()
                pending_row = pending["rows"][0]
                self.assertEqual(
                    pending_row["rule_coverage"]["status"], "no_market_rules"
                )
                self.assertEqual(
                    pending_row["screening"]["rule_coverage"]["status"],
                    "no_market_rules",
                )
                prepared = confirmation.prepare_page(
                    batch.workspace, "review", pending
                )
                html = Path(prepared["html"]).read_text(encoding="utf-8")
                self.assertIn("该市场无规则，仅为规则未命中", html)
                self.assertIn("规则未命中词", html)
                self.assertNotIn("已通过词", html)

                applied = batch.apply_review_result({
                    "rows": [{
                        "index": 1,
                        "action": "approve",
                        "title": GOOD_TITLE,
                        "tags": GOOD_TAGS,
                    }]
                })
                self.assertTrue(applied["applied"][0]["ok"])
                exported = batch.export()
                rows_out = read_export(Path(exported["path"]))
                coverage = json.loads(rows_out[0]["rule_coverage"])
                self.assertEqual(coverage["status"], "no_market_rules")
                screened = json.loads(rows_out[0]["screened_words"])
                self.assertTrue(screened["rule_clear_only"])

    def test_setup_pending_lists_empty_market_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(
                Path(directory), [product_row(country="NL")], setup="pending"
            )
            payload = batch.setup_payload()
            coverage = payload["market_rule_coverage"]
            self.assertEqual([item["country"] for item in coverage], ["NL"])
            self.assertEqual(coverage[0]["status"], "no_market_rules")
            self.assertIn("该市场无规则，仅为规则未命中", coverage[0]["note"])


if __name__ == "__main__":
    unittest.main()
