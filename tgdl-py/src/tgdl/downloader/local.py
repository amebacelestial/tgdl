"""Local downloads through the streaming reader: several files really at the same time.

TDLib's own downloader keeps about 2 MB of requests in flight per data center and gives
them to one large file at a time: of four downloads "running", three wait in a queue.
`StreamDownloadManager` reads the files with ``readFileRemotePart`` instead (TDLib builds
with the tdlib-stream patch) and splits a budget of part requests among the files being
downloaded, so every one of them advances and a lone file gets the whole budget.

Parts are written in file order straight to ``<dest>.part``, which is therefore always a
prefix of the file: an interrupted download continues from it on the next run, after
checking that its last part is still what Telegram serves. ``os.replace`` then puts the
finished file at ``dest``, so a file at ``dest`` is always complete.

A file the streaming reader cannot serve (kept on a CDN, unknown size, ...) is downloaded
by TDLib as before.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from tgdl.downloader.manager import (
    PROGRESS_INTERVAL,
    DownloadEvent,
    DownloadEventKind,
    DownloadJob,
    DownloadManager,
    _PermanentError,
    part_path,
    refuse_short_name,
)
from tgdl.downloader.stream import PART_SIZE, read_file, read_part
from tgdl.tdlib.client import TdError

if TYPE_CHECKING:
    from tgdl.tdlib.api import TdApi

log = logging.getLogger(__name__)

#: Part requests (1 MiB each) in flight over all files. The patched TDLib serves 16 at a
#: time and queues the rest.
DEFAULT_PARALLEL_PARTS = 16


class PartBudget:
    """Splits `total` part requests evenly among the files being read right now."""

    def __init__(self, total: int) -> None:
        self.total = max(1, total)
        self.readers = 0

    def share(self) -> int:
        """Requests one file may keep in flight (at least one, so every file advances)."""
        return max(1, self.total // max(1, self.readers))


async def _in_thread[T](func: Callable[..., T], *args: Any) -> T:
    """Run blocking file work in a thread. A thread cannot be interrupted: when the caller
    is cancelled the work still finishes before the cancellation goes on, so the file is
    never touched by two threads."""
    work = asyncio.ensure_future(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        with contextlib.suppress(BaseException):
            await work
        raise


def _part_length(part: Path) -> int:
    try:
        return part.stat().st_size
    except OSError:
        return 0


def _read_at(part: Path, offset: int, count: int) -> bytes:
    with part.open("rb") as source:
        source.seek(offset)
        return source.read(count)


def _open_part(part: Path, offset: int) -> IO[bytes]:
    """The part file ready to receive the byte at `offset`; what lies beyond is dropped."""
    part.parent.mkdir(parents=True, exist_ok=True)
    if offset == 0:
        return part.open("wb")
    out = part.open("r+b")
    try:
        out.truncate(offset)
        out.seek(offset)
    except BaseException:
        out.close()
        raise
    return out


def _publish(part: Path, dest: Path, expected: int) -> int:
    size = part.stat().st_size
    if size != expected:
        part.unlink(missing_ok=True)  # not a prefix of the file: nothing to continue from
        raise OSError(f"size mismatch: got {size} bytes, expected {expected}")
    refuse_short_name(dest)
    os.replace(part, dest)
    return size


def _needs_tdlib(exc: TdError) -> bool:
    """Whether the streaming reader refused the file itself (as opposed to a passing
    failure): CDN redirects are never followed and some file kinds have no readable parts."""
    return exc.code == 400 or "CDN" in exc.message


class StreamDownloadManager(DownloadManager):
    """`DownloadManager` whose attempts read the file part by part and write it themselves."""

    def __init__(
        self,
        api: TdApi,
        *,
        concurrency: int = 4,
        retries: int = 3,
        parallel_parts: int = DEFAULT_PARALLEL_PARTS,
    ) -> None:
        super().__init__(api, concurrency=concurrency, retries=retries)
        self.budget = PartBudget(parallel_parts)
        self._tdlib_jobs: set[int] = set()  # jobs only TDLib's own downloader can fetch

    async def _attempt(self, job: DownloadJob, attempt: int) -> int:
        if job.key in self._tdlib_jobs:
            return await super()._attempt(job, attempt)
        message = await self.api.get_message(job.chat_id, job.message_id)
        if message is None:
            raise _PermanentError(f"message {job.message_id} not found (deleted?)")
        media = message.media
        if media is None:
            raise _PermanentError(f"message {job.message_id} has no media")
        size = media.size or job.expected_size
        if size <= 0:
            return await self._tdlib_attempt(job, attempt, "its size is unknown")
        try:
            return await self._stream(job, media.file_id, size, attempt)
        except TdError as exc:
            if not _needs_tdlib(exc):
                raise
            return await self._tdlib_attempt(job, attempt, str(exc))
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise _PermanentError(f"no space left on the disk for {job.dest.name}") from exc
            raise

    async def _tdlib_attempt(self, job: DownloadJob, attempt: int, why: str) -> int:
        log.info("Message %s cannot be read in parts (%s); TDLib downloads it", job.message_id, why)
        self._tdlib_jobs.add(job.key)
        return await super()._attempt(job, attempt)

    async def _stream(self, job: DownloadJob, file_id: int, size: int, attempt: int) -> int:
        part = part_path(job.dest)
        last_emit = 0.0

        def progress(done: int) -> None:
            nonlocal last_emit
            now = time.monotonic()
            if now - last_emit >= PROGRESS_INTERVAL or done >= size:
                last_emit = now
                self._emit(
                    DownloadEvent(
                        DownloadEventKind.PROGRESS, job.key, downloaded=done, total=size, attempt=attempt
                    )
                )

        self.budget.readers += 1
        try:
            done = await self._resume_offset(part, file_id, size)
            out = await _in_thread(_open_part, part, done)
            try:
                progress(done)
                source = read_file(self.api, file_id, size, window=self.budget.share, start=done)
                try:
                    async for chunk in source:
                        await _in_thread(out.write, chunk)
                        done += len(chunk)
                        progress(done)
                finally:
                    await source.aclose()
            finally:
                await _in_thread(out.close)
        finally:
            self.budget.readers -= 1
        return await _in_thread(_publish, part, job.dest, size)

    async def _resume_offset(self, part: Path, file_id: int, size: int) -> int:
        """How much of `part` can be kept: its whole parts, when the last of them is still
        what Telegram serves at that position (the message may carry another file by now,
        and an interrupted write may have left a damaged tail)."""
        have = await _in_thread(_part_length, part)
        if have > size:
            return 0
        offset = have - have % PART_SIZE
        if offset == 0:
            return 0
        served = await read_part(self.api, file_id, offset - PART_SIZE)
        kept = await _in_thread(_read_at, part, offset - PART_SIZE, PART_SIZE)
        if served != kept:
            log.info("%s does not match the file on Telegram; starting it again", part.name)
            return 0
        return offset


__all__ = ["DEFAULT_PARALLEL_PARTS", "PartBudget", "StreamDownloadManager"]
