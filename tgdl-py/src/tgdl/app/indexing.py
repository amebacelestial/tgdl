"""The fifth layer of `App`: analyzing a channel, building its index and the user's arrangement."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tgdl.app.errors import AppError
from tgdl.app.history import AppHistory
from tgdl.app.types import ChannelData
from tgdl.models import Entry

if TYPE_CHECKING:
    from tgdl.indexer.filters import MediaFilter
    from tgdl.models import IndexResult, StrategyResult
    from tgdl.store.arrangement import Arrangement

log = logging.getLogger("tgdl.app")


class AppIndexing(AppHistory):
    """The fifth layer of `App`: analysis, the index, the user's arrangement and the strategy."""

    # ─── indexing ─────────────────────────────────────────────

    def analyze(self, data: ChannelData) -> list[StrategyResult]:
        from tgdl.indexer.pipeline import analyze

        with self.console.status("Analyzing the channel structure…"):
            return analyze(data.messages, data.info)

    def build_index(
        self,
        data: ChannelData,
        result: StrategyResult,
        media_filter: MediaFilter,
        candidates: Sequence[StrategyResult],
        *,
        quiet: bool = False,
    ) -> IndexResult:
        """The index of `data` with `result`'s layout, the user's arrangement on top and, for a
        drive channel, statuses from the manifest. `quiet`: for another use than the session's
        own (an export kept up to date), it changes nothing of the session and prints nothing."""
        from tgdl.indexer.pipeline import build_entries, resolve_status
        from tgdl.store.arrangement import apply_to_entries, placements

        index = build_entries(data.messages, result, data.out_dir, media_filter)
        if not index.candidates:
            index.candidates = list(candidates)
        # The user's own folders (tree picker, "arrange") go on top of the strategy's layout.
        index.base_layout = placements(index.entries, data.out_dir)
        ops = self.arrangement(data.out_dir).ops_for(result.strategy)
        if ops:
            moved = apply_to_entries(index.entries, data.out_dir, ops)
            for entry in moved:
                entry.status = resolve_status(entry)
            index.arranged = len(moved)
        if data.drive:
            if quiet:
                self.remote_statuses(data, index)
            else:
                self._apply_remote_status(data, index)
        return index

    def record(self, data: ChannelData, index: IndexResult) -> None:
        """`AppStore.record`, then the exports of the channel that tgdl keeps up to date are
        made again when what they describe changed (`tgdl.app.exports.refresh_exports`)."""
        super().record(data, index)
        from tgdl.app.exports import refresh_exports

        refresh_exports(self, data, index)

    def arrangement(self, out_dir: Path) -> Arrangement:
        """The user's stored arrangement of a channel (reading it creates nothing on disk)."""
        from tgdl.store.arrangement import Arrangement
        from tgdl.store.layout import META_DIR_NAME

        return Arrangement.load(out_dir / META_DIR_NAME)

    def save_arrangement(self, data: ChannelData, strategy: str, ops: Sequence[Any]) -> None:
        """Store `ops` as the arrangement of `strategy`; build the index again to see it."""
        from tgdl.store.arrangement import Arrangement
        from tgdl.store.layout import meta_dir

        arrangement = Arrangement.load(meta_dir(data.out_dir))
        arrangement.set(strategy, list(ops))
        arrangement.save()
        log.info("Arrangement of %s (%s): %d operation(s)", data.chat.id, strategy, len(ops))

    def move_part_files(self, before: Sequence[Entry], after: Sequence[Entry]) -> int:
        """Take unfinished downloads (`.part`) along when entries got new paths."""
        old = {e.msg.id: e.path for e in before}
        moved = 0
        for entry in after:
            src = old.get(entry.msg.id)
            if src is None or src == entry.path:
                continue
            part, target = src.with_name(src.name + ".part"), entry.path.with_name(entry.path.name + ".part")
            if part.is_file() and not target.exists():
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    part.replace(target)
                    moved += 1
                except OSError as exc:
                    log.warning("Could not move %s: %s", part, exc)
        return moved

    @staticmethod
    def choose_strategy(
        candidates: Sequence[StrategyResult], strategy_id: str | None = None, recorded: str = ""
    ) -> StrategyResult:
        """Explicit id → the strategy recorded in the manifest → the best-ranked one."""
        if not candidates:
            raise AppError("No indexing strategy produced a result for this channel.")
        by_id = {c.strategy: c for c in candidates}
        if strategy_id:
            if strategy_id not in by_id:
                available = ", ".join(by_id)
                raise AppError(
                    f"Strategy {strategy_id!r} does not apply to this channel. Applicable: {available}."
                )
            return by_id[strategy_id]
        if recorded and recorded in by_id:
            return by_id[recorded]
        return candidates[0]
