"""The seventh layer of `App`: a new layout for the files that are already on the cloud drive."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from rich.text import Text

from tgdl.app.downloads import AppDownloads
from tgdl.app.types import MANIFEST_SAVE_INTERVAL, ChannelData

if TYPE_CHECKING:
    from tgdl.models import IndexResult
    from tgdl.ops.reorganize_remote import RemoteMove, RemoteMoveReport

log = logging.getLogger("tgdl.app")

#: Shown after a second Ctrl+C stopped the moves at once.
CANCELLED_NOTE = (
    "Moving the files on the drive was stopped at once: a file whose move was under way may already "
    "be in its new place while tgdl still has it in the old one. “Move the files on the drive to this "
    "layout”, on the channel's page, finds it where it is."
)


class AppDriveMoves(AppDownloads):
    """The seventh layer of `App`: moves the files of a drive channel to the current layout
    (the drive counterpart of `plan_reorganize` / `apply_reorganize`)."""

    # ─── reorganizing on the drive ────────────────────────────

    def drive_misplaced(self, data: ChannelData) -> int:
        """How many files on the drive the last index built puts somewhere else."""
        state = self._drive.get(data.chat.id)
        return max(0, state.elsewhere) if state is not None else 0

    def plan_drive_moves(self, data: ChannelData, index: IndexResult) -> list[RemoteMove]:
        """The files on the drive that `index` puts somewhere else than where they were
        sent to (another strategy, or another arrangement of the folders)."""
        from tgdl.ops.reorganize_remote import plan_remote_moves

        if not data.drive:
            return []
        return plan_remote_moves(index.entries, self.manifest(data.out_dir), data.out_dir)

    def drive_recorded_twice(self, data: ChannelData, index: IndexResult) -> list[RemoteMove]:
        """The files on the drive that `index` puts somewhere else but that more than one
        record of the manifest claims: `plan_drive_moves` leaves them where they are."""
        from tgdl.ops.reorganize_remote import recorded_twice

        if not data.drive:
            return []
        return recorded_twice(index.entries, self.manifest(data.out_dir), data.out_dir)

    async def apply_drive_moves(
        self, data: ChannelData, index: IndexResult, moves: Sequence[RemoteMove]
    ) -> RemoteMoveReport:
        """Move and rename the files on the drive itself (nothing is downloaded or sent
        again), record each one in the manifest as it lands, and name the folders left
        empty (they stay on the drive) and the files left where they are because several
        records claim them. Ctrl+C once stops after the file being moved, twice
        stops at once; either way the manifest says exactly what was moved. The statuses
        of the entries of `index` are updated (a file that is gone is pending again)."""
        from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

        from tgdl.ops.reorganize_remote import RemoteMoveReport, apply_remote_moves

        manifest = self.manifest(data.out_dir)
        folder_id = str(manifest.remote.get("folder_id") or "")
        twice = self.drive_recorded_twice(data, index)
        if not moves or not folder_id:
            return RemoteMoveReport(recorded_twice=twice)
        store = await self.remote_store()
        progress = Progress(
            TextColumn("{task.description}"),
            BarColumn(bar_width=30),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=self.console,
            transient=True,
        )
        task = progress.add_task("Moving files on the drive", total=len(moves))
        stopping = False

        def on_interrupt() -> bool:
            nonlocal stopping
            if stopping:
                return False
            stopping = True
            self.console.print(
                "[yellow]Stopping after the file being moved… "
                "(press Ctrl+C again to stop immediately)[/yellow]"
            )
            return True

        with self.interrupts.handler(on_interrupt), progress:
            try:
                report = await apply_remote_moves(
                    store,
                    folder_id,
                    moves,
                    manifest,
                    strategy=index.strategy.strategy,
                    on_progress=lambda done, total: progress.update(task, completed=done, total=total),
                    should_stop=lambda: stopping,
                    save_interval=MANIFEST_SAVE_INTERVAL,
                )
            except asyncio.CancelledError:
                # A request already sent finishes in its thread after the manifest was saved.
                self.screen.note(Text(CANCELLED_NOTE, style="yellow"))
                raise
        report.recorded_twice = twice
        self._apply_remote_status(data, index)
        log.info(
            "Reorganized %s on the drive: %d moved, %d missing, %d failed, %d not tried",
            data.chat.id,
            len(report.moved),
            len(report.missing),
            len(report.failed),
            len(report.not_tried),
        )
        return report
