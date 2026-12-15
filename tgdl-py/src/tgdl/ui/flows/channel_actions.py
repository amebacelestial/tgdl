"""The second layer of `ChannelFlow`: the actions of the channel page.

The tree (choosing and arranging), the channel's folder on the drive, downloading,
reorganizing, verifying and exporting.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from rich.console import Group
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from tgdl.app import AppError, ChannelData, DownloadOutcome, NotEnoughSpaceError
from tgdl.app.hooks import begin_channel, end_channel
from tgdl.hooks.events import TRIGGER_VERIFY
from tgdl.models import Entry, EntryStatus, IndexResult
from tgdl.ui import fmt_size, plural, prompts, treepick
from tgdl.ui.flows.channel_base import ChannelFlowBase, writes_channel
from tgdl.ui.flows.render import (
    DRIVE_MOVES_HELP,
    EXPORT_FORMATS,
    MIN_OUTLINE_ROWS,
    _merge_outcomes,
    _pending,
    _rel,
    _size_of,
    drive_folder_help,
    drive_folder_problem,
    drive_moves_result,
    failures_table,
    kept_up_to_date_text,
    outcome_text,
    recorded_twice_lines,
    space_text,
    space_warning,
    upload_sources,
)
from tgdl.ui.prompts import Choice, PromptBack
from tgdl.ui.tree import render_outline

if TYPE_CHECKING:
    from rich.console import RenderableType

    from tgdl.ops.space import SpaceReport
    from tgdl.store.manifest import Manifest


class ChannelFlowActions(ChannelFlowBase):
    """The actions `ChannelFlow` runs from the channel page; every one returns to it."""

    # ─── the channel's folder on the drive ────────────────────

    @writes_channel
    async def _drive_folder_page(self, data: ChannelData) -> bool:
        """Choose the folder of this channel on the drive. False when the user went back."""
        app = self.app
        if app.drive_folder_created(data):
            self._page("Drive folder")
            self.console.print(
                "The files of this channel are in "
                f"[bold]Google Drive › {escape(app.drive_folder(data))}[/bold].\n\n"
                "To have them somewhere else, move or rename that folder on the Google Drive "
                "website: tgdl keeps sending to the same folder, wherever it is.\n",
                highlight=False,
            )
            await prompts.pause()
            return True
        suggestion, problem = app.drive_folder(data), ""
        while True:
            self._page("Drive folder", body=drive_folder_help(app.drive_folders_in_use(skip=data.chat.id)))
            if problem:
                self.console.print(f"[yellow]{escape(problem)}[/yellow]\n", highlight=False)
            try:
                answer = await prompts.text(
                    "Folder on Google Drive for this channel:",
                    default=suggestion,
                    validate=drive_folder_problem,
                    instruction="(Enter confirms · Esc back)",
                )
            except PromptBack:
                return False
            try:
                chosen = app.set_drive_folder(data, answer)
            except AppError as exc:
                suggestion, problem = answer, str(exc)
                continue
            self._say(
                f"[green]✔[/green] The files of this channel go to "
                f"[bold]Google Drive › {escape(chosen)}[/bold]"
            )
            return True

    # ─── the tree: choosing and arranging ─────────────────────

    @writes_channel
    async def _tree(self, data: ChannelData, *, arrange: bool) -> bool:
        """Open the tree picker. Returns whether a download ran."""
        rearranged = False
        while True:
            index = self.index
            assert index is not None
            picked = await treepick.pick_files(
                index.entries,
                data.out_dir,
                title=data.title,
                crumbs=self.trail,
                chosen=self.selection,
                base=index.base_layout,
                stored=self.app.arrangement(data.out_dir).ops_for(index.strategy.strategy),
                can_choose=not self.inspect,
                arrange=arrange,
            )
            self.selection = set(picked.chosen_ids)
            if picked.arranged:
                await self._save_arrangement(data, picked.ops)
                index = self.index
                assert index is not None
                rearranged = True
            if not picked.confirmed or self.inspect:
                if rearranged:
                    self._choose_selected(data, index, again=True)  # other paths
                return False
            wanted = [e for e in _pending(index.entries) if e.msg.id in self.selection]
            if not wanted:
                self._say("[yellow]Nothing that is still pending was chosen.[/yellow]")
                return False
            outcome = await self._download_flow(data, index, self.app.manifest(data.out_dir), wanted)
            if self._declined:
                arrange = False  # back to the tree, with the choice as it was
                continue
            if outcome is not None:
                self.selection.clear()
            return outcome is not None

    async def _download_chosen(self, data: ChannelData, index: IndexResult, manifest: Manifest) -> bool:
        """Download what is chosen, without opening the tree. Returns whether a download ran."""
        wanted = [e for e in _pending(index.entries) if e.msg.id in self.selection]
        outcome = await self._download_flow(data, index, manifest, wanted)
        if outcome is not None:
            self.selection.clear()
        return outcome is not None

    async def _save_arrangement(self, data: ChannelData, ops: Sequence[Any]) -> None:
        """Store the folders the user made, and offer to move what is already downloaded."""
        before = self.index
        assert before is not None
        self.app.save_arrangement(data, before.strategy.strategy, ops)
        index = self._rebuild(data)
        self.app.move_part_files(before.entries, index.entries)
        if ops:
            self._say("[green]✔ Your folder arrangement was saved.[/green]")
        else:
            self._say("[green]✔ Back to the folders of the strategy.[/green]")
        if data.drive:
            moves = self.app.plan_drive_moves(data, index)
            question = f"Move {plural(len(moves), 'file')} on the drive to the new folders?"
            if moves and await self._move_on_drive(data, index, moves, "Arrange", question) is None:
                self._say(
                    "[yellow]The files on the drive were left where they are; they are not sent "
                    "again.[/yellow]"
                )
            return
        moves = self.app.plan_reorganize(data, index)
        if not moves:
            return
        self._page("Arrange", body=self._moves_table(data, moves))
        if await prompts.confirm_or_no(
            f"Move {plural(len(moves), 'downloaded file')} to the new folders?", default=True
        ):
            self._run_moves(data, index, moves)
        else:
            self._say(
                "[yellow]Downloaded files were left where they are; in the new folders they count "
                "as not downloaded.[/yellow]"
            )

    # ─── downloading ──────────────────────────────────────────

    @staticmethod
    def _recorded_done(manifest: Manifest) -> int:
        return sum(1 for r in manifest.records if r.status is EntryStatus.DONE)

    async def _space(self, data: ChannelData, to_download: Sequence[Entry]) -> SpaceReport | None:
        """The room the download needs and what is free there; None when the check is off."""
        if not self.app.space_check:
            return None
        return await self.app.space_report(data, to_download)

    def _download_summary(
        self,
        data: ChannelData,
        to_download: Sequence[Entry],
        space: SpaceReport | None = None,
        streaming: bool = True,
    ) -> RenderableType:
        size = _size_of(to_download)
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="grey62", no_wrap=True)
        grid.add_column(overflow="fold")
        grid.add_row("Files", plural(len(to_download), "file") + (f" (~{fmt_size(size)})" if size else ""))
        where = self.app.destination_label(data)
        local = self.app.local_sources(data, to_download)
        if data.drive and not local and streaming:
            where += "  (streamed from Telegram; nothing is saved on this computer)"
        grid.add_row("Destination", Text(where))
        if local or not streaming:
            grid.add_row("Source", upload_sources(to_download, local, streaming=streaming))
        body: list[RenderableType] = [grid, Text("")]
        if space is not None:
            grid.add_row("Free space", space_text(space))
            if not space.enough:
                body += [Text(space_warning(space), style="bold yellow"), Text("")]
        rows = max(MIN_OUTLINE_ROWS, self.console.size.height - 12)
        return Group(*body, render_outline(to_download, data.out_dir, max_rows=rows))

    def _upload_plan(self, data: ChannelData, to_download: Sequence[Entry], streaming: bool = True) -> str:
        """Automatic mode, drive channel: where the files go and where they come from."""
        text = f"[bold]Destination:[/bold] {escape(self.app.destination_label(data))}"
        local = self.app.local_sources(data, to_download)
        if not local and streaming:
            return text + " [dim](streamed from Telegram; nothing is saved on this computer)[/dim]"
        return f"{text}\n[bold]Source:[/bold] {upload_sources(to_download, local, streaming=streaming)}"

    @writes_channel
    async def _download_flow(
        self, data: ChannelData, index: IndexResult, manifest: Manifest, to_download: list[Entry]
    ) -> DownloadOutcome | None:
        """Confirm and download. None when nothing ran; `_declined` says the user said no."""
        self._declined = False
        strategy_changed = manifest.strategy and manifest.strategy != index.strategy.strategy
        if (
            not self.auto
            and strategy_changed
            and self._recorded_done(manifest)
            and await self._offer_reorganize(data, index, manifest.strategy)
        ):
            to_download = [e for e in to_download if e.status is not EntryStatus.DONE]

        if not to_download:
            self._say("[green]Everything selected is already downloaded.[/green]")
            self.app.record(data, index)
            return None
        size = _size_of(to_download)
        # Drive mode needs the patched TDLib for every file that is not on this computer.
        streaming = not data.drive or await self.app.streams_from_telegram()
        if self.auto:
            if data.drive:
                self.console.print(self._upload_plan(data, to_download, streaming))
            space = await self._space(data, to_download)
            if space is not None:
                self.console.print(Text.assemble(("Free space: ", "bold"), space_text(space)))
                if not space.enough:
                    # Nobody is there to decide: a run that cannot fit does not start.
                    raise NotEnoughSpaceError(
                        f"{space_warning(space)} Nothing was downloaded. Free some space or download "
                        "less: `tgdl download` can take part of a channel (--max-size, --name) and "
                        'skip this check (--no-space-check); "space_check": false in config.json '
                        "turns it off for every run, the menu's batch included."
                    )
        else:
            if (
                data.drive
                and not self.app.drive_folder_chosen(data)
                and not await self._drive_folder_page(data)
            ):
                self._declined = True  # went back instead of choosing where the files go
                return None
            space = await self._space(data, to_download)
            self._page("Download", body=self._download_summary(data, to_download, space, streaming))
            question = f"{'Send' if data.drive else 'Download'} {plural(len(to_download), 'file')}"
            question += f" (~{fmt_size(size)})" if size else ""
            question += " to the drive?" if data.drive else "?"
            # Without enough room the answer has to be typed: Enter means no.
            if not await prompts.confirm_or_no(question, default=space is None or space.enough):
                self._declined = True
                return None
            self._page("Downloading")

        self._remember_choice(data, index, to_download)  # the sync mark and the standing filter
        hooks, wanted = begin_channel(self.app, data, self.hook_trigger), list(to_download)
        outcome = await self.app.download(data.chat.id, to_download)
        merged = outcome
        try:
            # After an error that ended the run (a limit of the drive) a retry would meet it again.
            while outcome.failed and not outcome.cancelled and not outcome.stopped and not self.auto:
                failed = outcome.failed_entries(to_download)
                self.console.print(failures_table(outcome))
                if not failed or not await prompts.confirm_or_no(
                    f"Retry {plural(len(failed), 'failed download')}?"
                ):
                    break
                outcome = await self.app.download(data.chat.id, failed)
                merged = _merge_outcomes(merged, outcome)
                to_download = failed
        except BaseException:  # Ctrl+C at the retry question: the run has ended all the same
            end_channel(self.app, hooks, data, merged, wanted)
            raise
        if outcome.failed and self.auto:
            self.console.print(failures_table(outcome))
        self.app.record(data, index)
        end_channel(self.app, hooks, data, merged, wanted)
        self.outcomes.append(merged)
        self._remember_download(data, merged)  # what sync owes
        if merged.cancelled and not self.auto and not data.drive:
            await self._offer_part_cleanup(data)
        if not self.auto:
            # The download page is about to be replaced: say what happened on the next one.
            self.screen.note(outcome_text(merged, drive=data.drive))
            if merged.failed:
                self.screen.note(failures_table(merged))
        return merged

    async def _offer_part_cleanup(self, data: ChannelData) -> None:
        leftovers = self.app.part_leftovers(data.out_dir)
        if not leftovers:
            return
        try:
            if self.app.resumable_parts:
                # What is already on the disk is not downloaded again: keeping it is the default.
                kept = sum(p.stat().st_size for p in leftovers if p.exists())
                if await prompts.confirm(
                    f"Keep {plural(len(leftovers), 'unfinished download')} ({fmt_size(kept)}) "
                    "to continue next time?",
                    default=True,
                ):
                    return
            elif not await prompts.confirm(
                f"Remove {plural(len(leftovers), 'leftover .part file')} of interrupted downloads?",
                default=True,
            ):
                return
        except PromptBack:
            return  # going back deletes nothing
        removed = self.app.part_leftovers(data.out_dir, remove=True)
        self._say(f"[dim]Removed {plural(len(removed), 'unfinished file')}.[/dim]")

    # ─── reorganize ───────────────────────────────────────────

    async def _offer_reorganize(self, data: ChannelData, index: IndexResult, recorded: str) -> bool:
        if data.drive:
            moves = self.app.plan_drive_moves(data, index)
            one = len(moves) == 1
            intro = (
                f"{plural(len(moves), 'file')} already on the drive {'was' if one else 'were'} sent "
                f"with strategy '{recorded}'. "
                + (
                    "It is not sent again; it stays under that layout unless it is moved."
                    if one
                    else "They are not sent again; they stay under that layout unless they are moved."
                )
            )
            question = f"Move {'it' if one else 'them'} to the new layout first?"
            return bool(moves) and bool(
                await self._move_on_drive(data, index, moves, "Download", question, intro)
            )
        moves = self.app.plan_reorganize(data, index)
        if not moves:
            return False
        warning = Text(
            f"{plural(len(moves), 'file')} already downloaded with strategy '{recorded}' would be "
            "downloaded again under the new layout.",
            style="yellow",
        )
        self._page("Download", body=Group(warning, Text(""), self._moves_table(data, moves)))
        if not await prompts.confirm_or_no("Move them to the new layout first?", default=True):
            return False
        return self._run_moves(data, index, moves)

    def _moves_table(self, data: ChannelData, moves: Sequence[Any], limit: int = 25) -> Table:
        table = Table(title=f"Planned moves ({len(moves)})", title_justify="left", header_style="bold")
        table.add_column("From", overflow="fold")
        table.add_column("To", overflow="fold")
        for move in moves[:limit]:
            table.add_row(Text(_rel(move.src, data)), Text(_rel(move.dst, data)))
        if len(moves) > limit:
            table.add_row(f"… {len(moves) - limit} more", "")
        return table

    def _run_moves(self, data: ChannelData, index: IndexResult, moves: Sequence[Any]) -> bool:
        """Move the files and say what happened. Returns whether any file moved."""
        report = self.app.apply_reorganize(data, moves)
        ok = len(getattr(report, "ok", []))
        failed = list(getattr(report, "failed", []))
        removed = len(getattr(report, "removed_dirs", []))
        self._say(
            f"[green]✔ Moved {plural(ok, 'file')}[/green]"
            + (f", removed {plural(removed, 'empty folder')}" if removed else "")
            + (f", [red]{len(failed)} failed[/red]" if failed else "")
        )
        for move, reason in failed[:10]:
            self._say(f"  [red]✖[/red] {escape(_rel(move.src, data))}: {escape(str(reason))}")
        self.app.refresh_statuses(index.entries)
        self.app.record(data, index)
        return ok > 0

    async def _move_on_drive(
        self,
        data: ChannelData,
        index: IndexResult,
        moves: Sequence[Any],
        page: str,
        question: str,
        intro: str = "",
    ) -> bool | None:
        """Show the moves planned for the files on the drive and, after a yes, make them
        there. Returns whether any file moved; None when the user said no."""
        body: list[RenderableType] = [self._moves_table(data, moves), Text(""), Text(DRIVE_MOVES_HELP)]
        if intro:
            body[:0] = [Text(intro, style="yellow"), Text("")]
        twice = self.app.drive_recorded_twice(data, index)
        if twice:
            body += [Text(""), *recorded_twice_lines(twice, done=False)]
        self._page(page, body=Group(*body))
        if not await prompts.confirm_or_no(question, default=True):
            return None
        try:
            report = await self.app.apply_drive_moves(data, index, moves)
        except AppError as exc:
            self._say(f"[red]The files on the drive were not moved: {escape(str(exc))}[/red]")
            return False
        self._say(*drive_moves_result(report))
        self.app.record(data, index)
        return bool(report.moved)

    # ─── verify, export, reorganize ───────────────────────────

    @writes_channel
    async def _post_action(self, action: str, data: ChannelData, index: IndexResult) -> None:
        if action == "verify":
            await self._verify(data, index, redownload=not self.inspect)
        elif action == "export":
            await self._export(data, index)
        elif action == "reorganize":
            if data.drive:
                moves = self.app.plan_drive_moves(data, index)
                twice = self.app.drive_recorded_twice(data, index)
                if not moves and twice:
                    self._say(*recorded_twice_lines(twice, done=False))
                    return
                if not moves:
                    self._say(
                        "[green]Nothing to move: the files on the drive already match this layout.[/green]"
                    )
                    return
                question = f"Move {plural(len(moves), 'file')} on the drive?"
                await self._move_on_drive(data, index, moves, "Move files", question)
                return
            moves = self.app.plan_reorganize(data, index)
            if not moves:
                self._say("[green]Nothing to move: recorded files already match this layout.[/green]")
                return
            self._page("Move files", body=self._moves_table(data, moves))
            if await prompts.confirm_or_no(f"Move {plural(len(moves), 'file')}?", default=True):
                self._run_moves(data, index, moves)

    async def _verify(self, data: ChannelData, index: IndexResult, *, redownload: bool = True) -> None:
        self._page("Verify")
        report = await self.app.verify_entries(data, index.entries)
        where = "on the drive" if data.drive else "on disk"
        result = (
            f"[green]✔ {len(report.ok)} ok[/green]   [yellow]◐ {len(report.partial)} partial[/yellow]"
            f"   [grey62]{len(report.missing)} not {where}[/grey62]   ({report.checked} checked)"
        )
        if not report.partial:
            self._say(result)
            self.app.record(data, index)
            return
        table = Table(title="Partial files", title_justify="left", header_style="bold yellow")
        table.add_column("File", overflow="fold")
        table.add_column(where.capitalize(), justify="right")
        table.add_column("Expected", justify="right")
        for entry in report.partial[:20]:
            actual = report.actual_sizes.get(entry.msg.id, 0)
            table.add_row(Text(_rel(entry.path, data)), fmt_size(actual), fmt_size(entry.size))
        if not redownload:
            self._say(result, table, "[dim]Use “Download channel” to delete and re-download them.[/dim]")
            return
        self._page("Verify", body=Group(Text.from_markup(result), Text(""), table))
        if not await prompts.confirm_or_no(
            f"Delete and re-download {plural(len(report.partial), 'partial file')}?"
        ):
            self._say(result)
            return
        reset = await self.app.reset_partial(data, report.partial)
        if not reset:
            self._say("[red]The partial files could not be deleted (see the log).[/red]")
            return
        self._page("Verify", "Downloading")
        hooks, wanted = begin_channel(self.app, data, TRIGGER_VERIFY), list(reset)
        outcome = await self.app.download(data.chat.id, reset)
        merged = outcome
        try:
            while outcome.failed and not outcome.cancelled and not outcome.stopped:
                failed = outcome.failed_entries(reset)
                self.console.print(failures_table(outcome))
                if not failed or not await prompts.confirm_or_no(
                    f"Retry {plural(len(failed), 'failed download')}?"
                ):
                    break
                outcome = await self.app.download(data.chat.id, failed)
                merged = _merge_outcomes(merged, outcome)
                reset = failed
        except BaseException:  # Ctrl+C at the retry question: the run has ended all the same
            end_channel(self.app, hooks, data, merged, wanted)
            raise
        self.app.record(data, index)
        end_channel(self.app, hooks, data, merged, wanted)
        self._say(outcome_text(merged, drive=data.drive))
        if merged.failed:
            self._say(failures_table(merged))

    async def _export(self, data: ChannelData, index: IndexResult) -> None:
        self._page("Export")
        try:
            formats = await prompts.checkbox(
                "Export formats:",
                [Choice(label, value=fmt, checked=fmt == "md") for fmt, label in EXPORT_FORMATS],
                validate=lambda v: bool(v) or "Select at least one format.",
            )
        except PromptBack:
            return
        if not formats:
            return
        try:
            paths = self.app.export(data, index, formats, self.media_filter)
        except AppError as exc:
            self._say(f"[red]The export stopped: {escape(str(exc))}[/red]")
            return
        for fmt, path in paths.items():
            self._say(f"  [green]✔[/green] {fmt}: {escape(str(path))}")
        if self.app.kept_up_to_date and self.app.settings.refresh_exports:
            self._say(kept_up_to_date_text(self.app.kept_up_to_date))
