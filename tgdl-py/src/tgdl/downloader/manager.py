"""Concurrent downloads through a single TDLib client.

Per job: refresh the message (file ids from a cache may be stale), download through TDLib,
move the result to ``<dest>.part`` next to the destination, then ``os.replace`` it onto
``dest``. A file at ``dest`` is therefore always complete.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tgdl.store.layout import short_name_of
from tgdl.tdlib.client import TdError

if TYPE_CHECKING:
    from tgdl.tdlib.api import TdApi

log = logging.getLogger(__name__)

#: Download priority passed to TDLib (1-32); the Node version used 32.
PRIORITY = 32
#: First backoff delay in seconds; doubles on every retry.
BACKOFF_BASE = 2.0
BACKOFF_MAX = 60.0
#: Flood waits do not consume retries, but a job gives up after this many of them.
MAX_FLOOD_WAITS = 10
#: Minimum seconds between two PROGRESS events of the same job.
PROGRESS_INTERVAL = 0.1

_RETRY_AFTER_RE = re.compile(r"(?:retry after|FLOOD_WAIT_)\s*(\d+)", re.IGNORECASE)


async def _sleep(seconds: float) -> None:
    """Indirection so tests can skip real waits."""
    await asyncio.sleep(seconds)


def flood_wait_seconds(exc: BaseException) -> int | None:
    """Seconds to wait if ``exc`` is a flood-wait error (TdError 429 / "retry after N")."""
    message = exc.message if isinstance(exc, TdError) else str(exc)
    m = _RETRY_AFTER_RE.search(message)
    if m:
        return int(m.group(1))
    if isinstance(exc, TdError) and exc.code == 429:
        return 0  # flood wait of unknown length: caller falls back to its backoff
    return None


@dataclass(frozen=True)
class DownloadJob:
    key: int  # message id
    chat_id: int
    message_id: int
    dest: Path
    expected_size: int = 0


class DownloadEventKind(StrEnum):
    STARTED = "started"
    PROGRESS = "progress"
    DONE = "done"
    FAILED = "failed"
    RETRY = "retry"


@dataclass(frozen=True)
class DownloadEvent:
    kind: DownloadEventKind
    key: int
    downloaded: int = 0
    total: int = 0
    error: str | None = None
    attempt: int = 1


@dataclass
class DownloadReport:
    done: list[int] = field(default_factory=list)
    failed: dict[int, str] = field(default_factory=dict)
    bytes: int = 0
    elapsed: float = 0.0
    #: Drive mode only: message id -> the file created on the remote storage.
    remote: dict[int, Any] = field(default_factory=dict)


class _PermanentError(Exception):
    """A failure that retrying cannot fix (message deleted, no media...)."""


def part_path(dest: Path) -> Path:
    return dest.with_name(dest.name + ".part")


def refuse_short_name(dest: Path) -> None:
    """Raise when `dest` is the 8.3 short name Windows gave another file of its folder
    (`tgdl.store.layout.short_name_of`): putting the download there would replace it."""
    other = short_name_of(dest)
    if other is not None:
        raise _PermanentError(
            f"{dest.name} is the short name Windows gave “{other}” in the same folder: saving it "
            "would replace that file. Give it another name in the tree (Arrange folders)."
        )


class DownloadManager:
    """Runs download jobs with bounded concurrency, retries and clean cancellation.

    Events (``on_event``):
      - STARTED once per job (``total`` = expected size),
      - PROGRESS while bytes arrive,
      - RETRY before each new attempt (``attempt`` = the upcoming attempt, ``error`` = cause),
      - DONE (``downloaded`` = ``total`` = final size) or FAILED (``error``).
    Jobs interrupted by :meth:`cancel` get a FAILED event with ``error="cancelled"`` but are not
    listed in ``DownloadReport.failed`` (they are simply not done).
    """

    def __init__(self, api: TdApi, *, concurrency: int = 4, retries: int = 3) -> None:
        self.api = api
        self.concurrency = max(1, concurrency)
        self.retries = max(0, retries)
        self._tasks: set[asyncio.Task[None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._cancelled = False
        self._flood_until = 0.0
        self._report = DownloadReport()
        self._on_event: Callable[[DownloadEvent], None] | None = None

    # ── public API ──

    async def run(
        self,
        jobs: Sequence[DownloadJob],
        on_event: Callable[[DownloadEvent], None] | None = None,
    ) -> DownloadReport:
        """Download every job; returns when all are done/failed or after :meth:`cancel`."""
        self._loop = asyncio.get_running_loop()
        self._cancelled = False
        self._report = report = DownloadReport()
        self._on_event = on_event
        started = time.monotonic()
        sem = asyncio.Semaphore(self.concurrency)
        self._tasks = {asyncio.create_task(self._run_job(job, sem), name=f"dl-{job.key}") for job in jobs}
        try:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        except asyncio.CancelledError:
            # The caller itself was cancelled: stop the jobs, let them clean up, propagate.
            self._cancel_tasks()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(*self._tasks, return_exceptions=True)
            raise
        finally:
            report.elapsed = time.monotonic() - started
            self._tasks = set()
        return report

    def cancel(self) -> None:
        """Cancel every running and pending job (in-flight TDLib downloads are cancelled too).

        Safe to call from another thread.
        """
        self._cancelled = True
        loop = self._loop
        if loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            self._cancel_tasks()
        else:
            loop.call_soon_threadsafe(self._cancel_tasks)

    # ── internals ──

    def _cancel_tasks(self) -> None:
        for task in self._tasks:
            task.cancel()

    def _emit(self, event: DownloadEvent) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(event)
        except Exception:
            log.exception("Download event handler failed")

    async def _run_job(self, job: DownloadJob, sem: asyncio.Semaphore) -> None:
        report = self._report
        attempt = 1
        flood_waits = 0
        started = False
        try:
            while True:
                try:
                    async with sem:
                        if self._cancelled:
                            raise asyncio.CancelledError
                        if not started:
                            started = True
                            self._emit(
                                DownloadEvent(DownloadEventKind.STARTED, job.key, total=job.expected_size)
                            )
                        await self._wait_flood()
                        size = await self._attempt(job, attempt)
                except _PermanentError as e:
                    self._fail(job, str(e), attempt)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    error = _describe(e)
                    wait = flood_wait_seconds(e)
                    if wait and flood_waits < MAX_FLOOD_WAITS:
                        flood_waits += 1
                        self._flood_until = max(self._flood_until, time.monotonic() + wait)
                        log.warning("Flood wait %ss while downloading %s", wait, job.key)
                        self._emit(
                            DownloadEvent(DownloadEventKind.RETRY, job.key, error=error, attempt=attempt)
                        )
                        await _sleep(wait)
                        continue
                    if attempt > self.retries:
                        self._fail(job, error, attempt)
                        return
                    delay = min(BACKOFF_BASE * 2 ** (attempt - 1), BACKOFF_MAX)
                    log.info("Download %s failed (%s); retry %d in %.0fs", job.key, error, attempt, delay)
                    attempt += 1
                    self._emit(DownloadEvent(DownloadEventKind.RETRY, job.key, error=error, attempt=attempt))
                    await _sleep(delay)
                    continue
                report.done.append(job.key)
                report.bytes += size
                self._emit(DownloadEvent(DownloadEventKind.DONE, job.key, downloaded=size, total=size))
                return
        except asyncio.CancelledError:
            if started:
                self._emit(
                    DownloadEvent(DownloadEventKind.FAILED, job.key, error="cancelled", attempt=attempt)
                )
            raise

    def _fail(self, job: DownloadJob, error: str, attempt: int) -> None:
        log.warning("Download %s failed: %s", job.key, error)
        self._report.failed[job.key] = error
        self._emit(DownloadEvent(DownloadEventKind.FAILED, job.key, error=error, attempt=attempt))

    async def _wait_flood(self) -> None:
        remaining = self._flood_until - time.monotonic()
        if remaining > 0:
            await _sleep(remaining)

    async def _attempt(self, job: DownloadJob, attempt: int) -> int:
        """One download attempt; returns the final size in bytes."""
        message = await self.api.get_message(job.chat_id, job.message_id)
        if message is None:
            raise _PermanentError(f"message {job.message_id} not found (deleted?)")
        if message.media is None:
            raise _PermanentError(f"message {job.message_id} has no media")
        file_id = message.media.file_id
        expected = message.media.size or job.expected_size

        last_emit = 0.0

        def progress(downloaded: int, total: int) -> None:
            nonlocal last_emit
            now = time.monotonic()
            total = total or expected
            if now - last_emit >= PROGRESS_INTERVAL or (total and downloaded >= total):
                last_emit = now
                self._emit(
                    DownloadEvent(
                        DownloadEventKind.PROGRESS,
                        job.key,
                        downloaded=downloaded,
                        total=total,
                        attempt=attempt,
                    )
                )

        try:
            local = await self.api.download_file(file_id, priority=PRIORITY, on_progress=progress)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(self.api.cancel_download(file_id), 5)
            raise
        return await self._finalize(local, job.dest, expected)

    async def _finalize(self, local: Path, dest: Path, expected: int) -> int:
        """Move the TDLib file to ``dest`` via ``dest.part``; never leaves a partial ``dest``."""
        part = part_path(dest)
        move = asyncio.ensure_future(asyncio.to_thread(_move_into_place, local, part, dest, expected))
        try:
            await asyncio.shield(move)
        except asyncio.CancelledError:
            # A thread cannot be interrupted: let the move finish before cleaning up.
            with contextlib.suppress(BaseException):
                await move
            with contextlib.suppress(OSError):
                part.unlink(missing_ok=True)
            raise
        except BaseException:
            with contextlib.suppress(OSError):
                part.unlink(missing_ok=True)
            raise
        return dest.stat().st_size


def _move_into_place(local: Path, part: Path, dest: Path, expected: int) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part.unlink(missing_ok=True)
    # shutil.move: plain rename on the same volume, copy + delete across volumes.
    shutil.move(os.fspath(local), os.fspath(part))
    size = part.stat().st_size
    if expected and size != expected:
        raise OSError(f"size mismatch: got {size} bytes, expected {expected}")
    refuse_short_name(dest)
    os.replace(part, dest)


def _describe(exc: BaseException) -> str:
    text = str(exc)
    return text if text else type(exc).__name__
