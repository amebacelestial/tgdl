"""`tgdl status` and the menu's *Library status*: what is downloaded, read from the disk.

The figures come from `tgdl.library`, which reads only what tgdl stored. Nothing here
connects, takes the session lock or changes a file, so it runs beside another tgdl.

Every title, folder and file name is text from somebody else: it goes into the tables as
`Text` on one line (`tgdl.safetext.one_line`; the console drops control and direction
characters), and into `--json` as data.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from rich import box
from rich.console import Console, Group, RenderableType
from rich.table import Table
from rich.text import Text

from tgdl import library as lib
from tgdl import sync
from tgdl.app import EXIT_OK, App, AppError, ChatNotFoundError
from tgdl.library import ChannelDetails, ChannelStatus, DiskCheck, Library, SyncMode, VolumeUsage
from tgdl.log import SafeConsole
from tgdl.safetext import one_line, without_lone_surrogates
from tgdl.selection import post_number
from tgdl.sources import shown
from tgdl.ui import fmt_size, plural, prompts
from tgdl.ui.prompts import BACK, BACK_LABEL, Choice, PromptBack, PromptCancelled

TRAIL = "Library"
#: Characters of a title shown in a table or a menu entry.
TITLE_LENGTH = 100
#: Names listed in a one-line summary before it only counts the rest.
NAMES_SHOWN = 6

SYNC_TEXT: dict[SyncMode, tuple[str, str]] = {
    SyncMode.ACTIVE: ("on", "green"),
    SyncMode.PAUSED: ("paused", "yellow"),
    SyncMode.NOT_FOLLOWED: ("not followed", "yellow"),
    SyncMode.NEVER: ("never synced", ""),
    SyncMode.NOTHING: ("–", "grey50"),
    SyncMode.NO_HISTORY: ("no history", "yellow"),
    SyncMode.UNREADABLE: ("unreadable", "red"),
}


@dataclass(frozen=True, slots=True)
class StatusOptions:
    """The command line of `tgdl status`."""

    chat: str | None = None
    details: bool = False
    sort: str = "activity"
    json: bool = False


# ─── Small texts ──────────────────────────────────────────────


def _line(text: str, limit: int = TITLE_LENGTH) -> str:
    """`text` (a title, a path: somebody else's) as one printable line, cut at `limit`
    characters (`safetext.one_line`; the console takes out what is left of control codes)."""
    line = one_line(text)
    return line if len(line) <= limit else line[: limit - 1] + "…"


def when(moment: datetime | None, *, time: bool = False) -> str:
    """A time in local time: `2026-12-14` (`2026-12-14 21:03` with `time`); "unknown"."""
    if moment is None:
        return "unknown"
    return moment.astimezone().strftime("%Y-%m-%d %H:%M" if time else "%Y-%m-%d")


def day(date: int) -> str:
    return datetime.fromtimestamp(date).strftime("%Y-%m-%d") if date else "unknown"


def name_text(channel: ChannelStatus, limit: int = TITLE_LENGTH) -> Text:
    """`Title @username`, safe to show."""
    text = Text(_line(channel.name, limit))
    if channel.usernames:
        text.append(f" @{_line(channel.usernames[0], 40)}", style="grey62")
    return text


def destination_text(channel: ChannelStatus) -> Text:
    if channel.on_drive:
        return Text("Drive › " + _line(channel.drive_folder or "?", TITLE_LENGTH))
    return Text("disk")


def size_text(size: int, unknown: int) -> str:
    """The size, with a `+` when some files have no recorded size (they count as 0)."""
    return fmt_size(size) + ("+" if unknown else "")


def _names(channels: Sequence[ChannelStatus]) -> str:
    names = [_line(c.name, 60) for c in channels[:NAMES_SHOWN]]
    more = len(channels) - NAMES_SHOWN
    return ", ".join(names) + (f" and {more} more" if more > 0 else "")


# ─── The overview ─────────────────────────────────────────────


def channels_table(channels: Sequence[ChannelStatus]) -> Table:
    """One row per channel: name, destination, files, size, failed, last activity, sync. It
    fits 80 columns (the width of redirected output); narrower, the texts wrap at their spaces
    instead of being cut or left out."""
    table = Table(
        box=box.SIMPLE_HEAD,
        header_style="bold",
        pad_edge=False,
        show_edge=False,
        collapse_padding=True,
        expand=False,
    )
    table.add_column("Channel", overflow="fold", min_width=10)
    table.add_column("Destination", overflow="fold")
    table.add_column("Files", justify="right", no_wrap=True)
    table.add_column("Size", justify="right", no_wrap=True)
    table.add_column("Failed", justify="right")
    table.add_column("Last activity", overflow="fold")
    table.add_column("Sync", overflow="fold")
    for channel in channels:
        sync_text, sync_style = SYNC_TEXT[channel.sync]
        sync_cell = Text(sync_text, style=sync_style)
        if channel.retry:
            sync_cell.append(f" +{len(channel.retry)} retry", style="yellow")
        if channel.given_up:
            sync_cell.append(f" {len(channel.given_up)} given up", style="yellow")
        failed = channel.failed
        table.add_row(
            name_text(channel),
            destination_text(channel),
            str(channel.downloaded),
            size_text(channel.downloaded_bytes, channel.unknown_sizes),
            Text(str(failed), style="yellow") if failed else Text("–", style="grey50"),
            when(channel.last_activity),
            sync_cell,
        )
    return table


def totals_text(library: Library) -> Text:
    local = sum(c.local_bytes for c in library.channels)
    drive = sum(c.drive_bytes for c in library.channels)
    text = Text.assemble(
        (plural(len(library.channels), "channel"), "bold"),
        " · ",
        plural(library.files, "file"),
        " · ",
        (fmt_size(library.bytes), "bold"),
    )
    if local and drive:
        text.append(f" ({fmt_size(local)} on this computer, {fmt_size(drive)} on Google Drive)")
    elif drive:
        text.append(" (on Google Drive)")
    if library.failed:
        text.append(f" · {library.failed} failed", style="yellow")
    return text


def volumes_table(library: Library, volumes: Sequence[VolumeUsage]) -> Table:
    """Per disk volume: the downloads recorded there, tgdl's metadata and the free space;
    then Google Drive, whose free space needs the network (`tgdl drive status`)."""
    table = Table.grid(padding=(0, 2))
    table.add_column(no_wrap=True, style="grey62")
    table.add_column(overflow="fold")
    for volume in volumes:
        line = Text(f"{fmt_size(volume.bytes)} downloaded ({plural(volume.files, 'file')})")
        line.append(f" + {fmt_size(volume.meta_bytes)} of tgdl metadata")
        if volume.free is not None:
            line.append(f" · {fmt_size(volume.free)} free", style="bold")
        else:
            line.append(f" · free space unknown ({volume.problem})", style="yellow")
        line.append("\n" + _line(str(volume.folder), 300), style="grey62")
        table.add_row("This computer", line)
    drive = library.on_drive
    if drive:
        files = sum(c.drive_files for c in drive)
        size = sum(c.drive_bytes for c in drive)
        line = Text(f"{fmt_size(size)} ({plural(files, 'file')} of {plural(len(drive), 'channel')})")
        line.append(" · free space: `tgdl drive status`", style="grey62")
        table.add_row("Google Drive", line)
    return table


def disks_table(channels: Sequence[ChannelStatus], disks: Mapping[int, DiskCheck | None]) -> Table | Text:
    """`--details`: every channel's files on this computer against its manifest."""
    checked = [(c, disks[c.chat_id]) for c in channels if disks.get(c.chat_id) is not None]
    if not checked:
        return Text("No channel has files on this computer.", style="grey62")
    table = Table(
        title="Files on this computer, checked against the manifests",
        title_justify="left",
        box=box.SIMPLE_HEAD,
        header_style="bold",
        pad_edge=False,
        show_edge=False,
        collapse_padding=True,
    )
    table.add_column("Channel", overflow="fold", min_width=10)
    table.add_column("Recorded", justify="right", no_wrap=True)
    table.add_column("Missing", justify="right", no_wrap=True)
    table.add_column("Other size", justify="right")
    table.add_column(".part", justify="right")
    table.add_column("On disk", justify="right", overflow="fold")
    for channel, check in checked:
        assert check is not None

        def count(value: int) -> Text:
            return Text(str(value), style="yellow") if value else Text("–", style="grey50")

        part = f"{check.part_files} ({fmt_size(check.part_bytes)})" if check.part_files else "–"
        on_disk = f"{fmt_size(check.bytes_on_disk)} in {plural(check.files_on_disk, 'file')}"
        if check.problem:
            on_disk += f" (not all readable: {check.problem})"
        table.add_row(
            name_text(channel, 60),
            str(check.checked),
            count(check.missing),
            count(check.other_size),
            Text(part, style="yellow" if check.part_files else "grey50"),
            Text(on_disk, style="yellow" if check.problem else ""),
        )
    return table


def problems_view(library: Library) -> list[RenderableType]:
    parts: list[RenderableType] = []
    if library.problems:
        parts.append(Text("Folders that are not readable channels", style="bold yellow"))
        table = Table.grid(padding=(0, 2))
        table.add_column(overflow="fold", max_width=30, style="bold")
        table.add_column(overflow="fold")
        for problem in library.problems:
            table.add_row(Text(_line(problem.folder.name or str(problem.folder), 80)), Text(problem.text))
        parts.append(table)
    if library.hidden:
        parts.append(
            Text(
                f"{plural(library.hidden, 'hidden folder')} of the export folder not looked at.",
                style="grey62",
            )
        )
    return parts


def overview(
    library: Library,
    channels: Sequence[ChannelStatus],
    volumes: Sequence[VolumeUsage],
    disks: Mapping[int, DiskCheck | None] | None = None,
) -> RenderableType:
    """The page of `tgdl status`: the channels with something downloaded (in the order
    given), the others in one line, the totals, the disks, and the folders that are not
    readable channels."""
    if not library.exists:
        return Text.assemble(
            "Nothing downloaded yet: the export folder ",
            (_line(str(library.export_dir), 200), "bold"),
            " does not exist.",
        )
    shown_rows = [c for c in channels if c.downloaded or c.failed]
    idle = [c for c in channels if not (c.downloaded or c.failed)]
    parts: list[RenderableType] = []
    if shown_rows:
        parts.append(channels_table(shown_rows))
    elif not library.problems:
        parts.append(Text("Nothing downloaded yet.", style="grey62"))
    if idle:
        line = Text(f"Looked at, nothing downloaded ({len(idle)}): ", style="grey62")
        parts.append(line.append(_names(idle), style=""))
    if library.channels:
        parts.append(totals_text(library))
    notes = []
    if any(c.unknown_sizes for c in library.channels):
        notes.append("+ some files have no recorded size: the real size is larger.")
    if shown_rows:
        notes.append(
            "Last activity: when tgdl last fetched the channel's history, recorded a download or changed "
            "its sync state. `tgdl status CHAT` shows one channel in depth."
        )
    parts.extend(Text(note, style="grey62") for note in notes)
    if library.channels or volumes:
        parts.extend([Text(), Text("Disk usage", style="bold"), volumes_table(library, volumes)])
    if disks is not None:
        parts.extend([Text(), disks_table(channels, disks)])
    problems = problems_view(library)
    if problems:
        parts.extend([Text(), *problems])
    return Group(*parts)


# ─── One channel ──────────────────────────────────────────────


def _strategy_label(strategy: str) -> str:
    try:
        from tgdl.indexer.strategies import all_strategies

        labels = {s.id: s.label for s in all_strategies()}
    except Exception:  # the label is a nicety; the id says it all
        labels = {}
    return f"{labels[strategy]} ({strategy})" if strategy in labels else strategy


def _files_text(channel: ChannelStatus) -> Text:
    text = Text(f"{plural(channel.downloaded, 'file')} downloaded, ")
    text.append(size_text(channel.downloaded_bytes, channel.unknown_sizes), style="bold")
    if channel.local_files and channel.drive_files:
        text.append(
            f" — on this computer {channel.local_files} ({fmt_size(channel.local_bytes)}), on Google Drive "
            f"{channel.drive_files} ({fmt_size(channel.drive_bytes)})"
        )
    if channel.unknown_sizes:
        text.append(f"; {plural(channel.unknown_sizes, 'file')} without a recorded size", style="grey62")
    return text


def _failed_text(channel: ChannelStatus) -> Text:
    parts = []
    if channel.retry:
        parts.append(
            f"{len(channel.retry)} failed to download (the next download or `tgdl sync` tries again)"
        )
    if channel.given_up:
        parts.append(
            f"{len(channel.given_up)} given up on by `tgdl sync` after failing in {sync.GIVE_UP_AFTER} "
            "rounds (download them from the channel page if you still want them)"
        )
    if channel.partial_ids:
        parts.append(
            f"{len(channel.partial_ids)} partial (`tgdl verify {channel.chat_id} --fix` downloads them again)"
        )
    return Text("; ".join(parts), style="yellow")


def _history_text(details: ChannelDetails) -> Text:
    channel, history = details.status, details.history
    if history is None:
        return Text(details.history_problem, style="yellow")
    saved = when(channel.history_saved_at, time=True)
    text = Text(
        f"saved {saved}: {plural(history.messages, 'message')}, {plural(history.files, 'file')}; "
        f"{history.downloaded} downloaded, {history.not_downloaded} not downloaded "
        f"({fmt_size(history.not_downloaded_bytes)})."
    )
    if history.filter is not None and history.not_downloaded:
        kinds = history.filter.describe() + (
            " — deduced from the files downloaded" if history.filter.inferred else ""
        )
        text.append(
            f"\nOf the kinds this channel downloads ({kinds}): {history.wanted} not downloaded "
            f"({fmt_size(history.wanted_bytes)})"
        )
        # A paused channel, or one sync does not follow, is synced only when it is named.
        who = (
            "the next `tgdl sync`"
            if channel.sync in (SyncMode.ACTIVE, SyncMode.NEVER)
            else f"`tgdl sync {channel.chat_id}`"
        )
        given_up = (
            f"; {history.given_up} of them failed in {sync.GIVE_UP_AFTER} rounds and were given up on"
            if history.given_up
            else ""
        )
        if not history.wanted:
            text.append(".")
        elif history.for_sync == history.wanted:
            text.append(f" — {who} takes them (newer than the last download, or failed).")
        elif not history.for_sync:
            text.append(
                f" — older than the last download: left out, `tgdl sync` does not take them{given_up}."
            )
        else:
            text.append(
                f" — {who} takes {history.for_sync} of them "
                f"({fmt_size(history.for_sync_bytes)}: newer than the last download, or failed); the others "
                f"were left out{given_up}."
            )
        if history.names_ignored:
            text.append(" The filter's name patterns are not applied here.", style="grey62")
    elif channel.sync is SyncMode.UNREADABLE and history.not_downloaded:
        text.append(" Its sync state cannot be read, so what sync would take is not known.")
    elif history.filter is None and history.not_downloaded:
        text.append(" Nothing was downloaded from it, so no kind of file is chosen yet.")
    if history.not_in_history:
        text.append(
            f" {history.not_in_history} downloaded files are no longer in the history.", style="grey62"
        )
    text.append(
        f"\nPosts after {saved} are not counted: `tgdl sync --dry-run` asks Telegram what is new.",
        style="grey62",
    )
    return text


def _sync_text(details: ChannelDetails) -> Text:
    channel = details.status
    texts = {
        SyncMode.ACTIVE: "kept up to date by `tgdl sync`",
        SyncMode.PAUSED: f"paused: `tgdl sync` leaves it out (`tgdl sync --resume {channel.chat_id}`)",
        SyncMode.NOT_FOLLOWED: (
            f"not followed: only some of its posts were downloaded ({sync.ONE_OFF_DOWNLOADS}), so "
            "`tgdl sync` leaves it out; "
            f"`tgdl sync --resume {channel.chat_id}`, or an ordinary download from it, follows it"
        ),
        SyncMode.NEVER: "never synced: the next `tgdl sync` starts after the newest post tgdl has seen in it",
        SyncMode.NOTHING: "nothing downloaded: `tgdl sync` has nothing to keep up to date",
        SyncMode.NO_HISTORY: (
            "no history cache: `tgdl sync` cannot read it (and says so) until the channel is opened once"
        ),
        SyncMode.UNREADABLE: sync.unreadable_text(channel.meta_dir, details.sync_problem or "unknown"),
    }
    text = Text(texts[channel.sync])
    if channel.sync is SyncMode.PAUSED and not channel.followed:
        text.append(" (and not followed: only some of its posts were downloaded)")
    if channel.mark is not None:
        text.append(f"; synced up to post {post_number(channel.mark)}")
        if channel.mark_date:
            text.append(f" ({datetime.fromtimestamp(channel.mark_date):%Y-%m-%d %H:%M})")
    standing = channel.standing or (details.history.filter if details.history is not None else None)
    if standing is not None:
        text.append("; filter: ")
        text.append(standing.describe())
        if standing.inferred:
            text.append(" (deduced from the files downloaded)", style="grey62")
    if channel.unfinished:
        from tgdl.ui.flows.sync import stopped_text

        text.append("\n" + stopped_text(channel.unfinished), style="yellow")
    return text


def _disk_text(details: ChannelDetails) -> Text:
    check, channel = details.disk, details.status
    if check is None:
        return Text("nothing of it is on this computer.", style="grey62")
    text = Text(f"{plural(check.checked, 'recorded file')}: {check.ok} in place")
    if check.missing:
        text.append(f", {check.missing} missing", style="yellow")
    if check.other_size:
        text.append(f", {check.other_size} of another size", style="yellow")
    text.append(f". The folder holds {plural(check.files_on_disk, 'file')}, {fmt_size(check.bytes_on_disk)}")
    if check.part_files:
        text.append(
            f", {plural(check.part_files, 'unfinished .part file')} ({fmt_size(check.part_bytes)}) that the "
            "next download continues",
            style="yellow",
        )
    text.append(".")
    if check.examples:
        text.append("\n" + "\n".join(f"  {_line(path, 160)}" for path in check.examples), style="grey62")
    if check.problems:
        text.append(
            f"\n`tgdl verify {channel.chat_id} --fix` downloads the files of another size again; missing "
            "files are pending for the next download."
        )
    if check.problem:
        text.append(f"\nSome of the folder could not be read: {check.problem}.", style="yellow")
    return text


def details_view(details: ChannelDetails) -> RenderableType:
    """Everything stored about one channel (`tgdl status CHAT`)."""
    channel = details.status
    grid = Table.grid(padding=(0, 2))
    grid.add_column(style="grey62", no_wrap=True)
    grid.add_column(overflow="fold")
    grid.add_row("Folder", Text(_line(str(channel.folder), 300)))
    if channel.on_drive:
        destination = Text("Google Drive › " + _line(channel.drive_folder or "?", 300))
    else:
        destination = Text("this computer")
        if channel.drive_folder:
            destination.append(
                f" (Google Drive folder chosen for later: {_line(channel.drive_folder, 300)})", style="grey62"
            )
    grid.add_row("Destination", destination)
    organization = Text(
        _strategy_label(channel.strategy) if channel.strategy else "none yet (nothing downloaded)"
    )
    if details.arranged:
        organization.append(f" · folders arranged by hand ({plural(details.arranged, 'change')})")
    if details.arranged_elsewhere:
        organization.append(f" · also arranged under {', '.join(details.arranged_elsewhere)}", style="grey62")
    grid.add_row("Organization", organization)
    grid.add_row("Files", _files_text(channel))
    if channel.failed:
        grid.add_row("Failed", _failed_text(channel))
    history = details.history
    if history is not None and history.by_type:
        types = " · ".join(f"{t.type} {t.files} ({fmt_size(t.bytes)})" for t in history.by_type)
        grid.add_row("By type", Text(types))
    if history is not None and history.first_date:
        grid.add_row(
            "Dates",
            Text(f"{day(history.first_date)} – {day(history.last_date)} (posts of the downloaded files)"),
        )
    grid.add_row("History", _history_text(details))
    grid.add_row("Sync", _sync_text(details))
    grid.add_row("Exports", Text(", ".join(details.exports) or "none (`tgdl export`)"))
    grid.add_row("This computer", _disk_text(details))
    if channel.drive_files:
        grid.add_row(
            "Google Drive",
            Text(
                f"{plural(channel.drive_files, 'file')} recorded; `tgdl verify {channel.chat_id}` compares "
                "them with the drive (size and MD5)."
            ),
        )
    activity = Text(when(channel.last_activity, time=True))
    activity.append(
        f" (history {when(channel.history_saved_at, time=True)}"
        f" · manifest {when(channel.manifest_updated_at, time=True)}"
        f" · sync state {when(channel.sync_updated_at, time=True)})",
        style="grey62",
    )
    grid.add_row("Last activity", activity)
    title = name_text(channel, 300)
    title.stylize("bold")
    return Group(title, grid)


# ─── Output ───────────────────────────────────────────────────


@contextlib.contextmanager
def logs_to_stderr() -> Iterator[None]:
    """While a JSON document is made, log records on the console go to stderr, so that
    stdout holds the document alone."""
    from rich.logging import RichHandler

    handlers = [h for h in logging.getLogger().handlers if isinstance(h, RichHandler)]
    saved = [h.console for h in handlers]
    for handler in handlers:
        handler.console = SafeConsole(stderr=True)
    try:
        yield
    finally:
        for handler, console in zip(handlers, saved, strict=True):
            handler.console = console


def print_json(console: Console, document: Mapping[str, Any]) -> None:
    """The document alone on the console: ASCII (every other character escaped), so that no
    console encoding can change it, and half a surrogate pair (a name on the disk can hold one)
    as U+FFFD, which every JSON parser takes (`safetext.without_lone_surrogates`)."""
    console.out(json.dumps(without_lone_surrogates(document), ensure_ascii=True, indent=2), highlight=False)


def find_channel(app: App, text: str, library: Library) -> ChannelStatus:
    """The downloaded channel CHAT names, found offline as `tgdl sync CHAT` finds it
    (`tgdl.app.sources.downloaded_chat_id`)."""
    from tgdl.app.sources import downloaded_chat_id

    hint = "`tgdl status` lists the downloaded channels."
    try:
        chat_id = downloaded_chat_id(app, text)
    except ChatNotFoundError as exc:
        raise ChatNotFoundError(f"{exc} {hint}") from None
    channel = library.find(chat_id)
    if channel is not None:
        return channel
    damaged = next((p for p in library.problems if p.folder.name == str(chat_id)), None)
    if damaged is not None:
        raise AppError(f"The folder of channel {chat_id} {damaged.text}")
    raise ChatNotFoundError(f"No downloaded channel matches {shown(text.strip())!r}. {hint}")


async def status_command(app: App, options: StatusOptions) -> int:
    """`tgdl status [CHAT]`. With `--json` stdout holds the document or nothing: an error
    goes to stderr, as the warnings do."""
    if not options.json:
        return await _status(app, options)
    console = app.console
    try:
        return await _status(app, options)
    except Exception as exc:
        app.console = SafeConsole(stderr=True)
        try:
            return app.print_error(exc)
        finally:
            app.console = console


def _export_folder(app: App) -> Path:
    """The export folder of the session's settings. Status uses no credential: when the
    settings cannot be loaded (the menu's session reads the credentials, `tgdl status` does
    not), they are loaded without them, so that a malformed one neither stops the page nor is
    quoted; what else is wrong is reported."""
    from tgdl.config import ConfigError, load_settings

    try:
        try:
            return app.settings.export_dir
        except ConfigError:
            hooks = app.hooks_enabled
            settings = load_settings(app.root, require_credentials=False, read_credentials=False, hooks=hooks)
            return settings.export_dir
    except ConfigError as exc:
        raise AppError(f"Configuration problem: {exc} `tgdl doctor` says what to fix.") from exc


async def _status(app: App, options: StatusOptions) -> int:
    console = app.console
    export_dir = _export_folder(app)
    with logs_to_stderr() if options.json else contextlib.nullcontext():
        library = lib.read_library(export_dir)
        if options.chat is not None:
            details = lib.channel_details(find_channel(app, options.chat, library))
            if options.json:
                print_json(console, lib.details_json(details))
            else:
                console.print(details_view(details))
            return EXIT_OK
        channels = lib.sort_channels(library.channels, options.sort)
        volumes = lib.volume_usage(library)
        disks = {c.chat_id: lib.disk_check(c) for c in channels} if options.details else None
        if options.json:
            print_json(console, lib.library_json(library, channels, volumes, disks))
        else:
            console.print(overview(library, channels, volumes, disks))
    return EXIT_OK


# ─── The menu ─────────────────────────────────────────────────


def _choice_title(channel: ChannelStatus) -> str:
    what = f"{plural(channel.downloaded, 'file')}, {fmt_size(channel.downloaded_bytes)}"
    if channel.failed:
        what += f", {channel.failed} failed"
    return f"{_line(channel.name, 70)} — {what}"


async def channel_page(app: App, channel: ChannelStatus) -> None:
    """One channel in depth; from here its channel page (`ChannelFlow`). Back: the list."""
    from tgdl.ui.flows.channel import ChannelFlow

    current: ChannelStatus | None = channel
    while current is not None:
        details = lib.channel_details(current)
        app.screen.page(TRAIL, _line(current.name, 60), body=details_view(details))
        try:
            answer = await prompts.select(
                "What do you want to do?",
                [
                    Choice("Open the channel page (download, tree, verify, export…)", value="open"),
                    Choice(BACK_LABEL, value=BACK),
                ],
                default="open",
            )
        except PromptBack:
            return
        if answer == BACK:
            return
        try:
            await ChannelFlow(app, current.chat, trail=(TRAIL,)).run()
        except PromptBack:
            pass  # out of the channel's first question: back to this page
        except PromptCancelled:
            raise  # Ctrl+C: the main menu
        except Exception as exc:
            with app.screen.capture():
                app.print_error(exc)
        current, _ = lib.read_channel(current.folder)  # it may have changed; gone: back to the list


async def status_flow(app: App) -> None:
    """The menu entry: the overview, and a channel to open from it."""
    while True:
        library = lib.read_library(_export_folder(app))
        channels = lib.sort_channels(library.channels)
        app.screen.page(TRAIL, body=overview(library, channels, lib.volume_usage(library)))
        if not channels:
            await prompts.pause()
            return
        choices = [
            Choice(BACK_LABEL, value=BACK),
            *(Choice(_choice_title(c), value=c.chat_id) for c in channels),
        ]
        try:
            picked = await prompts.select("Open a channel:", choices, default=BACK, search=True)
        except PromptBack:
            return
        if picked == BACK:
            return
        found = library.find(int(picked))
        if found is not None:
            await channel_page(app, found)


__all__ = [
    "StatusOptions",
    "channel_page",
    "channels_table",
    "details_view",
    "find_channel",
    "logs_to_stderr",
    "overview",
    "print_json",
    "status_command",
    "status_flow",
]
