"""Keeping downloaded channels up to date: one channel (`SyncFlow`) and one round over several.

The rules — the mark, the standing filter, what counts as new — are in `tgdl.sync`; here
they meet an `App`. `SyncFlow` is a `ChannelFlow` in automatic mode: it loads the channel
with the strategy, the arrangement and the destination the channel already has, selects the
files above the mark that pass the standing filter, and downloads them through the one
download path of the flows (`_download_flow`: free-space check, progress, manifest and
catalog). It works in two steps so that the menu can show what is new before anything is
downloaded: `check()` fetches and says what is new, `download()` downloads it and moves
the mark. `sync_round` does both for a list of channels, one compact block each, and a
channel that fails never stops the others.

`tgdl sync` (`sync_cli`) and the *Update downloaded channels* entry of the menu
(`sync_menu`) are built on this module.
"""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from rich.table import Table
from rich.text import Text

from tgdl import sync
from tgdl.app import (
    App,
    AppError,
    ChannelData,
    DownloadOutcome,
    DriveFolderGoneError,
    HistoryMode,
    NotEnoughSpaceError,
    friendly_error,
)
from tgdl.library import unix_time
from tgdl.models import Chat, ChatKind, Entry, EntryStatus, IndexResult
from tgdl.selection import post_number
from tgdl.sync import Mark, RunFilter, StandingFilter, SyncChannel
from tgdl.ui import fmt_size, plural
from tgdl.ui.flows.channel import ChannelFlow
from tgdl.ui.flows.render import _size_of

if TYPE_CHECKING:
    from tgdl.indexer.filters import MediaFilter
    from tgdl.selection import Selection

#: Paths listed per channel by a dry run before it only counts the rest.
DRY_RUN_PATHS = 5


class SyncStatus(StrEnum):
    UP_TO_DATE = "up to date"  # nothing to download
    UPDATED = "updated"  # everything selected was downloaded
    PLANNED = "would download"  # a dry run found files
    FAILED = "failed"  # an error, or files that could not be downloaded
    INTERRUPTED = "interrupted"  # Ctrl+C


@dataclass
class SyncReport:
    """What one round did with one channel."""

    channel: SyncChannel
    #: Messages above the mark.
    new_messages: int = 0
    #: Files the round takes that are not downloaded yet (`retried` of them failed before).
    new_files: int = 0
    retried: int = 0
    size: int = 0
    downloaded: int = 0
    failed: int = 0
    status: SyncStatus = SyncStatus.UP_TO_DATE
    #: Why the channel failed, in full (it is printed in the channel's block) ...
    error: str = ""
    #: ... and in a few words, for the summary table.
    brief: str = ""
    #: The filter of the run, as a text (it may hold what the user typed).
    filter: str = ""
    #: The first sync of a channel downloaded before sync existed (rule 3 of `tgdl.sync`).
    first: bool = False
    #: Files this round gave up on (rule 6 of `tgdl.sync`): not counted in `failed`.
    given_up: int = 0
    #: Paths of the new files inside the channel folder, in index order.
    paths: list[str] = field(default_factory=list)
    #: What the check had to say besides the numbers (plain texts; they may hold names).
    notices: list[str] = field(default_factory=list)

    @property
    def title(self) -> str:
        return self.channel.title

    @property
    def ok(self) -> bool:
        return self.status in (SyncStatus.UP_TO_DATE, SyncStatus.UPDATED, SyncStatus.PLANNED)

    def fail(self, error: str, brief: str = "") -> None:
        self.status, self.error = SyncStatus.FAILED, error
        self.brief = brief or short_reason(error)

    def failed_with(self, exc: BaseException) -> None:
        """The channel failed with `exc` (already printed by `App.print_error`)."""
        brief = "not enough free space (see above)" if isinstance(exc, NotEnoughSpaceError) else ""
        if isinstance(exc, UnreadableStateError):
            brief = "cannot read .tgdl/sync.json (see above)"
        if isinstance(exc, DriveFolderGoneError):
            brief = "the folder of this channel on Google Drive is gone (see above)"
        self.fail(friendly_error(exc) or f"{type(exc).__name__}: {exc}", brief)


class UnreadableStateError(AppError):
    """The channel's `.tgdl/sync.json` is there but cannot be used (`SyncState.problem`)."""


def short_reason(error: str, limit: int = 70) -> str:
    """The first sentence of an error, at most `limit` characters."""
    sentence = error.split("\n", 1)[0].split(". ", 1)[0].rstrip(".")
    return sentence if len(sentence) <= limit else sentence[: limit - 1] + "…"


def when(date: int) -> str:
    """A message date for the user, in local time; "" when unknown, and for a date no calendar
    of this system has (a damaged sync.json, a post dated beyond the year 3000: `unix_time`)."""
    moment = unix_time(date)
    return moment.astimezone().strftime("%Y-%m-%d %H:%M") if moment else ""


def mark_text(mark: Mark) -> str:
    """`since 2026-12-01 14:03`, or `after message 456` when the date is not known."""
    date = when(mark.date)
    return f"since {date}" if date else f"after message {post_number(mark.id)}"


def files_text(count: int, size: int = 0, *, retried: int = 0) -> str:
    """`2 new files (~15 MB)`; `3 files (~15 MB)` when some of them failed before."""
    return plural(count, "file" if retried else "new file") + (f" (~{fmt_size(size)})" if size else "")


def retried_text(retried: int) -> str:
    """What follows `files_text` when files of an earlier download are tried again."""
    return f", {retried} of them failed before" if retried else ""


def stopped_text(count: int) -> str:
    """What sync says of the files the last download left when it was stopped (rule 7)."""
    them = "it" if count == 1 else "them"
    return (
        f"The last download of this channel was stopped with {plural(count, 'file')} to go; sync "
        f"does not take {them}: continue from the channel page or with `tgdl download`."
    )


def first_sync_text(mark: Mark, standing: StandingFilter, skipped: int = 0, *, one_off: bool = False) -> str:
    """What the first sync of a channel downloaded before sync existed goes by (rule 3), and
    how many older files of that filter it leaves pending. `one_off`: the channel had only
    one-off downloads (rule 8) and is now followed, or named on the command line. Plain text
    with the filter in it: print it as `Text`, or escaped."""
    newest = when(mark.date) or f"message {post_number(mark.id)}"
    kinds = " (the kinds of files already downloaded)" if standing.inferred else ""
    why = "only some of its posts had been downloaded" if one_off else "it was downloaded before sync existed"
    text = (
        f"First sync of this channel: {why}, so sync takes the "
        f"files of the messages after {newest}, the newest one tgdl had seen in it, with this "
        f"filter: {standing.describe()}{kinds}. A download from the channel page or "
        "`tgdl download` sets both from then on."
    )
    if skipped:
        one = skipped == 1
        text += (
            f" {plural(skipped, 'older file')} of that filter {'was' if one else 'were'} never "
            f"downloaded and {'stays' if one else 'stay'} pending: download {'it' if one else 'them'} "
            f"from the channel page if you want {'it' if one else 'them'}."
        )
    return text


class UnattendedAuth:
    """The `AuthHandler` of a command that never asks: a login request is an error."""

    def _refuse(self) -> AppError:
        return AppError(
            "The Telegram session is not logged in (or it expired). Run `tgdl login` once; "
            "sync itself never asks a question."
        )

    async def phone_number(self) -> str:
        raise self._refuse()

    async def code(self) -> str:
        raise self._refuse()

    async def password(self, hint: str) -> str:
        raise self._refuse()

    async def email_address(self) -> str:
        raise self._refuse()

    async def email_code(self) -> str:
        raise self._refuse()

    def notify(self, message: str) -> None:
        return None


# ─── One channel ──────────────────────────────────────────────


class SyncFlow(ChannelFlow):
    """One channel of a sync round: `check()`, then `download()` (or `sync()` for both).

    `types` and `options` are what the command line gave for this run (`--types`, the
    selection options); they replace their stored counterpart and keep the mark from moving.
    A dry run stops after `check()` and leaves the channel folder as it was.
    """

    hook_trigger = "sync"

    def __init__(
        self,
        app: App,
        channel: SyncChannel,
        *,
        types: MediaFilter | None = None,
        options: Selection | None = None,
        dry_run: bool = False,
        trail: Sequence[str] = (),
    ) -> None:
        chat = Chat(id=channel.chat_id, title=channel.title, kind=ChatKind.UNKNOWN)
        super().__init__(app, chat, history_mode=HistoryMode.INCREMENTAL, auto=True, trail=trail)
        self.channel = channel
        self.types = types
        self.options = options
        self.dry_run = dry_run
        self.report = SyncReport(channel)
        self.mark: Mark | None = None
        self.standing: StandingFilter | None = None
        self.run_filter: RunFilter | None = None
        self.wanted: list[Entry] = []
        self._one_off_before = False

    def _remember_choice(self, data: ChannelData, index: IndexResult, to_download: Sequence[Entry]) -> None:
        """Nothing: a sync round is not a choice of the user. `download()` moves the mark by
        the rule of sync rounds and the standing filter stays as it is."""

    def _remember_download(self, data: ChannelData, outcome: DownloadOutcome) -> None:
        """Nothing: `download()` settles what the round owes (rule 4 of `tgdl.sync`)."""

    async def sync(self) -> SyncReport:
        await self.check()
        return self.report if self.dry_run else await self.download()

    # ── what is new ──

    def _start(self) -> tuple[Mark, StandingFilter]:
        """The mark and the standing filter in force. A channel downloaded before sync
        existed has them deduced from its folder as it was before this run fetched anything
        (`SyncChannel`); they are written down now, so neither the new messages nor a round
        that fails can shift them (a dry run writes nothing)."""
        channel = self.channel
        state = sync.load_state(channel.meta_dir)
        if state.problem:
            raise UnreadableStateError(sync.unreadable_text(channel.meta_dir, state.problem))
        mark = channel.mark
        if state.mark is not None and (mark is None or not mark.stored or mark.id != state.mark):
            mark = Mark(state.mark, state.mark_date, state.origin or sync.ORIGIN_SYNC, stored=True)
        if mark is None:
            raise AppError(
                "Nothing was ever downloaded from this channel, so there is nothing to keep up "
                "to date. Download from it first (`tgdl download`, or the menu)."
            )
        standing = state.filter or channel.standing or StandingFilter()
        #: Not followed (rule 8): named on the command line although only posts were downloaded.
        self._one_off_before = not state.followed
        if not mark.stored and not self.dry_run:
            sync.adopt(channel.meta_dir, mark, standing)
        return mark, standing

    async def _load(self) -> ChannelData:
        """The channel with its new messages, at the destination its files already have
        (not this session's default). A dry run puts the files loading may change back as
        they were (the history cache, and the manifest when the drive folder is gone)."""
        from tgdl.store.cache import CACHE_FILE_NAME
        from tgdl.store.layout import atomic_write_bytes
        from tgdl.store.manifest import MANIFEST_FILE_NAME

        app, meta = self.app, self.channel.meta_dir
        kept: dict[str, bytes | None] = {}
        if self.dry_run:
            for name in (CACHE_FILE_NAME, MANIFEST_FILE_NAME):
                kept[name] = (meta / name).read_bytes() if (meta / name).is_file() else None
        wanted, app.drive = app.drive, self.channel.on_drive
        try:
            # A drive channel stays one: a folder that is gone fails the channel, and sync
            # forgets nothing, makes no new folder and never downloads its files to the disk.
            return await app.load_channel(self.chat, HistoryMode.INCREMENTAL, keep_drive_folder=True)
        finally:
            app.drive = wanted
            for name, content in kept.items():
                if content is not None:
                    atomic_write_bytes(meta / name, content)
                else:
                    (meta / name).unlink(missing_ok=True)

    async def check(self) -> SyncReport:
        """Fetch the new messages and say what is new: fills `report`, `wanted`, `mark`."""
        app, console, report = self.app, self.console, self.report
        self.mark, self.standing = mark, standing = self._start()
        self.data = data = await self._load()
        self.candidates = app.analyze(data)
        manifest = app.manifest(data.out_dir)
        self.result = result = app.choose_strategy(self.candidates, None, manifest.strategy)
        state = sync.load_state(self.channel.meta_dir)
        self.run_filter = run = sync.run_filter(
            mark.id,
            standing,
            retry=state.retry,
            given_up=state.given_up,
            types=self.types,
            options=self.options,
        )
        # Topics, hashtags and pinned posts are worked out on this channel's history.
        self.run_filter = run = dataclasses.replace(run, selection=self.for_channel(run.selection, data))
        self.media_filter = run.media_filter
        index = self.index = app.build_index(data, result, run.media_filter, self.candidates)
        self.wanted = wanted = sync.new_files(index.entries, run, data.out_dir)

        report.new_messages = sum(1 for m in data.messages if m.id > mark.id)
        report.new_files, report.size = len(wanted), _size_of(wanted)
        report.retried = sum(1 for e in wanted if e.msg.id <= mark.id)
        report.filter, report.first = run.describe(), not mark.stored
        report.paths = [e.path.relative_to(data.out_dir).as_posix() for e in wanted]
        report.status = SyncStatus.PLANNED if wanted and self.dry_run else SyncStatus.UP_TO_DATE

        if report.first:
            text = first_sync_text(mark, standing, self._skipped(index, run), one_off=self._one_off_before)
            console.print(Text(text, style="yellow"))
        if manifest.strategy and manifest.strategy != result.strategy:
            report.notices.append(
                f"The organization '{manifest.strategy}' of the downloaded files no longer applies "
                f"to this channel: new files are placed with '{result.strategy}'."
            )
        report.notices += self._moved(data, index)
        downloaded = {e.msg.id for e in index.entries if e.status is EntryStatus.DONE}
        stopped = sync.unfinished_left(state, downloaded | set(sync.downloaded_ids(manifest)), data.messages)
        if stopped:
            report.notices.append(stopped_text(stopped))
        for notice in report.notices:
            console.print(Text(notice, style="yellow"))
        if data.drive and (misplaced := app.drive_misplaced(data)):
            # Printed by `App._apply_remote_status` already; kept for the menu's page.
            it = "it" if misplaced == 1 else "them"
            report.notices.append(
                f"{plural(misplaced, 'file')} on the drive {'is' if misplaced == 1 else 'are'} stored "
                f"under another layout: sync does not send {it} again, and “Move the files on the "
                f"drive to this layout”, on the channel's page, moves {it}."
            )
        console.print(self._news(mark, report, data))
        return report

    def _skipped(self, index: IndexResult, run: RunFilter) -> int:
        """First sync of an older channel: pending files of the filter between the newest
        downloaded file and the deduced mark. They were in the history when the channel was
        last seen and were not downloaded, so sync leaves them; the user is told."""
        newest_file = self.channel.newest_file
        if newest_file is None or self.mark is None or newest_file >= self.mark.id:
            return 0
        older = RunFilter(run.media_filter, run.selection, mark=newest_file)
        mark = self.mark.id
        assert self.data is not None
        return sum(1 for e in sync.new_files(index.entries, older, self.data.out_dir) if e.msg.id <= mark)

    def _moved(self, data: ChannelData, index: IndexResult) -> list[str]:
        """What happens to downloaded files that the new messages gave another place in the
        folder layout: what `tgdl download --yes` does with them, said once."""
        if data.drive:
            return []  # files on the drive are not sent again (`App._apply_remote_status`)
        moves = self.app.plan_reorganize(data, index)
        taken = {e.msg.id for e in self.wanted}
        again = sum(1 for move in moves if move.msg_id in taken)
        stay = len(moves) - again
        notices: list[str] = []
        if stay:
            one = stay == 1
            it = "it" if one else "them"
            notices.append(
                f"{plural(stay, 'downloaded file')} now {'belongs' if one else 'belong'} elsewhere in "
                f"the folder layout. Sync leaves {'it where it is' if one else 'them where they are'}; "
                f"“Move downloaded files to this layout”, on the channel page, moves {it}."
            )
        if again:
            notices.append(
                f"{plural(again, 'file')} to download {'was' if again == 1 else 'were'} downloaded "
                "before under another path: like `tgdl download --yes`, sync downloads "
                f"{'it' if again == 1 else 'them'} again at the new place and leaves the old copy."
            )
        return notices

    def _news(self, mark: Mark, report: SyncReport, data: ChannelData) -> Text:
        """The line of the block that says what is new, and for a dry run what would happen."""
        messages = plural(report.new_messages, "new message")
        text = Text()
        if not self.wanted:
            text.append("Up to date", style="green")
            text.append(f": {messages} {mark_text(mark)}, no file to download")
            text.append(f" · {report.filter}", style="grey62")
            return text
        files = files_text(report.new_files, report.size, retried=report.retried)
        text.append(f"Would download {files}" if self.dry_run else f"{files} to download", style="bold")
        text.append(retried_text(report.retried))
        text.append(f" · {messages} {mark_text(mark)}")
        text.append(f" · {report.filter}", style="grey62")
        if self.dry_run:
            text.append(f"\n  to {self.app.destination_label(data)}")
            for path in report.paths[:DRY_RUN_PATHS]:
                text.append(f"\n  {path}")
            if len(report.paths) > DRY_RUN_PATHS:
                text.append(f"\n  … and {len(report.paths) - DRY_RUN_PATHS} more", style="grey62")
        return text

    # ── downloading it ──

    async def download(self) -> SyncReport:
        """Download what `check()` found, move the mark and leave what it could not get to the
        next round (rule 4 of `tgdl.sync`)."""
        app, report, channel = self.app, self.report, self.channel
        data, index, mark, run = self.data, self.index, self.mark, self.run_filter
        assert data is not None and index is not None and mark is not None and run is not None
        outcome: DownloadOutcome | None = None
        if self.wanted:
            outcome = await self._download_flow(data, index, app.manifest(data.out_dir), list(self.wanted))
        elif data.new_messages:
            app.record(data, index)  # nothing to download: the search catalog still gets the new posts
        gone, there = await self._gone(outcome)
        left = [e for e in self.wanted if e.status is not EntryStatus.DONE and e.msg.id not in gone]
        newest, _ = sync.newest_message(data.messages)
        moved = sync.mark_after_round(mark.id, newest, overridden=run.overridden)
        done = {e.msg.id for e in index.entries if e.status is EntryStatus.DONE}
        owed = None if run.overridden else [e.msg.id for e in left]
        before = set(sync.load_state(channel.meta_dir).given_up)
        failed = await self._own_failures(outcome, there)
        state = sync.finish_round(channel.meta_dir, data.messages, moved, done, gone, owed, failed)
        given_up = [e for e in left if e.msg.id in set(state.given_up) - before]
        left = [e for e in left if e not in given_up]
        if outcome is not None:
            report.downloaded = len(outcome.done)
            report.failed = len(outcome.failed) - len(gone) - len(given_up)
        report.given_up = len(given_up)

        if given_up:
            one = len(given_up) == 1
            it = "it" if one else "them"
            paths = [e.path.relative_to(data.out_dir).as_posix() for e in given_up]
            shown = ", ".join(paths[:DRY_RUN_PATHS])
            if len(paths) > DRY_RUN_PATHS:
                shown += f" and {len(paths) - DRY_RUN_PATHS} more"
            self.console.print(
                Text(
                    f"Gave up on {plural(len(given_up), 'file')} after {sync.GIVE_UP_AFTER} attempts: "
                    f"{shown}. Download {it} from the channel page if you still want {it}.",
                    style="yellow",
                )
            )
        if gone:
            one = len(gone) == 1
            self.console.print(
                Text(
                    f"{plural(len(gone), 'file')} {'is' if one else 'are'} no longer in the channel "
                    f"({'its message was' if one else 'their messages were'} deleted or lost "
                    f"{'its' if one else 'their'} file): sync no longer looks for "
                    f"{'it' if one else 'them'}.",
                    style="yellow",
                )
            )
        if outcome is not None and outcome.cancelled:
            report.status = SyncStatus.INTERRUPTED
        elif left:
            report.fail(f"{len(left)} of {plural(len(self.wanted), 'file')} not downloaded")
            text = f"{plural(len(left), 'file')} could not be downloaded: the next sync tries again."
            self.console.print(Text(text, style="red"))
        elif report.downloaded:
            report.status = SyncStatus.UPDATED
        if run.overridden and newest > mark.id:
            self.console.print(
                Text(
                    "This run had options of its own, so the mark was not moved: the next sync "
                    "looks at the same messages with the channel's own filter.",
                    style="grey62",
                )
            )
        return report

    async def _gone(self, outcome: DownloadOutcome | None) -> tuple[set[int], set[int]]:
        """Of the files that failed, `(gone, there)`: those Telegram can never give — their
        message no longer exists or has no file — and those whose message Telegram showed
        with its file. The history cache keeps deleted messages, so without asking such a file
        would fail the channel in every round (rule 4 drops what is gone from the history). A
        message that cannot be checked is in neither: it counts as there, and is tried again."""
        if outcome is None or outcome.cancelled or not outcome.failed:
            return set(), set()
        api = await self.app.api()
        gone: set[int] = set()
        there: set[int] = set()
        for message_id in outcome.failed:
            try:
                message = await api.get_message(self.chat.id, message_id)
            except Exception:  # cannot tell now: it is tried again
                continue
            if message is None or message.media is None:
                gone.add(message_id)
            else:
                there.add(message_id)
        return gone, there

    async def _own_failures(self, outcome: DownloadOutcome | None, there: set[int]) -> set[int]:
        """The files whose own download was tried and failed in this round: the attempts of
        rule 6. Not when the round could not really try: an interruption, a run that a limit
        of the drive stopped, a message Telegram could not be asked about (no connection, a
        session error), nor — on the drive, with a TDLib build that cannot stream — a file
        that is not on this computer."""
        if outcome is None or outcome.cancelled or outcome.stopped:
            return set()
        failed = set(outcome.failed) & there
        data = self.data
        if failed and data is not None and data.drive and not await self.app.streams_from_telegram():
            failed &= set(self.app.local_sources(data, self.wanted))
        return failed


# ─── One round ────────────────────────────────────────────────


async def sync_round(
    app: App,
    channels: Sequence[SyncChannel],
    *,
    types: MediaFilter | None = None,
    options: Selection | None = None,
    dry_run: bool = False,
) -> list[SyncReport]:
    """Sync `channels` one after the other with the same client: one block of output each.
    A channel that fails is reported and the round goes on; Ctrl+C ends the round."""
    console = app.console
    reports: list[SyncReport] = []
    for number, channel in enumerate(channels, 1):
        console.rule(Text(f"[{number}/{len(channels)}] {channel.title}", style="bold"))
        flow = SyncFlow(app, channel, types=types, options=options, dry_run=dry_run)
        reports.append(flow.report)
        try:
            await flow.sync()
        except asyncio.CancelledError:
            if not app.interrupts.consume():
                raise
            flow.report.status = SyncStatus.INTERRUPTED
        except Exception as exc:
            app.print_error(exc)
            flow.report.failed_with(exc)
        if flow.report.status is SyncStatus.INTERRUPTED:
            break
    return reports


def result_text(report: SyncReport) -> Text:
    """The last column of the summary: what happened to the channel."""
    status = report.status
    if status is SyncStatus.FAILED:
        return Text(f"failed: {report.brief or report.error}", style="red")
    if status is SyncStatus.INTERRUPTED:
        return Text("interrupted", style="yellow")
    if status is SyncStatus.PLANNED:
        size = f" (~{fmt_size(report.size)})" if report.size else ""
        return Text(f"would download {plural(report.new_files, 'file')}{size}")
    return Text(str(status), style="green")


def summary_table(reports: Sequence[SyncReport], *, title: str = "Sync summary") -> Table:
    """One line per channel: new messages, new files, downloaded, failed, result."""
    table = Table(title=title, title_justify="left", header_style="bold")
    table.add_column("Channel", overflow="fold")
    table.add_column("New messages", justify="right")
    table.add_column("New files", justify="right")
    table.add_column("Downloaded", justify="right")
    table.add_column("Failed", justify="right")
    table.add_column("Result", overflow="fold")
    for report in reports:
        table.add_row(
            Text(report.title),
            str(report.new_messages),
            str(report.new_files),
            str(report.downloaded),
            str(report.failed),
            result_text(report),
        )
    return table


__all__ = [
    "DRY_RUN_PATHS",
    "SyncFlow",
    "SyncReport",
    "SyncStatus",
    "UnattendedAuth",
    "files_text",
    "first_sync_text",
    "mark_text",
    "result_text",
    "retried_text",
    "short_reason",
    "stopped_text",
    "summary_table",
    "sync_round",
    "when",
]
