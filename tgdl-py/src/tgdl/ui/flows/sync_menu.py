"""*Update downloaded channels* in the main menu: sync, with a look at what is new first.

The new messages of every candidate are fetched (`SyncFlow.check`), one page shows what is
new per channel, and the user downloads it all, ticks channels off, or goes back. The
download is `SyncFlow.download`, the same step `tgdl sync` runs: each channel keeps its
strategy, folders, destination and filter, and nothing is asked per channel.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING

from rich.console import Group
from rich.table import Table
from rich.text import Text

from tgdl import sync
from tgdl.app import App
from tgdl.app.hooks import FROM_MENU, sync_finished
from tgdl.ui import fmt_size, plural, prompts
from tgdl.ui.flows.sync import (
    SyncFlow,
    SyncReport,
    SyncStatus,
    files_text,
    mark_text,
    retried_text,
    summary_table,
)
from tgdl.ui.prompts import BACK, BACK_LABEL, Choice, PromptBack

if TYPE_CHECKING:
    from rich.console import RenderableType

TRAIL = "Update channels"
#: Channel names listed in a one-line summary before it only counts the rest.
NAMES_SHOWN = 6


def _names(titles: Sequence[str]) -> str:
    shown = ", ".join(titles[:NAMES_SHOWN])
    return shown + (f" and {len(titles) - NAMES_SHOWN} more" if len(titles) > NAMES_SHOWN else "")


def _total(flows: Sequence[SyncFlow]) -> str:
    """`7 files (~1.5 GB) from 2 channels`."""
    files = sum(f.report.new_files for f in flows)
    size = sum(f.report.size for f in flows)
    return (
        plural(files, "file")
        + (f" (~{fmt_size(size)})" if size else "")
        + f" from {plural(len(flows), 'channel')}"
    )


def overview(
    new: Sequence[SyncFlow],
    chosen: set[int],
    quiet: Sequence[SyncReport],
    failed: Sequence[SyncReport],
    paused: Sequence[str],
    unfollowed: Sequence[str] = (),
) -> RenderableType:
    """The page: a line per channel with something new, the others summed up in one line."""
    parts: list[RenderableType] = []
    if new:
        table = Table(title="New in your channels", title_justify="left", header_style="bold")
        table.add_column("", no_wrap=True)
        table.add_column("Channel", overflow="fold")
        table.add_column("New files", justify="right")
        table.add_column("Size", justify="right")
        table.add_column("New messages", overflow="fold")
        table.add_column("Filter", overflow="fold")
        for flow in new:
            report = flow.report
            assert flow.mark is not None
            picked = report.channel.chat_id in chosen
            style = "" if picked else "grey50"
            table.add_row(
                Text("✔" if picked else "–", style="green" if picked else "grey50"),
                Text(report.title + (" *" if report.first else ""), style=style),
                Text(str(report.new_files) + retried_text(report.retried), style=style),
                Text(fmt_size(report.size) if report.size else "?", style=style),
                Text(f"{report.new_messages} {mark_text(flow.mark)}", style=style),
                Text(report.filter, style=style),
            )
        parts.append(table)
        if any(flow.report.first for flow in new):
            parts.append(
                Text(
                    "* first update of a channel downloaded before updates existed: it takes the files of "
                    "the messages after the newest one tgdl had seen in it, of the kinds of files already "
                    "downloaded.",
                    style="grey62",
                )
            )
    else:
        parts.append(Text("Everything is up to date: no channel has a new file to download.", style="green"))
    for report in [*(flow.report for flow in new), *quiet]:
        for notice in report.notices:
            parts.append(Text(f"{report.title}: {notice}", style="yellow"))
    if quiet:
        line = Text(f"{plural(len(quiet), 'channel')} with nothing new: ", style="grey62")
        parts.append(line.append(_names([r.title for r in quiet])))
    for report in failed:
        line = Text("Could not be checked: ", style="red")
        parts.append(line.append(f"{report.title} — {report.error}", style=""))
    if paused:
        line = Text(f"{plural(len(paused), 'paused channel')} left out: ", style="grey62")
        parts.append(line.append(_names(paused)))
    if unfollowed:
        line = Text(f"{plural(len(unfollowed), 'channel')} not followed left out: ", style="grey62")
        parts.append(line.append(_names(unfollowed)))
    return Group(*parts)


async def _choose(app: App, new: Sequence[SyncFlow], body: RenderableType, chosen: set[int]) -> set[int]:
    """Tick channels off (or on again). Esc keeps the choice as it was."""
    app.screen.page(TRAIL, "Channels", body=body)
    choices = [
        Choice(
            f"{flow.report.title} — "
            + files_text(flow.report.new_files, flow.report.size, retried=flow.report.retried),
            value=flow.report.channel.chat_id,
            checked=flow.report.channel.chat_id in chosen,
        )
        for flow in new
    ]
    try:
        picked = await prompts.checkbox("Channels to update:", choices)
    except PromptBack:
        return chosen
    return {int(value) for value in picked}


async def sync_flow(app: App) -> list[SyncReport]:
    """The menu entry. Returns the report of every channel it looked at (empty: none)."""
    console, screen = app.console, app.screen
    candidates = [c for c in sync.sync_channels(app.settings.export_dir) if c.candidate]
    active = [c for c in candidates if not c.paused and c.followed]
    paused = [c.title for c in candidates if c.paused]
    unfollowed = [c.title for c in candidates if not c.paused and not c.followed]
    screen.page(TRAIL)
    if not active:
        text = "No downloaded channel to update yet: download from a channel first."
        if paused:
            text = f"Every downloaded channel is paused ({_names(paused)}): `tgdl sync --resume CHAT`."
        if unfollowed:
            text = (
                f"Every downloaded channel is paused or not followed ({_names(paused + unfollowed)}): "
                "`tgdl sync --resume CHAT`."
            )
        screen.note(Text(text, style="yellow"))
        return []

    # 1. What is new: fetch the new messages of every channel.
    await app.api()
    console.print(f"Looking for new messages in {plural(len(active), 'downloaded channel')}…")
    flows: list[SyncFlow] = []
    for number, channel in enumerate(active, 1):
        console.rule(Text(f"[{number}/{len(active)}] {channel.title}", style="bold"))
        flow = SyncFlow(app, channel, trail=(TRAIL,))
        flows.append(flow)
        try:
            await flow.check()
            if not flow.wanted:
                await flow.download()  # nothing to download: the mark moves on, nothing to ask
        except Exception as exc:
            app.print_error(exc)
            flow.report.failed_with(exc)
    reports = [flow.report for flow in flows]
    new = [flow for flow in flows if flow.report.ok and flow.wanted]
    quiet = [r for r in reports if r.ok and not r.new_files]
    failed = [r for r in reports if not r.ok]

    # 2. The page: download everything, tick channels off, or go back.
    chosen = {flow.report.channel.chat_id for flow in new}
    while True:
        body = overview(new, chosen, quiet, failed, paused, unfollowed)
        screen.page(TRAIL, body=body)
        if not new:
            await prompts.pause()
            return reports
        picked = [flow for flow in new if flow.report.channel.chat_id in chosen]
        choices = [Choice(f"Download {_total(picked)}", value="download")] if picked else []
        choices += [Choice("Choose the channels to update", value="choose"), Choice(BACK_LABEL, value=BACK)]
        answer = await prompts.select("What do you want to do?", choices, default=choices[0].value)
        if answer == BACK:
            return reports
        if answer == "choose":
            chosen = await _choose(app, new, body, chosen)
            continue
        break

    # 3. Download, channel after channel; what happened is told on the page that follows.
    screen.page(TRAIL, "Downloading")
    for number, flow in enumerate(picked, 1):
        console.rule(Text(f"[{number}/{len(picked)}] {flow.report.title}", style="bold"))
        try:
            await flow.download()
        except asyncio.CancelledError:
            if not app.interrupts.consume():
                raise
            flow.report.status = SyncStatus.INTERRUPTED
        except Exception as exc:
            with screen.capture():
                app.print_error(exc)
            flow.report.failed_with(exc)
        if flow.report.status is SyncStatus.INTERRUPTED:
            screen.note("[yellow]Update stopped (downloads were cancelled).[/yellow]")
            break
    screen.note(summary_table([flow.report for flow in picked], title="Update summary"))
    sync_finished(app, [flow.report for flow in picked], started_from=FROM_MENU)  # the hooks
    return reports


__all__ = ["overview", "sync_flow"]
