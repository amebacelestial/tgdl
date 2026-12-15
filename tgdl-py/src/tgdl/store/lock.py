"""The lock of a data folder: one tgdl at a time uses the TDLib database in it.

TDLib's database serves a single process. A second tgdl that starts while one is running
has to find that out at once, before it touches the database, and say who is there.

The lock is an operating-system lock on an open file (`msvcrt.locking` on Windows, `flock`
elsewhere), never the mere existence of the file: the system drops it when the process that
holds it ends, however it ends, so a crashed run cannot block the next one. The file stays
where it is between runs; while the lock is held it carries one line of JSON about the
holder (`pid`, `command`, `started`), which is what the other process reports.

`FileLock` is one such lock. `hold` / `drop` are what the application uses: inside one
process the lock of a path is taken once and counted, so the process never blocks itself.
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

LOCK_FILE_NAME = "tgdl.lock"

#: The byte that is locked. Windows denies other processes the bytes of a locked range, so
#: it lies far beyond the line about the holder, which stays readable.
_LOCK_OFFSET = 1 << 30
_INFO_LIMIT = 4096
#: What a non-blocking lock attempt answers when somebody else holds the lock.
_BUSY_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK})


class LockBusy(Exception):
    """Another process holds the lock. `holder` is what it wrote about itself (maybe nothing)."""

    def __init__(self, path: Path, holder: Mapping[str, Any]) -> None:
        super().__init__(f"{path} is locked by another process")
        self.path = path
        self.holder: dict[str, Any] = dict(holder)


def _lock(fd: int) -> None:
    """Lock the file without waiting; `OSError` when it cannot be locked now."""
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


class FileLock:
    """An exclusive lock on `path`, held from `acquire()` until `release()` or the end of
    the process. Two `FileLock` objects exclude each other, also inside one process."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self, info: Mapping[str, Any] | None = None) -> bool:
        """Take the lock without waiting and write `info` about the holder into the file.

        False when somebody else holds it. Where locking is not possible at all (a folder
        that cannot be written, a file system without locks) the answer is True and nothing
        is held: the lock is a courtesy on top of TDLib's own guard, never an obstacle.
        """
        if self._fd is not None:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
        except OSError as exc:
            log.warning("No lock on %s: %s", self.path, exc)
            return True
        try:
            _lock(fd)
        except OSError as exc:
            os.close(fd)
            if exc.errno in _BUSY_ERRNOS:
                return False
            log.warning("No lock on %s: %s", self.path, exc)
            return True
        self._fd = fd
        line = json.dumps(dict(info or {}), ensure_ascii=False).encode("utf-8")[:_INFO_LIMIT]
        with contextlib.suppress(OSError):  # the line is for messages only
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, line)
        return True

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)  # nobody is here any more
        with contextlib.suppress(OSError):
            _unlock(fd)
        with contextlib.suppress(OSError):
            os.close(fd)

    def holder(self) -> dict[str, Any]:
        """What the current holder wrote about itself; empty when that cannot be read."""
        return read_holder(self.path)


def read_holder(path: Path) -> dict[str, Any]:
    """The line of JSON in a lock file, as a dict (empty when missing or unreadable)."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        return {}
    try:
        raw = os.read(fd, _INFO_LIMIT)
    except OSError:
        return {}
    finally:
        os.close(fd)
    try:
        value = json.loads(raw.decode("utf-8"))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


# ─── One lock per path and process ────────────────────────────

_held: dict[str, tuple[FileLock, int]] = {}


def _key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(path))


def hold(path: Path, info: Mapping[str, Any] | None = None) -> None:
    """Hold the lock of `path` for this process (counted: every `hold` needs its `drop`).
    Raises `LockBusy`, at once, when another process holds it."""
    key = _key(path)
    current = _held.get(key)
    if current is not None:
        _held[key] = (current[0], current[1] + 1)
        return
    lock = FileLock(path)
    if not lock.acquire(info):
        raise LockBusy(path, lock.holder())
    _held[key] = (lock, 1)


def holding(path: Path) -> bool:
    """Whether this process holds the lock of `path` (`hold`, not yet given back)."""
    return _key(path) in _held


def drop(path: Path) -> None:
    """Give back one `hold` of `path`; the lock is released with the last one."""
    key = _key(path)
    current = _held.get(key)
    if current is None:
        return
    lock, count = current
    if count > 1:
        _held[key] = (lock, count - 1)
        return
    del _held[key]
    lock.release()


__all__ = ["LOCK_FILE_NAME", "FileLock", "LockBusy", "drop", "hold", "holding", "read_holder"]
