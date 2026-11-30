"""Batch review workbench tests: render contract and cross-page UI state.

The page keeps its workbench state in browser memory.  The core state helpers
live in a standalone ``script`` block so these tests can execute the exact
shipped JavaScript with the local Node runtime; Node is optional and the tests
skip when it is unavailable.  Python-only rendering and submission checks run
without it.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from typing import Any

from tests.helpers import (
    GOOD_TAGS,
    GOOD_TITLE,
    make_batch,
    prepare_candidates,
    product_row,
)

from shelfcheck import confirmation

NODE = shutil.which("node")
CORE_RE = re.compile(r'<script id="review-core">(.*?)</script>', re.DOTALL)
DATA_RE = re.compile(
    r'<script type="application/json" id="review-data">(.*?)</script>',
    re.DOTALL,
)

NODE_HARNESS = r"""
const fs = require('fs');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const core = globalThis.ReviewCore;
const state = core.createState(input.rows);
const results = [];
for (const step of input.steps) {
  if (typeof core[step.fn] !== 'function') {
    throw new Error('unknown ReviewCore function: ' + step.fn);
  }
  const value = core[step.fn].apply(null, [state].concat(step.args || []));
  results.push(value === undefined ? null : value);
}
process.stdout.write(JSON.stringify({
  results: results,
  snapshot: core.snapshot(state)
}));
"""


def review_row(index: int, **overrides: Any) -> dict[str, Any]:
    """Return one complete review payload row for UI-state tests."""
    row: dict[str, Any] = {
        "index": index,
        "sku": f"SKU-{index:03d}",
        "country": "DE",
        "status": "awaiting_review",
        "title": f"Compact title {index}",
        "tags": ["tag-a", "tag-b"],
        "score": {"total": 82, "threshold": 70, "passed": True, "findings": []},
        "gaps": [],
        "rule_coverage": {"status": "ok"},
        "screening": {"counts": {}, "decisions": {}, "passed": []},
        "draft_screening": {"blocked": [], "review": []},
        "listing": {"status": "approved", "missing": [], "prescribed_text": []},
        "prescribed_text": [],
        "product": {
            "product_type": "other",
            "lucid_packaging_registration_number": "DE1234567890123",
            "epr_syderep_number": "",
            "responsible_person": "ACME GmbH",
            "batch_traceability": f"LOT-{index}",
            "hs_code": "620342",
            "ce_declaration": "",
            "ukca_declaration": "",
        },
        "requires_review_ack": False,
        "can_approve": True,
        "attempts": 1,
        "retries_used": 0,
    }
    row.update(overrides)
    return row


def render_rows(rows: list[dict[str, Any]]) -> str:
    return confirmation.render_page(
        "review",
        {
            "page_token": "test-token",
            "batch_id": "BATCH-TEST",
            "threshold": 70,
            "max_retries": 2,
            "instructions": "测试说明",
            "rows": rows,
        },
    )


def extract_core(page: str) -> str:
    match = CORE_RE.search(page)
    if match is None:
        raise AssertionError("review-core script block is missing")
    return match.group(1)


def run_core_page(
    page: str,
    rows: list[dict[str, Any]],
    steps: list[dict[str, Any]],
) -> dict[str, Any]:
    """Execute the shipped core helpers against one page's row data."""
    if NODE is None:
        raise unittest.SkipTest("Node.js is required for workbench state tests")
    script = extract_core(page) + "\n" + NODE_HARNESS
    with tempfile.TemporaryDirectory() as directory:
        script_path = Path(directory) / "review-core-test.js"
        script_path.write_text(script, encoding="utf-8")
        completed = subprocess.run(
            [NODE, str(script_path)],
            input=json.dumps({"rows": rows, "steps": steps}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
    if completed.returncode != 0:
        raise AssertionError(f"review-core failed: {completed.stderr.strip()}")
    return json.loads(completed.stdout)


@unittest.skipUnless(NODE, "Node.js is required for workbench state tests")
class ReviewCoreBehaviorTests(unittest.TestCase):
    def run_core(
        self,
        rows: list[dict[str, Any]],
        steps: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return run_core_page(render_rows(rows), rows, steps)

    def test_batch_approve_skips_hard_rule_rows_and_reports_reasons(self):
        rows = [
            review_row(1),
            review_row(
                2,
                listing={
                    "status": "human_review_required",
                    "missing": [{
                        "field": "lucid_packaging_registration_number",
                        "code": "missing",
                        "reason": "德国 LUCID 包装注册号缺失。",
                    }],
                    "prescribed_text": [],
                },
            ),
            review_row(
                3,
                can_approve=False,
                draft_screening={"blocked": [{"word": "gift"}], "review": []},
                gaps=[{"code": "prohibited_words", "reason": "禁止词"}],
            ),
            review_row(
                4,
                requires_review_ack=True,
                draft_screening={"blocked": [], "review": [{"word": "warning"}]},
            ),
        ]
        output = self.run_core(
            rows,
            [
                {"fn": "selectAllFiltered"},
                {"fn": "batchApprove"},
            ],
        )
        result = output["results"][1]
        self.assertEqual(result["approved"], [1])
        self.assertEqual([item["index"] for item in result["skipped"]], [2, 3, 4])
        by_index = {item["index"]: item for item in result["skipped"]}
        self.assertEqual(by_index[2]["kind"], "hard")
        self.assertIn("上架硬性信息未通过", by_index[2]["reason"])
        self.assertEqual(by_index[3]["kind"], "hard")
        self.assertIn("没有可批准的草稿", by_index[3]["reason"])
        self.assertEqual(by_index[4]["kind"], "ack")
        self.assertIn("年龄确认", by_index[4]["reason"])
        self.assertEqual(output["snapshot"]["actions"], {"1": "approve"})
        self.assertEqual(output["snapshot"]["statusCounts"], {
            "total": 4, "queueable": 1, "review": 1, "blocked": 2
        })

    def test_filtered_select_all_covers_every_page_and_survives_filter_change(self):
        rows = [
            review_row(index, requires_review_ack=index % 2 == 0)
            for index in range(1, 121)
        ]
        filtered = self.run_core(
            rows,
            [
                {"fn": "setFilter", "args": ["status", "review"]},
                {"fn": "selectAllFiltered"},
            ],
        )
        expected = [index for index in range(2, 121, 2)]
        self.assertEqual(filtered["results"][1], 60)
        self.assertEqual(filtered["snapshot"]["filtered"], expected)
        self.assertEqual(sorted(filtered["snapshot"]["selected"]), expected)
        self.assertEqual(filtered["snapshot"]["page"], 1)
        self.assertEqual(filtered["snapshot"]["pageCount"], 2)
        self.assertEqual(len(filtered["snapshot"]["pageRows"]), 50)

        switched = self.run_core(
            rows,
            [
                {"fn": "setFilter", "args": ["status", "review"]},
                {"fn": "selectAllFiltered"},
                {"fn": "setFilter", "args": ["status", "all"]},
            ],
        )
        self.assertEqual(switched["snapshot"]["statusCounts"]["total"], 120)
        self.assertEqual(sorted(switched["snapshot"]["selected"]), expected)

    def test_header_checkbox_selects_only_the_current_page(self):
        rows = [review_row(index) for index in range(1, 121)]
        output = self.run_core(
            rows,
            [
                {"fn": "setPageSelection", "args": [True]},
            ],
        )
        self.assertEqual(output["results"][0], 50)
        self.assertEqual(output["snapshot"]["selected"], list(range(1, 51)))

        second = self.run_core(
            rows,
            [
                {"fn": "setPage", "args": [2]},
                {"fn": "setPageSelection", "args": [True]},
            ],
        )
        self.assertEqual(second["results"][1], 50)
        self.assertEqual(second["snapshot"]["selected"], list(range(51, 101)))

    def test_pagination_keeps_selection_and_drawer_edits(self):
        rows = [review_row(index) for index in range(1, 61)]
        output = self.run_core(
            rows,
            [
                {"fn": "setSelected", "args": [1, True]},
                {"fn": "setAction", "args": [1, "approve"]},
                {"fn": "updateRow", "args": [1, {
                    "title": "Edited on page one",
                    "tags": "alpha, beta",
                    "listing": {"hs_code": "999999"},
                }]},
                {"fn": "setPage", "args": [2]},
                {"fn": "setSelected", "args": [55, True]},
                {"fn": "setAction", "args": [55, "reoptimize"]},
                {"fn": "updateRow", "args": [55, {"title": "Edited on page two"}]},
                {"fn": "setPage", "args": [1]},
            ],
        )
        snapshot = output["snapshot"]
        self.assertEqual(snapshot["selected"], [1, 55])
        self.assertEqual(snapshot["titles"]["1"], "Edited on page one")
        self.assertEqual(snapshot["titles"]["55"], "Edited on page two")
        self.assertEqual(snapshot["actions"], {"1": "approve", "55": "reoptimize"})
        submission = {item["index"]: item for item in snapshot["submission"]}
        self.assertEqual(submission[1]["tags"], "alpha, beta")
        self.assertEqual(submission[1]["listing"]["hs_code"], "999999")
        self.assertEqual(submission[55]["title"], "Edited on page two")
        self.assertEqual(len(snapshot["submission"]), 2)

    def test_modified_prescribed_text_is_a_hard_issue_for_batch_approve(self):
        rows = [
            review_row(
                1,
                prescribed_text=[{
                    "field": "ce_declaration",
                    "text": "EU DECLARATION OF CONFORMITY\n\nFixed wording.",
                }],
                listing={
                    "status": "human_review_required",
                    "missing": [{
                        "field": "ce_declaration",
                        "code": "missing",
                        "reason": "CE 规定原文缺失。",
                    }],
                    "prescribed_text": [],
                },
            )
        ]
        changed = self.run_core(
            rows,
            [
                {"fn": "selectAllFiltered"},
                {"fn": "updateRow", "args": [1, {
                    "listing": {"ce_declaration": "Our own rewritten wording."}
                }]},
                {"fn": "batchApprove"},
            ],
        )
        self.assertEqual(changed["results"][2]["approved"], [])
        self.assertEqual(changed["results"][2]["skipped"][0]["kind"], "hard")
        self.assertIn("规定原文被改写", changed["results"][2]["skipped"][0]["reason"])
        self.assertEqual(changed["snapshot"]["actions"], {})

        restored = self.run_core(
            rows,
            [
                {"fn": "selectAllFiltered"},
                {"fn": "batchApprove"},
            ],
        )
        self.assertEqual(restored["results"][1]["approved"], [1])

    def test_explicit_ack_moves_a_review_row_to_queueable(self):
        rows = [review_row(1, requires_review_ack=True)]
        output = self.run_core(
            rows,
            [
                {"fn": "selectAllFiltered"},
                {"fn": "batchAck"},
                {"fn": "batchApprove"},
            ],
        )
        self.assertEqual(output["results"][1]["acked"], [1])
        self.assertEqual(output["snapshot"]["ack"], {"1": True})
        self.assertEqual(output["results"][2]["approved"], [1])
        self.assertEqual(output["snapshot"]["statusCounts"], {
            "total": 1, "queueable": 1, "review": 0, "blocked": 0
        })

    def test_hard_rule_approval_is_still_listed_for_submit_confirmation(self):
        rows = [
            review_row(
                9,
                can_approve=False,
                draft_screening={"blocked": [{"word": "gift"}], "review": []},
            )
        ]
        output = self.run_core(
            rows,
            [
                {"fn": "selectAllFiltered"},
                {"fn": "setAction", "args": [9, "approve"]},
            ],
        )
        self.assertEqual(output["snapshot"]["counts"]["approve"], 1)
        self.assertEqual(len(output["snapshot"]["hardApprovals"]), 1)
        self.assertIn("没有可批准的草稿", output["snapshot"]["hardApprovals"][0]["reason"])


class ReviewWorkbenchRenderTests(unittest.TestCase):
    def test_page_has_table_metrics_filters_batch_bar_and_drawer(self):
        page = render_rows([review_row(1)])
        for text in (
            "缩略标题",
            "详情",
            "总行数",
            "可入队",
            "需人工确认",
            "硬规则拦截",
            "全选筛选结果",
            "批量批准",
            "批量退回重写",
            "批量拒绝",
            "填入规定原文",
            "勾选年龄确认",
            "清除选择",
            "提交将生效",
            "恢复原文",
            "规定的固定原文",
            "未点击提交",
            "硬规则不能由页面批准放行",
        ):
            self.assertIn(text, page)
        self.assertIn("width: 430px", page)
        self.assertIn("font-size: 17px", page)
        self.assertIn("width: 22px; height: 22px", page)
        self.assertIn("PAGE_SIZE = 50", page)
        self.assertIn("table-wrap", page)
        self.assertIn("position: sticky", page)
        self.assertNotIn("<script src=", page)
        self.assertNotIn("cdn.", page)
        self.assertNotIn("@import", page)

    def test_row_data_escapes_script_breakout_and_round_trips(self):
        hostile = '</script><script>alert("x")</script>&value'
        page = render_rows([review_row(1, title=hostile)])
        self.assertNotIn(hostile, page)
        self.assertNotIn("<script>alert", page)
        match = DATA_RE.search(page)
        self.assertIsNotNone(match)
        data = json.loads(match.group(1))
        self.assertEqual(data[0]["title"], hostile)

    def test_row_values_that_look_like_page_placeholders_are_not_rewritten(self):
        hostile = (
            "__TOKEN_JSON__ __ROWS_JSON__ __BATCH_ID__ "
            "__THRESHOLD__ __MAX_RETRIES__ __INSTRUCTIONS__"
        )
        page = render_rows([review_row(1, title=hostile)])
        match = DATA_RE.search(page)
        self.assertIsNotNone(match)
        data = json.loads(match.group(1))
        self.assertEqual(data[0]["title"], hostile)

    def test_prescribed_text_is_embedded_verbatim(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row(country="FR", product_type="toy")
            row["CE Declaration"] = ""
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            payload = batch.prepare_review()
            prescribed = payload["rows"][0]["prescribed_text"][0]["text"]
            page = confirmation.render_page("review", payload)
            match = DATA_RE.search(page)
            self.assertIsNotNone(match)
            data = json.loads(match.group(1))
            self.assertEqual(data[0]["prescribed_text"][0]["text"], prescribed)
            self.assertIn("EU DECLARATION OF CONFORMITY", page)

    def test_two_hundred_rows_render_quickly_without_a_repo_fixture(self):
        rows = [review_row(index) for index in range(1, 201)]
        started = time.perf_counter()
        page = render_rows(rows)
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 2.0, f"200-row render took {elapsed:.3f}s")
        self.assertLess(len(page.encode("utf-8")), 2_000_000)
        match = DATA_RE.search(page)
        self.assertIsNotNone(match)
        self.assertEqual(len(json.loads(match.group(1))), 200)


@unittest.skipUnless(NODE, "Node.js is required for the 200-row submission check")
class ReviewLargeBatchTests(unittest.TestCase):
    def test_two_hundred_row_submission_stays_within_request_limit(self):
        rows = [review_row(index) for index in range(1, 201)]
        page = render_rows(rows)
        started = time.perf_counter()
        output = run_core_page(
            page,
            rows,
            [
                {"fn": "selectAllFiltered"},
                {"fn": "batchApprove"},
            ],
        )
        elapsed = time.perf_counter() - started
        self.assertEqual(output["results"][1]["approved"], list(range(1, 201)))
        self.assertEqual(output["snapshot"]["counts"]["approve"], 200)
        self.assertEqual(output["snapshot"]["hardApprovals"], [])
        body = json.dumps({"token": "test-token", "rows": output["snapshot"]["submission"]})
        self.assertLess(len(body.encode("utf-8")), confirmation.MAX_BODY_BYTES)
        self.assertLess(elapsed, 10.0, f"200-row core submission took {elapsed:.3f}s")


class ReviewPrescribedTextTests(unittest.TestCase):
    def _prepared_review(self, directory: str):
        row = product_row(country="FR", product_type="toy")
        row["CE Declaration"] = ""
        batch = make_batch(Path(directory), [row])
        prepare_candidates(batch)
        batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
        payload = batch.prepare_review()
        return batch, payload

    @unittest.skipUnless(NODE, "Node.js is required for the workbench fill action")
    def test_batch_filled_prescribed_text_is_submitted_verbatim_and_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            batch, payload = self._prepared_review(directory)
            prescribed = payload["rows"][0]["prescribed_text"][0]["text"]
            page = confirmation.render_page("review", payload)
            output = run_core_page(
                page,
                payload["rows"],
                [
                    {"fn": "selectAllFiltered"},
                    {"fn": "batchFillPrescribed"},
                    {"fn": "setAction", "args": [1, "approve"]},
                ],
            )
            snapshot = output["snapshot"]
            self.assertEqual(snapshot["listings"]["1"]["ce_declaration"], prescribed)
            submission = snapshot["submission"]
            self.assertEqual(len(submission), 1)
            self.assertEqual(submission[0]["listing"]["ce_declaration"], prescribed)
            applied = batch.apply_review_result({"rows": submission})
            self.assertTrue(applied["applied"][0]["ok"], applied["applied"][0])
            self.assertEqual(batch.row(1)["status"], "queued")

    @unittest.skipUnless(NODE, "Node.js is required for the workbench fill action")
    def test_edited_prescribed_text_is_still_rejected_verbatim(self):
        with tempfile.TemporaryDirectory() as directory:
            batch, payload = self._prepared_review(directory)
            page = confirmation.render_page("review", payload)
            output = run_core_page(
                page,
                payload["rows"],
                [
                    {"fn": "selectAllFiltered"},
                    {"fn": "batchFillPrescribed"},
                    {"fn": "setAction", "args": [1, "approve"]},
                ],
            )
            submission = output["snapshot"]["submission"]
            submission[0]["listing"]["ce_declaration"] += " Our own wording."
            applied = batch.apply_review_result({"rows": submission})
            self.assertFalse(applied["applied"][0]["ok"])
            self.assertEqual(batch.row(1)["status"], "awaiting_review")
            self.assertEqual(batch._exportable_rows(), [])


class ReviewNoSubmitTests(unittest.TestCase):
    def test_closing_without_posting_never_writes_a_result_file(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row()
            row["LUCID"] = ""
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            payload = batch.prepare_review()
            confirmation.prepare_page(batch.workspace, "review", payload)
            server = confirmation.ConfirmationServer(
                batch.workspace, "review", open_browser=False
            ).start()
            try:
                with urllib.request.urlopen(server.url) as response:
                    self.assertEqual(response.status, 200)
                    self.assertIn("Shelfcheck", response.read().decode("utf-8"))
                self.assertFalse(server.wait_for_result(0.4))
            finally:
                server.stop()
            self.assertFalse(confirmation.result_path(batch.workspace, "review").exists())
            self.assertTrue(confirmation.pending_path(batch.workspace, "review").exists())


if __name__ == "__main__":
    unittest.main()
