"""Move already-downloaded files to the paths of a new indexing (port of ``utils/reorganizer.js``).

The manifest says where each message's file was saved; when the user switches strategy, the
new entries carry new paths. :func:`plan_moves` lists the files to move, :func:`apply_moves`
moves them (or only validates them with ``dry_run=True``) and removes the folders the moves
left empty. Afterwards, run ``ops.integrity.verify`` and re-record the entries in the manifest.
"""

from __future__ import annotations

import errno
import logging
import os
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from tgdl.models import Entry
from tgdl.store.layout import META_DIR_NAME
from tgdl.store.manifest import Manifest, ManifestRecord

log = logging.getLogger(__name__)

_ERROR_NOT_SAME_DEVICE = 17  # Windows


@dataclass(frozen=True, slots=True)
class Move:
    msg_id: int
    src: Path
    dst: Path


@dataclass
class MoveReport:
    ok: list[Move] = field(default_factory=list)  # moved (or, in a dry run, would be moved)
    failed: list[tuple[Move, str]] = field(default_factory=list)  # move + reason
    removed_dirs: list[Path] = field(default_factory=list)
    dry_run: bool = False

    @property
    def total(self) -> int:
        return len(self.ok) + len(self.failed)


def _key(p: Path) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _in_meta_dir(p: Path, channel_dir: Path) -> bool:
    try:
        return META_DIR_NAME in p.relative_to(channel_dir).parts
    except ValueError:
        return False


def plan_moves(entries: Iterable[Entry], manifest: Manifest, channel_dir: Path) -> list[Move]:
    """Moves needed so that files recorded in `manifest` end up at the entries' new paths.

    An entry gets a move when its manifest record (by message id, else by unique id) points
    to a different path, the old file exists and nothing exists at the new path yet.
    """
    by_uid: dict[str, ManifestRecord] = {r.unique_id: r for r in manifest.records if r.unique_id}
    used_records: set[int] = set()
    claimed_dst: set[str] = set()
    moves: list[Move] = []
    for entry in entries:
        rec = manifest.get(entry.msg.id)
        if rec is None and entry.msg.media is not None:
            rec = by_uid.get(entry.msg.media.unique_id)
        if rec is None or rec.msg_id in used_records:
            continue
        src, dst = rec.resolve(channel_dir), entry.path
        dst_key = _key(dst)
        if _key(src) == dst_key:
            continue
        if _in_meta_dir(src, channel_dir) or _in_meta_dir(dst, channel_dir):
            log.warning("Refusing to move %s -> %s (metadata folder)", src, dst)
            continue
        if not src.is_file():
            log.debug("Not moving message %d: %s does not exist", entry.msg.id, src)
            continue
        if dst.exists():
            log.debug("Not moving message %d: %s already exists", entry.msg.id, dst)
            continue
        if dst_key in claimed_dst:
            log.warning("Not moving %s: another file is already planned for %s", src, dst)
            continue
        used_records.add(rec.msg_id)
        claimed_dst.add(dst_key)
        moves.append(Move(entry.msg.id, src, dst))
    log.info("Planned %d move(s)", len(moves))
    return moves


def _move_file(src: Path, dst: Path) -> None:
    try:
        os.replace(src, dst)
    except OSError as exc:
        if exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == _ERROR_NOT_SAME_DEVICE:
            shutil.move(str(src), str(dst))
        else:
            raise


def _common_root(moves: Sequence[Move]) -> Path | None:
    try:
        return Path(os.path.commonpath([str(p) for m in moves for p in (m.src.parent, m.dst.parent)]))
    except ValueError:  # different drives, or relative and absolute paths mixed
        return None


def _remove_empty_dirs(dirs: Iterable[Path], root: Path) -> list[Path]:
    """rmdir each dir (and then its parents) while empty, stopping at `root` (never removed)
    and never touching the meta dir."""
    removed: list[Path] = []
    root_key = _key(root.resolve())
    for start in sorted({d for d in dirs}, key=lambda d: len(d.parts), reverse=True):
        cur = start
        while True:
            resolved = cur.resolve()
            if _key(resolved) == root_key:
                break
            try:
                rel = resolved.relative_to(root.resolve())
            except ValueError:
                break
            if META_DIR_NAME in rel.parts:
                break
            try:
                os.rmdir(cur)
            except OSError:  # not empty, missing or locked
                break
            removed.append(cur)
            cur = cur.parent
    return removed


def apply_moves(
    moves: Sequence[Move], *, dry_run: bool = False, channel_dir: Path | None = None
) -> MoveReport:
    """Execute `moves` (creating parent folders) and remove folders emptied by them.

    Folders are only removed below `channel_dir` (default: the deepest folder containing every
    source and destination), which itself is never removed, nor is the ``.tgdl`` meta dir.
    With ``dry_run=True`` nothing changes on disk; the report says what would happen.
    """
    report = MoveReport(dry_run=dry_run)
    planned_dst: set[str] = set()
    for move in moves:
        dst_key = _key(move.dst)
        if not move.src.is_file():
            report.failed.append((move, "source file not found"))
        elif move.dst.exists() or dst_key in planned_dst:
            report.failed.append((move, "destination already exists"))
        elif dry_run:
            planned_dst.add(dst_key)
            report.ok.append(move)
        else:
            try:
                move.dst.parent.mkdir(parents=True, exist_ok=True)
                _move_file(move.src, move.dst)
            except OSError as exc:
                log.warning("Could not move %s -> %s: %s", move.src, move.dst, exc)
                report.failed.append((move, str(exc)))
            else:
                log.debug("Moved %s -> %s", move.src, move.dst)
                report.ok.append(move)

    if not dry_run and report.ok:
        root = channel_dir if channel_dir is not None else _common_root(report.ok)
        if root is not None:
            report.removed_dirs = _remove_empty_dirs((m.src.parent for m in report.ok), root)
    log.info(
        "%s %d file(s), %d failed, %d empty folder(s) removed",
        "Would move" if dry_run else "Moved",
        len(report.ok),
        len(report.failed),
        len(report.removed_dirs),
    )
    return report
