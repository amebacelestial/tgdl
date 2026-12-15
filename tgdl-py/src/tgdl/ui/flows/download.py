"""`tgdl download`: one source, or several in one command.

One source is one `ChannelFlow`, as it always was. Several are resolved first, all of them
(`tgdl.app.sources.resolve_sources`): the ones that name the same chat are merged, and the
ones that name nothing usable are reported together before anything is downloaded. Then

- with `--yes` every chat is downloaded in turn; one that fails is reported and the next
  goes on; a summary table closes the run, and the exit code is 1 when anything failed
  (a source that could not be used, a chat that could not be loaded, a file that failed);
- without it the user is asked whether to go on without the unusable sources, and the chats
  go through `batch_flow`: the batch of the menu with these chats already picked.

Linked posts become what `ChannelFlow(only=...)` downloads (`Target.only`).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from rich.table import Table
from rich.text import Text

from tgdl.app import (
    EXIT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_OK,
    App,
    DownloadOutcome,
    HistoryMode,
    friendly_error,
)
from tgdl.app.sources import (
    SourcePlan,
    SourceUsageError,
    Target,
    merge_sources,
    resolve_sources,
    shown_title,
)
from tgdl.models import Chat
from tgdl.ui import plural, prompts
from tgdl.ui.flows.channel import ChannelFlow
from tgdl.ui.flows.menu import batch_flow
from tgdl.ui.flows.sources import plan_tables, unresolved_table
from tgdl.ui.prompts import PromptCancelled

if TYPE_CHECKING:
    from tgdl.indexer.filters import MediaFilter
    from tgdl.selection import Selection


@dataclass(frozen=True, slots=True)
class DownloadOptions:
    """What every chat of one `tgdl download` shares."""

    media_filter: MediaFilter | None = None
    strategy_id: str | None = None
    full_refresh: bool = False
    #: `--yes`: no question, everything pending (of what `only` and the links select).
    yes: bool = False
    #: The selection options of the command; every chat and every linked post is within it.
    only: Selection | None = None

    @property
    def history_mode(self) -> HistoryMode | None:
        if self.full_refresh:
            return HistoryMode.FULL
        return HistoryMode.INCREMENTAL if self.yes else None


def _flow(app: App, target: Target, options: DownloadOptions) -> ChannelFlow:
    return ChannelFlow(
        app,
        target.chat,
        media_filter=options.media_filter,
        strategy_id=options.strategy_id,
        history_mode=options.history_mode,
        auto=options.yes,
        only=target.only(options.only),
    )


def _exit_code(outcome: DownloadOutcome | None) -> int:
    if outcome is None:
        return EXIT_OK
    if outcome.cancelled:
        return EXIT_INTERRUPTED
    return EXIT_ERROR if outcome.failed else EXIT_OK


async def download_sources(app: App, sources: Sequence[str], options: DownloadOptions) -> int:
    """Run `tgdl download` for `sources` (as `tgdl.sources.sources_from_args` returns them).
    Returns the exit code."""
    if len(sources) == 1:
        # One source: its problems are the command's (their own exit codes, the list of
        # chats an ambiguous title matches).
        resolved = await app.resolve_source(sources[0])
        target = merge_sources([resolved])[0]
        problem = target.conflict(options.only)
        if problem is not None:
            raise SourceUsageError(problem)
        for note in resolved.notes():
            app.screen.note(Text(note, style="dim"))
        return _exit_code(await _flow(app, target, options).run())

    plan = await resolve_sources(app, sources, options.only)
    targets = plan.targets
    if plan.unresolved and app.screen.enabled:
        app.screen.page("Download", "Sources", body=plan_tables(plan))  # the question is about it
    else:
        app.screen.note(plan_tables(plan))  # printed at once without pages
    if not targets:
        return EXIT_ERROR
    if len(targets) > 1 and app.drive_folder_choice:
        raise SourceUsageError(
            f"--drive-folder names the folder of one chat, and these sources are {len(targets)} chats. "
            "Use --drive (each chat gets a folder of its own), or download them one at a time."
        )
    if plan.unresolved:
        usable = f"the {plural(len(targets), 'chat')} that can be used"
        if options.yes:
            app.console.print(f"[yellow]Going on with {usable}.[/yellow]")
        elif not await prompts.confirm_or_no(f"Go on with {usable}?", default=True):
            return EXIT_ERROR
    elif len(targets) == 1:
        return _exit_code(await _flow(app, targets[0], options).run())  # several links, one chat
    if options.yes:
        return await _download_each(app, plan, options)
    if len(targets) == 1:
        code = _exit_code(await _flow(app, targets[0], options).run())
        return code if code == EXIT_INTERRUPTED else EXIT_ERROR  # a source could not be used
    return await _download_batch(app, plan, options)


# ─── --yes: every chat in turn ────────────────────────────────


@dataclass(slots=True)
class _Row:
    """One line of the summary."""

    chat: str
    done: int | None = None
    failed: int | None = None
    note: str = ""
    problem: bool = False


def summary_table(rows: Sequence[_Row]) -> Table:
    table = Table(title="Summary", title_justify="left", header_style="bold")
    table.add_column("Chat", overflow="fold", max_width=48)
    table.add_column("Downloaded", justify="right")
    table.add_column("Failed", justify="right")
    table.add_column("Note", overflow="fold")
    for row in rows:
        table.add_row(
            Text(row.chat),
            "-" if row.done is None else str(row.done),
            "-" if row.failed is None else str(row.failed),
            Text(row.note, style="red" if row.problem else ""),
        )
    return table


async def _download_each(app: App, plan: SourcePlan, options: DownloadOptions) -> int:
    console = app.console
    targets = plan.targets
    rows: list[_Row] = []
    interrupted = False
    for i, target in enumerate(targets, 1):
        console.print(f"\n[bold cyan][{i}/{len(targets)}][/bold cyan]")
        title = shown_title(target.chat)
        try:
            outcome = await _flow(app, target, options).run()
        except asyncio.CancelledError:
            if not app.interrupts.consume():
                raise
            rows.append(_Row(title, note="interrupted"))
            interrupted = True
            break
        except Exception as exc:
            app.print_error(exc)  # and the next chat goes on
            error = friendly_error(exc) or f"{type(exc).__name__}: {exc}"
            rows.append(_Row(title, note=f"error: {error}", problem=True))
            continue
        if outcome is None:
            rows.append(_Row(title, 0, 0, "nothing to download"))
            continue
        row = _Row(title, len(outcome.done), len(outcome.failed), problem=bool(outcome.failed))
        rows.append(row)
        if outcome.cancelled:
            row.note = "cancelled"
            interrupted = True
            break
    rows += [_Row(shown_title(t.chat), note="not started") for t in targets[len(rows) :]]
    rows += [_Row(item.source, note=item.error, problem=True) for item in plan.unresolved]
    console.print()
    console.print(summary_table(rows))
    if interrupted:
        return EXIT_INTERRUPTED
    return EXIT_ERROR if any(row.problem for row in rows) else EXIT_OK


# ─── without --yes: the batch of the menu ─────────────────────


class _RecordedFlow(ChannelFlow):
    """A `ChannelFlow` that leaves how it ended (an outcome, None, or the exception) in
    `record`, by chat id: `batch_flow` only hands back a text per chat."""

    def __init__(self, app: App, chat: Chat, *, record: dict[int, Any], **options: Any) -> None:
        super().__init__(app, chat, **options)
        self._record = record

    async def run(self) -> DownloadOutcome | None:
        try:
            outcome = await super().run()
        except BaseException as exc:
            self._record[self.chat.id] = exc
            raise
        self._record[self.chat.id] = outcome
        return outcome


async def _download_batch(app: App, plan: SourcePlan, options: DownloadOptions) -> int:
    record: dict[int, Any] = {}

    def flow(app_: App, chat: Chat, **kwargs: Any) -> ChannelFlow:
        kwargs["strategy_id"] = options.strategy_id
        if options.full_refresh:
            kwargs["history_mode"] = HistoryMode.FULL
        return _RecordedFlow(app_, chat, record=record, **kwargs)

    only = {t.chat.id: selection for t in plan.targets if (selection := t.only(options.only)) is not None}
    await batch_flow(
        app, [t.chat for t in plan.targets], media_filter=options.media_filter, only=only, flow=flow
    )
    if plan.unresolved:
        app.screen.note(unresolved_table(plan.unresolved))
    ended = list(record.values())
    outcomes = [item for item in ended if isinstance(item, DownloadOutcome)]
    if any(isinstance(item, asyncio.CancelledError) for item in ended) or any(o.cancelled for o in outcomes):
        return EXIT_INTERRUPTED
    failed = any(isinstance(item, Exception) and not isinstance(item, PromptCancelled) for item in ended)
    if failed or plan.unresolved or any(o.failed for o in outcomes):
        return EXIT_ERROR
    return EXIT_OK


__all__ = ["DownloadOptions", "download_sources", "summary_table"]
