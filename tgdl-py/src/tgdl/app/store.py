"""The second layer of `App`: the manifest, the SQLite catalog, exports and the files on the disk."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from rich.markup import escape

from tgdl.app.base import AppBase
from tgdl.app.types import ChannelData
from tgdl.models import Entry, EntryStatus

if TYPE_CHECKING:
    from tgdl.indexer.filters import MediaFilter
    from tgdl.models import IndexResult
    from tgdl.ops.integrity import IntegrityReport

log = logging.getLogger("tgdl.app")


class AppStore(AppBase):
    """The second layer of `App`: records the downloads (manifest and catalog), exports, and
    works on the files on the disk (verify, reorganize, `.part` leftovers)."""

    # ─── store ────────────────────────────────────────────────

    def record(self, data: ChannelData, index: IndexResult) -> None:
        """Update the manifest with downloaded files and rebuild the SQLite catalog."""
        from tgdl.store.catalog import export_sqlite

        manifest = self.manifest(data.out_dir)
        strategy = index.strategy.strategy
        recorded = 0
        if data.drive:
            # Uploads were recorded one by one as they finished (`_record_upload`); the records
            # of files already on the drive must keep the path they were uploaded to.
            recorded = len(manifest.remote_records)
        else:
            manifest.strategy = strategy
            for entry in index.entries:
                if entry.status is EntryStatus.DONE or (
                    entry.status is EntryStatus.PARTIAL and entry.msg.id in manifest
                ):
                    manifest.record(entry, data.out_dir, strategy=strategy)
                    recorded += 1
            manifest.save()
        try:
            export_sqlite(index, data.out_dir, data.messages, data.info)
        except Exception as exc:  # the catalog is a convenience; never lose a download over it
            log.warning("Could not update the SQLite catalog: %s", exc, exc_info=True)
            self.console.print(f"[yellow]Could not update the search catalog: {escape(str(exc))}[/yellow]")
        log.info("Manifest of %s: %d records updated (strategy %s)", data.chat.id, recorded, strategy)

    def export(
        self,
        data: ChannelData,
        index: IndexResult,
        formats: Sequence[str],
        media_filter: MediaFilter | None = None,
    ) -> dict[str, Path]:
        """Write the exports `formats` of `index`. Given the file types the index was built
        with, the exports are recorded and kept up to date from then on (`tgdl.app.exports`;
        `kept_up_to_date` says which)."""
        from tgdl.app.errors import AppError
        from tgdl.app.exports import remember_exports
        from tgdl.store.catalog import ExportError, export_all
        from tgdl.store.html_archive import ArchiveError

        try:
            paths = export_all(
                index, data.out_dir, data.messages, data.info, formats=list(formats), title=data.title
            )
        except (ArchiveError, ExportError) as exc:
            raise AppError(str(exc)) from exc
        try:
            self.kept_up_to_date = remember_exports(self, data, index, paths, media_filter)
        except Exception as exc:  # the exports are written; only keeping them up to date failed
            log.warning("The exports of %s were not recorded: %s", data.chat.id, exc, exc_info=True)
            self.kept_up_to_date = []
        return paths

    def verify(self, entries: Sequence[Entry]) -> IntegrityReport:
        from tgdl.ops.integrity import verify

        return verify(entries)

    def delete_partial(self, entries: Sequence[Entry], failed: dict[int, str] | None = None) -> list[Entry]:
        from tgdl.ops.integrity import delete_partial

        return delete_partial(entries, failed)

    def plan_reorganize(self, data: ChannelData, index: IndexResult) -> list[Any]:
        from tgdl.ops.reorganize import plan_moves

        return list(plan_moves(index.entries, self.manifest(data.out_dir), data.out_dir))

    def apply_reorganize(self, data: ChannelData, moves: Sequence[Any]) -> Any:
        """Move files (the manifest is updated afterwards by `record`)."""
        from tgdl.ops.reorganize import apply_moves

        return apply_moves(list(moves), channel_dir=data.out_dir)

    def refresh_statuses(self, entries: Sequence[Entry]) -> None:
        """Re-read every entry's status from the disk (after moves or deletions)."""
        from tgdl.ops.integrity import verify

        verify(entries)

    def part_leftovers(self, out_dir: Path, *, remove: bool = False) -> list[Path]:
        """`*.part` files left by interrupted downloads (deleted when `remove`). When
        `resumable_parts` is set they are what the next run continues from."""
        from tgdl.ops.integrity import clean_part_files

        return clean_part_files(out_dir, dry_run=not remove)
