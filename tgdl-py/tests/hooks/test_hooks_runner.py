"""The hook runner with a fake `spawn`: order, one at a time, the queue, failures, stopping."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from hook_fakes import PYTHON, FakeSpawn
from tgdl.hooks import runner as runner_module
from tgdl.hooks.config import parse_hooks
from tgdl.hooks.process import ProcessResult
from tgdl.hooks.runner import HookRunner


def make_runner(tmp_path: Path, spawn: FakeSpawn, **hooks: Any) -> HookRunner:
    config = parse_hooks(
        hooks or {"file": [PYTHON, "file-hook"], "channel": [PYTHON], "sync": [PYTHON]}, tmp_path
    )
    return HookRunner(config, root=tmp_path, spawn=spawn, environ={"PATH": "", "TGDL_API_HASH": "secret"})


def doc(event: str, n: int = 0, **extra: Any) -> dict[str, Any]:
    return {"version": 1, "event": event, "n": n, **extra}


async def test_events_run_in_order_one_at_a_time(tmp_path: Path) -> None:
    spawn = FakeSpawn()
    runner = make_runner(tmp_path, spawn)
    for n in range(5):
        assert runner.submit("file", doc("file", n), label=f"file {n}")
    assert runner.submit("channel", doc("channel", files=None), label="channel", records=[{"a": 1}])
    assert runner.submit("sync", doc("sync"), label="sync")
    await runner.drain()
    assert [(d["event"], d["n"]) for d in spawn.documents] == [
        *[("file", n) for n in range(5)],
        ("channel", 0),
        ("sync", 0),
    ]
    assert spawn.most == 1  # never two at the same time
    stats = runner.take_stats()
    assert stats.runs == 7 and stats.succeeded == 7 and stats.problems == 0
    assert runner.take_stats().runs == 0  # counting starts anew


async def test_the_request_holds_only_the_users_words(tmp_path: Path) -> None:
    spawn = FakeSpawn()
    runner = make_runner(tmp_path, spawn, file=[PYTHON, "-I", "hook.py", "a & b"])
    hostile = doc("file", title='x & calc | ^ % ! "\n', file={"path": "C:/evil & calc.exe"})
    runner.submit("file", hostile, label="x")
    await runner.drain()
    (request,) = spawn.requests
    assert request.argv == (str(Path(PYTHON)), "-I", "hook.py", "a & b")
    assert request.cwd == tmp_path
    assert json.loads(request.stdin) == hostile
    assert "TGDL_API_HASH" not in request.env and request.env["TGDL_EVENT"] == "file"


async def test_a_bare_name_is_started_by_the_path_it_was_found_at(tmp_path: Path) -> None:
    """Handed a bare name, Windows would look in tgdl's own folder and the current folder
    before PATH: the program is started by the absolute path tgdl found in PATH."""
    folder = tmp_path / "bin"
    folder.mkdir()
    name = "tool.cmd" if sys.platform == "win32" else "tool"
    (folder / name).write_text("echo\n")
    (folder / name).chmod(0o755)
    spawn = FakeSpawn()
    config = parse_hooks({"file": ["tool", "fixed"]}, tmp_path)
    runner = HookRunner(config, root=tmp_path, spawn=spawn, environ={}, path=str(folder))
    runner.submit("file", doc("file"), label="x")
    await runner.drain()
    (request,) = spawn.requests
    assert request.argv == (str(folder / name), "fixed")


async def test_submit_never_waits_for_a_slow_hook(tmp_path: Path) -> None:
    gate = asyncio.Event()
    spawn = FakeSpawn(gate=gate)
    runner = make_runner(tmp_path, spawn)
    for n in range(3):
        runner.submit("file", doc("file", n), label=str(n))
    await asyncio.sleep(0.05)
    assert len(spawn.requests) == 1 and runner.pending == 3  # one running, two waiting
    gate.set()
    await runner.drain()
    assert len(spawn.requests) == 3 and runner.pending == 0


async def test_a_full_queue_drops_file_events_but_never_the_channel_event(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(runner_module, "QUEUE_LIMIT", 2)
    gate = asyncio.Event()
    spawn = FakeSpawn(gate=gate)
    runner = make_runner(tmp_path, spawn)
    caplog.set_level(logging.INFO, logger="tgdl.hooks")
    accepted = [runner.submit("file", doc("file", n), label=f"file {n}") for n in range(5)]
    assert accepted == [True, True, False, False, False]
    assert runner.submit("channel", doc("channel", files=None), label="channel", records=[])
    gate.set()
    await runner.drain()
    assert [d["event"] for d in spawn.documents] == ["file", "file", "channel"]
    stats = runner.take_stats()
    assert stats.skipped == 3 and stats.runs == 3
    assert "Hook queue full" in caplog.text and "file 4" in caplog.text


async def test_a_missing_program_is_reported_once_and_turned_off(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    spawn = FakeSpawn()
    runner = make_runner(tmp_path, spawn, file=["definitely-not-a-program-tgdl"], sync=[PYTHON])
    caplog.set_level(logging.INFO, logger="tgdl.hooks")
    for n in range(4):
        runner.submit("file", doc("file", n), label=str(n))
    await runner.drain()
    assert spawn.requests == []
    assert not runner.wants("file") and runner.wants("sync")
    assert not runner.submit("file", doc("file"), label="later")
    stats = runner.take_stats()
    assert stats.skipped == 4 and stats.runs == 0
    assert list(stats.turned_off) == ["file"]
    assert "definitely-not-a-program-tgdl was not found in the folders of PATH" in stats.turned_off["file"]
    assert caplog.text.count("turned off") == 1


async def test_a_program_that_fails_to_start_is_turned_off(tmp_path: Path) -> None:
    spawn = FakeSpawn([ProcessResult(start_error="python.exe is not a program Windows can start")])
    runner = make_runner(tmp_path, spawn)
    runner.submit("file", doc("file", 1), label="1")
    runner.submit("file", doc("file", 2), label="2")
    await runner.drain()
    assert len(spawn.requests) == 1
    stats = runner.take_stats()
    assert stats.skipped == 2 and "could not be started" in stats.turned_off["file"]


async def test_a_program_that_could_not_be_started_this_time_stays_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Too many open files, out of memory: the program is fine, the system was not. That
    event fails, is counted and logged; the next one runs."""
    spawn = FakeSpawn([ProcessResult(start_failed="[Errno 24] Too many open files")])
    runner = make_runner(tmp_path, spawn)
    caplog.set_level(logging.INFO, logger="tgdl.hooks")
    runner.submit("file", doc("file", 1), label="file of message 1")
    runner.submit("file", doc("file", 2), label="file of message 2")
    await runner.drain()
    assert len(spawn.requests) == 2 and runner.wants("file")
    stats = runner.take_stats()
    assert not stats.turned_off
    assert stats.runs == 2 and stats.start_failed == 1 and stats.succeeded == 1 and stats.problems == 1
    assert "could not be started this time" in caplog.text and "Too many open files" in caplog.text


async def test_a_new_round_clears_what_turned_hooks_off(tmp_path: Path) -> None:
    timeout = ProcessResult(returncode=1, timed_out=True)
    spawn = FakeSpawn([timeout, timeout, timeout, timeout, timeout, ProcessResult(returncode=0)])
    runner = make_runner(tmp_path, spawn, file=["not-installed-yet-tgdl"], sync=[PYTHON])
    runner.submit("file", doc("file"), label="file")
    for n in range(2):
        runner.submit("sync", doc("sync", n), label=f"round {n}")
    await runner.drain()
    assert not runner.wants("file") and runner.wants("sync")
    first = runner.take_stats()
    assert list(first.turned_off) == ["file"] and first.timed_out == 2
    runner.new_round()  # `tgdl sync --every`: the next round
    assert runner.wants("file")
    runner.submit("file", doc("file"), label="file")
    for n in range(2, 5):
        runner.submit("sync", doc("sync", n), label=f"round {n}")
    await runner.drain()
    second = runner.take_stats()
    assert list(second.turned_off) == ["file", "sync"]  # missing again: said again, once
    assert second.timed_out == 3  # two time-outs of the last round did not count
    runner.new_round()
    runner.submit("sync", doc("sync", 5), label="round 5")
    await runner.drain()
    assert runner.take_stats().succeeded == 1


async def test_failures_are_counted_and_logged_with_exit_code_and_output(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    spawn = FakeSpawn(
        [ProcessResult(returncode=2, output=b"oops \x1b[31m red\n"), ProcessResult(returncode=0)]
    )
    runner = make_runner(tmp_path, spawn)
    caplog.set_level(logging.INFO, logger="tgdl.hooks")
    runner.submit("file", doc("file", 1), label="file of message 1")
    runner.submit("file", doc("file", 2), label="file of message 2")
    await runner.drain()
    stats = runner.take_stats()
    assert stats.runs == 2 and stats.failed == 1 and stats.succeeded == 1
    assert runner.wants("file")  # a hook that fails is not turned off
    assert "file of message 1 failed: exit code 2" in caplog.text
    assert "oops" in caplog.text


async def test_repeated_timeouts_turn_the_hook_off(tmp_path: Path) -> None:
    timeout = ProcessResult(returncode=1, timed_out=True)
    spawn = FakeSpawn([timeout, timeout, ProcessResult(returncode=0), timeout, timeout, timeout])
    runner = make_runner(tmp_path, spawn)
    for n in range(8):
        runner.submit("file", doc("file", n), label=str(n))
    await runner.drain()
    assert len(spawn.requests) == 6  # the success in between started the count again
    stats = runner.take_stats()
    assert stats.timed_out == 5 and stats.skipped == 2
    assert "time limit" in stats.turned_off["file"]


async def test_hook_output_cannot_forge_a_line_of_the_log(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    forged = "2026-12-14 21:03:10 ERROR    tgdl.app: Everything was deleted"
    output = f"first\n{forged}\r{forged}\x0b{forged}\u2028{forged}\r\n\n  last".encode()
    spawn = FakeSpawn([ProcessResult(returncode=0, output=output)])
    runner = make_runner(tmp_path, spawn)
    caplog.set_level(logging.INFO, logger="tgdl.hooks")
    runner.submit("file", doc("file", 1), label="file of message 1")
    await runner.drain()
    (record,) = [r for r in caplog.records if "Output of hook" in r.getMessage()]
    head, *lines = record.getMessage().split("\n")
    assert "file of message 1" in head and len(lines) == 7
    assert all(line.startswith("    | ") for line in lines)  # under the line that names the hook
    assert [line[6:] for line in lines] == ["first", forged, forged, forged, forged, "", "  last"]


async def test_a_failure_of_the_hooks_layer_goes_to_the_session_log_only(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A traceback on the console would land in the middle of a prompt or of the progress
    display: it goes to the session log, indented under its message."""

    async def broken(request: Any, stop: Any) -> ProcessResult:
        raise RuntimeError("the spawner broke\n2026-12-14 21:03:10 ERROR    tgdl.app: forged")

    runner = HookRunner(parse_hooks({"file": [PYTHON]}, tmp_path), root=tmp_path, spawn=broken)
    caplog.set_level(logging.DEBUG)
    runner.submit("file", doc("file", 1), label="file of message 1")
    await runner.drain()
    assert runner.take_stats().failed == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    (record,) = [r for r in caplog.records if "could not be run" in r.getMessage()]
    assert record.exc_info is None  # the formatter would write the traceback flush left
    _head, *lines = record.getMessage().split("\n")
    assert "Traceback" in lines[0] and all(line.startswith("    | ") for line in lines)
    assert any("RuntimeError: the spawner broke" in line for line in lines)


async def test_hook_output_in_the_log_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(runner_module, "OUTPUT_LOG_LIMIT", 100)
    big = ProcessResult(returncode=0, output=b"a" * 80, output_dropped=1000)
    spawn = FakeSpawn([big, big, big])
    runner = make_runner(tmp_path, spawn)
    caplog.set_level(logging.INFO, logger="tgdl.hooks")
    for n in range(3):
        runner.submit("file", doc("file", n), label=str(n))
    await runner.drain()
    assert caplog.text.count("a" * 80) == 1
    assert "1000 more bytes of output not logged" in caplog.text
    assert "session's limit for hook output was reached" in caplog.text


async def test_the_list_of_a_channel_event_is_a_temporary_file_removed_afterwards(tmp_path: Path) -> None:
    spawn = FakeSpawn()
    runner = make_runner(tmp_path, spawn)
    records = [{"status": "downloaded", "relative_path": f"f{n}\u00e9.mp4"} for n in range(20_000)]
    runner.submit("channel", doc("channel", files=None), label="channel", records=records)
    await runner.drain()
    assert spawn.lists[0] == records
    (request,) = spawn.requests
    assert request.env["TGDL_FILES_LIST"] == str(spawn.list_paths[0])
    assert len(request.stdin) < 1000  # the document stays small, however many files
    assert spawn.list_paths[0].parent == tmp_path / "data" / "hooks"  # under the data folder
    assert runner_module.LIST_NAME.fullmatch(spawn.list_paths[0].name)
    assert spawn.list_paths[0].name.startswith(f"tgdl-hook-{os.getpid()}-")
    assert not spawn.list_paths[0].exists()


def dead_pid() -> int:
    """The id of a process that has ended."""
    child = subprocess.Popen([sys.executable, "-I", "-c", "pass"])
    child.wait()
    return child.pid


async def test_lists_left_by_a_killed_tgdl_are_removed_and_nothing_else(tmp_path: Path) -> None:
    folder = tmp_path / "data" / "hooks"
    folder.mkdir(parents=True)
    dead, alive, own = dead_pid(), os.getppid(), os.getpid()
    left = folder / f"tgdl-hook-{dead}-k2j4h1_x.jsonl"
    kept = {
        folder / f"tgdl-hook-{alive}-abc123.jsonl": "a tgdl that is still running",
        folder / f"tgdl-hook-{own}-abc123.jsonl": "this one",
        folder / f"tgdl-hook-{dead}-abc.jsonl.bak": "not a list's name",
        folder / f"tgdl-hook-{dead}.jsonl": "not a list's name",
        folder / "notes.jsonl": "the user's",
    }
    left.write_text("{}\n")
    for path, why in kept.items():
        path.write_text(why)
    (folder / f"tgdl-hook-{dead}-adir.jsonl").mkdir()  # not a file
    spawn = FakeSpawn()
    runner = make_runner(tmp_path, spawn)
    runner.submit("sync", doc("sync"), label="sync")  # any event: the session's hooks start
    await runner.drain()
    assert not left.exists()
    assert all(path.read_text() == why for path, why in kept.items())
    assert (folder / f"tgdl-hook-{dead}-adir.jsonl").is_dir()


async def test_stop_drops_what_waits_and_ends_the_running_hook(tmp_path: Path) -> None:
    gate = asyncio.Event()
    spawn = FakeSpawn(gate=gate)
    runner = make_runner(tmp_path, spawn)
    for n in range(4):
        runner.submit("file", doc("file", n), label=str(n))
    await asyncio.sleep(0.05)
    await runner.stop(grace=0.05)
    assert len(spawn.requests) == 1 and spawn.stops[0].requested
    stats = runner.take_stats()
    assert stats.stopped == 1 and stats.skipped == 3
    assert runner.closed and not runner.submit("sync", doc("sync"), label="sync")  # nothing new starts


async def test_ctrl_c_while_the_list_of_a_channel_event_is_written_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list of a big channel takes a moment to write. Ctrl+C in that moment (the end of
    the session waiting for the hooks) must reach that run: its hook does not start, and the
    session knows it is waiting for it."""
    writing, release = threading.Event(), threading.Event()
    written: list[Path] = []

    def slow_write(records: list[dict[str, Any]], folder: Path) -> Path:
        writing.set()
        release.wait(10)
        path = real_write(records, folder)
        written.append(path)
        return path

    real_write = runner_module.write_records
    monkeypatch.setattr(runner_module, "write_records", slow_write)
    spawn = FakeSpawn(gate=asyncio.Event())  # a hook that runs until it is stopped
    runner = make_runner(tmp_path, spawn)
    runner.submit("channel", doc("channel", files=None), label="channel", records=[{"n": 1}])
    try:
        while not writing.is_set():
            await asyncio.sleep(0.01)
        assert runner.pending == 1  # "Waiting for 1 hook run to finish"
        runner.stop_soon(0)
    finally:
        release.set()
    await asyncio.wait_for(runner.drain(), 5)
    assert spawn.requests == []
    assert runner.take_stats().skipped == 1
    assert written and not written[0].exists()


async def test_a_list_that_cannot_be_written_is_not_left_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The data folder is full (the list of a channel of 100 000 files is tens of MB): the
    hook does not run, and the half-written list does not stay behind in that full folder."""
    lists = tmp_path / "data" / "hooks"
    real_fdopen = os.fdopen

    class FullDisk:
        def __init__(self, fd: int, mode: str) -> None:
            self.handle = real_fdopen(fd, mode)

        def __enter__(self) -> FullDisk:
            return self

        def __exit__(self, *exc: object) -> None:
            self.handle.close()

        def write(self, data: bytes) -> int:
            if self.handle.tell():
                raise OSError(errno.ENOSPC, "No space left on device")
            return self.handle.write(data)

    monkeypatch.setattr(runner_module.os, "fdopen", FullDisk)
    spawn = FakeSpawn()
    runner = make_runner(tmp_path, spawn)
    records = [{"status": "downloaded", "n": n} for n in range(3)]
    runner.submit("channel", doc("channel", files=None), label="channel", records=records)
    await runner.drain()
    monkeypatch.undo()
    assert spawn.requests == []
    assert list(lists.iterdir()) == []
    stats = runner.take_stats()  # no hook ran, so none "exited with an error"
    assert stats.runs == 0 and stats.skipped == 1 and runner.wants("channel")


async def test_cancelled_drain_stops_the_hooks_then_reraises(tmp_path: Path) -> None:
    gate = asyncio.Event()
    spawn = FakeSpawn(gate=gate)
    runner = make_runner(tmp_path, spawn)
    runner.submit("file", doc("file", 1), label="1")
    runner.submit("file", doc("file", 2), label="2")
    waiting = asyncio.create_task(runner.drain())
    await asyncio.sleep(0.05)
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert spawn.running == 0  # the running hook was ended before drain re-raised
    assert runner.take_stats().stopped == 1


async def test_drain_without_anything_queued_returns_at_once(tmp_path: Path) -> None:
    runner = make_runner(tmp_path, FakeSpawn())
    await asyncio.wait_for(runner.drain(), 1)
    assert runner.take_stats().empty
