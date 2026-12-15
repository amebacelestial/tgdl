"""Exports that keep themselves up to date (`tgdl.store.exports` holds the records).

- `remember_exports(app, data, index, paths, media_filter)` — `tgdl export` and *Export the
  index* on the channel page: record `INDEX.md`, `index.json`, `index.csv` and the offline copy
  just made, with what they were made with.
- `refresh_exports(app, data, index)` — called by `App.record` (after every download run,
  move of files and verify, where the search catalog is rebuilt too): the recorded exports whose
  channel records changed since they were made (`manifest_digest`) are made again, with their
  own options. Nothing happens when nothing changed, when no export is recorded, when the
  ``refresh_exports`` setting is off, or in a process that does not hold the library's lock
  (they are then made again by the next `record` that does).

The rule for the organization: an export made with the channel's own organization (the one its
files were downloaded with) follows the channel — after the files were moved to another
organization, it shows that one, not a layout no file is in any more; one made with another
organization on purpose (`--strategy by_date`) keeps it. The file types are always the ones it
was made with. A refresh never fails the run: a problem is one warning line, Ctrl+C stops the
refresh (`Interrupts.at_once`: the press goes no further, the session goes on) and what was not
made again is made again by the next `record`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from rich.text import Text

if TYPE_CHECKING:
    from tgdl.app.indexing import AppIndexing
    from tgdl.app.store import AppStore
    from tgdl.app.types import ChannelData
    from tgdl.indexer.filters import MediaFilter
    from tgdl.models import IndexResult, StrategyResult
    from tgdl.store.manifest import Manifest

log = logging.getLogger("tgdl.app")

#: How an export is named in messages.
LABELS = {"md": "INDEX.md", "json": "index.json", "csv": "index.csv", "html": "CHANNEL.html"}


def _channel_strategy(manifest: Manifest, index: IndexResult) -> str:
    """The channel's own organization: the one its files are recorded with, else the one tgdl
    would pick for it (the best ranked)."""
    if manifest.strategy:
        return manifest.strategy
    return index.candidates[0].strategy if index.candidates else index.strategy.strategy


def remember_exports(
    app: AppStore,
    data: ChannelData,
    index: IndexResult,
    paths: Mapping[str, Path],
    media_filter: MediaFilter | None,
) -> list[str]:
    """Record the exports in `paths` (format -> file) made from `index` with `media_filter`, so
    that tgdl keeps them up to date. Returns the formats recorded (none without a filter: what
    the export was made with is then unknown)."""
    if media_filter is None:
        return []
    from tgdl.store.exports import KEPT, ExportRecord, ExportRecords, file_digest, manifest_digest, now_iso
    from tgdl.store.layout import meta_dir

    manifest = app.manifest(data.out_dir)
    records = ExportRecords.load(meta_dir(data.out_dir))
    strategy = index.strategy.strategy
    follows = strategy == _channel_strategy(manifest, index)
    state = manifest_digest(manifest)
    kept: list[str] = []
    for fmt, path in paths.items():
        digest = file_digest(path) if fmt in KEPT else None
        if digest is None:
            continue
        records.exports[fmt] = ExportRecord(
            path.name, digest, strategy, follows, media_filter, state, now_iso()
        )
        kept.append(fmt)
    if kept:
        records.save()
    return kept


def refresh_exports(app: AppIndexing, data: ChannelData, index: IndexResult) -> None:
    """Make the recorded exports of `data` again when the files they describe changed (see the
    module docstring). Never raises an error."""
    try:
        _refresh(app, data, index)
    except Exception as exc:  # an export is a convenience: never lose a download over it
        log.warning("The exports of %s were not updated: %s", data.chat.id, exc, exc_info=True)
        app.screen.note(Text(f"The exports of this channel were not updated: {exc}", style="yellow"))


def _say(app: AppIndexing, text: str) -> None:
    app.screen.note(Text(text, style="yellow"))


def _refresh(app: AppIndexing, data: ChannelData, index: IndexResult) -> None:
    from tgdl.store.exports import FILE_NAME, KEPT, ExportRecords, file_digest, manifest_digest, now_iso
    from tgdl.store.layout import meta_dir
    from tgdl.store.lock import LOCK_FILE_NAME, holding

    meta = meta_dir(data.out_dir)
    if not app.settings.refresh_exports or not (meta / FILE_NAME).is_file():
        return
    records = ExportRecords.load(meta)
    if not records.exports:
        return
    manifest = app.manifest(data.out_dir)
    state = manifest_digest(manifest)
    stale = {fmt: record for fmt, record in records.exports.items() if record.manifest != state}
    if not stale:
        return  # nothing they describe changed
    if not holding(app.settings.data_dir / LOCK_FILE_NAME):
        # Another tgdl may be writing this channel: the next `record` that holds it does it.
        log.info("Exports of %s not updated: this tgdl does not hold the library's lock", data.chat.id)
        return
    due: dict[str, MediaFilter] = {}
    strategies: dict[str, str] = {}
    channel = _channel_strategy(manifest, index)
    for fmt, record in sorted(stale.items(), key=lambda item: KEPT.index(item[0])):  # the copy last
        digest = file_digest(data.out_dir / record.file)
        if digest is None:  # deleted by the user: an export that is not there is never made
            log.info("%s is gone: it is no longer kept up to date", record.file)
            del records.exports[fmt]
        elif digest != record.sha256:  # replaced or edited: not tgdl's any more
            _say(
                app,
                f"{record.file} was changed since tgdl wrote it, so tgdl no longer updates it; "
                "export it again to have it kept up to date.",
            )
            del records.exports[fmt]
        else:
            due[fmt] = record.types
            strategies[fmt] = channel if record.follows_channel else record.strategy
    if not due:
        records.save()
        return
    stop = _Stop()
    names = ", ".join(LABELS[fmt] for fmt in due)
    slow = " (the offline copy takes a while in a big channel)" if "html" in due else ""
    app.console.print(Text(f"Updating the exports of {data.title}: {names}{slow}…", style="grey62"))
    done: list[str] = []
    with app.interrupts.at_once(stop.take):
        built: dict[tuple[str, MediaFilter], IndexResult | None] = {}
        for fmt in due:
            if stop.asked:
                break
            key = (strategies[fmt], due[fmt])
            if key not in built:
                built[key] = _index(app, data, index, *key)
            fresh = built[key]
            if fresh is None:
                _say(
                    app,
                    f"{LABELS[fmt]} was made with the organization '{key[0]}', which no longer applies "
                    "to this channel: it was not updated.",
                )
                continue
            path = _export(app, fmt, data, fresh, stop)
            if path is None:
                continue
            record = records.exports[fmt]
            record.sha256 = file_digest(path) or record.sha256
            record.manifest = state
            record.made_at = now_iso()
            done.append(fmt)
    records.save()
    left = [LABELS[fmt] for fmt in due if fmt not in done]
    if stop.asked and left:
        _say(
            app,
            f"Updating the exports was stopped (Ctrl+C): {', '.join(left)} "
            f"{'is' if len(left) == 1 else 'are'} not up to date yet; tgdl updates "
            f"{'it' if len(left) == 1 else 'them'} after the next download, or run tgdl export.",
        )
    log.info("Exports of %s updated: %s", data.chat.id, ", ".join(LABELS[f] for f in done) or "none")


class _Stop:
    """Ctrl+C during a refresh: taken at once (the refresh is synchronous), looked at between
    exports and between the pages of the offline copy."""

    def __init__(self) -> None:
        self.asked = False

    def take(self) -> bool:
        self.asked = True
        return True

    def __call__(self) -> bool:
        return self.asked


def _index(
    app: AppIndexing, data: ChannelData, index: IndexResult, strategy: str, types: MediaFilter
) -> IndexResult | None:
    """The index the export was made with: its organization and file types, the user's
    arrangement, the statuses of now. None when that organization no longer applies."""
    candidates: list[StrategyResult] = list(index.candidates) or [index.strategy]
    result = next((c for c in candidates if c.strategy == strategy), None)
    if result is None:
        return None
    return app.build_index(data, result, types, candidates, quiet=True)


def _export(app: AppIndexing, fmt: str, data: ChannelData, index: IndexResult, stop: _Stop) -> Path | None:
    """Make one export again; None when it was stopped, or could not be made (one line)."""
    from tgdl.store.catalog import ExportError, ExportStopped, export_csv, export_json, export_markdown
    from tgdl.store.html_archive import ArchiveError, export_html

    try:
        if fmt == "md":
            return export_markdown(index, data.out_dir, data.title)
        if fmt == "json":
            return export_json(index, data.out_dir, data.info)
        if fmt == "csv":
            return export_csv(index, data.out_dir)
        return export_html(index, data.out_dir, data.messages, data.info, data.title, should_stop=stop)
    except ExportStopped:
        return None
    except (ExportError, ArchiveError, OSError, ValueError) as exc:
        log.warning("Could not update %s of %s: %s", LABELS[fmt], data.chat.id, exc)
        _say(app, f"Could not update {LABELS[fmt]}: {exc}")
        return None


__all__ = ["LABELS", "refresh_exports", "remember_exports"]
