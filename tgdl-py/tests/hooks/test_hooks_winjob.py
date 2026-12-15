"""Windows: a hook runs in a job object, so that ending it ends what it started.

Every process these tests start is the current interpreter running a script of the test's
own; each one that is meant to outlive its parent ends by itself after `LIFE` seconds, so a
test that fails leaves nothing running for long, and each test waits until what it started
is gone."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="job objects are a Windows thing")

from tgdl.hooks import process  # noqa: E402
from tgdl.hooks.process import ProcessRequest, Stop, run_blocking  # noqa: E402
from tgdl.store.leftovers import process_alive  # noqa: E402

PYTHON = sys.executable
#: Seconds a process meant to be ended lives if nothing ends it.
LIFE = 20
#: Writes its process id to argv[1], starts a grandchild that writes its own to argv[2] and
#: lives LIFE seconds; then waits (argv[3] == "wait") or ends at once ("leave").
CHILD = (
    "import os,subprocess,sys,time;"
    "open(sys.argv[1],'w').write(str(os.getpid()));"
    "subprocess.Popen([sys.executable,'-I','-c',"
    "'import os,sys,time;open(sys.argv[1],\"w\").write(str(os.getpid()));time.sleep(LIFE)',sys.argv[2]],"
    "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL);"
    "time.sleep(LIFE if sys.argv[3]=='wait' else 0)"
).replace("LIFE", str(LIFE))


def read_pid(path: Path, within: float = 15.0) -> int:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        try:
            return int(path.read_text())
        except (OSError, ValueError):
            time.sleep(0.05)
    raise AssertionError(f"{path.name} was never written")


def gone(pid: int, within: float) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if process_alive(pid) is False:
            return True
        time.sleep(0.05)
    return process_alive(pid) is False


def hook(tmp_path: Path, mode: str, timeout: float) -> tuple[ProcessRequest, Path, Path]:
    child, grandchild = tmp_path / "child.pid", tmp_path / "grandchild.pid"
    argv = (PYTHON, "-I", "-c", CHILD, str(child), str(grandchild), mode)
    request = ProcessRequest(argv=argv, stdin=b"{}", env=dict(os.environ), cwd=tmp_path, timeout=timeout)
    return request, child, grandchild


def test_the_time_limit_ends_the_hook_and_what_it_started(tmp_path: Path) -> None:
    request, child, grandchild = hook(tmp_path, "wait", timeout=4)
    result = run_blocking(request, Stop())
    assert result.timed_out and result.returncode is not None
    pids = [read_pid(child), read_pid(grandchild)]
    assert all(gone(pid, 5) for pid in pids)  # both would have lived LIFE seconds


def test_ctrl_c_ends_the_hook_and_what_it_started(tmp_path: Path) -> None:
    request, child, grandchild = hook(tmp_path, "wait", timeout=60)
    stop = Stop()
    import threading

    def press_ctrl_c_when_both_run() -> None:
        read_pid(grandchild)
        stop.stop(0)

    pressing = threading.Thread(target=press_ctrl_c_when_both_run)
    pressing.start()
    result = run_blocking(request, stop)
    pressing.join()
    assert result.stopped
    assert gone(read_pid(child), 5) and gone(read_pid(grandchild), 5)


def test_what_a_hook_leaves_running_when_it_ends_by_itself_keeps_running(tmp_path: Path) -> None:
    """A hook that starts a program on purpose and ends: the program is not ended with it."""
    request, _child, grandchild = hook(tmp_path, "leave", timeout=60)
    result = run_blocking(request, Stop())
    assert result.ok
    left = read_pid(grandchild)
    assert process_alive(left) is True
    assert gone(left, LIFE + 10)  # it ends by itself: nothing stays behind the test


#: Runs a hook with tgdl's own `run_blocking` in a thread, prints a line when the hook's
#: grandchild runs, then dies without cleaning up (argv[5] == "die") or waits for the result
#: and prints it as JSON.
HELPER = """
import json, os, sys, threading
from pathlib import Path
from tgdl.hooks import process
from tgdl.hooks.process import ProcessRequest, Stop, run_blocking
child, grandchild, timeout, cwd, how = sys.argv[1:6]
argv = (sys.executable, "-I", "-c", CHILD, child, grandchild, "wait")
request = ProcessRequest(argv=argv, stdin=b"{}", env=dict(os.environ), cwd=Path(cwd), timeout=float(timeout))
done = {}
runner = threading.Thread(target=lambda: done.update(result=run_blocking(request, Stop())), daemon=True)
runner.start()
if how == "die":
    import time
    while not Path(grandchild).exists():
        time.sleep(0.05)
    time.sleep(0.3)
    os._exit(3)
runner.join()
result = done["result"]
print(json.dumps({"timed_out": result.timed_out, "without_job": process._job_problem_said}))
""".replace("CHILD", repr(CHILD))


def helper(tmp_path: Path, timeout: float, how: str) -> list[str]:
    child, grandchild = tmp_path / "child.pid", tmp_path / "grandchild.pid"
    return [PYTHON, "-I", "-c", HELPER, str(child), str(grandchild), str(timeout), str(tmp_path), how]


def test_tgdl_dying_ends_the_hook_and_what_it_started(tmp_path: Path) -> None:
    """tgdl killed (Task Manager, a crash) while a hook runs: the system closes tgdl's handle
    of the job, and the job ends the hook and what it started."""
    done = subprocess.run(helper(tmp_path, 60, "die"), capture_output=True, timeout=60)
    assert done.returncode == 3, done.stderr.decode(errors="replace")
    pids = [read_pid(tmp_path / "child.pid"), read_pid(tmp_path / "grandchild.pid")]
    assert all(gone(pid, 5) for pid in pids)


def test_a_hook_runs_in_its_job_when_tgdl_itself_runs_in_a_job(tmp_path: Path) -> None:
    """A terminal, a scheduler or an IDE may run tgdl inside a job of its own (this test
    makes one that allows no breakaway): the hook's job is nested in it, and it still works."""
    from tgdl.hooks.winjob import Job

    outer, why = Job.create()
    assert outer is not None, why
    try:
        started = subprocess.Popen(
            helper(tmp_path, 4, "wait"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=process.subprocess.CREATE_NO_WINDOW | 0x00000004,  # CREATE_SUSPENDED
        )
        assert outer.adopt(started.pid) == ""
        from tgdl.hooks.winjob import resume

        assert resume(started.pid) == ""
        out, err = started.communicate(timeout=60)
        assert started.returncode == 0, err.decode(errors="replace")
        report = json.loads(out.decode().strip().splitlines()[-1])
        assert report == {"timed_out": True, "without_job": False}
        pids = [read_pid(tmp_path / "child.pid"), read_pid(tmp_path / "grandchild.pid")]
        assert all(gone(pid, 5) for pid in pids)
    finally:
        outer.close()  # nothing is left in it; if something were, it ends with the handle


def make_job_that(fails: str) -> Callable[[], Any]:
    from tgdl.hooks.winjob import Job

    def make() -> Any:
        if fails == "create":
            process._without_job("CreateJobObject failed (a test)")
            return None
        job, _ = Job.create()
        assert job is not None
        job.adopt = lambda pid: "AssignProcessToJobObject failed (a test)"  # type: ignore[method-assign]
        return job

    return make


@pytest.mark.parametrize("fails", ["create", "assign"])
def test_without_a_job_the_hook_runs_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, fails: str
) -> None:
    import logging

    monkeypatch.setattr(process, "_job_problem_said", False)
    monkeypatch.setattr(process, "make_job", make_job_that(fails))
    caplog.set_level(logging.INFO, logger="tgdl.hooks")
    marker = tmp_path / "ran"
    code = "import sys;open(sys.argv[1],'w').write('yes')"
    for _ in range(2):
        request = ProcessRequest(
            argv=(PYTHON, "-I", "-c", code, str(marker)),
            stdin=b"{}",
            env=dict(os.environ),
            cwd=tmp_path,
            timeout=30,
        )
        result = run_blocking(request, Stop())
        assert result.ok and marker.read_text() == "yes"
    assert caplog.text.count("without a Windows job object") == 1  # said once


def handle_count() -> int:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    count = wintypes.DWORD()
    assert kernel.GetProcessHandleCount(kernel.GetCurrentProcess(), ctypes.byref(count))
    return count.value


def test_no_handle_is_left_open(tmp_path: Path) -> None:
    def run(n: int) -> None:
        for _ in range(n):
            request = ProcessRequest(
                argv=(PYTHON, "-I", "-c", "pass"), stdin=b"", env=dict(os.environ), cwd=tmp_path, timeout=30
            )
            assert run_blocking(request, Stop()).ok

    run(3)  # what the first runs open once (threads, modules) is not a leak
    before = handle_count()
    run(15)
    assert handle_count() - before < 10  # three handles a run would leave 45
