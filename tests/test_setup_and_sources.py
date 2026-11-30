"""Batch setup and external-word-source behavior tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.helpers import COMPETITORS, make_batch, product_row

from shelfcheck import confirmation
from shelfcheck.errors import WorkflowError
from shelfcheck.workflow import Batch


class SetupGateTests(unittest.TestCase):
    def test_processing_refuses_to_start_before_setup_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), setup="pending")
            with self.assertRaises(WorkflowError) as context:
                batch.record_competitors(1, COMPETITORS)
            self.assertIn("还没有确认", context.exception.message)
            self.assertEqual(batch.row(1)["step"], "competitors")
            self.assertEqual(batch.row(1)["competitors"]["status"], "pending")

    def test_setup_page_content_is_prepared_with_defaults_and_mapping(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), setup="pending")
            payload = batch.setup_payload()
            self.assertEqual(payload["defaults"], {
                "threshold": 70,
                "max_retries": 2,
                "auto_queue": True,
            })
            self.assertEqual(payload["mapping"]["sku"], "SKU")
            self.assertEqual(payload["countries"], ["DE"])
            prepared = confirmation.prepare_page(batch.workspace, "setup", payload)
            html = Path(prepared["html"]).read_text(encoding="utf-8")
            self.assertIn("确认设置，开始处理", html)
            self.assertIn("70", html)
            self.assertIn("SKU", html)

    def test_explicit_setup_confirmation_updates_the_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), setup="pending")
            result = batch.apply_setup_result({
                "action": "confirm",
                "threshold": 82,
                "max_retries": 1,
                "auto_queue": False,
            })
            self.assertEqual(result["setup_status"], "confirmed")
            self.assertEqual(batch.state["threshold"], 82)
            self.assertEqual(batch.state["max_retries"], 1)
            self.assertFalse(batch.state["auto_queue"])
            self.assertEqual(batch.next_action()["action"], "lookup_competitors")

    def test_explicit_skip_uses_defaults_for_unstated_values(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), setup="pending", threshold=88, max_retries=4)
            result = batch.apply_setup_result({"action": "skip"})
            self.assertEqual(result["setup_status"], "skipped")
            # Skipping does not silently reset values the user already stated.
            self.assertEqual(batch.state["threshold"], 88)
            self.assertEqual(batch.state["max_retries"], 4)

    def test_setup_page_skip_action_is_persisted(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), setup="pending")
            confirmation.prepare_page(batch.workspace, "setup", batch.setup_payload())
            server = confirmation.ConfirmationServer(
                batch.workspace, "setup", open_browser=False
            ).start()
            try:
                import json
                import urllib.request

                pending = json.loads(
                    confirmation.pending_path(batch.workspace, "setup").read_text(encoding="utf-8")
                )
                request = urllib.request.Request(
                    server.url + "api/submit",
                    data=json.dumps({
                        "token": pending["page_token"],
                        "action": "skip",
                    }).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Origin": f"http://127.0.0.1:{server.actual_port}",
                        "X-Shelfcheck-Token": pending["page_token"],
                    },
                    method="POST",
                )
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(response.status, 200)
                self.assertTrue(server.wait_for_result(3))
            finally:
                server.stop()
            submitted = confirmation.read_json(confirmation.result_path(batch.workspace, "setup"))
            self.assertEqual(submitted["action"], "skip")
            batch.apply_setup_result(submitted)
            self.assertEqual(batch.state["setup_status"], "skipped")


class WordSourceTests(unittest.TestCase):
    def test_empty_word_source_pauses_the_row_without_drafting(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            batch.record_competitors(1, COMPETITORS)
            result = batch.record_word_sources(1, [])
            row = batch.row(1)
            self.assertEqual(row["status"], "paused_no_words")
            self.assertEqual(row["step"], "word_sources")
            self.assertIn("no_word_source_candidates", [gap["code"] for gap in row["gaps"]])
            self.assertEqual(row["draft"]["title"], "")
            self.assertEqual(result["next"]["action"], "query_word_sources")

    def test_no_seeds_means_no_source_query_and_a_pause(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row(description="防水轻量登山鞋")
            batch = make_batch(Path(directory), [row])
            batch.record_competitors(1, COMPETITORS)
            result = batch.query_word_sources(1)
            self.assertEqual(batch.row(1)["status"], "paused_no_words")
            self.assertEqual(result["gaps"][0]["code"], "no_word_source_candidates")

    def test_competitor_lookup_failure_is_a_warning_and_the_row_continues(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            result = batch.record_competitors(
                1, [], status="failed", warning="search API unavailable"
            )
            row = batch.row(1)
            self.assertEqual(row["competitors"]["status"], "failed")
            self.assertEqual(row["competitors"]["warning"], "search API unavailable")
            self.assertEqual(row["step"], "word_sources")
            self.assertEqual(result["next"]["action"], "query_word_sources")
            # The row still accepts candidates and keeps processing.
            from tests.helpers import CANDIDATES

            batch.record_word_sources(1, CANDIDATES)
            self.assertEqual(batch.row(1)["step"], "draft")

    def test_paused_row_can_accept_more_candidates_later(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            batch.record_competitors(1, COMPETITORS)
            batch.record_word_sources(1, [])
            self.assertEqual(batch.row(1)["status"], "paused_no_words")
            batch.record_word_sources(1, ["trekking schuhe", "wasserdichte wanderschuhe herren"])
            self.assertEqual(batch.row(1)["step"], "draft")
            self.assertGreater(batch.row(1)["screening"]["counts"]["passed"], 0)


if __name__ == "__main__":
    unittest.main()
