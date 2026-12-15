"""Starting a hook for real: the only children these tests start are the current Python
interpreter running a one-line script of the test's own."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tgdl.hooks import process
from tgdl.hooks.config import parse_hooks
from tgdl.hooks.events import encode_document, event_variables, hook_environment
from tgdl.hooks.process import ProcessRequest, Stop, find_program, run_process
from tgdl.hooks.runner import HookRunner

PYTHON = sys.executable
#: Writes what it received (standard input, TGDL_* variables, folder, arguments) to argv[1].
RECORD = (
    "import sys,os,json;data=sys.stdin.buffer.read();"
    "env={k:v for k,v in os.environ.items() if k.upper().startswith('TGDL_')};"
    "open(sys.argv[1],'w',encoding='utf-8').write(json.dumps("
    "{'stdin':data.decode('ascii'),'env':env,'cwd':os.getcwd(),'argv':sys.argv[1:]}))"
)


def request(
    tmp_path: Path, code: str, *args: str, stdin: bytes = b"{}\n", timeout: float = 30, **env: str
) -> ProcessRequest:
    environment = dict(os.environ)
    environment.update(env)
    return ProcessRequest(
        argv=(PYTHON, "-I", "-c", code, *args), stdin=stdin, env=environment, cwd=tmp_path, timeout=timeout
    )


async def test_child_gets_the_document_the_environment_and_the_project_folder(tmp_path: Path) -> None:
    title = 'Ação 中文 😀 & | ^ % !x! "q" <b>'
    document = {"version": 1, "event": "sync", "title": title, "caption": "a\nb"}
    variables = event_variables({"event": "sync", "version": 1}, tmp_path)
    variables["TGDL_CHAT_TITLE"] = title  # what a file event would set, non-ASCII included
    out = tmp_path / "got.json"
    env = hook_environment(os.environ, variables)
    req = ProcessRequest(
        argv=(PYTHON, "-I", "-c", RECORD, str(out), "fixed & argument"),
        stdin=encode_document(document),
        env=env,
        cwd=tmp_path,
        timeout=30,
    )
    result = await run_process(req, Stop())
    assert result.ok, result
    got = json.loads(out.read_text(encoding="utf-8"))
    assert json.loads(got["stdin"]) == document
    assert got["env"]["TGDL_CHAT_TITLE"] == title  # survives the Windows code page
    assert got["env"]["TGDL_EVENT"] == "sync" and got["env"]["TGDL_ROOT"] == str(tmp_path)
    assert Path(got["cwd"]).resolve() == tmp_path.resolve()
    assert got["argv"] == [str(out), "fixed & argument"]  # the user's arguments, untouched


async def test_output_is_kept_for_the_log_and_never_reaches_the_terminal(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    code = "import sys;print('MARK-OUT');print('MARK-ERR',file=sys.stderr)"
    result = await run_process(request(tmp_path, code), Stop())
    assert result.ok
    assert b"MARK-OUT" in result.output and b"MARK-ERR" in result.output
    captured = capfd.readouterr()
    assert "MARK" not in captured.out and "MARK" not in captured.err


async def test_a_child_that_floods_its_output_does_not_stall(tmp_path: Path) -> None:
    code = "import sys;sys.stdout.buffer.write(b'x'*20_000_000);sys.stdout.flush()"
    started = time.monotonic()
    result = await run_process(request(tmp_path, code), Stop())
    assert result.ok
    assert len(result.output) == process.OUTPUT_KEPT
    assert result.output_dropped == 20_000_000 - process.OUTPUT_KEPT
    assert time.monotonic() - started < 20


async def test_a_child_that_never_reads_its_input_does_not_block(tmp_path: Path) -> None:
    code = "import time;time.sleep(0.3)"
    result = await run_process(request(tmp_path, code, stdin=b"y" * 5_000_000), Stop())
    assert result.ok


async def test_a_program_left_running_with_the_output_open_is_not_waited_for(tmp_path: Path) -> None:
    """The hook starts a program that keeps its output open and ends at once: tgdl reads
    the output for `AFTER_EXIT` seconds more, then goes on (the program is the hook's)."""
    done = tmp_path / "grandchild-ended"
    grandchild = f"import time;time.sleep(4);open({str(done)!r},'w').close()"
    code = (
        "import subprocess,sys;"
        f"subprocess.Popen([sys.executable,'-I','-c',{grandchild!r}],stdout=sys.stdout,"
        "stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL);print('started',flush=True)"
    )
    started = time.monotonic()
    result = await run_process(request(tmp_path, code), Stop())
    took = time.monotonic() - started
    try:
        assert result.ok and result.lingering
        assert b"started" in result.output
        assert took < 3.5  # not the 4 s of the program it left running
    finally:
        deadline = time.monotonic() + 15
        while not done.exists() and time.monotonic() < deadline:  # leave no process behind
            await asyncio.sleep(0.1)
    assert done.exists()


async def test_a_child_that_exits_with_an_error(tmp_path: Path) -> None:
    result = await run_process(request(tmp_path, "import sys;print('bad');sys.exit(3)"), Stop())
    assert result.returncode == 3 and not result.ok and not result.timed_out
    assert b"bad" in result.output


async def test_timeout_ends_the_child_and_says_so(tmp_path: Path) -> None:
    marker = tmp_path / "still-running"
    code = "import time,sys;time.sleep(2.5);open(sys.argv[1],'w').write('x')"
    started = time.monotonic()
    result = await run_process(request(tmp_path, code, str(marker), timeout=1), Stop())
    took = time.monotonic() - started
    assert result.timed_out and not result.ok
    assert result.returncode is not None  # waited for: no zombie
    assert took < 1 + process.KILL_GRACE + process.AFTER_EXIT + 3
    time.sleep(max(0.0, 3.0 - took))
    assert not marker.exists()  # it really was ended


@pytest.mark.skipif(sys.platform == "win32", reason="signals are a POSIX thing")
async def test_a_child_that_ignores_sigterm_is_killed(tmp_path: Path) -> None:
    code = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(30)"
    started = time.monotonic()
    result = await run_process(request(tmp_path, code, timeout=1), Stop())
    assert result.timed_out and result.returncode == -9
    assert time.monotonic() - started < 1 + process.KILL_GRACE + process.AFTER_EXIT + 3


async def test_stop_gives_a_grace_period_then_ends_the_child(tmp_path: Path) -> None:
    stop = Stop()
    task = asyncio.create_task(run_process(request(tmp_path, "import time;time.sleep(30)"), stop))
    await asyncio.sleep(0.5)
    started = time.monotonic()
    stop.stop(0.4)
    result = await task
    assert result.stopped and result.returncode is not None
    assert 0.3 < time.monotonic() - started < 0.4 + process.KILL_GRACE + 3


async def test_a_child_that_ends_within_the_grace_period_is_not_stopped(tmp_path: Path) -> None:
    stop = Stop()
    task = asyncio.create_task(run_process(request(tmp_path, "import time;time.sleep(0.5)"), stop))
    await asyncio.sleep(0.1)
    stop.stop(10)
    result = await task
    assert result.ok and not result.stopped


async def test_cancelling_the_caller_ends_the_child_before_it_returns(tmp_path: Path) -> None:
    stop = Stop()
    task = asyncio.create_task(run_process(request(tmp_path, "import time;time.sleep(30)"), stop))
    await asyncio.sleep(0.3)
    task.cancel()
    await asyncio.sleep(0.05)
    task.cancel()  # a second request: at once
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stop.requested and stop.due()


async def test_a_program_that_cannot_be_started(tmp_path: Path) -> None:
    missing = tmp_path / "missing-program.exe"
    req = ProcessRequest(argv=(str(missing),), stdin=b"", env=dict(os.environ), cwd=tmp_path, timeout=5)
    result = await run_process(req, Stop())
    assert result.start_error == "missing-program.exe was not found"
    assert not result.ok and result.returncode is None


def start_error(**attributes: Any) -> OSError:
    exc = OSError(attributes.pop("errno", None), attributes.pop("text", "failed"))
    for name, value in attributes.items():
        setattr(exc, name, value)
    return exc


@pytest.mark.parametrize(
    "exc",
    [
        FileNotFoundError(errno.ENOENT, "No such file or directory"),
        PermissionError(errno.EACCES, "Permission denied"),
        start_error(errno=errno.ENOEXEC, text="Exec format error"),
        start_error(errno=errno.ENOEXEC, text="bad exe", winerror=193),
        start_error(errno=None, text="machine type mismatch", winerror=216),
    ],
)
async def test_a_program_that_cannot_be_run_is_a_start_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: OSError
) -> None:
    def popen(*args: Any, **kwargs: Any) -> Any:
        raise exc

    monkeypatch.setattr(process.subprocess, "Popen", popen)
    result = await run_process(request(tmp_path, "pass"), Stop())
    assert result.start_error and not result.start_failed and not result.ok


@pytest.mark.parametrize(
    "exc",
    [
        start_error(errno=errno.EMFILE, text="Too many open files"),
        start_error(errno=errno.ENOMEM, text="Cannot allocate memory"),
        start_error(errno=errno.EAGAIN, text="Resource temporarily unavailable"),
        start_error(errno=errno.ENOMEM, text="Not enough memory", winerror=8),
        start_error(errno=None, text="The paging file is too small", winerror=1455),
    ],
)
async def test_any_other_start_failure_fails_this_event_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: OSError
) -> None:
    def popen(*args: Any, **kwargs: Any) -> Any:
        raise exc

    monkeypatch.setattr(process.subprocess, "Popen", popen)
    result = await run_process(request(tmp_path, "pass"), Stop())
    assert result.start_failed and not result.start_error and not result.ok
    assert exc.strerror is None or exc.strerror in result.start_failed


async def test_an_event_whose_data_cannot_be_passed_does_not_turn_the_hook_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When starting the program still fails for a reason of this event's data (a value the
    check of `passable_environment` did not foresee: here, `Popen` itself refuses every value
    Latin-1 cannot hold), the program itself is fine, so one stranger's title must not turn
    the user's hook off for every other channel: that event does not reach the hook, the
    next one does."""
    real_popen = subprocess.Popen

    def popen_of_a_latin1_system(args: Any, *more: Any, env: Any = None, **options: Any) -> Any:
        for name, value in (env or {}).items():
            if name.startswith("TGDL_"):
                value.encode("latin-1")  # what os.fsencode does there: UnicodeEncodeError
        return real_popen(args, *more, env=env, **options)

    monkeypatch.setattr(process.subprocess, "Popen", popen_of_a_latin1_system)
    got = tmp_path / "titles.txt"
    code = "import os,sys;open(sys.argv[1],'a').write(os.environ['TGDL_CHAT_TITLE']+'\\n')"
    config = parse_hooks({"file": [PYTHON, "-I", "-c", code, str(got)]}, tmp_path)
    runner = HookRunner(config, root=tmp_path)
    for title in ("中文频道", "Plain title"):
        runner.submit("file", {"version": 1, "event": "file", "chat": {"title": title}}, label=title)
    await runner.drain()
    assert got.read_text() == "Plain title\n"
    stats = runner.take_stats()
    assert not stats.turned_off and runner.wants("file")
    assert stats.runs == 1 and stats.skipped == 1


async def test_a_variable_the_system_cannot_encode_is_left_out_and_the_hook_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """On Linux or macOS with a locale that is not UTF-8 (LANG=en_US.ISO-8859-1), a variable
    holding a character of another script (a channel titled in Chinese) cannot be put into
    the environment of a program. That variable is left out and logged; the hook runs, and
    the document on its standard input still has the title."""
    monkeypatch.setattr(process, "env_encoder", lambda: lambda value: value.encode("latin-1"))
    got = tmp_path / "seen.jsonl"
    code = (
        "import os,sys,json;doc=json.loads(sys.stdin.read());"
        "open(sys.argv[1],'a').write(json.dumps([os.environ.get('TGDL_CHAT_TITLE'),"
        "doc['chat']['title'],os.environ.get('TGDL_EVENT')])+'\\n')"
    )
    config = parse_hooks({"file": [PYTHON, "-I", "-c", code, str(got)]}, tmp_path)
    runner = HookRunner(config, root=tmp_path)
    caplog.set_level(logging.INFO, logger="tgdl.hooks")
    for title in ("中文频道", "Ação"):
        runner.submit("file", {"version": 1, "event": "file", "chat": {"title": title}}, label=title)
    await runner.drain()
    seen = [json.loads(line) for line in got.read_text().splitlines()]
    assert seen == [[None, "中文频道", "file"], ["Ação", "Ação", "file"]]
    stats = runner.take_stats()
    assert stats.runs == 2 and stats.succeeded == 2 and not stats.skipped
    assert caplog.text.count("TGDL_CHAT_TITLE left out of its environment") == 1


def test_find_program_looks_in_path_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "bin"
    folder.mkdir()
    name = "tool.cmd" if sys.platform == "win32" else "tool"
    program = folder / name
    program.write_text("echo\n")
    program.chmod(0o755)
    here = tmp_path / "cwd"
    here.mkdir()
    (here / name).write_text("echo\n")
    (here / name).chmod(0o755)
    monkeypatch.chdir(here)
    found = find_program("tool", path=os.pathsep.join(["", ".", "relative/dir", str(folder)]))
    assert found is not None and found.parent == folder  # never the current folder
    assert find_program("tool", path=os.pathsep.join(["", "."])) is None
    assert find_program(str(program)) == program
    assert find_program(str(folder / "absent")) is None
    assert find_program("sub/tool", path=str(tmp_path)) is None  # relative paths are made absolute by config


def test_a_relative_path_is_never_looked_up_in_path(tmp_path: Path) -> None:
    """`sub/tool` names a file of the project (config made it absolute); one that reached
    the lookup anyway is not found in a folder of PATH that happens to hold `sub/tool`."""
    name = "tool.cmd" if sys.platform == "win32" else "tool"
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / name).write_text("echo\n")
    (tmp_path / "sub" / name).chmod(0o755)
    assert find_program(f"sub/{name}", path=str(tmp_path)) is None
    assert find_program("sub/tool", path=str(tmp_path)) is None


@pytest.mark.skipif(sys.platform != "win32", reason="PATHEXT and extensions are a Windows thing")
def test_windows_finds_a_name_with_its_extension_and_only_programs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`tool.cmd` is found as written; PATHEXT may list .PS1, .JS or .PY, but those are not
    programs Windows starts, so a bare `notify` never becomes `notify.ps1`."""
    (tmp_path / "tool.cmd").write_text("echo\n")
    (tmp_path / "notify.ps1").write_text("x")
    monkeypatch.setenv("PATHEXT", ".PS1;.JS;.PY;.EXE;.CMD")
    assert find_program("tool.cmd", path=str(tmp_path)) == tmp_path / "tool.cmd"
    assert find_program("tool", path=str(tmp_path)) == tmp_path / "tool.cmd"
    assert find_program("notify", path=str(tmp_path)) is None


@pytest.mark.skipif(sys.platform == "win32", reason="the executable bit is a POSIX thing")
def test_a_file_that_is_not_executable_is_not_a_program(tmp_path: Path) -> None:
    (tmp_path / "tool").write_text("echo\n")
    (tmp_path / "tool").chmod(0o644)
    assert find_program("tool", path=str(tmp_path)) is None


async def test_the_program_inherits_no_handle_of_tgdl(tmp_path: Path) -> None:
    """A hook, or a program it leaves running, must not hold tgdl's files open — the lock
    data/tgdl.lock, the session log, a file being downloaded: on Windows an open handle
    keeps the next tgdl from starting and a file from being moved into place. Not even a
    handle made inheritable is passed on (`close_fds`)."""
    held = tmp_path / "tgdl.lock"
    fd = os.open(held, os.O_RDWR | os.O_CREAT)
    try:
        os.set_inheritable(fd, True)
        if sys.platform == "win32":
            import msvcrt

            token = msvcrt.get_osfhandle(fd)
            reach = "import msvcrt;fd=msvcrt.open_osfhandle(int(sys.argv[2]),os.O_RDONLY)"
        else:
            token = fd
            reach = "fd=int(sys.argv[2])"
        code = (
            f"import os,sys\ntry:\n {reach};r=str(os.fstat(fd).st_ino)\nexcept OSError:\n r='none'\n"
            "open(sys.argv[1],'w').write(r)"
        )
        out = tmp_path / "seen.txt"
        result = await run_process(request(tmp_path, code, str(out), str(token)), Stop())
        assert result.ok, result.output
        assert out.read_text() != str(os.fstat(fd).st_ino)
    finally:
        os.close(fd)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows starts .exe/.com/.bat/.cmd only")
def test_a_script_is_not_a_program_on_windows(tmp_path: Path) -> None:
    script = tmp_path / "notify.ps1"
    script.write_text("x")
    assert "put its interpreter first" in process.program_problem(script)
    assert process.program_problem(Path(PYTHON)) == ""
