"""A cross-process exclusive lock on a stable file.

``ScopeLocks`` serializes one process. The CLI, standalone servers and the
daemon are separate processes, so a read-modify-write that all of them perform
takes this lock too. The operating system drops it when the holder dies.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TypeVar

DEFAULT_LOCK_TIMEOUT_SECONDS = 30.0
_POLL_SECONDS = 0.02
_BUSY_FILE_SECONDS = 3.0
_FILES_ARE_EXCLUSIVE = sys.platform == "win32"
_Result = TypeVar("_Result")


def _try_lock(fd: int) -> bool:
    if sys.platform == "win32":
        import msvcrt

        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def exclusive_file_lock(path: Path, *, timeout: float = DEFAULT_LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Hold ``path`` exclusively. Not reentrant: do not nest it on one path."""

    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{path.name} is held by another process (waited {timeout:g}s); retry this call later")
            time.sleep(_POLL_SECONDS)
        try:
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


def when_free(action: Callable[[], _Result]) -> _Result:
    """Open or replace a file that another process may be using at this very moment.

    Windows refuses to replace a file while somebody reads it, and to open one
    that is being replaced. Both last milliseconds, so try again for a while.
    """

    deadline = time.monotonic() + _BUSY_FILE_SECONDS
    while True:
        try:
            return action()
        except PermissionError:
            if not _FILES_ARE_EXCLUSIVE or time.monotonic() >= deadline:
                raise
            time.sleep(_POLL_SECONDS)


__all__ = ["DEFAULT_LOCK_TIMEOUT_SECONDS", "exclusive_file_lock", "when_free"]
