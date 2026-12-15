"""Constants and pure rendering helpers of the flows (several are also used by the CLI)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from typing import TYPE_CHECKING, Any

from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from tgdl.app import ChannelData, DownloadOutcome
from tgdl.models import Entry, EntryStatus, StrategyResult
from tgdl.selection import post_number
from tgdl.ui import fmt_duration, fmt_size, plural
from tgdl.ui.tree import toc_size

if TYPE_CHECKING:
    from rich.console import RenderableType

    from tgdl.ops.reorganize_remote import RemoteMove, RemoteMoveReport
    from tgdl.ops.space import SpaceReport
    from tgdl.selection import Selection

BANNER = """[bold cyan]╔══════════════════════════════════════════════╗
║   tgdl — Telegram channel downloader  v3     ║
║   TDLib · smart indexing · resumable         ║
╚══════════════════════════════════════════════╝[/bold cyan]"""

EXPORT_FORMATS: tuple[tuple[str, str], ...] = (
    ("md", "INDEX.md — readable tree with status"),
    ("json", "index.json — machine-readable index"),
    ("csv", "index.csv — spreadsheet"),
    ("html", "CHANNEL.html — the posts as web pages, to read offline"),
)

#: Folders listed on the channel page when the terminal is too small to say otherwise.
MIN_OUTLINE_ROWS = 6


def kept_up_to_date_text(formats: Sequence[str]) -> Text:
    """After an export: which exports tgdl updates by itself from now on."""
    from tgdl.app.exports import LABELS

    names = ", ".join(LABELS[f] for f in formats if f in LABELS)
    return Text(
        f"tgdl updates {names} by itself after it downloads or moves files of this channel "
        '("refresh_exports": false in config.json turns that off).',
        style="grey62",
    )


# ─── Rendering helpers (also used by the CLI) ─────────────────


def _fmt_stat(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, list | tuple | set | frozenset):
        return ", ".join(str(v) for v in value) or "-"
    if isinstance(value, dict):
        return ", ".join(f"{k}={v}" for k, v in value.items()) or "-"
    return str(value)


def _coverage(result: StrategyResult) -> str:
    cov = result.stats.get("coverage")
    return f"{cov:.0%}" if isinstance(cov, int | float) else "-"


def strategy_table(
    candidates: Sequence[StrategyResult], *, selected: str | None = None, recorded: str = ""
) -> Table:
    """Ranked strategies: rank, label, score, sections, coverage, notes."""
    table = Table(title="Indexing strategies", title_justify="left", header_style="bold", expand=False)
    table.add_column("#", justify="right", style="grey62")
    table.add_column("Strategy")
    table.add_column("Score", justify="right")
    table.add_column("Sections", justify="right")
    table.add_column("Coverage", justify="right")
    table.add_column("Notes", overflow="fold", max_width=60)
    for rank, result in enumerate(candidates, 1):
        name = Text(result.label, style="bold" if result.strategy == selected else "")
        name.append(f"\n{result.strategy}", style="dim")
        if result.toc is not None:
            name.append("  [toc]", style="cyan")
        if recorded and result.strategy == recorded:
            name.append("  (current files)", style="yellow")
        marker = "▶ " if result.strategy == selected else ""
        notes = "; ".join(result.notes[:3]) + (" …" if len(result.notes) > 3 else "")
        table.add_row(
            f"{marker}{rank}",
            name,
            f"{result.score:.2f}",
            str(result.stats.get("sections", "-")),
            _coverage(result),
            Text(notes),
        )
    return table


def strategy_details(result: StrategyResult) -> Panel:
    """Every stat (arbitrary keys, e.g. edges_reply / edges_link), notes and the TOC summary."""
    table = Table.grid(padding=(0, 2))
    table.add_column(style="grey62", no_wrap=True)
    table.add_column(overflow="fold")
    table.add_row("id", result.strategy)
    table.add_row("layout", str(result.layout))
    table.add_row("score", f"{result.score:.4f}")
    table.add_row("classified media", str(len(result.contexts)))
    if result.excluded_ids:
        table.add_row("excluded messages", str(len(result.excluded_ids)))
    for key, value in result.stats.items():
        table.add_row(str(key), Text(_fmt_stat(value)))
    if result.toc is not None:
        table.add_row("table of contents", plural(toc_size(result.toc), "section"))
    for i, note in enumerate(result.notes):
        table.add_row("notes" if i == 0 else "", Text(note))
    return Panel(table, title=f"[bold]{result.label}[/bold]", title_align="left", expand=False)


def _strategy_choice_title(rank: int, result: StrategyResult, recorded: str) -> str:
    sections = result.stats.get("sections", "-")
    title = (
        f"{rank:>2}. {result.label:<30} score {result.score:.2f} · sections {sections}"
        f" · coverage {_coverage(result)}"
    )
    if result.toc is not None:
        title += " · toc"
    if recorded and result.strategy == recorded:
        title += "  (current files)"
    return title


def _pending(entries: Sequence[Entry]) -> list[Entry]:
    return [e for e in entries if e.status is not EntryStatus.DONE]


def _size_of(entries: Sequence[Entry]) -> int:
    return sum(e.size for e in entries)


def selection_text(selection: Selection, matching: int, pending: int, downloaded: int) -> Text:
    """What the selection is and how much of what is pending it takes: `matching` of the
    `pending` files; `downloaded` files it matches are already there."""
    text = Text("Selection: ")
    text.append(selection.describe(), style="bold")
    if matching:
        files = "file" if pending == 1 else "files"
        text.append(f" — {matching} of {pending} pending {files} {'matches' if matching == 1 else 'match'}")
    elif downloaded:
        verb = "is" if downloaded == 1 else "are"
        text.append(
            f" — nothing to download: the {plural(downloaded, 'file')} it matches {verb} already downloaded",
            style="yellow",
        )
    else:
        text.append(f" — no file matches it (0 of {pending} pending)", style="yellow")
    return text


def repeats_text(repeats: Sequence[tuple[int, int]]) -> Text:
    """One line about messages a selection names whose file is listed under an earlier
    message, given as `(named, earlier)` message ids: the earlier one is what is selected."""

    def label(message_id: int) -> str:
        number = post_number(message_id)
        return str(number) if number != message_id else f"id:{message_id}"

    if len(repeats) == 1:
        named, earlier = repeats[0]
        return Text(
            f"Message {label(named)} repeats the file of message {label(earlier)}, so that file is selected."
        )
    pairs = [f"{label(named)} (the file of {label(earlier)})" for named, earlier in repeats]
    if len(pairs) > 6:
        pairs = [*pairs[:6], f"… {len(pairs) - 6} more"]
    head = f"{len(repeats)} messages repeat files posted earlier, so those files are selected"
    return Text(f"{head}: {', '.join(pairs)}.")


def space_text(report: SpaceReport) -> Text:
    """The free space where a download lands, for the line of its summary."""
    text = Text()
    for i, need in enumerate(report.needs):
        if i:
            text.append(" · ")
        if need.problem:
            where = "" if len(report.needs) == 1 else f" in {need.where}"
            text.append(f"could not be checked{where} ({need.problem})", style="yellow")
        elif need.free is None:
            text.append(f"no limit reported by {need.where}")
        else:
            text.append(fmt_size(need.free), style="red" if need.missing else "")
            if need.remote:
                text.append(f" on {need.where}")
            elif need.temporary:
                text.append(f" in {need.where}", style="grey62")
                text.append(f" (TDLib keeps up to {fmt_size(need.needed)} there while downloading)", "grey62")
            elif len(report.needs) > 1:
                text.append(" at the destination")
    if report.unknown_sizes:
        text.append(f" · {plural(report.unknown_sizes, 'file')} of unknown size not counted", style="grey62")
    return text


def space_warning(report: SpaceReport) -> str:
    """Why a download does not fit, one sentence per place that lacks room ("" when it
    fits). Plain text with paths in it: print it as `Text`, or escaped."""
    sentences: list[str] = []
    for need in report.short:
        if need.remote:
            place = f"on {need.where}"
        elif need.temporary:
            place = f"in {need.where}, where TDLib keeps the files while they are downloaded"
        else:
            place = f"in {need.where}"
        sentences.append(
            f"Not enough free space {place}: {fmt_size(need.needed)} needed, "
            f"{fmt_size(need.free or 0)} free, {fmt_size(need.missing)} missing."
        )
    if sentences and report.unknown_sizes:
        verb = "is" if report.unknown_sizes == 1 else "are"
        sentences.append(f"{plural(report.unknown_sizes, 'file')} of unknown size {verb} not counted.")
    return " ".join(sentences)


def outcome_text(outcome: DownloadOutcome, *, drive: bool = False) -> Text:
    """One line about a finished download, for the page the user returns to (and a second
    one when an error of the drive ended the run)."""
    verb = "sent to the drive" if drive else "downloaded"
    text = Text()
    text.append("✔ ", style="green")
    text.append(f"{plural(len(outcome.done), 'file')} {verb}")
    if outcome.bytes:
        text.append(f" · {fmt_size(outcome.bytes)}")
        if outcome.elapsed > 0:
            text.append(f" in {fmt_duration(outcome.elapsed)}")
            text.append(f" · avg {fmt_size(outcome.bytes / outcome.elapsed)}/s", style="grey62")
    if outcome.failed:
        text.append(" · ")
        text.append(f"✖ {len(outcome.failed)} failed", style="red")
    if outcome.not_started:
        text.append(f" · {len(outcome.not_started)} not started", style="yellow")
    if outcome.cancelled:
        text.append("  (cancelled)", style="yellow")
    if outcome.stopped:
        text.append(f"\n{outcome.stopped}", style="red")
    return text


#: Why a file that is not on this computer cannot go to the drive with the stock TDLib.
NO_STREAMING_TEXT = (
    "the TDLib library in use cannot read files from Telegram without saving them (drive mode "
    "needs the build with readFileRemotePart)"
)


def upload_sources(entries: Sequence[Entry], local: Collection[int], *, streaming: bool = True) -> str:
    """Where the files of an upload to the drive come from: `local` holds the message ids
    of the files that are complete on this computer, the others are read from Telegram
    (which needs `streaming`: without it they cannot be sent)."""

    def files(items: Sequence[Entry]) -> str:
        size = _size_of(items)
        return plural(len(items), "file") + (f" (~{fmt_size(size)})" if size else "")

    on_disk = [e for e in entries if e.msg.id in local]
    streamed = [e for e in entries if e.msg.id not in local]
    parts = [f"{files(on_disk)} uploaded from this computer (the local files are kept)"] if on_disk else []
    if not streamed:
        parts.append("nothing is read from Telegram")
    elif streaming:
        parts.append(f"{files(streamed)} streamed from Telegram")
    else:
        parts.append(f"{files(streamed)} cannot be sent: {NO_STREAMING_TEXT}")
    return "; ".join(parts)


#: Shown below the planned moves of a drive channel, before the user confirms them.
DRIVE_MOVES_HELP = (
    "The files are moved and renamed on Google Drive itself: nothing is downloaded or sent again.\n"
    "Folders the moves leave empty stay where they are: tgdl only sees what it sent, so it cannot "
    "tell whether you keep something of your own in them. The result names them."
)


def recorded_twice_lines(moves: Sequence[RemoteMove], *, done: bool) -> list[RenderableType]:
    """The files that moves on the drive leave where they are because more than one record of
    the manifest claims them (`done`: said after the moves, else before), one line each
    with the places those records name."""
    places: dict[str, set[str]] = {}
    for move in moves:
        places.setdefault(move.remote_id, set()).add(move.src)
    one = len(places) == 1
    left = ("was" if one else "were") if done else ("is" if one else "are")
    head = Text(
        f"{plural(len(places), 'file')} {'is' if one else 'are'} recorded twice and {left} left where "
        f"{'it is' if one else 'they are'}:",
        style="yellow",
    )
    lines: list[RenderableType] = [head]
    lines.extend(Text("  " + " · ".join(sorted(paths))) for paths in list(places.values())[:10])
    if len(places) > 10:
        lines.append(Text(f"  … {len(places) - 10} more"))
    return lines


def drive_moves_result(report: RemoteMoveReport) -> list[RenderableType]:
    """What moving files on the drive did, as notes for the next page."""
    head = Text()
    head.append(f"✔ Moved {plural(len(report.moved), 'file')} on the drive", style="green")
    if report.failed:
        head.append(", ")
        head.append(f"{len(report.failed)} failed", style="red")
    if report.not_tried:
        head.append(f", {len(report.not_tried)} not tried", style="yellow")
    lines: list[RenderableType] = [head]
    if report.error:
        lines.append(Text(f"  The moves were stopped: {report.error}", style="red"))
    for move, reason in report.failed[:10]:
        lines.append(Text.assemble(("  ✖ ", "red"), f"{move.src}: {reason}"))
    if len(report.failed) > 10:
        lines.append(Text(f"  … {len(report.failed) - 10} more"))
    if report.missing:
        # A 404 does not say which: with the drive.file scope a file this login may not see
        # answers exactly like a deleted one.
        it = "it" if len(report.missing) == 1 else "them"
        lines.append(
            Text(
                f"{plural(len(report.missing), 'file')} not found on the drive (deleted, in the trash, "
                f"or not visible to this login); the next download sends {it} again:",
                style="yellow",
            )
        )
        lines.extend(Text(f"  ? {move.src}") for move in report.missing[:10])
        if len(report.missing) > 10:
            lines.append(Text(f"  … {len(report.missing) - 10} more"))
    if report.recorded_twice:
        lines.extend(recorded_twice_lines(report.recorded_twice, done=True))
    if report.empty_folders:
        folders = report.empty_folders
        them = "it" if len(folders) == 1 else "them"
        lines.append(
            Text(
                f"{plural(len(folders), 'folder')} left empty by the moves (as far as tgdl can see) "
                f"stayed on the drive; remove {them} there if nothing of yours is in {them}:",
                style="dim",
            )
        )
        lines.extend(Text(f"  {folder}") for folder in folders[:10])
        if len(folders) > 10:
            lines.append(Text(f"  … {len(folders) - 10} more"))
    return lines


def failures_table(outcome: DownloadOutcome) -> Table:
    table = Table(title="Failed downloads", title_justify="left", header_style="bold red")
    table.add_column("Message", justify="right")
    table.add_column("Error", overflow="fold")
    for key, error in list(outcome.failed.items())[:20]:
        table.add_row(str(key), Text(error))
    if len(outcome.failed) > 20:
        table.add_row("…", f"{len(outcome.failed) - 20} more")
    return table


def _rel(path: Any, data: ChannelData) -> str:
    try:
        return str(path.relative_to(data.out_dir))
    except (ValueError, AttributeError):
        return str(path)


def _merge_outcomes(first: DownloadOutcome, retry: DownloadOutcome) -> DownloadOutcome:
    done_ids = {e.msg.id for e in retry.done}
    return DownloadOutcome(
        done=[*first.done, *retry.done],
        failed=dict(retry.failed),
        not_started=[e for e in first.not_started if e.msg.id not in done_ids] + retry.not_started,
        cancelled=first.cancelled or retry.cancelled,
        bytes=first.bytes + retry.bytes,
        elapsed=first.elapsed + retry.elapsed,
        report=retry.report,
        stopped=retry.stopped or first.stopped,
    )


def search_table(hits: Sequence[Any], query: str) -> Table | Text:
    if not hits:
        return Text(
            f"No results for {query!r}. (Catalogs are built after a download or an export.)", style="yellow"
        )
    title = f"{len(hits)} result(s) for {escape(repr(query))}"
    table = Table(title=title, title_justify="left", header_style="bold")
    table.add_column("Channel", overflow="fold", max_width=24)
    table.add_column("Msg", justify="right", style="grey62")
    table.add_column("Status")
    table.add_column("File / text", overflow="fold")
    for hit in hits:
        snippet = Text(hit.snippet or "")
        snippet.highlight_regex(r"«[^»]*»", "bold yellow")
        body = Text(hit.path, style="cyan") + Text("\n") + snippet if hit.path else snippet
        table.add_row(Text(hit.chat_title or str(hit.chat_id)), str(hit.msg_id), hit.status or "-", body)
    return table


def print_drive_account(console: Any, account: Any, folder: str) -> None:
    """Who is logged in to the drive, how much room is left and where channels go."""
    who = " ".join(p for p in (account.name, f"<{account.email}>" if account.email else "") if p)
    console.print(f"[green]✔ Google Drive: {escape(who) or 'logged in'}[/green]", highlight=False)
    if account.free is None:
        console.print("  storage: no limit reported")
    else:
        console.print(f"  storage: {fmt_size(account.free)} free of {fmt_size(account.limit)}")
    console.print(f"  channels are stored in: {escape(folder)}/<channel title>", highlight=False)


def drive_folder_problem(value: str) -> bool | str:
    """Validator of a typed drive folder path: True, or what is wrong with it."""
    from tgdl.config import ConfigError, parse_drive_folder

    try:
        parse_drive_folder(value)
    except ConfigError:
        return "Type folder names separated by /, for example Archive/Design"
    return True


def drive_folder_help(in_use: Sequence[tuple[str, str]] = ()) -> RenderableType:
    """What a folder path on the drive means, and the folders the other channels use."""
    lines = Text()
    lines.append("The channel gets one folder on Google Drive, with its own folders inside.\n")
    lines.append("Type where it should be, with / between folders, for example ")
    lines.append("Archive/Design/My channel", style="bold")
    lines.append(".\nFolders that do not exist yet are created.\n\n")
    lines.append(
        "tgdl only sees the folders it created itself: a folder you made by hand on the Drive\n"
        "website cannot be used (a second one with the same name would appear). Let tgdl create\n"
        "it; afterwards you can move or rename it on the website, tgdl follows it.\n",
        style="grey62",
    )
    if in_use:
        lines.append("\nFolders of your other channels:\n", style="grey62")
        for path, _channel in sorted(in_use, key=lambda item: item[0].casefold()):
            lines.append(f"  {path}\n")
    return lines
