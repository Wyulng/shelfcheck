"""Durable local state for plugin runs.

Each batch has its own workspace.  ``batch.json`` holds configuration and
summary state; every row is persisted separately, so a resumed process can
continue from the exact failed step without replaying completed rows.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .errors import WorkflowError

try:  # pragma: no cover - the normal path has the declared package
    from filelock import FileLock
except ModuleNotFoundError:  # pragma: no cover - fallback for a host without filelock
    from ._filelock import FileLock

LOCK_TIMEOUT = 30.0
_LOCKS: dict[str, FileLock] = {}
_LOCKS_GUARD = threading.Lock()


def utc_now() -> str:
    """Return a stable UTC timestamp string for state and results."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def timestamp_slug() -> str:
    """Timestamp fragment used in export filenames."""
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def new_batch_id() -> str:
    """Human-sortable batch id with a short random suffix."""
    return f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"


def atomic_write_json(path: str | Path, payload: Any) -> Path:
    """Write JSON atomically so an interrupted process never leaves half a file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return target


def read_json(path: str | Path, default: Any = None) -> Any:
    """Read JSON, returning ``default`` when the file is absent or unreadable."""
    try:
        with Path(path).open("r", encoding="utf-8") as stream:
            return json.load(stream)
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return default


def require_workspace(path: str | Path) -> Path:
    """Validate an existing batch workspace before any state transition."""
    workspace = Path(path).expanduser().resolve()
    if not (workspace / "batch.json").is_file():
        raise WorkflowError(
            "找不到批次状态文件；请先运行 init 读取 SKU 表。",
            details={"workspace": str(workspace)},
        )
    return workspace


def _workspace_lock(root: Path) -> FileLock:
    """Return the process-wide lock object shared by all Workspace handles."""
    key = str(root)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            root.mkdir(parents=True, exist_ok=True)
            lock = FileLock(str(root / ".shelfcheck.lock"), timeout=LOCK_TIMEOUT)
            _LOCKS[key] = lock
        return lock


class Workspace:
    """Path helpers for one batch workspace."""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser().resolve()

    @property
    def batch_file(self) -> Path:
        return self.root / "batch.json"

    @property
    def rows_dir(self) -> Path:
        return self.root / "rows"

    @property
    def confirmation_dir(self) -> Path:
        return self.root / "confirmation"

    @property
    def exports_dir(self) -> Path:
        return self.root / "exports"

    @property
    def cache_dir(self) -> Path:
        return self.root / ".shelfcheck-cache"

    @contextmanager
    def lock(self) -> Iterator[None]:
        """Serialize state reads and writes for this workspace.

        The lock is re-entrant per thread, so a public workflow method can hold
        it while its helpers read and write rows.  Separate processes contend
        on the same ``.shelfcheck.lock`` file.
        """
        with _workspace_lock(self.root):
            yield

    def row_file(self, index: int) -> Path:
        return self.rows_dir / f"{int(index):04d}.json"

    def confirmation_file(self, stage: str, kind: str, extension: str = "json") -> Path:
        return self.confirmation_dir / f"{stage}.{kind}.{extension}"

    def ensure(self) -> None:
        self.rows_dir.mkdir(parents=True, exist_ok=True)
        self.confirmation_dir.mkdir(parents=True, exist_ok=True)
        self.exports_dir.mkdir(parents=True, exist_ok=True)

    def load_batch(self) -> dict[str, Any]:
        if not self.batch_file.is_file():
            raise WorkflowError(
                "批次状态文件无法读取。", details={"workspace": str(self.root)}
            )
        with self.lock():
            payload = read_json(self.batch_file)
            if not isinstance(payload, dict):
                raise WorkflowError(
                    "批次状态文件无法读取。", details={"workspace": str(self.root)}
                )
            return payload

    def save_batch(self, payload: dict[str, Any], *, merge: bool = True) -> None:
        with self.lock():
            # Keep concurrent additive writes (a new export entry, a setup
            # flag written by another command) instead of replacing the whole
            # file with a stale snapshot.  The workflow refreshes its state
            # under the same lock before writing, so the merged values still
            # reflect the current command.
            if merge:
                current = read_json(self.batch_file)
                if isinstance(current, dict):
                    merged = dict(current)
                    merged.update(payload)
                    payload = merged
            payload["updated_at"] = utc_now()
            atomic_write_json(self.batch_file, payload)

    def update_batch(self, mutate: Callable[[dict[str, Any]], Any]) -> Any:
        """Locked read-modify-write of ``batch.json``.

        This is the safe primitive for concurrent commands: the callback sees
        the latest on-disk state and its mutation is persisted before the lock
        is released.
        """
        with self.lock():
            payload = self.load_batch()
            result = mutate(payload)
            self.save_batch(payload, merge=False)
            return result

    def load_row(self, index: int) -> dict[str, Any]:
        if not self.row_file(index).is_file():
            raise WorkflowError(
                f"第 {index} 行的状态文件不存在或无法读取。",
                details={"row": index, "workspace": str(self.root)},
            )
        with self.lock():
            payload = read_json(self.row_file(index))
            if not isinstance(payload, dict):
                raise WorkflowError(
                    f"第 {index} 行的状态文件不存在或无法读取。",
                    details={"row": index, "workspace": str(self.root)},
                )
            return payload

    def save_row(self, payload: dict[str, Any]) -> None:
        with self.lock():
            payload["updated_at"] = utc_now()
            atomic_write_json(self.row_file(int(payload["index"])), payload)

    def update_row(self, index: int, mutate: Callable[[dict[str, Any]], Any]) -> Any:
        """Locked read-modify-write of one row file."""
        with self.lock():
            payload = self.load_row(index)
            result = mutate(payload)
            self.save_row(payload)
            return result
