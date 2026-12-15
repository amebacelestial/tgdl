"""The per-channel flow: `ChannelFlow`, over the layers of `channel_base` and `channel_actions`."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.console import Group
from rich.table import Table
from rich.text import Text

from tgdl.app import ChannelData, DownloadOutcome, HistoryMode
from tgdl.models import IndexResult, StrategyResult
from tgdl.ui import fmt_size, plural, prompts
from tgdl.ui.flows.channel_actions import ChannelFlowActions
from tgdl.ui.flows.render import (
    MIN_OUTLINE_ROWS,
    _pending,
    _size_of,
    _strategy_choice_title,
    strategy_details,
    strategy_table,
)
from tgdl.ui.prompts import BACK, BACK_LABEL, Choice, PromptBack, Separator
from tgdl.ui.tree import print_tree, render_outline, render_summary, render_toc

if TYPE_CHECKING:
    from rich.console import RenderableType

    from tgdl.indexer.filters import MediaFilter
    from tgdl.store.manifest import Manifest


# ─── Per-channel flow ─────────────────────────────────────────


class ChannelFlow(ChannelFlowActions):
    """One channel: a few questions, then its page.

    file types → history (incremental via cache) → analyze → the channel page, where the
    user downloads everything pending, chooses files in the tree, arranges the folders,
    changes how the channel is organized or which file types count, verifies, exports and
    reorganizes. Every action comes back to that page; "Back" leaves the channel.

    `auto=True` runs without any prompt or page (batch "automatic" mode and
    `tgdl download --yes`). `post_menu=False` leaves the channel as soon as a download ran.
    `trail` is what the page header shows before the channel's name.
    """

    # ─── steps ────────────────────────────────────────────────

    async def run(self) -> DownloadOutcome | None:
        """Returns the outcome of the last download (None when nothing was downloaded)."""
        if self.auto:
            self.console.rule(Text(str(self.chat.title or self.chat.id), style="bold"))
        setup = await self._setup()
        if setup is None:
            return None
        self.media_filter, mode = setup
        self._page()
        self.data = data = await self.app.load_channel(self.chat, mode)
        self._loaded(data)
        self.candidates = self.app.analyze(data)
        if not self.candidates:
            self._say("[yellow]No indexing strategy produced a result for this channel.[/yellow]")
            return None
        manifest = self.app.manifest(data.out_dir)
        self.result = self.app.choose_strategy(self.candidates, self.strategy_id, manifest.strategy)
        if self.auto:
            return await self._run_auto(data, self.result, self.media_filter, manifest)
        return await self._channel_page(data)

    async def _setup(self) -> tuple[MediaFilter, HistoryMode] | None:
        """File types and history mode, one page each; Esc walks back, and out at the first."""
        from tgdl.indexer.filters import MediaFilter

        media_filter, mode = self.media_filter, self.history_mode
        steps: list[str] = []
        if media_filter is None:
            if self.inspect or self.auto:
                media_filter = MediaFilter.all()
            else:
                steps.append("types")
        if mode is None:
            if self.auto or not self.app.has_cache(self.chat.id):
                mode = HistoryMode.INCREMENTAL
            else:
                steps.append("history")
        step = 0
        while step < len(steps):
            self._page(body=self._setup_summary(media_filter))
            try:
                if steps[step] == "types":
                    media_filter = await prompts.choose_media_filter(current=media_filter)
                else:
                    mode = await self._ask_history_mode(mode)
            except PromptBack:
                if step == 0:
                    return None
                step -= 1
                continue
            step += 1
        assert media_filter is not None and mode is not None
        return media_filter, mode

    @staticmethod
    def _setup_summary(media_filter: MediaFilter | None) -> RenderableType | None:
        if media_filter is None:
            return None
        return Text.assemble(("File types  ", "grey62"), prompts.describe_media_filter(media_filter))

    async def _ask_history_mode(self, current: HistoryMode | None) -> HistoryMode:
        answer = await prompts.select(
            "A cached history exists for this channel:",
            [
                Choice("Fetch only new messages (incremental)", value=HistoryMode.INCREMENTAL),
                Choice(
                    "Full refresh (re-fetch everything: edited captions, deleted messages)",
                    value=HistoryMode.FULL,
                ),
                Choice("Use the cached history only (offline)", value=HistoryMode.CACHE),
                Choice(BACK_LABEL, value=BACK),
            ],
            default=current or HistoryMode.INCREMENTAL,
        )
        if answer == BACK:
            raise PromptBack
        return HistoryMode(answer)

    # ─── the channel page ─────────────────────────────────────

    async def _channel_page(self, data: ChannelData) -> DownloadOutcome | None:
        # What the caller asked for is the choice the page starts with.
        self._choose_selected(data, self._rebuild(data))
        while True:
            index = self.index
            assert index is not None
            manifest = self.app.manifest(data.out_dir)  # fresh: moves and downloads update it
            self._page(body=self._summary(data, index, manifest))
            action = await self._menu(data, index)
            if action == BACK:
                return self.outcomes[-1] if self.outcomes else None
            self._last_action = action
            if action in ("all", "chosen", "pick", "arrange"):
                if action == "all":
                    ran = (
                        await self._download_flow(data, index, manifest, _pending(index.entries)) is not None
                    )
                elif action == "chosen":
                    ran = await self._download_chosen(data, index, manifest)
                else:
                    ran = bool(await self._tree(data, arrange=action == "arrange"))  # None: not done
                if ran and not self.post_menu:
                    return self.outcomes[-1] if self.outcomes else None
                if ran:
                    self._rebuild(data)
            elif action == "tree":
                await self._show_tree(data, index)
            elif action == "toc":
                await self._show_toc(index.strategy)
            elif action == "strategy":
                if await self._strategy_page(manifest.strategy):
                    self._choose_selected(data, self._rebuild(data), again=True)  # other paths
            elif action == "types":
                self._page("File types")
                try:
                    self.media_filter = await prompts.choose_media_filter(current=self.media_filter)
                except PromptBack:
                    continue
                self._choose_selected(data, self._rebuild(data), again=True)  # other files
            elif action == "drive_folder":
                await self._drive_folder_page(data)
            else:
                await self._post_action(action, data, index)

    def _summary(self, data: ChannelData, index: IndexResult, manifest: Manifest) -> RenderableType:
        """What the channel page shows above its menu."""
        assert self.media_filter is not None
        result = index.strategy
        grid = Table.grid(padding=(0, 2))
        grid.add_column(style="grey62", no_wrap=True)
        grid.add_column(overflow="fold")

        history = f"{plural(len(data.messages), 'message')}"
        if data.from_cache:
            history += " (cached history, offline)"
        elif data.new_messages:
            history += f" ({data.new_messages} new)"
        grid.add_row("History", history)

        organization = Text(result.label, style="bold")
        organization.append(f"  score {result.score:.2f}", style="grey62")
        if len(self.candidates) > 1:
            organization.append(f" · {plural(len(self.candidates) - 1, 'other option')}", style="grey62")
        if manifest.strategy and manifest.strategy != result.strategy:
            organization.append(f"  (downloaded files use '{manifest.strategy}')", style="yellow")
        grid.add_row("Organization", organization)
        if index.arranged:
            grid.add_row("Your folders", f"{plural(index.arranged, 'file')} placed by your own arrangement")
        grid.add_row("File types", prompts.describe_media_filter(self.media_filter))
        grid.add_row("Destination", Text(self.app.destination_label(data)))
        misplaced = self.app.drive_misplaced(data)
        if misplaced:
            they = "it" if misplaced == 1 else "they"
            note = f"{plural(misplaced, 'file')} under another layout (not sent again; {they} can be moved)"
            grid.add_row("On the drive", Text(note, style="yellow"))
        if not index.entries:
            grid.add_row("Files", Text("No files match the selected file types.", style="yellow"))
            return grid
        files = render_summary(
            index.entries, duplicates=index.duplicates, collisions=index.collisions, out_dir=data.out_dir
        )
        files.plain = files.plain.lstrip()
        grid.add_row("Files", files)
        chosen = [e for e in _pending(index.entries) if e.msg.id in self.selection]
        if chosen:
            size = _size_of(chosen)
            # Still what the selection put there: say which one. The text holds what was typed.
            untouched = self.only is not None and self.selection == self._preselected
            origin = self.only.describe() if self.only is not None and untouched else ""
            text = f"{plural(len(chosen), 'file')} chosen {'by the selection' if origin else 'in the tree'}"
            text += f" (~{fmt_size(size)})" if size else ""
            grid.add_row("Chosen", Text(text + (f": {origin}" if origin else "")))
        rows = max(MIN_OUTLINE_ROWS, self.console.size.height - 26)
        return Group(grid, Text(""), render_outline(index.entries, data.out_dir, max_rows=rows))

    async def _menu(self, data: ChannelData, index: IndexResult) -> str:
        assert self.media_filter is not None
        result = index.strategy
        pending = _pending(index.entries)
        choices: list[Choice | Separator] = []
        if pending and not self.inspect:
            picked = [e for e in pending if e.msg.id in self.selection]
            chosen = len(picked)
            if picked:
                size = _size_of(picked)
                label = f"Download the {plural(chosen, 'chosen file')}"
                choices.append(Choice(label + (f" (~{fmt_size(size)})" if size else ""), value="chosen"))
            size = _size_of(pending)
            label = f"Download all pending ({plural(len(pending), 'file')}"
            choices.append(Choice(label + (f", ~{fmt_size(size)})" if size else ")"), value="all"))
            label = "Choose files in the tree"
            choices.append(Choice(label + (f" ({chosen} chosen)" if chosen else ""), value="pick"))
        if index.entries:
            choices.append(Choice("Arrange folders (new groups, rename, move)", value="arrange"))
            choices.append(Choice("Show the whole tree", value="tree"))
        if result.toc is not None:
            choices.append(Choice("Show the table of contents", value="toc"))
        choices.append(Separator())
        choices.append(Choice(f"Organization: {result.label} (change, details)", value="strategy"))
        types = prompts.describe_media_filter(self.media_filter)
        choices.append(Choice(f"File types: {types} (change)", value="types"))
        if data.drive:
            folder = self.app.drive_folder(data)
            change = "" if self.app.drive_folder_created(data) else " (change)"
            choices.append(Choice(f"Drive folder: {folder}{change}", value="drive_folder"))
        if index.entries:
            choices.append(Choice("Verify downloaded files", value="verify"))
            choices.append(Choice("Export the index (Markdown / JSON / CSV)", value="export"))
            where = "the files on the drive" if data.drive else "downloaded files"
            choices.append(Choice(f"Move {where} to this layout", value="reorganize"))
        choices.append(Separator())
        choices.append(Choice(BACK_LABEL, value=BACK))
        return str(await prompts.select("What do you want to do?", choices, default=self._last_action))

    # ─── pages that only show something ───────────────────────

    async def _show_tree(self, data: ChannelData, index: IndexResult) -> None:
        self._page("Tree")
        print_tree(
            index.entries,
            data.out_dir,
            duplicates=index.duplicates,
            collisions=index.collisions,
            title=f"{data.title}  ({index.strategy.label})",
            console=self.console,
        )
        await prompts.pause()

    async def _show_toc(self, result: StrategyResult) -> None:
        self._page("Table of contents")
        if result.toc is None:
            self.console.print("[yellow]This strategy has no derived table of contents.[/yellow]")
        else:
            self.console.print(render_toc(result.toc, title=f"Table of contents — {result.label}"))
        await prompts.pause()

    async def _strategy_page(self, recorded: str) -> bool:
        """Choose how the channel is organized. Returns whether it changed."""
        assert self.result is not None
        while True:
            current = self.result
            table = strategy_table(self.candidates, selected=current.strategy, recorded=recorded)
            self._page("Organization", body=table)
            choices: list[Choice | Separator] = [
                Choice(_strategy_choice_title(rank, c, recorded), value=rank - 1)
                for rank, c in enumerate(self.candidates, 1)
            ]
            choices += [
                Separator(),
                Choice(f"Details of “{current.label}”", value="details"),
                Choice(BACK_LABEL, value=BACK),
            ]
            default = next((i for i, c in enumerate(self.candidates) if c is current), 0)
            answer = await prompts.select("Organize this channel with:", choices, default=default)
            if answer == BACK:
                return False
            if answer == "details":
                self._page("Organization", "Details", body=strategy_details(current))
                await prompts.pause()
                continue
            chosen = self.candidates[int(answer)]
            if chosen is current:
                return False
            self.result = chosen
            self._say(f"[green]✔ Organized with “{chosen.label}”.[/green]")
            return True

    # ─── automatic mode ───────────────────────────────────────

    async def _run_auto(
        self, data: ChannelData, result: StrategyResult, media_filter: MediaFilter, manifest: Manifest
    ) -> DownloadOutcome | None:
        self.console.print(
            strategy_table(self.candidates, selected=result.strategy, recorded=manifest.strategy)
        )
        index = self.index = self.app.build_index(data, result, media_filter, self.candidates)
        self.console.print(
            render_summary(index.entries, duplicates=index.duplicates, collisions=index.collisions)
        )
        if manifest.strategy and manifest.strategy != result.strategy and self._recorded_done(manifest):
            self.console.print(
                f"[yellow]Files here were organized with '{manifest.strategy}'; they are not moved in "
                "automatic mode (use the interactive menu or reorganize first).[/yellow]"
            )
        if self.only is None:
            return await self._download_flow(data, index, manifest, _pending(index.entries))
        wanted = self._selected(data, index)
        if not wanted:
            self.app.record(data, index)  # nothing to do is not an error; the catalog stays current
            return None
        return await self._download_flow(data, index, manifest, wanted)
