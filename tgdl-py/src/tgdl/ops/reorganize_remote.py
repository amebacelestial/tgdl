"""Give files that are already on a cloud drive the paths of a new indexing.

The drive counterpart of `tgdl.ops.reorganize`. The manifest says where each uploaded file
is inside the channel's folder (`ManifestRecord.path` and `remote_id`); when the user picks
another strategy or arranges the folders, the entries carry new paths.
:func:`plan_remote_moves` lists the files whose place changed; :func:`apply_remote_moves`
moves and renames them on the storage itself (`RemoteStore.move`: no content is read or
sent), updates each record as soon as its own file is in place, and names the folders the
moves left empty.

Nothing outside the channel's folder is touched: files are addressed by the ids recorded in
the channel's manifest and destination folders are created below the channel's folder.
Folders are never removed: with Google Drive's ``drive.file`` scope a listing only shows what
tgdl created, so a folder that looks empty may hold the user's own files, and a folder in the
trash takes everything in it along (and is deleted for good after 30 days).
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING

from tgdl.models import Entry
from tgdl.remote.base import RemoteError, RemoteNotFoundError, RemoteUnavailableError
from tgdl.store.layout import META_DIR_NAME
from tgdl.store.manifest import Manifest, relative_posix, utc_now_iso

if TYPE_CHECKING:
    from tgdl.remote.base import RemoteListing, RemoteStore

log = logging.getLogger(__name__)

#: Seconds between two saves of the manifest while moves are running (it is always saved
#: at the end, whatever happened).
SAVE_INTERVAL = 15.0
#: Files in a row the storage could not be reached for (after its own retries) before the
#: run ends: the next ones would wait through the same retries only to fail the same way.
MAX_OUTAGES_IN_A_ROW = 3
CLASH = "another file already has this name in the destination folder"
STALE = "the manifest changed after the moves were planned"


@dataclass(frozen=True, slots=True)
class RemoteMove:
    msg_id: int
    remote_id: str
    src: str  # POSIX path inside the channel's folder: where the manifest says the file is
    dst: str  # POSIX path inside the channel's folder: where the index puts it


@dataclass
class RemoteMoveReport:
    moved: list[RemoteMove] = field(default_factory=list)
    #: Not found on the storage (deleted, in its trash, or no longer visible to this login):
    #: their records were dropped, so the files count as not downloaded.
    missing: list[RemoteMove] = field(default_factory=list)
    failed: list[tuple[RemoteMove, str]] = field(default_factory=list)  # move + reason
    #: Not tried: the run was stopped, or ended by `error`.
    not_tried: list[RemoteMove] = field(default_factory=list)
    #: POSIX paths of the folders the moves left with nothing tgdl can see in them (the
    #: topmost of them, sorted). They stay on the storage: they may hold the user's files.
    empty_folders: list[str] = field(default_factory=list)
    #: The error that ended the run early (login revoked...); "" otherwise.
    error: str = ""
    #: Left where they are: more than one record claims their file (`recorded_twice`).
    recorded_twice: list[RemoteMove] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.moved) + len(self.missing) + len(self.failed) + len(self.not_tried)


def _inside(path: str) -> bool:
    """Whether `path` is a relative POSIX path that stays inside the channel's folder."""
    if not path or PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute():
        return False
    parts = path.split("/")
    return all(part not in ("", ".", "..") for part in parts) and parts[0] != META_DIR_NAME


def plan_remote_moves(entries: Iterable[Entry], manifest: Manifest, channel_dir: Path) -> list[RemoteMove]:
    """Moves needed so that the files uploaded according to `manifest` end up where the
    entries are now.

    An entry gets a move when its record (by message id) points to an uploaded file of the
    entry's size under another path. Files that were never uploaded are not planned: they
    are simply sent to the new path. A file that more than one record claims (a manifest
    damaged by an older version) is never moved: `recorded_twice` lists those.
    """
    return _plan(entries, manifest, channel_dir)[0]


def recorded_twice(entries: Iterable[Entry], manifest: Manifest, channel_dir: Path) -> list[RemoteMove]:
    """The moves `plan_remote_moves` leaves out because more than one record of `manifest`
    claims their file: moving it for one message would take it from the other, and a plan
    would hold it twice. They stay where they are."""
    return _plan(entries, manifest, channel_dir)[1]


def _plan(
    entries: Iterable[Entry], manifest: Manifest, channel_dir: Path
) -> tuple[list[RemoteMove], list[RemoteMove]]:
    """(the moves, the moves of files that several records claim)."""
    claims = Counter(record.remote_id for record in manifest.remote_records)
    moves: list[RemoteMove] = []
    twice: list[RemoteMove] = []
    for entry in entries:
        record = manifest.get(entry.msg.id)
        if record is None or not record.remote_id:
            continue
        if entry.size and record.size != entry.size:
            continue  # another version of the file: it counts as not sent
        dst = relative_posix(entry.path, channel_dir)
        if record.path == dst:
            continue
        if not _inside(record.path) or not _inside(dst):
            log.warning("Refusing to move %s -> %s (outside the channel's folder)", record.path, dst)
            continue
        move = RemoteMove(entry.msg.id, record.remote_id, record.path, dst)
        (twice if claims[record.remote_id] > 1 else moves).append(move)
    if twice:
        log.warning("Not moving %d file(s) that several records claim", len({m.remote_id for m in twice}))
    log.info("Planned %d move(s) on the drive", len(moves))
    return moves, twice


def _split(path: str) -> tuple[tuple[str, ...], str]:
    *folders, name = path.split("/")
    return tuple(folders), name


def _key(folders: Sequence[str]) -> tuple[str, ...]:
    return tuple(part.casefold() for part in folders)


def _in_order(moves: Sequence[RemoteMove]) -> list[RemoteMove]:
    """`moves` with every file that sits where another one goes placed before that one, so
    a destination is free when its file arrives (files that trade places cannot be ordered;
    the storage holds two files of the same name for a moment)."""
    by_src = {move.src.casefold(): move for move in moves}
    placed: set[int] = set()
    ordered: list[RemoteMove] = []
    for move in moves:
        chain: list[RemoteMove] = []
        current: RemoteMove | None = move
        while current is not None and current.msg_id not in placed:
            placed.add(current.msg_id)
            chain.append(current)
            current = by_src.get(current.dst.casefold())
        ordered.extend(reversed(chain))
    return ordered


class _Tree:
    """Folder ids below the channel's folder, by path. Every folder is listed afresh the
    first time a run looks into it: the session's cache may be older than what the user did
    on the storage's own website."""

    def __init__(self, store: RemoteStore, root_id: str) -> None:
        self.store = store
        self.root_id = root_id
        self._ids: dict[tuple[str, ...], str] = {}
        self._fresh: set[str] = set()

    async def listing(self, folder_id: str) -> RemoteListing:
        listing = await self.store.listing(folder_id, refresh=folder_id not in self._fresh)
        self._fresh.add(folder_id)
        return listing

    async def folder(self, folders: Sequence[str], *, create: bool = False) -> str | None:
        """Id of the folder at `folders`; None when it does not exist (unless `create`)."""
        folder_id = self.root_id
        for depth, name in enumerate(folders, 1):
            key = _key(folders[:depth])
            known = self._ids.get(key)
            if known is None:
                known = (await self.listing(folder_id)).folder(name)
                if known is None:
                    if not create:
                        return None
                    known = await self.store.ensure_folder(folder_id, name)
                    self._fresh.add(known)  # just created: known to be empty
                self._ids[key] = known
            folder_id = known
        return folder_id


async def _place(store: RemoteStore, tree: _Tree, move: RemoteMove, leaving: set[str]) -> str:
    """Put the file of `move` where it belongs. Returns "" when it is there, else why not."""
    src_folders, src_name = _split(move.src)
    dst_folders, dst_name = _split(move.dst)
    target = await tree.folder(dst_folders, create=True)
    assert target is not None
    occupant = (await tree.listing(target)).file(dst_name, move.remote_id)
    if occupant is not None and occupant.id == move.remote_id and occupant.name == dst_name:
        return ""  # already in place: an earlier run moved it and could not record it
    if occupant is not None and occupant.id != move.remote_id and occupant.id not in leaving:
        return CLASH
    # The folder the file leaves is only passed on when a fresh listing shows the file in
    # it; otherwise the store looks up where the file really is.
    parent = await tree.folder(src_folders)
    if parent is not None:
        found = (await tree.listing(parent)).file(src_name, move.remote_id)
        if found is None or found.id != move.remote_id:
            parent = None
    await store.move(move.remote_id, target, name=dst_name, parent_id=parent)
    return ""


async def _find_emptied(store: RemoteStore, tree: _Tree, report: RemoteMoveReport) -> None:
    """Name the folders the moved files were in that a fresh listing shows empty, or holding
    only such folders (then their parents, never the channel's folder itself). Only the
    topmost of them are reported; none is removed."""
    candidates: dict[tuple[str, ...], tuple[str, ...]] = {}
    for move in report.moved:
        folders = _split(move.src)[0]
        if folders:
            candidates.setdefault(_key(folders), folders)
    empty: dict[tuple[str, ...], tuple[str, ...]] = {}
    empty_ids: set[str] = set()
    while candidates:
        depth = max(len(key) for key in candidates)
        level = [candidates.pop(key) for key in [k for k in candidates if len(k) == depth]]
        for folders in level:
            try:
                folder_id = await tree.folder(folders)
                if folder_id is None:
                    continue
                listing = await store.listing(folder_id, refresh=True)
            except RemoteError as exc:
                # Only a note for the user is lost; do not insist with the others.
                log.warning("Could not look into the folder %s: %s", "/".join(folders), exc)
                return
            if listing.files or not empty_ids.issuperset(listing.folder_ids):
                continue
            empty[_key(folders)] = folders
            empty_ids.add(folder_id)
            if depth > 1:
                candidates.setdefault(_key(folders[:-1]), folders[:-1])
    topmost = [folders for key, folders in empty.items() if key[:-1] not in empty]
    report.empty_folders = sorted("/".join(folders) for folders in topmost)


async def apply_remote_moves(
    store: RemoteStore,
    folder_id: str,
    moves: Sequence[RemoteMove],
    manifest: Manifest,
    *,
    strategy: str | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    should_stop: Callable[[], bool] | None = None,
    save_interval: float = SAVE_INTERVAL,
) -> RemoteMoveReport:
    """Execute `moves` inside the channel's folder `folder_id` and update `manifest`.

    One file after the other: the destination folders are created as needed, the file is
    moved and renamed, and only then its record gets the new path (and `strategy`). A file
    the storage does not find is reported in `missing` and its record dropped; a
    destination name taken by another file, or an error of the storage, leaves the file
    and its record as they were (`failed`). An error that would repeat for every file
    (login revoked), or the storage being unreachable for `MAX_OUTAGES_IN_A_ROW` files in a
    row, ends the run (`error`, `not_tried`). `should_stop` is asked before each file. The
    manifest is saved every `save_interval` seconds and at the end, also when the run is
    interrupted, so it always describes what is on the storage.
    """
    report = RemoteMoveReport()
    ordered = _in_order(moves)
    tree = _Tree(store, folder_id)
    leaving = {move.remote_id for move in ordered}  # files still to be moved away
    saved_at = time.monotonic()
    outages = 0  # in a row
    try:
        for done, move in enumerate(ordered):
            if should_stop is not None and should_stop():
                report.not_tried = ordered[done:]
                break
            leaving.discard(move.remote_id)
            record = manifest.get(move.msg_id)
            current = record is not None and (record.remote_id, record.path) == (move.remote_id, move.src)
            try:
                problem = await _place(store, tree, move, leaving) if current else STALE
            except RemoteNotFoundError:
                log.warning("%s was not found on the drive", move.src)
                manifest.forget(move.msg_id)
                report.missing.append(move)
                outages = 0
            except RemoteError as exc:
                log.warning("Could not move %s -> %s: %s", move.src, move.dst, exc)
                report.failed.append((move, str(exc)))
                outages = outages + 1 if isinstance(exc, RemoteUnavailableError) else 0
                if not exc.retryable or outages >= MAX_OUTAGES_IN_A_ROW:
                    report.error = str(exc)
                    report.not_tried = ordered[done + 1 :]
                    break
            else:
                outages = 0
                if problem or record is None:
                    log.warning("Not moving %s -> %s: %s", move.src, move.dst, problem)
                    report.failed.append((move, problem))
                else:
                    record.path = move.dst
                    record.updated_at = utc_now_iso()
                    if strategy is not None:
                        record.strategy = strategy
                    report.moved.append(move)
            if on_progress is not None:
                on_progress(done + 1, len(ordered))
            if time.monotonic() - saved_at >= save_interval:
                manifest.save()
                saved_at = time.monotonic()
        if report.moved and not report.error:
            await _find_emptied(store, tree, report)
    finally:
        if strategy is not None and report.moved:
            manifest.strategy = strategy
        manifest.save()
    log.info(
        "Drive reorganize: %d moved, %d missing, %d failed, %d not tried, %d empty folder(s) left",
        len(report.moved),
        len(report.missing),
        len(report.failed),
        len(report.not_tried),
        len(report.empty_folders),
    )
    return report


__all__ = ["RemoteMove", "RemoteMoveReport", "apply_remote_moves", "plan_remote_moves", "recorded_twice"]
