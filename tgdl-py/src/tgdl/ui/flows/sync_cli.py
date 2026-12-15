"""`tgdl sync`: the unattended command over `tgdl.ui.flows.sync`.

One round over the downloaded channels, or one every `--every` interval until Ctrl+C;
`--list`, `--pause` and `--resume` say which channels take part and work offline.

Nothing here asks a question. A round that finds another tgdl using the data folder does
not start (`EXIT_BUSY`); between the rounds of `--every` the Telegram session is closed, so
the menu can be used while the loop sleeps and a round that finds it open is simply skipped.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from rich.table import Table
from rich.text import Text

from tgdl import sync
from tgdl.app import (
    EXIT_BUSY,
    EXIT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_OK,
    AlreadyRunningError,
    App,
    AppError,
    ChatNotFoundError,
)
from tgdl.app.hooks import begin_round, round_finished
from tgdl.selection import post_number
from tgdl.sync import SyncChannel
from tgdl.ui import plural
from tgdl.ui.flows.sync import (
    SyncReport,
    SyncStatus,
    UnattendedAuth,
    stopped_text,
    summary_table,
    sync_round,
    when,
)

if TYPE_CHECKING:
    from tgdl.indexer.filters import MediaFilter
    from tgdl.selection import Selection


@dataclass(frozen=True, slots=True)
class SyncOptions:
    """The command line of `tgdl sync`."""

    #: CHAT arguments; empty: every candidate that is not paused.
    chats: tuple[str, ...] = ()
    dry_run: bool = False
    #: `--every`, in seconds, from the start of one round to the start of the next.
    every: float | None = None
    #: `--types` and the selection options: they replace the stored ones for this run.
    types: MediaFilter | None = None
    selection: Selection | None = None
    pause: tuple[str, ...] = ()
    resume: tuple[str, ...] = ()
    show_list: bool = False


# ─── Which channels ───────────────────────────────────────────


def named_channel(app: App, name: str, channels: Sequence[SyncChannel]) -> SyncChannel:
    """The sync candidate a CHAT argument names: a numeric id, part of a title, an @username
    or a link. Only downloaded channels can be kept up to date, so the name is looked up
    among them alone, from the disk (`tgdl.app.sources.downloaded_chat_id`), never online."""
    from tgdl.app.sources import downloaded_chat_id
    from tgdl.sources import shown

    hint = "`tgdl sync --list` shows the channels sync keeps up to date."
    try:
        chat_id = downloaded_chat_id(app, name)
    except ChatNotFoundError as exc:
        raise ChatNotFoundError(f"{exc} {hint}") from None
    channel = next((c for c in channels if c.chat_id == chat_id), None)
    if channel is None:
        raise ChatNotFoundError(f"No downloaded channel matches {shown(name.strip())!r}. {hint}")
    if not channel.candidate:
        raise ChatNotFoundError(
            f"Nothing was ever downloaded from {channel.title!r}, so there is nothing to keep up to "
            "date. Download from it first (`tgdl download`, or the menu)."
        )
    return channel


def pick_channels(app: App, names: Sequence[str]) -> tuple[list[SyncChannel], list[SyncChannel]]:
    """`(channels to sync, channels left out)`. Without names: every candidate that is not
    paused and is followed; the others are left out. With names: those channels, paused or
    followed or not."""
    channels = sync.sync_channels(app.settings.export_dir)
    if not names:
        candidates = [c for c in channels if c.candidate]
        taken = [c for c in candidates if not c.paused and c.followed]
        return taken, [c for c in candidates if c not in taken]
    chosen: dict[int, SyncChannel] = {}
    for name in names:
        channel = named_channel(app, name, channels)
        chosen.setdefault(channel.chat_id, channel)
    return list(chosen.values()), []


def exit_code(reports: Sequence[SyncReport]) -> int:
    """0 when every channel is up to date or was updated, 1 when one failed, 130 on Ctrl+C."""
    if any(r.status is SyncStatus.INTERRUPTED for r in reports):
        return EXIT_INTERRUPTED
    return EXIT_ERROR if any(r.status is SyncStatus.FAILED for r in reports) else EXIT_OK


# ─── --list, --pause, --resume ────────────────────────────────


def list_table(channels: Sequence[SyncChannel]) -> Table:
    """The sync candidates: title, destination, the mark as a date, paused or not, filter."""
    table = Table(title="Channels kept up to date by sync", title_justify="left", header_style="bold")
    table.add_column("Id", justify="right", no_wrap=True, style="grey62")
    table.add_column("Channel", overflow="fold")
    table.add_column("Destination", overflow="fold")
    table.add_column("Synced up to", overflow="fold")
    table.add_column("Paused")
    table.add_column("Filter", overflow="fold")
    for channel in channels:
        mark, standing = channel.mark, channel.standing
        assert mark is not None and standing is not None
        up_to = when(mark.date) or f"message {post_number(mark.id)}"
        if channel.state.problem:
            up_to = f"? (cannot read .tgdl/sync.json: {channel.state.problem})"
        elif not mark.stored:
            up_to += " (never synced: the history it was last seen with)"
        if channel.state.retry:
            up_to += f" + {plural(len(channel.state.retry), 'file')} to try again"
        if channel.state.given_up:
            up_to += f"; gave up on {plural(len(channel.state.given_up), 'file')}"
        kinds = " (kinds already downloaded)" if standing.inferred else ""
        paused = Text("paused", style="yellow") if channel.paused else Text("no", style="grey62")
        if not channel.followed:
            paused = Text("paused, not followed" if channel.paused else "not followed", style="yellow")
        table.add_row(
            str(channel.chat_id),
            Text(channel.title),
            Text(channel.destination),
            Text(up_to),
            Text("?") if channel.state.problem else paused,
            Text("?" if channel.state.problem else standing.describe() + kinds),
        )
    return table


def list_notes(channels: Sequence[SyncChannel]) -> list[Text]:
    """What `--list` says under its table, one line per thing to say of a channel."""
    notes: list[Text] = []
    for channel in channels:
        if channel.state.problem:
            continue
        if not channel.followed:
            notes.append(Text(f"{channel.title}: {NOT_FOLLOWED}", style="yellow"))
        if channel.unfinished:
            notes.append(Text(f"{channel.title}: {stopped_text(channel.unfinished)}", style="yellow"))
    return notes


#: What `--list` says of a channel sync does not follow (rule 8 of `tgdl.sync`).
NOT_FOLLOWED = (
    f"not followed — only some of its posts were downloaded ({sync.ONE_OFF_DOWNLOADS}), so "
    "`tgdl sync` leaves it out. `tgdl sync --resume CHAT`, or any download of it that is not one "
    "of those, makes sync keep it up to date."
)


def _start_of(channel: SyncChannel) -> str:
    """A channel that was not followed is followed: write down where sync starts (rule 3 of
    `tgdl.sync`, as its first sync would deduce it) and say it."""
    mark, standing = channel.mark, channel.standing
    if mark is None or standing is None or mark.stored:
        return "."
    sync.adopt(channel.meta_dir, mark, standing)
    newest = when(mark.date) or f"message {post_number(mark.id)}"
    kinds = " (the kinds of files already downloaded)" if standing.inferred else ""
    return (
        f": it takes the files of the messages after {newest}, the newest one tgdl has seen in it, "
        f"with this filter: {standing.describe()}{kinds}."
    )


async def manage(app: App, options: SyncOptions) -> int:
    """`--pause`, `--resume` and `--list`: change and show which channels sync takes."""
    console = app.console
    if options.pause or options.resume:
        app.claim_library()  # never while a round is writing the same sync.json
    channels = sync.sync_channels(app.settings.export_dir)
    for paused, names in ((True, options.pause), (False, options.resume)):
        for name in names:
            channel = named_channel(app, name, channels)
            followed = sync.load_state(channel.meta_dir).followed
            try:
                changed = sync.set_paused(channel.meta_dir, paused)
            except ValueError as exc:  # a state it cannot read is not written over
                raise AppError(str(exc)) from None
            line = Text()
            if paused:
                line.append("Paused: " if changed else "Already paused: ", style="yellow")
                line.append(channel.title, style="bold")
                line.append(" — `tgdl sync` leaves it out until `tgdl sync --resume`.")
            elif not followed:
                line.append("Followed: ", style="green")
                line.append(channel.title, style="bold")
                line.append(" — `tgdl sync` keeps it up to date from now on" + _start_of(channel))
            else:
                line.append("Resumed: " if changed else "Was not paused: ", style="green")
                line.append(channel.title, style="bold")
                line.append(" — `tgdl sync` keeps it up to date.")
            console.print(line)
    if options.show_list:
        candidates = [c for c in sync.sync_channels(app.settings.export_dir) if c.candidate]
        if candidates:
            console.print(list_table(candidates))
            for note in list_notes(candidates):
                console.print(note)
        else:
            console.print("No downloaded channel yet: sync keeps up to date what was downloaded once.")
        for folder, _ in sync.without_history(app.settings.export_dir):
            console.print(Text(sync.without_history_text(folder), style="yellow"))
    return EXIT_OK


# ─── Rounds ───────────────────────────────────────────────────


async def sync_once(app: App, options: SyncOptions, *, now: Callable[[], datetime] = datetime.now) -> int:
    """One round; returns its exit code. Raises `AlreadyRunningError`, before anything is
    printed or touched, when another tgdl is using the data folder."""
    console = app.console
    app.lock_session()
    begin_round(app)  # a hook turned off in an earlier round of `--every` is tried again
    channels, left_out = pick_channels(app, options.chats)
    head = f"Sync {now():%Y-%m-%d %H:%M:%S} — {plural(len(channels), 'channel')}"
    console.print(Text(head + (" — dry run: nothing is downloaded" if options.dry_run else ""), style="bold"))
    paused = [c for c in left_out if c.paused]
    unfollowed = [c for c in left_out if not c.paused]
    if paused:
        names = Text(f"{plural(len(paused), 'paused channel')} left out: ", style="grey62")
        console.print(names.append(", ".join(c.title for c in paused)))
    if unfollowed:
        names = Text(f"{plural(len(unfollowed), 'channel')} not followed left out: ", style="grey62")
        console.print(names.append(", ".join(c.title for c in unfollowed)))
    # Folders sync cannot read: said, and a failure unless they are paused.
    unreadable = [] if options.chats else sync.without_history(app.settings.export_dir)
    for folder, _ in unreadable:
        console.print(Text(sync.without_history_text(folder), style="red"))
    broken = EXIT_ERROR if any(not state.paused for _, state in unreadable) else EXIT_OK
    if not channels:
        if paused and not unfollowed:
            console.print("Every downloaded channel is paused: `tgdl sync --resume CHAT` puts one back.")
        elif unfollowed:
            console.print(
                "Every downloaded channel is paused or not followed (only some of its posts were "
                "downloaded): `tgdl sync --resume CHAT` puts one back."
            )
        else:
            console.print("No downloaded channel to keep up to date: download from a channel once, first.")
        return broken
    await app.api()  # connect once: a session that does not start fails the round, not every channel
    reports = await sync_round(
        app, channels, types=options.types, options=options.selection, dry_run=options.dry_run
    )
    console.print(summary_table(reports, title="Dry run summary" if options.dry_run else "Sync summary"))
    await round_finished(app, reports, dry_run=options.dry_run)  # the hooks: the sync event, and wait
    code = exit_code(reports)
    return broken if code == EXIT_OK else code


def busy_text(busy: AlreadyRunningError) -> Text:
    """The one line of a sync that found tgdl already running."""
    return Text(
        "Not synced: another tgdl is running" + (f" ({busy.who})" if busy.who else "") + ".", style="yellow"
    )


async def sync_command(
    app: App,
    options: SyncOptions,
    *,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = datetime.now,
) -> int:
    """`tgdl sync`. `sleep`, `clock` and `now` are the waiting, the stopwatch and the wall
    clock of `--every` (tests replace them)."""
    console = app.console
    app.interactive = False
    app.use_auth(UnattendedAuth())
    if options.pause or options.resume or options.show_list:
        return await manage(app, options)
    if options.every is None:
        try:
            return await sync_once(app, options, now=now)
        except AlreadyRunningError as busy:
            console.print(busy_text(busy), soft_wrap=True)
            return EXIT_BUSY

    pick_channels(app, options.chats)  # a CHAT that names no downloaded channel ends it at once
    every = sync.format_duration(options.every)
    while True:
        started, code = clock(), EXIT_OK
        try:
            code = await sync_once(app, options, now=now)
        except asyncio.CancelledError:
            if not app.interrupts.consume():
                raise
            code = EXIT_INTERRUPTED
        except AlreadyRunningError as busy:
            console.print(busy_text(busy), soft_wrap=True)
        except Exception as exc:  # a round that fails is reported; the next one may work
            app.print_error(exc)
        if code == EXIT_INTERRUPTED:
            break
        await app.close()  # the Telegram session is free while the loop sleeps
        wait = max(0.0, options.every - (clock() - started))
        following = now() + timedelta(seconds=wait)
        console.print(
            Text(f"Next round at {following:%H:%M:%S} (every {every}). Ctrl+C stops.", style="grey62")
        )
        try:
            await sleep(wait)
        except asyncio.CancelledError:
            if not app.interrupts.consume():
                raise
            break
    console.print("[yellow]Sync stopped.[/yellow]")
    return EXIT_INTERRUPTED


__all__ = [
    "NOT_FOLLOWED",
    "SyncOptions",
    "busy_text",
    "exit_code",
    "list_notes",
    "list_table",
    "manage",
    "named_channel",
    "pick_channels",
    "sync_command",
    "sync_once",
]
