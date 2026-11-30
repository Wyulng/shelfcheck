"""Minimal ``filelock.FileLock`` fallback for the read-only plugin path.

``services.rule_manager`` imports ``filelock`` at module import time.  The
plugin only reads rules, but it still has to import that module.  ``filelock``
is declared in ``requirements.txt``; this fallback keeps the
plugin importable on a host where the small dependency has not been installed
yet.  It is not a second rule engine and it is never used when the real package
is available.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any


class FileLock:
    """Cross-platform exclusive file lock with the subset used by rule_manager."""

    def __init__(self, lock_file: str | os.PathLike[str], timeout: float = 10) -> None:
        self.lock_file = Path(lock_file)
        self.timeout = timeout
        self._handle: Any = None

    def acquire(self, timeout: float | None = None) -> "FileLock":
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        handle = self.lock_file.open("a+b")
        while True:
            try:
                if os.name == "nt":  # pragma: no cover - Windows
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._handle = handle
                return self
            except OSError:
                if time.monotonic() >= deadline:
                    handle.close()
                    raise TimeoutError(
                        f"could not acquire file lock: {self.lock_file}"
                    )
                time.sleep(0.05)

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            if os.name == "nt":  # pragma: no cover - Windows
                import msvcrt

                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
            self._handle = None

    def __enter__(self) -> "FileLock":
        return self.acquire()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()

    def __del__(self) -> None:  # pragma: no cover - best effort
        try:
            self.release()
        except Exception:
            pass
