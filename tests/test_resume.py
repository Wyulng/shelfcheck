"""Resume tests: an interrupted row continues from its failed step only."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import COMPETITORS, make_batch, prepare_candidates

from shelfcheck.workflow import Batch


class ResumeTests(unittest.TestCase):
    def test_screening_failure_resumes_from_screening_not_from_competitors(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            batch.record_competitors(1, COMPETITORS)
            original_competitors = batch.row(1)["competitors"]
            with patch(
                "shelfcheck.workflow.screening.screen_candidate_pool",
                side_effect=RuntimeError("temporary screen failure"),
            ):
                with self.assertRaises(RuntimeError):
                    batch.record_word_sources(1, ["wasserdichte wanderschuhe herren", "trekking schuhe"])
            failed = batch.row(1)
            self.assertEqual(failed["status"], "failed")
            self.assertEqual(failed["step"], "screening")
            self.assertIn("temporary screen failure", failed["last_error"])
            self.assertEqual(failed["competitors"]["items"], original_competitors["items"])
            self.assertEqual(
                [item["word"] for item in failed["word_sources"]["candidates"]],
                ["wasserdichte wanderschuhe herren", "trekking schuhe"],
            )

            reloaded = Batch.load(batch.workspace.root)
            resumed = reloaded.resume()
            self.assertEqual(resumed["resumed"][0]["row"], 1)
            self.assertEqual(resumed["resumed"][0]["from_step"], "screening")
            after = reloaded.row(1)
            self.assertEqual(after["step"], "draft")
            self.assertEqual(after["status"], "pending")
            self.assertEqual(after["competitors"]["items"], original_competitors["items"])
            self.assertGreater(after["screening"]["counts"]["passed"], 0)

    def test_next_action_points_to_resume_after_a_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            batch.record_competitors(1, COMPETITORS)
            with patch(
                "shelfcheck.workflow.screening.screen_candidate_pool",
                side_effect=RuntimeError("boom"),
            ):
                with self.assertRaises(RuntimeError):
                    batch.record_word_sources(1, ["trekking schuhe"])
            action = batch.next_action()
            self.assertEqual(action["action"], "resume")
            self.assertIn("resume", action["command"])

    def test_resume_does_not_replay_completed_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            from tests.helpers import process_good

            batch = make_batch(Path(directory))
            process_good(batch)
            queued_before = batch.row(1)
            resumed = batch.resume()
            self.assertEqual(resumed["resumed"], [])
            self.assertEqual(resumed["needs_agent"], [])
            self.assertEqual(batch.row(1)["status"], queued_before["status"])


if __name__ == "__main__":
    unittest.main()
