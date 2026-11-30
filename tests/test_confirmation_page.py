"""Local confirmation page tests: loopback binding, port fallback, persistence."""

from __future__ import annotations

import json
import socket
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from tests.helpers import (
    GOOD_TAGS,
    GOOD_TITLE,
    make_batch,
    prepare_candidates,
    product_row,
)

from shelfcheck import confirmation
from shelfcheck.errors import ConfirmationError


class ConfirmationPageTests(unittest.TestCase):
    def test_server_refuses_to_start_before_content_is_prepared(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            server = confirmation.ConfirmationServer(batch.workspace, "review", open_browser=False)
            with self.assertRaises(ConfirmationError):
                server.start()

    def test_server_binds_loopback_only_and_scans_to_the_next_free_port(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            payload = batch.prepare_review()
            confirmation.prepare_page(batch.workspace, "review", payload)
            occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            occupied.bind(("127.0.0.1", 0))
            try:
                occupied.listen(1)
                requested = occupied.getsockname()[1]
                server = confirmation.ConfirmationServer(
                    batch.workspace, "review", port=requested, open_browser=False
                ).start()
                try:
                    self.assertNotEqual(server.actual_port, requested)
                    self.assertEqual(server.host, "127.0.0.1")
                    self.assertEqual(
                        server.httpd.server_address[0],
                        "127.0.0.1",
                    )
                    self.assertTrue(server.url.startswith("http://127.0.0.1:"))
                    with urllib.request.urlopen(server.url) as response:
                        self.assertEqual(response.status, 200)
                        body = response.read().decode("utf-8")
                    self.assertIn("Shelfcheck", body)
                finally:
                    server.stop()
            finally:
                occupied.close()

    def test_review_submission_is_persisted_and_revalidated(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row()
            row["LUCID"] = ""
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            self.assertEqual(batch.row(1)["status"], "awaiting_review")
            payload = batch.prepare_review()
            self.assertEqual([item["index"] for item in payload["rows"]], [1])
            confirmation.prepare_page(batch.workspace, "review", payload)
            server = confirmation.ConfirmationServer(
                batch.workspace, "review", open_browser=False
            ).start()
            try:
                with urllib.request.urlopen(server.url) as response:
                    page = response.read().decode("utf-8")
                self.assertIn(GOOD_TITLE, page)
                pending = json.loads(
                    confirmation.pending_path(batch.workspace, "review").read_text(encoding="utf-8")
                )
                body = {
                    "token": pending["page_token"],
                    "rows": [{
                        "index": 1,
                        "action": "approve",
                        "title": GOOD_TITLE,
                        "tags": GOOD_TAGS,
                        "review_ack": False,
                        "listing": {
                            "lucid_packaging_registration_number": "DE1234567890123",
                        },
                    }]
                }
                request = urllib.request.Request(
                    server.url + "api/submit",
                    data=json.dumps(body).encode("utf-8"),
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
            result_file = confirmation.result_path(batch.workspace, "review")
            self.assertTrue(result_file.exists())
            applied = batch.apply_review_result(json.loads(result_file.read_text(encoding="utf-8")))
            self.assertTrue(applied["applied"][0]["ok"])
            self.assertEqual(batch.row(1)["status"], "queued")

    def test_review_page_contains_prescribed_ce_text_for_a_missing_declaration(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row(country="FR", product_type="toy")
            row["CE Declaration"] = ""
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            payload = batch.prepare_review()
            prepared = confirmation.prepare_page(batch.workspace, "review", payload)
            page = Path(prepared["html"]).read_text(encoding="utf-8")
            self.assertIn("EU DECLARATION OF CONFORMITY", page)
            self.assertIn("规定的固定原文", page)

    def test_review_submission_cannot_approve_edited_prohibited_words(self):
        with tempfile.TemporaryDirectory() as directory:
            row = product_row()
            row["LUCID"] = ""
            batch = make_batch(Path(directory), [row])
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            batch.prepare_review()
            result = batch.apply_review_result({
                "rows": [{
                    "index": 1,
                    "action": "approve",
                    "title": "Eco-friendly waterproof hiking shoes",
                    "tags": "eco-friendly, hiking shoes",
                    "review_ack": True,
                    "listing": {"lucid_packaging_registration_number": "DE1234567890123"},
                }]
            })
            self.assertFalse(result["applied"][0]["ok"])
            self.assertEqual(batch.row(1)["status"], "awaiting_review")
            self.assertEqual(batch._exportable_rows(), [])

    def test_page_start_failure_falls_back_to_conversation(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            payload = batch.prepare_review()
            confirmation.prepare_page(batch.workspace, "review", payload)
            with patch.object(confirmation.ConfirmationServer, "start", side_effect=OSError("port busy")):
                result = confirmation.open_page(batch.workspace, "review", open_browser=False)
            self.assertFalse(result["opened"])
            self.assertEqual(result["fallback"], "conversation")
            self.assertIn("port busy", result["reason"])
            self.assertIn("沉默不等于同意", result["instruction"])


if __name__ == "__main__":
    unittest.main()
