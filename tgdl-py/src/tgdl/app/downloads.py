"""The sixth layer of `App`: downloading, to the disk or to the cloud drive, with live progress."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from rich.text import Text

from tgdl.app.indexing import AppIndexing
from tgdl.app.types import CANCELLED_ERROR, ChannelData, DownloadOutcome, _event_kind
from tgdl.models import Entry, EntryStatus
from tgdl.ui import plural

if TYPE_CHECKING:
    from tgdl.downloader.manager import DownloadEvent
    from tgdl.ops.space import SpaceReport
    from tgdl.tdlib.api import TdApi

log = logging.getLogger("tgdl.app")


class AppDownloads(AppIndexing):
    """The sixth layer of `App`: chooses the download manager and runs the downloads."""

    # ─── downloading ──────────────────────────────────────────

    def _new_manager(self, api: TdApi) -> Any:
        """TDLib's own downloader: any TDLib build, but large files one after the other."""
        from tgdl.downloader.manager import DownloadManager

        return DownloadManager(api, concurrency=self.settings.concurrency, retries=self.settings.retries)

    def _new_stream_manager(self, api: TdApi) -> Any:
        from tgdl.downloader.local import StreamDownloadManager

        return StreamDownloadManager(
            api,
            concurrency=self.settings.concurrency,
            retries=self.settings.retries,
            parallel_parts=self.settings.parallel_parts,
        )

    async def _local_manager(self, api: TdApi) -> Any:
        """The manager for downloads to the disk: the one that reads the files in parts,
        several at the same time, when the TDLib build can serve parts (tdlib-stream patch)
        and `parallel_parts` is not 0; TDLib's own downloader otherwise."""
        self.resumable_parts = False
        if self.settings.parallel_parts > 0 and await api.supports_remote_read():
            self.resumable_parts = True
            return self._new_stream_manager(api)
        return self._new_manager(api)

    async def space_report(self, data: ChannelData, entries: Sequence[Entry]) -> SpaceReport:
        """What downloading `entries` needs and what is free where their bytes will land
        (`tgdl.ops.space`): the cloud account for a drive channel (with a TDLib build that
        cannot stream, only for the files uploaded from this computer), else the channel folder's
        volume and, when TDLib's own downloader fetches the files, the volume of its files
        folder too. Free space that cannot be read is reported as unknown, never raised."""
        from tgdl.ops.space import local_space, remote_space

        if data.drive:
            if not await self.streams_from_telegram():
                # The stock TDLib build sends only the files on this computer: the others fail.
                local = self.local_sources(data, entries)
                entries = [entry for entry in entries if entry.msg.id in local]
            store = await self.remote_store()
            free, problem = None, ""
            try:
                free = (await store.account()).free
            except Exception as exc:  # the quota is a courtesy: the upload itself reports real trouble
                problem = str(exc) or type(exc).__name__
                log.warning("Could not read the free space of %s: %s", store.label, problem)
            report = remote_space(entries, free, label=store.label, problem=problem)
        else:
            settings = self.settings
            # Same choice as `_local_manager`: the parts reader writes straight to the channel folder.
            in_place = settings.parallel_parts > 0 and await (await self.api()).supports_remote_read()
            report = local_space(
                entries,
                data.out_dir,
                staging=None if in_place else settings.tdlib_files_dir,
                concurrency=settings.concurrency,
            )
        log.info(
            "Space for %d file(s) of %s: %s",
            len(entries),
            data.chat.id,
            "; ".join(f"{n.where}: {n.needed} needed, {n.free} free" for n in report.needs),
        )
        return report

    async def download(self, chat_id: int, entries: Sequence[Entry]) -> DownloadOutcome:
        """Download `entries` with a live progress display.

        Ctrl+C once: cancel gracefully (in-flight TDLib downloads are cancelled, completed files
        stay valid). Twice: stop immediately. Entry statuses are updated (DONE / FAILED).
        """
        from tgdl.downloader.manager import DownloadJob
        from tgdl.ui.progress import DownloadProgress

        outcome = DownloadOutcome()
        if not entries:
            return outcome
        api = await self.api()
        state = self._drive.get(chat_id)
        by_key = {e.msg.id: e for e in entries}
        hooks = self.channel_hooks.get(chat_id)  # `tgdl.app.hooks.begin_channel`: file events
        if state is not None:
            # Drive mode: stream to the cloud drive and record every upload as it finishes.
            # Files that are already complete on this computer are uploaded from the disk.
            manager = await self._remote_manager(api, state, self.local_sources(state.data, entries))
            manifest = self.manifest(state.data.out_dir)
        else:
            manager = await self._local_manager(api)
        jobs = [
            DownloadJob(key=e.msg.id, chat_id=chat_id, message_id=e.msg.id, dest=e.path, expected_size=e.size)
            for e in entries
        ]
        done_keys: set[int] = set()
        events_failed: dict[int, str] = {}
        presses = 0

        def on_interrupt() -> bool:
            nonlocal presses
            presses += 1
            if presses == 1:
                manager.cancel()
                self.console.print(
                    "[yellow]Cancelling downloads… (press Ctrl+C again to stop immediately)[/yellow]"
                )
                return True
            return False

        with DownloadProgress(jobs, console=self.console) as progress:

            def on_event(event: DownloadEvent) -> None:
                kind = _event_kind(event)
                if kind == "done":
                    done_keys.add(event.key)
                    remote = None
                    if state is not None:
                        remote = manager.uploaded.get(event.key)
                        if remote is not None:
                            self._record_upload(state, manifest, by_key[event.key], remote)
                    if hooks is not None and event.key in by_key:
                        hooks.file_done(by_key[event.key], remote, getattr(self._store, "provider", ""))
                elif kind == "failed" and event.error != CANCELLED_ERROR:
                    events_failed[event.key] = event.error or "unknown error"
                progress(event)

            with self.interrupts.handler(on_interrupt):
                task = asyncio.create_task(manager.run(jobs, on_event=on_event))
                try:
                    outcome.report = await task
                except asyncio.CancelledError:
                    if not self.interrupts.consume():
                        raise
                    outcome.cancelled = True
                    if not task.done():
                        task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, Exception):
                        await task
                finally:
                    if state is not None:
                        manifest.save()
                        state.saved_at = time.monotonic()

        report = outcome.report
        if report is not None:
            # The report is authoritative: jobs stopped by cancel() are "not done", not failed.
            done_keys.update(report.done)
            outcome.failed = dict(report.failed)
            outcome.bytes = report.bytes
            outcome.elapsed = report.elapsed
        else:
            outcome.failed = events_failed
            outcome.bytes = progress.stats.bytes_done
            outcome.elapsed = progress.stats.elapsed
        outcome.cancelled = outcome.cancelled or presses > 0

        for entry in entries:
            key = entry.msg.id
            if key in done_keys:
                entry.status = EntryStatus.DONE
                outcome.done.append(entry)
                outcome.failed.pop(key, None)
            elif key in outcome.failed:
                entry.status = EntryStatus.FAILED
            else:
                outcome.not_started.append(entry)
        progress.print_summary(cancelled=outcome.cancelled)
        if state is not None and manager.stopped:
            # One message for the error that ended the run, and how far it got.
            sent, others = len(outcome.done), len(entries) - len(outcome.done)
            reason = manager.stopped.rstrip(".")
            outcome.stopped = (
                f"The uploads were stopped: {reason}. {sent} of {plural(len(entries), 'file')} "
                f"{'was' if sent == 1 else 'were'} sent; "
                f"the other {others} {'was' if others == 1 else 'were'} not."
            )
            self.console.print(Text(outcome.stopped, style="red"))
        log.info(
            "Download of %s finished: %d done, %d failed, %d not started, cancelled=%s",
            chat_id,
            len(outcome.done),
            len(outcome.failed),
            len(outcome.not_started),
            outcome.cancelled,
        )
        if state is not None and manager.from_disk:
            log.info("%d of them were uploaded from this computer", len(manager.from_disk))
        return outcome
