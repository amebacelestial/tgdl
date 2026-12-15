"""Drive mode: stream each file from Telegram straight into a remote storage.

`RemoteDownloadManager` keeps everything of `DownloadManager` (bounded concurrency, retries,
flood waits, events, cancellation) and only replaces what one attempt does: instead of a
TDLib download plus a move into place, the file is read with ``readFileRemotePart`` and
uploaded while it arrives. No media byte is written to the local disk.

A job's destination is still the local path the indexer computed; its position relative to
`RemoteTarget.base_dir` is where the file goes inside `RemoteTarget.folder_id`.

A file that is already complete on this computer does not need Telegram at all: the manager
is told about it (`LocalSource`) and feeds the same upload from the disk (`read_local_file`)
instead of from ``readFileRemotePart``. The local file is only read, never moved or deleted.
"""

from __future__ import annotations

import logging
import stat
import time
from collections.abc import AsyncGenerator, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING

from tgdl.downloader.local import _in_thread
from tgdl.downloader.manager import (
    PROGRESS_INTERVAL,
    DownloadEvent,
    DownloadEventKind,
    DownloadJob,
    DownloadManager,
    DownloadReport,
    _PermanentError,
)
from tgdl.downloader.stream import DEFAULT_WINDOW, PART_SIZE, read_file
from tgdl.remote.base import RemoteError, RemoteFile, RemoteRefusedError, RemoteStore
from tgdl.store.layout import short_name_of

if TYPE_CHECKING:
    from tgdl.models import Entry
    from tgdl.store.manifest import Manifest
    from tgdl.tdlib.api import TdApi

log = logging.getLogger(__name__)

NO_STREAMING = (
    "it is not complete on this computer, and the TDLib library in use cannot read it from "
    "Telegram without saving it (drive mode needs the build with readFileRemotePart)"
)


@dataclass(frozen=True)
class RemoteTarget:
    store: RemoteStore
    folder_id: str  # remote folder that stands for `base_dir`
    base_dir: Path  # local channel folder the job destinations are relative to
    folder_name: str = ""  # for messages only


@dataclass(frozen=True)
class LocalSource:
    """A complete copy of a job's file on this computer, with what the message says about
    it (the upload gets the same type and date a streamed one would)."""

    path: Path
    size: int
    mime_type: str | None = None
    modified: int = 0  # date of the message (Unix time); 0 = unknown


def _is_complete(path: Path, size: int) -> bool:
    """Whether `path` is a regular file of exactly `size` bytes (an unknown size never is).
    A path that opens another file through its 8.3 short name is not (`short_name_of`)."""
    try:
        status = path.stat()
    except OSError:
        return False
    if short_name_of(path) is not None:
        return False
    return size > 0 and stat.S_ISREG(status.st_mode) and status.st_size == size


def local_sources(entries: Iterable[Entry], manifest: Manifest, channel_dir: Path) -> dict[int, LocalSource]:
    """The entries whose file tgdl itself downloaded to this computer and that is still
    complete there (message id -> the copy).

    Only a download `manifest` records counts: a record of that very message without a
    remote id, done, with the message's unique id and size when it has them. Its path
    (the entry's own, or the one of an earlier layout) must hold a regular file of exactly
    the announced size. A file that merely lies at the entry's path is not trusted (it may
    be another message's file left by an older layout, or anything put there), nor a path
    that a record of another message names too: which file is there cannot be told."""
    from tgdl.models import EntryStatus

    claimed: dict[str, set[int]] = {}
    for other in manifest.records:
        claimed.setdefault(other.path.casefold(), set()).add(other.msg_id)
    found: dict[int, LocalSource] = {}
    for entry in entries:
        record = manifest.get(entry.msg.id)
        media = entry.msg.media
        if record is None or record.remote_id or record.status is not EntryStatus.DONE:
            continue
        if record.unique_id and record.unique_id != (media.unique_id if media else ""):
            continue  # the message's file was replaced since
        if (record.size and record.size != entry.size) or claimed[record.path.casefold()] != {entry.msg.id}:
            continue
        path = record.resolve(channel_dir)
        if _is_complete(path, entry.size):
            mime_type = media.mime_type if media else None
            found[entry.msg.id] = LocalSource(path, entry.size, mime_type, entry.msg.date)
    return found


async def read_local_file(path: Path, size: int) -> AsyncGenerator[bytes]:
    """Yield the first `size` bytes of a local file in order, in parts of up to
    `PART_SIZE`, the way `read_file` yields a Telegram file. The file is opened for reading
    only. A file that turns out shorter raises `OSError`."""
    source: IO[bytes] = await _in_thread(open, path, "rb")
    try:
        left = size
        while left > 0:
            chunk = await _in_thread(source.read, min(PART_SIZE, left))
            if not chunk:
                raise OSError(f"{path.name} ended after {size - left} of {size} bytes")
            left -= len(chunk)
            yield chunk
    finally:
        await _in_thread(source.close)


class RemoteDownloadManager(DownloadManager):
    """Uploads jobs to `target`; `uploaded` maps finished job keys to their remote files.

    `local` maps job keys to complete copies on this computer: those files are uploaded
    from the disk (`from_disk` lists the keys that were) and nothing about them is asked
    from Telegram. `streaming` says whether the TDLib build can read files in parts; when
    it cannot, only the jobs with a local copy can be sent. `recorded` maps the ids of the
    files the manifest records on the storage to their message ids: a file of another
    message that has a job's name (left there under another layout) is neither taken for
    the job's file nor replaced; the job's file goes next to it.

    An error with `retryable` False (storage full, a daily limit, access revoked) ends the
    run: `stopped` is its text, the job that met it fails with it, no other job starts and
    the jobs that had not started are neither done nor failed. A `RemoteRefusedError` fails
    its job at once, without retries, and the others go on.
    """

    def __init__(
        self,
        api: TdApi,
        target: RemoteTarget,
        *,
        concurrency: int = 4,
        retries: int = 3,
        window: int = DEFAULT_WINDOW,
        local: Mapping[int, LocalSource] | None = None,
        streaming: bool = True,
        recorded: Mapping[str, int] | None = None,
    ) -> None:
        super().__init__(api, concurrency=concurrency, retries=retries)
        self.target = target
        self.window = window
        self.local = dict(local or {})
        self.streaming = streaming
        self.recorded = dict(recorded or {})
        self.uploaded: dict[int, RemoteFile] = {}
        self.from_disk: set[int] = set()
        self.stopped = ""  # the error that ended the run ("" = none did)

    async def run(
        self,
        jobs: Sequence[DownloadJob],
        on_event: Callable[[DownloadEvent], None] | None = None,
    ) -> DownloadReport:
        self.uploaded = {}
        self.from_disk = set()
        self.stopped = ""
        report = await super().run(jobs, on_event)
        report.remote = dict(self.uploaded)
        return report

    async def _local_copy(self, job: DownloadJob) -> LocalSource | None:
        """The job's copy on this computer, if it is (still) complete."""
        local = self.local.get(job.key)
        if local is None:
            return None
        if await _in_thread(_is_complete, local.path, local.size):
            return local
        log.info("%s is no longer complete on this computer; reading it from Telegram", local.path.name)
        self.local.pop(job.key, None)
        return None

    async def _attempt(self, job: DownloadJob, attempt: int) -> int:
        """One upload, from this computer or streamed from Telegram; returns the size of
        the remote file in bytes."""
        if self.stopped:
            raise _PermanentError(self.stopped)
        local = await self._local_copy(job)
        if local is not None:
            file_id, size, mime_type, modified = 0, local.size, local.mime_type, local.modified
        else:
            if not self.streaming:
                raise _PermanentError(f"{job.dest.name}: {NO_STREAMING}")
            message = await self.api.get_message(job.chat_id, job.message_id)
            if message is None:
                raise _PermanentError(f"message {job.message_id} not found (deleted?)")
            media = message.media
            if media is None:
                raise _PermanentError(f"message {job.message_id} has no media")
            file_id, size, mime_type, modified = media.file_id, media.size, media.mime_type, message.date
            size = size or job.expected_size
            if size <= 0:
                raise _PermanentError(f"message {job.message_id}: unknown file size, cannot stream it")
        try:
            relative = job.dest.relative_to(self.target.base_dir)
        except ValueError:
            raise _PermanentError(f"{job.dest} is outside {self.target.base_dir}") from None

        store = self.target.store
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

        try:
            folder_id = await store.ensure_path(self.target.folder_id, relative.parts[:-1])
            existing = (await store.listing(folder_id)).file(relative.name)
            if existing is not None and self.recorded.get(existing.id, job.message_id) != job.message_id:
                existing = None  # the file of another message: it stays, this one goes next to it
            if existing is not None and existing.size == size:
                # Already there (an earlier run that could not record it): nothing to send.
                self.uploaded[job.key] = existing
                progress(size)
                return size
            source = (
                read_local_file(local.path, size)
                if local is not None
                else read_file(self.api, file_id, size, window=self.window)
            )
            try:
                remote = await store.upload(
                    folder_id,
                    relative.name,
                    size,
                    source,
                    mime_type=mime_type,
                    modified=modified or None,
                    on_progress=progress,
                )
            finally:
                await source.aclose()
            if local is not None:
                self.from_disk.add(job.key)
            if existing is not None:
                # Same name, other size: the channel replaced the file. Keep only the new one.
                try:
                    await store.trash(existing.id)
                except RemoteError as exc:
                    log.warning("Could not remove the outdated %s: %s", relative.as_posix(), exc)
        except RemoteError as exc:
            if isinstance(exc, RemoteRefusedError):
                raise _PermanentError(str(exc)) from exc  # this file only: asking again cannot help
            if not exc.retryable:
                # No space left, a daily limit, access revoked: every other job would fail the
                # same way. None starts any more (the jobs under way finish as they can).
                if not self.stopped:
                    self.stopped = str(exc)
                self._cancelled = True
                raise _PermanentError(str(exc)) from exc
            raise
        except OSError:
            if local is not None and self.streaming:
                # The copy on this computer cannot be read: the next attempt asks Telegram.
                self.local.pop(job.key, None)
            raise
        self.uploaded[job.key] = remote
        return remote.size


__all__ = ["LocalSource", "RemoteDownloadManager", "RemoteTarget", "local_sources", "read_local_file"]
