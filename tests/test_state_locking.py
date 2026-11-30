"""Workspace state locking: concurrent read-modify-write must not lose updates."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from tests.helpers import make_batch, process_good

from shelfcheck.state import Workspace
from shelfcheck.workflow import Batch


class StateLockTests(unittest.TestCase):
    def test_concurrent_batch_updates_do_not_overwrite_each_other(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            workspace = Workspace(batch.workspace.root)

            def increment(_: int) -> None:
                for _ in range(10):
                    workspace.update_batch(
                        lambda state: state.__setitem__(
                            "counter", int(state.get("counter", 0)) + 1
                        )
                    )

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(increment, range(8)))

            state = workspace.load_batch()
            self.assertEqual(state["counter"], 80)
            self.assertTrue(workspace.batch_file.is_file())
            json.loads(workspace.batch_file.read_text(encoding="utf-8"))

    def test_direct_saves_merge_concurrent_additive_keys(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            workspace = Workspace(batch.workspace.root)
            start = threading.Barrier(2)

            def write_key(key: str) -> None:
                state = workspace.load_batch()
                state[key] = key
                start.wait()
                workspace.save_batch(state)

            threads = [
                threading.Thread(target=write_key, args=(key,))
                for key in ("left", "right")
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

            state = workspace.load_batch()
            self.assertEqual(state["left"], "left")
            self.assertEqual(state["right"], "right")

    def test_concurrent_exports_are_both_recorded_in_batch_state(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            process_good(batch)
            left = Batch.load(batch.workspace.root)
            right = Batch.load(batch.workspace.root)

            with ThreadPoolExecutor(max_workers=2) as pool:
                paths = list(pool.map(lambda item: item.export()["path"], (left, right)))

            self.assertEqual(len(set(paths)), 2)
            self.assertTrue(all(Path(path).is_file() for path in paths))
            state = Workspace(batch.workspace.root).load_batch()
            self.assertEqual(len(state["exports"]), 2)

    def test_concurrent_row_updates_do_not_lose_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            batch = make_batch(Path(directory))
            workspace = Workspace(batch.workspace.root)

            def increment(_: int) -> None:
                for _ in range(10):
                    workspace.update_row(
                        1,
                        lambda row: row.__setitem__(
                            "counter", int(row.get("counter", 0)) + 1
                        ),
                    )

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(increment, range(8)))

            row = workspace.load_row(1)
            self.assertEqual(row["counter"], 80)
            self.assertEqual(row["sku"], "A1")


if __name__ == "__main__":
    unittest.main()
