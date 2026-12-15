"""Starting a hook: the one place where tgdl starts a process.

`run_process(request, stop)` runs one program to its end and returns what happened; the
blocking work happens in a worker thread, so the event loop (and every download on it) never
waits for a hook. The rules it keeps:

- **No shell.** The program is started directly with the list of arguments of the request,
  which holds the user's own words only (`tgdl.hooks.config`); event data goes to standard
  input and the environment. On Windows a ``.bat`` / ``.cmd`` program is run by ``cmd.exe``,
  which reads its command line again: since that line is the user's fixed arguments, nothing
  a channel wrote can reach it.
- **Standard input** is a pipe that receives the document, then is closed; a program that
  never reads it does not block anything (the writing thread gives up when it ends). The
  terminal's input is never inherited.
- **Output** (standard output and error, together) is read as it comes, so a program that
  writes a lot never stalls on a full pipe; the first `OUTPUT_KEPT` bytes are kept for the
  log and the rest is counted and thrown away. Nothing of it reaches the terminal.
- **Its own console, without a window** on Windows (``CREATE_NO_WINDOW``): no window flashes
  and the Ctrl+C of tgdl's console does not reach it. On Linux and macOS it starts a session
  of its own (``start_new_session``), so the terminal's Ctrl+C does not reach it either and
  ending it ends the programs it started.
- **Time limit.** At `ProcessRequest.timeout` the program is ended (Windows: terminated;
  elsewhere: ``SIGTERM`` to its process group, ``SIGKILL`` `KILL_GRACE` seconds later) and
  waited for, so nothing is left behind as a zombie.
- **Stopping.** `Stop.stop(grace)` (Ctrl+C) lets the program run `grace` more seconds, then
  ends it the same way.
- Programs it started itself that keep its output open are not waited for: after the program
  ended, its output is read for at most `AFTER_EXIT` more seconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tgdl.hooks.winjob import Job

log = logging.getLogger(__name__)

#: Bytes of a run's output kept for the log.
OUTPUT_KEPT = 8 * 1024
#: Ctrl+C: seconds the hook that is running gets to finish before it is ended.
CANCEL_GRACE = 3.0
#: After SIGTERM, seconds before SIGKILL (Linux, macOS).
KILL_GRACE = 2.0
#: After the program ended, seconds its output is still read (programs it started may hold it).
AFTER_EXIT = 2.0
#: How often the waiting thread looks at the clock and at `Stop`.
POLL = 0.05
#: Extensions Windows starts as programs (``.bat`` and ``.cmd`` through ``cmd.exe``).
WINDOWS_PROGRAMS = (".com", ".exe", ".bat", ".cmd")
#: Errors of starting a program that say the program cannot be run at all: not found, not
#: allowed, not a program. Its hook is turned off. Any other error (too many open files, out
#: of memory, try again) is the system's state at that moment: that event fails, the hook
#: stays on.
CANNOT_RUN_ERRNOS = frozenset(
    {
        errno.ENOENT,
        errno.EACCES,
        errno.EPERM,
        errno.ENOEXEC,
        errno.ENOTDIR,
        errno.EISDIR,
        errno.ELOOP,
        errno.ENAMETOOLONG,
    }
)
#: The same for Windows' own codes: file or path not found (2, 3), access denied (5), not a
#: valid program (11 ERROR_BAD_FORMAT, 129, 191, 193 ERROR_BAD_EXE_FORMAT), made for another
#: processor (216 ERROR_EXE_MACHINE_TYPE_MISMATCH).
CANNOT_RUN_WINERRORS = frozenset({2, 3, 5, 11, 129, 191, 193, 216})


@dataclass(frozen=True, slots=True)
class ProcessRequest:
    argv: tuple[str, ...]  # the program (an absolute path) and the user's fixed arguments
    stdin: bytes
    env: Mapping[str, str]
    cwd: Path
    timeout: float
    output_limit: int = OUTPUT_KEPT


@dataclass(slots=True)
class ProcessResult:
    returncode: int | None = None
    timed_out: bool = False
    #: Ended because tgdl was stopping (Ctrl+C), after its grace period.
    stopped: bool = False
    #: The program cannot be run at all: not found, not allowed, not a program (why, in a few
    #: words). Its hook is turned off.
    start_error: str = ""
    #: The program was not started this time for a reason of the system (too many open
    #: files, out of memory): this event fails, the hook stays on.
    start_failed: str = ""
    #: The program was not started because this run's data (an argument, a variable) cannot
    #: be handed to a program on this system: a matter of this event, not of the program.
    data_error: str = ""
    #: The first bytes of its output (standard output and error together).
    output: bytes = b""
    #: Bytes of output beyond those.
    output_dropped: int = 0
    elapsed: float = 0.0
    #: Its output was still open after it ended: a program it started holds it.
    lingering: bool = False
    #: Variables left out of its environment: this system cannot pass their values
    #: (`passable_environment`). The document on standard input has them.
    left_out: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return (
            not self.start_error
            and not self.start_failed
            and not self.data_error
            and not self.timed_out
            and not self.stopped
            and self.returncode == 0
        )


class Stop:
    """Tells a running hook to end: `stop(grace)` lets it run `grace` more seconds; a later
    call with a shorter grace shortens it. Thread-safe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._deadline: float | None = None

    @property
    def requested(self) -> bool:
        return self._deadline is not None

    def stop(self, grace: float = CANCEL_GRACE) -> None:
        deadline = time.monotonic() + max(0.0, grace)
        with self._lock:
            if self._deadline is None or deadline < self._deadline:
                self._deadline = deadline

    def due(self, now: float | None = None) -> bool:
        """Whether the program must be ended now."""
        deadline = self._deadline
        return deadline is not None and (time.monotonic() if now is None else now) >= deadline


# ─── Finding the program ──────────────────────────────────────


def _candidates(name: str) -> list[str]:
    if sys.platform != "win32":
        return [name]
    if Path(name).suffix.lower() in WINDOWS_PROGRAMS:
        return [name]
    extensions = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")
    return [name + ext.lower() for ext in extensions if ext.lower() in WINDOWS_PROGRAMS]


def find_program(program: str, path: str | None = None) -> Path | None:
    """The file `program` names: an absolute path as it is, a bare name looked up in the
    absolute folders of `path` (default: ``PATH``) — never in the current folder — with the
    extensions of ``PATHEXT`` that Windows can start. None when there is no such file."""
    if os.path.isabs(program):
        candidate = Path(program)
        return candidate if candidate.is_file() else None
    if any(sep in program for sep in (os.sep, os.altsep) if sep):
        return None  # a relative path: `tgdl.hooks.config` made the project's ones absolute
    folders = os.environ.get("PATH", "") if path is None else path
    for folder in folders.split(os.pathsep):
        folder = folder.strip().strip('"')
        if not folder or not os.path.isabs(folder):
            continue  # an empty or relative entry would mean the current folder
        for name in _candidates(program):
            candidate = Path(folder) / name
            if candidate.is_file() and (sys.platform == "win32" or os.access(candidate, os.X_OK)):
                return candidate
    return None


def program_problem(program: Path) -> str:
    """Why `program` cannot be started directly, or "" when it can be tried."""
    if sys.platform == "win32" and program.suffix.lower() not in WINDOWS_PROGRAMS:
        return (
            f"{program.name} is not a program Windows starts (only .exe, .com, .bat and .cmd are): "
            "put its interpreter first, e.g. "
            '["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "script.ps1"] '
            'or ["python", "script.py"]'
        )
    return ""


def cannot_run(exc: OSError) -> bool:
    """Whether `exc`, raised while starting a program, says the program cannot be run at all
    (rather than that the system could not start it this time)."""
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return winerror in CANNOT_RUN_WINERRORS
    return isinstance(exc, FileNotFoundError | PermissionError) or exc.errno in CANNOT_RUN_ERRNOS


def _start_error(exc: BaseException, program: str) -> str:
    name = Path(program).name
    if isinstance(exc, FileNotFoundError):
        return f"{name} was not found"
    if isinstance(exc, PermissionError):
        return f"not allowed to run {name} (is it executable?)"
    if getattr(exc, "winerror", None) in (193, 216):
        return f"{name} is not a program Windows can start on this computer"
    if isinstance(exc, OSError) and exc.errno == errno.ENOEXEC:
        return f"{name} is not a program this system can start"
    return f"{type(exc).__name__}: {exc}"


# ─── Running it ───────────────────────────────────────────────


class _Output(threading.Thread):
    """Reads a pipe to its end: keeps the first `limit` bytes, counts the rest."""

    def __init__(self, pipe: IO[bytes], limit: int) -> None:
        super().__init__(name="tgdl-hook-output", daemon=True)
        self._pipe = pipe
        self._limit = limit
        self._kept = bytearray()
        self.dropped = 0

    @property
    def kept(self) -> bytes:
        return bytes(self._kept)

    def run(self) -> None:
        fd = self._pipe.fileno()
        try:
            while chunk := os.read(fd, 65536):
                room = self._limit - len(self._kept)
                if room > 0:
                    self._kept += chunk[:room]
                self.dropped += max(0, len(chunk) - max(0, room))
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                self._pipe.close()


def _feed(pipe: IO[bytes], data: bytes) -> None:
    """Write the document, then close standard input. A program that ended or closed its
    input makes the write fail: that is its choice, not an error."""
    try:
        pipe.write(data)
        pipe.flush()
    except (OSError, ValueError):
        pass
    finally:
        with contextlib.suppress(OSError, ValueError):
            pipe.close()


def env_encoder() -> Callable[[str], bytes] | None:
    """How this system hands a variable to a program: Linux and macOS encode it with the
    locale's encoding (`os.fsencode`), which may not hold every character (a Latin-1 locale
    and a title in Chinese); Windows passes any text. Looked up at call time."""
    return None if sys.platform == "win32" else os.fsencode


def passable_environment(env: Mapping[str, str]) -> tuple[dict[str, str], tuple[str, ...]]:
    """`env` without the variables this system cannot pass to a program (a value its
    encoding cannot hold, a NUL), and their names. Leaving one variable out lets the hook run:
    the same value is in the document on its standard input."""
    encode = env_encoder()
    kept: dict[str, str] = {}
    left_out: list[str] = []
    for name, value in env.items():
        try:
            if "\x00" in name or "\x00" in value:
                raise ValueError("NUL")
            if encode is not None:
                encode(name)
                encode(value)
        except (UnicodeError, ValueError):
            left_out.append(name)
            continue
        kept[name] = value
    return kept, tuple(left_out)


_job_problem_said = False


def _without_job(why: str) -> None:
    """The hook runs without a job object, as before there was one; said once per process."""
    global _job_problem_said
    if not _job_problem_said:
        _job_problem_said = True
        log.info(
            "Hooks run without a Windows job object (%s): a program a hook starts is not ended "
            "with it at its time limit",
            why,
        )


def make_job() -> Job | None:
    """Windows: the job object a hook runs in (`tgdl.hooks.winjob`), or None when the system
    refuses one (the hook then runs without). Elsewhere None: the process group does the same.
    Looked up at call time (tests replace it)."""
    if sys.platform != "win32":
        return None
    from tgdl.hooks.winjob import Job

    job, why = Job.create()
    if job is None:
        _without_job(why)
    return job


def _options(*, suspended: bool = False) -> dict[str, Any]:
    if sys.platform == "win32":
        from tgdl.hooks.winjob import CREATE_SUSPENDED

        flags = subprocess.CREATE_NO_WINDOW | (CREATE_SUSPENDED if suspended else 0)
        return {"creationflags": flags}
    return {"start_new_session": True}


def _enter_job(proc: subprocess.Popen[bytes], job: Job) -> tuple[Job | None, str]:
    """Put the suspended `proc` in `job`, then let it run. Returns the job it is in (None when
    it could not be put there: it runs without) and "" — or, when it could not be resumed,
    why: it never ran."""
    from tgdl.hooks.winjob import resume

    problem = job.adopt(proc.pid)
    if problem:
        _without_job(problem)
        job.close()
    why = resume(proc.pid)
    return (None if problem else job), why


def _signal_group(proc: subprocess.Popen[bytes], kill: bool, job: Job | None = None) -> None:
    if sys.platform == "win32":
        if job is not None and job.terminate():
            return  # the hook and everything it started
        with contextlib.suppress(OSError):
            proc.kill()
    else:
        import signal

        sig = signal.SIGKILL if kill else signal.SIGTERM
        try:
            os.killpg(proc.pid, sig)  # its own session: the group is the hook and what it started
        except (ProcessLookupError, PermissionError):
            with contextlib.suppress(OSError):
                proc.send_signal(sig)


def _end(proc: subprocess.Popen[bytes], job: Job | None = None) -> int | None:
    """End the program (and, in its job, what it started) and wait for it (no zombie)."""
    _signal_group(proc, kill=False, job=job)
    if sys.platform != "win32":
        try:
            return proc.wait(KILL_GRACE)
        except subprocess.TimeoutExpired:
            _signal_group(proc, kill=True)
    try:
        return proc.wait(10.0)
    except subprocess.TimeoutExpired:  # pragma: no cover - the system did not end it
        return None


def run_blocking(request: ProcessRequest, stop: Stop) -> ProcessResult:
    """Run the program of `request` to its end (blocking: call it in a thread)."""
    started = time.monotonic()
    env, left_out = passable_environment(request.env)
    job = make_job()
    try:
        proc = subprocess.Popen(
            list(request.argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            cwd=request.cwd,
            env=env,
            close_fds=True,
            **_options(suspended=job is not None),
        )
    except ValueError as exc:  # still a value the system cannot pass: this event only
        if job is not None:
            job.close()
        return ProcessResult(
            data_error=f"{type(exc).__name__}: {exc}", elapsed=time.monotonic() - started, left_out=left_out
        )
    except OSError as exc:
        if job is not None:
            job.close()
        elapsed = time.monotonic() - started
        if cannot_run(exc):
            return ProcessResult(start_error=_start_error(exc, request.argv[0]), elapsed=elapsed)
        return ProcessResult(start_failed=f"{type(exc).__name__}: {exc}", elapsed=elapsed)
    assert proc.stdin is not None and proc.stdout is not None
    if job is not None:
        job, why = _enter_job(proc, job)
        if why:  # it never ran: end it, it is not the program's fault
            with contextlib.suppress(OSError):
                proc.kill()
            proc.wait()
            for pipe in (proc.stdin, proc.stdout):
                with contextlib.suppress(OSError):
                    pipe.close()
            if job is not None:
                job.close()
            return ProcessResult(
                start_failed=f"it could not be resumed: {why}",
                elapsed=time.monotonic() - started,
                left_out=left_out,
            )
    try:
        return _supervise(proc, job, request, stop, started, left_out)
    finally:
        if job is not None:
            job.release()  # ended by itself: what it left running on purpose keeps running


def _supervise(
    proc: subprocess.Popen[bytes],
    job: Job | None,
    request: ProcessRequest,
    stop: Stop,
    started: float,
    left_out: tuple[str, ...],
) -> ProcessResult:
    """Wait for the program, end it at the time limit or when `stop` is due, read its output."""
    assert proc.stdin is not None and proc.stdout is not None
    output = _Output(proc.stdout, request.output_limit)
    output.start()
    feeder = threading.Thread(
        target=_feed, args=(proc.stdin, request.stdin), name="tgdl-hook-input", daemon=True
    )
    feeder.start()
    result = ProcessResult(left_out=left_out)
    deadline = started + request.timeout
    while True:
        try:
            result.returncode = proc.wait(POLL)
            break
        except subprocess.TimeoutExpired:
            pass
        now = time.monotonic()
        if stop.due(now):
            result.stopped = True
            result.returncode = _end(proc, job)
            break
        if now >= deadline:
            result.timed_out = True
            result.returncode = _end(proc, job)
            break
    feeder.join(AFTER_EXIT)
    output.join(AFTER_EXIT)
    result.lingering = output.is_alive()
    result.output, result.output_dropped = output.kept, output.dropped
    result.elapsed = time.monotonic() - started
    return result


async def run_process(request: ProcessRequest, stop: Stop) -> ProcessResult:
    """Run the program of `request` in a worker thread and return what happened.

    Cancelling the caller stops the program as `stop` would (after `CANCEL_GRACE` seconds;
    at once on a second cancellation) and waits until it has ended before re-raising."""
    loop = asyncio.get_running_loop()
    future = loop.run_in_executor(None, run_blocking, request, stop)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        stop.stop(CANCEL_GRACE)
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                stop.stop(0)
        raise


__all__ = [
    "AFTER_EXIT",
    "CANCEL_GRACE",
    "CANNOT_RUN_ERRNOS",
    "CANNOT_RUN_WINERRORS",
    "KILL_GRACE",
    "OUTPUT_KEPT",
    "WINDOWS_PROGRAMS",
    "ProcessRequest",
    "ProcessResult",
    "Stop",
    "cannot_run",
    "env_encoder",
    "find_program",
    "make_job",
    "passable_environment",
    "program_problem",
    "run_blocking",
    "run_process",
]
