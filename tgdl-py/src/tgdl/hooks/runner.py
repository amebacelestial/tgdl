"""Running the hooks of a session: one at a time, in order, off the download's path.

`HookRunner.submit` puts an event in a queue and returns at once; one worker task runs the
queued events one after the other (`tgdl.hooks.process.run_process`), so a hook never runs
twice at the same time, events reach it in the order they happened, and a slow hook never
slows a download down. `drain` waits for the queue to empty; `stop` (Ctrl+C) drops what has
not started and ends the hook that is running after a short grace period.

- **The queue** holds at most `QUEUE_LIMIT` ``file`` events. A hook that falls that far
  behind loses the newest ones (counted, and each logged): the download is never slowed
  down to wait for a hook, and memory stays bounded. ``channel`` and ``sync`` events are
  never dropped, and the ``channel`` event lists every file of the run anyway.
- **Failures** never fail a download: a hook that exits with another code than 0, or is
  ended at its time limit, is counted and logged with its exit code and the first bytes of
  its output (`HookStats`). A hook whose program cannot be run at all (not found, not
  allowed, not a program) is turned off for the rest of the session after the first attempt,
  while one the system could not start this time (too many open files, out of memory) fails
  that event only; a hook is turned off too when it hit its time limit `TIMEOUTS_IN_A_ROW`
  times in a row.
- **The log** gets one line per run and the output of the run (sanitized by the log file's
  formatter), at most `OUTPUT_LOG_LIMIT` bytes of output per session; nothing goes to the
  terminal. `tgdl.app.hooks` prints one summary line at the end.

`ChannelHooks` collects what one download run of a channel says: a ``file`` event per file
as it becomes complete, and the ``channel`` event when the run ends.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import tempfile
import traceback
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tgdl.hooks import events, process
from tgdl.hooks.config import HookCommand, HooksConfig

if TYPE_CHECKING:
    from tgdl.models import Entry
    from tgdl.remote.base import RemoteFile

log = logging.getLogger(__name__)

#: ``file`` events that may wait for the hook; more are dropped (and counted).
QUEUE_LIMIT = 10_000
#: A hook that reaches its time limit this many times in a row is turned off.
TIMEOUTS_IN_A_ROW = 3
#: Bytes of hook output written to the session log over a whole session.
OUTPUT_LOG_LIMIT = 1024 * 1024
#: The folder of the lists of files of ``channel`` events, inside the data folder.
LISTS_DIR_NAME = "hooks"
#: The name of such a list: tgdl's process id, then `tempfile`'s random part.
LIST_NAME = re.compile(r"tgdl-hook-(?P<pid>[0-9]+)-[A-Za-z0-9_]+\.jsonl")

Spawn = Callable[[process.ProcessRequest, process.Stop], Awaitable[process.ProcessResult]]
#: What starts every line of a hook's output, or of a traceback, in the session log: below the
#: line that names the hook, no line of it can look like a record of the log.
LOG_INDENT = "    | "


def indented(text: str) -> str:
    """`text` with `LOG_INDENT` before each of its lines (any line break counts: ``\r``,
    ``\v``, U+2028…)."""
    return "\n".join(LOG_INDENT + line for line in text.splitlines())


def log_failure(
    logger: logging.Logger, message: str, *args: object, error: BaseException | None = None
) -> None:
    """A failure of the hooks layer: `message` and the traceback (of `error`, or of the
    exception being handled), indented under it, at INFO — the session log, not the console,
    where a traceback would land in the middle of a prompt or of the progress display (the
    console shows warnings and errors; with ``--verbose`` it shows the whole log)."""
    text = "".join(traceback.format_exception(error)) if error is not None else traceback.format_exc()
    text = text.rstrip()
    logger.info(message + ":\n%s", *args, indented(text))


@dataclass(slots=True)
class HookStats:
    """What the hooks did since the last summary."""

    runs: int = 0  # programs started
    succeeded: int = 0
    failed: int = 0  # ended with an exit code other than 0
    #: Not started this time for a reason of the system (too many open files, out of memory).
    start_failed: int = 0
    timed_out: int = 0
    stopped: int = 0  # ended by Ctrl+C
    #: Events that did not reach their hook: the queue was full, the hook was turned off,
    #: or tgdl stopped before their turn.
    skipped: int = 0
    #: Hooks turned off for the rest of the session (event -> why), in this period.
    turned_off: dict[str, str] = field(default_factory=dict)

    @property
    def problems(self) -> int:
        return self.failed + self.start_failed + self.timed_out + self.stopped

    @property
    def empty(self) -> bool:
        return not (self.runs or self.skipped or self.turned_off)


@dataclass(slots=True)
class _Item:
    event: str
    document: dict[str, Any]
    label: str  # for the log
    #: A ``channel`` event: its list of files, written to a file just before the hook runs.
    records: list[dict[str, Any]] | None = None


def write_records(records: Sequence[Mapping[str, Any]], folder: Path) -> Path:
    """The list of files of a ``channel`` event as a JSON-lines file (one ASCII JSON object
    per line) in `folder` (`<data>/hooks`, made when first needed), named after this process
    (`LIST_NAME`); the runner removes it when the hook has ended, and a later session removes
    the lists of a tgdl that was killed (`tgdl.store.leftovers.sweep`)."""
    folder.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f"tgdl-hook-{os.getpid()}-", suffix=".jsonl", dir=folder)
    try:
        with os.fdopen(fd, "wb") as handle:
            for record in records:
                line = json.dumps(
                    events.clean(record), ensure_ascii=True, allow_nan=False, separators=(",", ":")
                )
                handle.write(line.encode("ascii") + b"\n")
    except BaseException:  # the folder is full: nothing half-written stays behind
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise
    return Path(name)


class HookRunner:
    """The hooks of one session (see the module's docstring).

    `spawn` runs one program (default: `tgdl.hooks.process.run_process`); `environ` is the
    environment hooks inherit (default: tgdl's own, read when a hook starts); `path` is where
    bare program names are looked up (default: ``PATH``); `lists` is the folder of the lists
    of files of ``channel`` events (default: ``<root>/data/hooks``)."""

    def __init__(
        self,
        config: HooksConfig,
        *,
        root: Path,
        lists: Path | None = None,
        spawn: Spawn | None = None,
        environ: Mapping[str, str] | None = None,
        path: str | None = None,
    ) -> None:
        self.config = config
        self.root = root
        self.lists = lists if lists is not None else root / "data" / LISTS_DIR_NAME
        self._swept = False
        self._spawn = spawn
        self._environ = environ
        self._path = path
        self._queue: deque[_Item] = deque()
        self._waiting_files = 0
        self._worker: asyncio.Task[None] | None = None
        self._stop: process.Stop | None = None  # of the hook that is running
        self._closed = False
        self._off: dict[str, str] = {}
        self._programs: dict[str, Path] = {}
        self._timeouts: dict[str, int] = {}
        self._logged = 0
        self.stats = HookStats()

    # ─── state ────────────────────────────────────────────────

    def wants(self, event: str) -> bool:
        """Whether an event of this kind would run a hook now."""
        return not self._closed and event not in self._off and self.config.command(event) is not None

    @property
    def pending(self) -> int:
        """Events waiting, plus the one running."""
        running = self._worker is not None and not self._worker.done() and self._stop is not None
        return len(self._queue) + int(running)

    @property
    def closed(self) -> bool:
        return self._closed

    def new_round(self) -> None:
        """A new round of `tgdl sync --every` starts: the hooks turned off (a program not found,
        too many time-outs) are tried again, and the count of time-outs in a row starts over.
        The program may have been installed or fixed meanwhile; if it fails again it is turned
        off and reported again, once. A runner stopped with Ctrl+C stays stopped."""
        if self._off:
            log.info("A new round: the hooks turned off are tried again (%s)", ", ".join(sorted(self._off)))
        self._off.clear()
        self._timeouts.clear()
        self._programs.clear()  # looked up again: it may have moved, or come to exist

    def take_stats(self) -> HookStats:
        """What happened since the last call (for a summary), and start counting anew."""
        stats, self.stats = self.stats, HookStats()
        return stats

    # ─── events in ────────────────────────────────────────────

    def submit(
        self,
        event: str,
        document: dict[str, Any],
        *,
        label: str,
        records: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Queue an event for its hook; False when it does not run (no hook, turned off,
        stopped, or the queue of file events is full). Never blocks, never raises."""
        if not self.wants(event):
            return False
        if event == "file" and self._waiting_files >= QUEUE_LIMIT:
            self.stats.skipped += 1
            log.info(
                "Hook queue full (%d file events waiting): %s is not passed to the hook", QUEUE_LIMIT, label
            )
            return False
        self._queue.append(_Item(event, document, label, records))
        if event == "file":
            self._waiting_files += 1
        if self._worker is None or self._worker.done():
            self._worker = asyncio.get_running_loop().create_task(self._work(), name="tgdl-hooks")
        return True

    # ─── running ──────────────────────────────────────────────

    async def _work(self) -> None:
        if not self._swept:  # the first hooks of the session: lists a killed tgdl left behind
            self._swept = True
            from tgdl.store.leftovers import sweep

            await asyncio.to_thread(sweep, self.lists, LIST_NAME)
        while self._queue:
            item = self._queue.popleft()
            if item.event == "file":
                self._waiting_files -= 1
            if not self.wants(item.event):
                self.stats.skipped += 1
                continue
            try:
                await self._run(item)
            except asyncio.CancelledError:
                raise
            except Exception:
                log_failure(log, "Hook for %s could not be run", item.label)
                self.stats.runs += 1
                self.stats.failed += 1

    def _program(self, event: str, command: HookCommand) -> Path | None:
        """The program of a hook (looked up once); None after turning the hook off."""
        if event in self._programs:
            return self._programs[event]
        found = process.find_program(command.program, self._path)
        if found is None:
            where = "" if os.path.isabs(command.program) else " in the folders of PATH"
            hint = (
                " (a program of the project is written as a path: ./name or folder/name)"
                if not os.path.isabs(command.program)
                else ""
            )
            self._turn_off(event, command, f"{command.program} was not found{where}{hint}")
            return None
        problem = process.program_problem(found)
        if problem:
            self._turn_off(event, command, problem)
            return None
        self._programs[event] = found
        return found

    def _turn_off(self, event: str, command: HookCommand, why: str) -> None:
        self._off[event] = why
        self.stats.turned_off[event] = why
        log.info("The %s hook (%s) is turned off for the rest of this session: %s", event, command.name, why)

    async def _run(self, item: _Item) -> None:
        command = self.config.command(item.event)
        assert command is not None
        program = self._program(item.event, command)
        if program is None:
            self.stats.skipped += 1
            return
        listing: Path | None = None
        stop = process.Stop()
        self._stop = stop  # the run is under way: `pending` counts it, `stop_soon` reaches it
        try:
            if item.records is not None:
                try:
                    listing = await asyncio.to_thread(write_records, item.records, self.lists)
                except OSError as exc:  # the data folder is full or not writable
                    self.stats.skipped += 1
                    log.info(
                        "Hook %s did not run for %s: its list of files could not be written: %s",
                        command.name,
                        item.label,
                        exc,
                    )
                    return
                item.document["files"] = str(listing)
            if self._closed:  # stopped while the list was written: nothing new starts
                self.stats.skipped += 1
                return
            environ = os.environ if self._environ is None else self._environ
            request = process.ProcessRequest(
                argv=(str(program), *command.argv[1:]),
                stdin=events.encode_document(item.document),
                env=events.hook_environment(environ, events.event_variables(item.document, self.root)),
                cwd=self.root,
                timeout=command.timeout,
            )
            spawn = self._spawn or process.run_process
            result = await spawn(request, stop)
        finally:
            self._stop = None
            if listing is not None:
                try:
                    listing.unlink(missing_ok=True)
                except OSError as exc:  # a program the hook started still has it open
                    log.info("Could not remove %s: %s", listing, exc)
        self._account(item, command, result)

    def _account(self, item: _Item, command: HookCommand, result: process.ProcessResult) -> None:
        stats, event = self.stats, item.event
        if result.left_out:
            log.info(
                "Hook %s for %s: %s left out of its environment: this system cannot encode the "
                "value (the document on standard input has it)",
                command.name,
                item.label,
                ", ".join(result.left_out),
            )
        if result.data_error:  # this event only: the next one may well run
            stats.skipped += 1
            log.info("Hook %s did not run for %s: %s", command.name, item.label, result.data_error)
            return
        if result.start_error:
            stats.skipped += 1
            self._turn_off(event, command, f"{command.name} could not be started: {result.start_error}")
            return
        stats.runs += 1
        if result.start_failed:  # the system's state at that moment, not the program's fault
            stats.start_failed += 1
            log.info(
                "Hook %s for %s could not be started this time (the hook stays on): %s",
                command.name,
                item.label,
                result.start_failed,
            )
            return
        took = f"after {result.elapsed:.1f} s"
        if result.stopped:
            stats.stopped += 1
            log.info("Hook %s for %s was ended when tgdl stopped (%s)", command.name, item.label, took)
        elif result.timed_out:
            stats.timed_out += 1
            self._timeouts[event] = self._timeouts.get(event, 0) + 1
            log.info(
                "Hook %s for %s did not end within %g s and was ended",
                command.name,
                item.label,
                command.timeout,
            )
            if self._timeouts[event] >= TIMEOUTS_IN_A_ROW:
                self._turn_off(
                    event,
                    command,
                    f"it reached its time limit ({command.timeout:g} s) {TIMEOUTS_IN_A_ROW} times in a row",
                )
        else:
            self._timeouts[event] = 0
            if result.returncode == 0:
                stats.succeeded += 1
                log.info("Hook %s for %s ended well %s", command.name, item.label, took)
            else:
                stats.failed += 1
                log.info(
                    "Hook %s for %s failed: exit code %s %s",
                    command.name,
                    item.label,
                    result.returncode,
                    took,
                )
        self._log_output(command, item, result)

    def _log_output(self, command: HookCommand, item: _Item, result: process.ProcessResult) -> None:
        if result.lingering:
            log.info(
                "A program started by hook %s still holds its output; tgdl stopped reading it", command.name
            )
        if not result.output and not result.output_dropped:
            return
        if self._logged >= OUTPUT_LOG_LIMIT:
            log.info(
                "Output of hook %s not logged: the session's limit for hook output was reached", command.name
            )
            return
        kept = result.output[: OUTPUT_LOG_LIMIT - self._logged]
        self._logged += len(kept)
        dropped = result.output_dropped + len(result.output) - len(kept)
        text = indented(kept.decode("utf-8", "replace").rstrip())
        more = f"\n{LOG_INDENT}[… {dropped} more bytes of output not logged]" if dropped else ""
        log.info("Output of hook %s for %s:\n%s%s", command.name, item.label, text, more)

    # ─── waiting and stopping ─────────────────────────────────

    async def drain(self) -> None:
        """Wait until every queued event has run. Cancelled (Ctrl+C), it stops the hooks as
        `stop` does — nothing new starts, the running hook gets its grace period and is
        ended — and only then re-raises."""
        try:
            await self._wait_worker()
        except asyncio.CancelledError:
            await self.stop()
            raise

    def stop_soon(self, grace: float = process.CANCEL_GRACE) -> None:
        """Nothing new starts from now on (for the rest of the session); the hook that is
        running is ended after `grace` seconds. Safe to call again: a shorter grace wins."""
        if not self._closed:
            self._closed = True
            dropped = len(self._queue)
            self._queue.clear()
            self._waiting_files = 0
            self.stats.skipped += dropped
            if dropped:
                log.info("Hooks stopped: %d queued event(s) not passed to their hook", dropped)
        if self._stop is not None:
            self._stop.stop(grace)

    async def stop(self, grace: float = process.CANCEL_GRACE) -> None:
        """`stop_soon`, then wait until the running hook has ended. Cancelled again while
        waiting, it ends the hook at once (and still waits for that)."""
        self.stop_soon(grace)
        cancelled = False
        while True:
            try:
                await self._wait_worker()
                break
            except asyncio.CancelledError:
                cancelled = True
                self.stop_soon(0)
        if cancelled:
            raise asyncio.CancelledError

    async def _wait_worker(self) -> None:
        while self._worker is not None and not self._worker.done():
            worker = self._worker
            with contextlib.suppress(Exception):
                await asyncio.shield(worker)
            if worker.done() and not worker.cancelled() and worker.exception() is not None:
                log_failure(log, "The hook runner failed", error=worker.exception())


class ChannelHooks:
    """The hooks of one download run of a channel: `file_done` for each file that became
    complete, `finish` once when the run ended."""

    def __init__(self, runner: HookRunner, channel: events.ChannelRef) -> None:
        self.runner = runner
        self.channel = channel
        self._remote: dict[int, tuple[RemoteFile, str]] = {}
        self._finished = False

    def _label(self, entry: Entry | None = None) -> str:
        title = self.channel.title or str(self.channel.chat_id)
        if entry is None:
            return f"channel {title!r}"
        post = events.post_of(entry.msg.id)
        number = f"message {post}" if post is not None else f"message id:{entry.msg.id}"
        return f"file of {number} of {title!r}"

    def file_done(self, entry: Entry, remote: RemoteFile | None = None, provider: str = "") -> None:
        """`entry` is complete at its final place (`remote`: recorded on the drive). Called
        from the download's event handler: cheap, and it never raises."""
        try:
            if self.channel.drive and remote is None:
                return  # a drive channel: only a file recorded on the drive counts
            if remote is not None:
                self._remote[entry.msg.id] = (remote, provider)
            if self.runner.wants("file"):
                document = events.file_document(self.channel, entry, remote=remote, provider=provider)
                self.runner.submit("file", document, label=self._label(entry))
        except Exception:
            log_failure(log, "The file event of %r could not be made", entry.path.name)

    def finish(
        self,
        *,
        downloaded: Sequence[Entry],
        failed: Sequence[tuple[Entry, str]],
        not_started: Sequence[Entry],
        cancelled: bool,
        elapsed: float,
        stopped: str = "",
        drive_folder: Mapping[str, Any] | None = None,
    ) -> None:
        """The run ended: queue the ``channel`` event (once). Never raises."""
        if self._finished:
            return
        self._finished = True
        try:
            if not self.runner.wants("channel"):
                return
            document = events.channel_document(
                self.channel,
                downloaded=downloaded,
                failed=failed,
                not_started=not_started,
                cancelled=cancelled,
                elapsed=elapsed,
                stopped=stopped,
                drive_folder=drive_folder,
            )
            records = events.channel_records(self.channel, downloaded, failed, not_started, self._remote)
            self.runner.submit("channel", document, label=self._label(), records=records)
        except Exception:
            log_failure(log, "The channel event of %s could not be made", self.channel.chat_id)


__all__ = [
    "LISTS_DIR_NAME",
    "LIST_NAME",
    "OUTPUT_LOG_LIMIT",
    "QUEUE_LIMIT",
    "TIMEOUTS_IN_A_ROW",
    "ChannelHooks",
    "HookRunner",
    "HookStats",
    "write_records",
]
