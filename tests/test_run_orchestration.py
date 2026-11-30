"""One-command run orchestration stops at model/user decisions."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import (
    COMPETITORS,
    GOOD_TAGS,
    GOOD_TITLE,
    make_batch,
    prepare_candidates,
)

from shelfcheck import cli


class RunOrchestrationTests(unittest.TestCase):
    def test_run_stops_at_setup_confirmation(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), setup="pending")
            result = batch.run()
            self.assertEqual(result["stopped_at"], "confirm_setup")
            self.assertEqual(result["next"]["action"], "confirm_setup")

    def test_run_queries_sources_then_stops_at_draft(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            batch.record_competitors(1, COMPETITORS)

            def fake_get_json(url, params, timeout):
                if "amazon" in url:
                    return {"suggestions": [{"value": "trekking schuhe"}]}
                return ["trail", ["trekking schuhe"]]

            with patch("shelfcheck.sources._get_json", side_effect=fake_get_json):
                result = batch.run(seeds=["trail"], total_timeout=5.0)
            self.assertEqual(result["stopped_at"], "draft")
            self.assertEqual(batch.row(1)["step"], "draft")
            self.assertEqual(result["next"]["action"], "draft")

    def test_run_never_approves_a_review_row(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory), auto_queue=False)
            prepare_candidates(batch)
            batch.submit_draft(1, GOOD_TITLE, GOOD_TAGS)
            result = batch.run()
            self.assertEqual(result["stopped_at"], "confirm_review")
            self.assertEqual(batch.row(1)["status"], "awaiting_review")

    def test_run_cli_returns_json(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            batch.record_competitors(1, COMPETITORS)
            output = io.StringIO()
            with patch("shelfcheck.sources._get_json", side_effect=sources_fake):
                with contextlib.redirect_stdout(output):
                    code = cli.main([
                        "run", "--workspace", str(batch.workspace.root),
                        "--seeds", "trail",
                    ])
            self.assertEqual(code, 0)
            payload = json.loads(output.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["run"]["next"]["action"], "draft")


def sources_fake(url, params, timeout):
    if "amazon" in url:
        return {"suggestions": [{"value": "trekking schuhe"}]}
    return ["trail", ["trekking schuhe"]]


if __name__ == "__main__":
    unittest.main()
