"""Confirmation-page request-forgery defenses: token, Origin, JSON content type."""

from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from tests.helpers import make_batch

from shelfcheck import confirmation


class ConfirmationSecurityTests(unittest.TestCase):
    def _server(self, directory: str):
        batch = make_batch(Path(directory), setup="pending")
        payload = batch.prepare_setup()
        confirmation.prepare_page(batch.workspace, "setup", payload)
        pending = json.loads(
            confirmation.pending_path(batch.workspace, "setup").read_text(encoding="utf-8")
        )
        server = confirmation.ConfirmationServer(
            batch.workspace, "setup", open_browser=False
        ).start()
        return batch, server, pending["page_token"]

    def _post(
        self,
        server,
        body: dict,
        *,
        content_type: str = "application/json",
        origin: str | None = None,
        token_header: str | None = None,
    ) -> int:
        headers = {"Content-Type": content_type}
        if origin is not None:
            headers["Origin"] = origin
        if token_header is not None:
            headers["X-Shelfcheck-Token"] = token_header
        request = urllib.request.Request(
            server.url + "api/submit",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code

    def test_missing_token_is_rejected_without_writing_a_result(self):
        with tempfile.TemporaryDirectory() as directory:
            batch, server, token = self._server(directory)
            try:
                status = self._post(
                    server,
                    {"action": "confirm", "threshold": 0, "max_retries": 10},
                    origin=f"http://127.0.0.1:{server.actual_port}",
                )
                self.assertEqual(status, 403)
                self.assertFalse(
                    confirmation.result_path(batch.workspace, "setup").exists()
                )
            finally:
                server.stop()

    def test_wrong_token_is_rejected_without_writing_a_result(self):
        with tempfile.TemporaryDirectory() as directory:
            batch, server, token = self._server(directory)
            try:
                status = self._post(
                    server,
                    {
                        "token": "not-the-token",
                        "action": "confirm",
                        "threshold": 0,
                        "max_retries": 10,
                    },
                    origin=f"http://127.0.0.1:{server.actual_port}",
                    token_header="not-the-token",
                )
                self.assertEqual(status, 403)
                self.assertFalse(
                    confirmation.result_path(batch.workspace, "setup").exists()
                )
            finally:
                server.stop()

    def test_wrong_origin_is_rejected_even_with_the_right_token(self):
        with tempfile.TemporaryDirectory() as directory:
            batch, server, token = self._server(directory)
            try:
                status = self._post(
                    server,
                    {"token": token, "action": "confirm"},
                    origin="http://evil.example",
                    token_header=token,
                )
                self.assertEqual(status, 403)
                self.assertFalse(
                    confirmation.result_path(batch.workspace, "setup").exists()
                )
            finally:
                server.stop()

    def test_text_plain_cross_site_simple_request_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            batch, server, token = self._server(directory)
            try:
                status = self._post(
                    server,
                    {"token": token, "action": "confirm", "threshold": 0},
                    content_type="text/plain",
                    origin=f"http://127.0.0.1:{server.actual_port}",
                    token_header=token,
                )
                self.assertEqual(status, 415)
                self.assertFalse(
                    confirmation.result_path(batch.workspace, "setup").exists()
                )
            finally:
                server.stop()

    def test_body_token_is_accepted_and_the_token_is_not_persisted_in_the_result(self):
        with tempfile.TemporaryDirectory() as directory:
            batch, server, token = self._server(directory)
            try:
                status = self._post(
                    server,
                    {"token": token, "action": "skip"},
                    origin=f"http://127.0.0.1:{server.actual_port}",
                )
                self.assertEqual(status, 200)
                result = json.loads(
                    confirmation.result_path(batch.workspace, "setup").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(result["action"], "skip")
                self.assertNotIn("page_token", result)
                self.assertTrue(server.wait_for_result(3))
            finally:
                server.stop()

    def test_token_is_one_time_and_resubmission_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            batch, server, token = self._server(directory)
            try:
                origin = f"http://127.0.0.1:{server.actual_port}"
                first = self._post(
                    server, {"token": token, "action": "skip"},
                    origin=origin, token_header=token,
                )
                self.assertEqual(first, 200)
                second = self._post(
                    server,
                    {"token": token, "action": "confirm", "threshold": 0},
                    origin=origin,
                    token_header=token,
                )
                self.assertEqual(second, 409)
                result = json.loads(
                    confirmation.result_path(batch.workspace, "setup").read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(result["action"], "skip")
            finally:
                server.stop()


if __name__ == "__main__":
    unittest.main()
