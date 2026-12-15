"""The lock of the data folder (`tgdl.store.lock`): one tgdl at a time uses TDLib's database.

What matters, on Windows first: a second holder is refused at once and learns who holds the
lock, and a process that ends without letting go (a crash) leaves nothing that blocks the
next one. The cross-process tests start a real second Python process; it ends by itself."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from tgdl.store.lock import LOCK_FILE_NAME, FileLock, LockBusy, drop, hold, read_holder

HOLDER = """
import os, sys
from pathlib import Path
from tgdl.store.lock import FileLock
lock = FileLock(Path(sys.argv[1]))
print("held" if lock.acquire({"pid": os.getpid(), "command": "tgdl [menu]"}) else "busy", flush=True)
if sys.stdin.readline().strip() == "crash":
    os._exit(3)  # no release, no clean-up: what a crash or a killed process leaves
lock.release()
"""


def test_a_held_lock_refuses_another_holder_and_says_who(tmp_path: Path) -> None:
    path = tmp_path / "data" / LOCK_FILE_NAME
    first, second = FileLock(path), FileLock(path)
    assert first.acquire({"pid": 4242, "command": "tgdl sync"}) and first.held
    assert second.acquire({"pid": 1}) is False and not second.held
    assert read_holder(path) == {"pid": 4242, "command": "tgdl sync"} == second.holder()
    first.release()
    assert read_holder(path) == {}  # nobody is there any more
    assert second.acquire({"pid": 1}) and read_holder(path) == {"pid": 1}
    second.release()


def test_hold_is_counted_within_one_process(tmp_path: Path) -> None:
    path = tmp_path / LOCK_FILE_NAME
    hold(path, {"pid": 7})
    hold(path)  # the same process never blocks itself
    drop(path)
    assert FileLock(path).acquire() is False  # still held
    drop(path)
    other = FileLock(path)
    assert other.acquire()
    with pytest.raises(LockBusy) as busy:
        hold(path)
    assert busy.value.holder == {} and busy.value.path == path
    other.release()
    drop(path)  # nothing held: nothing happens


def test_no_lock_where_none_can_be_made(tmp_path: Path) -> None:
    """The lock is a courtesy on top of TDLib's own guard, never an obstacle."""
    blocker = tmp_path / "data"
    blocker.write_text("a file where the folder should be", encoding="utf-8")
    lock = FileLock(blocker / LOCK_FILE_NAME)
    assert lock.acquire() is True and not lock.held
    lock.release()


def test_another_process_is_refused_at_once_and_its_crash_frees_the_lock(tmp_path: Path) -> None:
    path = tmp_path / "data" / LOCK_FILE_NAME
    child = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "held"
        started = time.monotonic()
        with pytest.raises(LockBusy) as busy:
            hold(path, {"pid": 1})
        assert time.monotonic() - started < 1.0  # no waiting
        # (a virtual environment's python.exe on Windows is a launcher: the holder is its child)
        assert busy.value.holder["command"] == "tgdl [menu]" and isinstance(busy.value.holder["pid"], int)
    finally:
        assert child.stdin is not None
        child.stdin.write("crash\n")
        child.stdin.close()
        assert child.wait(timeout=60) == 3
    hold(path, {"pid": 2})  # the crashed holder blocks nothing
    assert read_holder(path) == {"pid": 2}
    drop(path)
