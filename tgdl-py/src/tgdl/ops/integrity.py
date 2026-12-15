"""Integrity check of downloaded files (port of ``utils/integrity.js``, extended).

:func:`verify` compares each entry's file on disk with the expected size and updates
``entry.status``; :func:`delete_partial` removes partial files so they can be downloaded
again; :func:`clean_part_files` removes leftover ``*.part`` files of interrupted downloads.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from tgdl.models import Entry, EntryStatus
from tgdl.store.layout import META_DIR_NAME, disk_status

log = logging.getLogger(__name__)

PART_SUFFIX = ".part"


@dataclass
class IntegrityReport:
    checked: int = 0
    ok: list[Entry] = field(default_factory=list)
    partial: list[Entry] = field(default_factory=list)  # on disk, wrong size (or empty)
    missing: list[Entry] = field(default_factory=list)  # not on disk
    actual_sizes: dict[int, int] = field(default_factory=dict)  # msg_id -> on-disk size (partial)

    @property
    def all_ok(self) -> bool:
        return not self.partial and not self.missing

    @property
    def problems(self) -> list[Entry]:
        return [*self.partial, *self.missing]


def verify(entries: Iterable[Entry]) -> IntegrityReport:
    """Check every entry against the disk and set its status (DONE / PARTIAL / PENDING).

    Unknown expected size (0) → existence only (an empty file counts as partial).
    """
    report = IntegrityReport()
    for entry in entries:
        report.checked += 1
        status = disk_status(entry.path, entry.size)
        entry.status = status
        if status is EntryStatus.DONE:
            report.ok.append(entry)
        elif status is EntryStatus.PARTIAL:
            report.partial.append(entry)
            try:
                report.actual_sizes[entry.msg.id] = entry.path.stat().st_size
            except OSError:
                report.actual_sizes[entry.msg.id] = 0
        else:
            report.missing.append(entry)
    if report.partial:
        log.warning("%d of %d file(s) have an unexpected size", len(report.partial), report.checked)
    log.info(
        "Integrity: %d checked, %d ok, %d partial, %d missing",
        report.checked,
        len(report.ok),
        len(report.partial),
        len(report.missing),
    )
    return report


def delete_partial(entries: Iterable[Entry], failed: dict[int, str] | None = None) -> list[Entry]:
    """Delete the files of entries whose status is PARTIAL (run :func:`verify` first).

    Returns the entries that were reset to PENDING (ready to be downloaded again). Files that
    cannot be deleted are logged, keep the PARTIAL status and, when `failed` is given, are
    put there (message id -> why).
    """
    reset: list[Entry] = []
    for entry in entries:
        if entry.status is not EntryStatus.PARTIAL:
            continue
        try:
            entry.path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("Could not delete partial file %s: %s", entry.path, exc)
            if failed is not None:
                failed[entry.msg.id] = exc.strerror or str(exc)
            continue
        log.info("Deleted partial file %s", entry.path)
        entry.status = EntryStatus.PENDING
        reset.append(entry)
    return reset


def clean_part_files(channel_dir: Path, *, dry_run: bool = False) -> list[Path]:
    """Remove ``*.part`` leftovers of interrupted downloads under `channel_dir` (skipping
    the meta dir). Do not call while downloads are running. Returns the affected paths."""
    found = [
        p
        for p in channel_dir.rglob(f"*{PART_SUFFIX}")
        if p.is_file() and META_DIR_NAME not in p.relative_to(channel_dir).parts
    ]
    removed: list[Path] = []
    for p in sorted(found):
        if dry_run:
            removed.append(p)
            continue
        try:
            p.unlink()
            removed.append(p)
        except OSError as exc:
            log.warning("Could not delete %s: %s", p, exc)
    return removed
