"""The user's own arrangement of a channel: folders created, renamed and moved in the tree.

An arrangement is an ordered list of operations replayed on top of the layout an indexing
strategy produced. Folder operations match by path, so files that arrive later in a renamed
or moved folder follow it; file operations match by message id. Operations that no longer
match anything (the channel changed, a message was deleted) do nothing. So do operations
whose names are not plain folder or file names, or whose fields are not what their kind
needs (`well_formed`): the file can be edited by hand, damaged or written by another
version, and nothing in it may place a file outside the channel folder, give it a name the
file system refuses, or stop the channel from opening.

It is stored in ``<channel>/.tgdl/arrangement.json``, one list of operations per indexing
strategy: under another strategy the folders are different ones, so each has its own.

Operations (JSON objects):

``{"op": "rename_dir", "path": [...], "name": "..."}``   rename the folder at `path`
``{"op": "move_dir", "path": [...], "to": [...]}``       move the folder at `path` into `to`
``{"op": "move", "ids": [...], "to": [...]}``            move these files into `to`
``{"op": "rename", "id": N, "name": "..."}``             rename one file
``{"op": "new_dir", "path": [...]}``                     an empty folder (no effect on files)
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tgdl.indexer.paths import safe_component
from tgdl.models import Entry
from tgdl.safetext import has_lone_surrogate
from tgdl.store.catalog import CSV_FILE_NAME, JSON_FILE_NAME, MARKDOWN_FILE_NAME
from tgdl.store.html_archive.build import ENTRY_FILE_NAME

log = logging.getLogger(__name__)

FILE_NAME = "arrangement.json"
VERSION = 1

Op = dict[str, Any]
#: Where one file goes: (folders below the channel folder, file name).
Placement = tuple[tuple[str, ...], str]


#: What one folder or file name cannot hold: path separators, the drive colon and the other
#: characters Windows refuses. The picker never writes them (`treepick.clean_name`).
_NOT_A_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _name(value: Any) -> str | None:
    """`value` when it is one usable path component, else None: no separator, and nothing
    that `safe_component` would have to change (a device name such as ``CON``, a dot or a
    space at the end, the metadata folder, an endless name)."""
    if not isinstance(value, str) or not value or value in (".", "..") or _NOT_A_NAME.search(value):
        return None
    return value if safe_component(value) == value else None


def _parts(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, list | tuple) or not all(_name(p) for p in value):
        return None
    return tuple(value)


def _id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def well_formed(op: Op) -> bool:
    """Whether `op` can be replayed: the fields its kind needs are there, names are plain
    names and ids are message ids. A kind this version does not know is left alone (it does
    nothing here and another version may want it back)."""
    kind = op.get("op")
    if kind == "rename_dir":
        return bool(_parts(op.get("path"))) and _name(op.get("name")) is not None
    if kind == "move_dir":
        return bool(_parts(op.get("path"))) and _parts(op.get("to") or []) is not None
    if kind == "move":
        ids = op.get("ids")
        return _parts(op.get("to") or []) is not None and isinstance(ids, list) and all(map(_id, ids))
    if kind == "rename":
        return _id(op.get("id")) and _name(op.get("name")) is not None
    if kind == "new_dir":
        return bool(_parts(op.get("path")))
    return isinstance(kind, str)


def _under(folder: tuple[str, ...], path: tuple[str, ...]) -> bool:
    """Whether `folder` is `path` or lies below it (names compared without case, as Windows does)."""
    if len(folder) < len(path):
        return False
    return all(a.casefold() == b.casefold() for a, b in zip(folder, path, strict=False))


def apply_ops(layout: Mapping[int, Placement], ops: Iterable[Op]) -> dict[int, Placement]:
    """`layout` (message id -> placement) after `ops`, in order. Malformed operations are skipped."""
    out = dict(layout)
    for op in ops:
        if not well_formed(op):
            continue
        kind = op.get("op")
        if kind == "rename_dir":
            path, name = _parts(op.get("path")), _name(op.get("name"))
            if not path or name is None:
                continue
            for key, (folder, file_name) in out.items():
                if _under(folder, path):
                    out[key] = ((*folder[: len(path) - 1], name, *folder[len(path) :]), file_name)
        elif kind == "move_dir":
            path, target = _parts(op.get("path")), _parts(op.get("to") or [])
            if not path or target is None or _under(target, path):
                continue  # a folder cannot go into itself
            for key, (folder, file_name) in out.items():
                if _under(folder, path):
                    out[key] = ((*target, *folder[len(path) - 1 :]), file_name)
        elif kind == "move":
            target = _parts(op.get("to") or [])
            ids = op.get("ids")
            if target is None or not isinstance(ids, list):
                continue
            for key in ids:
                if key in out:
                    out[key] = (target, out[key][1])
        elif kind == "rename":
            target_id, name = op.get("id"), _name(op.get("name"))
            if target_id in out and name is not None:
                out[target_id] = (out[target_id][0], name)
    return out


def _fold(parts: Iterable[str]) -> tuple[str, ...]:
    return tuple(p.casefold() for p in parts)


#: What the exports write in the channel folder itself (the offline copy: its entry page).
_OWN_FILES = frozenset(
    (name.casefold(),) for name in (MARKDOWN_FILE_NAME, JSON_FILE_NAME, CSV_FILE_NAME, ENTRY_FILE_NAME)
)


def resolve_clashes(layout: Mapping[int, Placement]) -> dict[int, Placement]:
    """Give every file its own path: a file landing on another file, on a folder, or on a
    file the exports write at the top of the channel folder, gets `` (2)``, `` (3)``... before
    its extension. Lower message ids keep their name."""
    # Each folder once, and its parents by slicing: folding every prefix of every file's
    # folder made deep trees quadratic.
    distinct = {_fold(folder) for folder in {folder for folder, _ in layout.values()}}
    folders = {folder[:n] for folder in distinct for n in range(1, len(folder) + 1)}
    used: set[tuple[str, ...]] = set(_OWN_FILES)
    out: dict[int, Placement] = {}
    for key in sorted(layout):
        folder, name = layout[key]
        stem, dot, ext = name.rpartition(".")
        if not dot or not stem:
            stem, ext = name, ""
        candidate, n = name, 1
        while (full := _fold((*folder, candidate))) in used or full in folders:
            n += 1
            candidate = f"{stem} ({n}).{ext}" if ext else f"{stem} ({n})"
        used.add(full)
        out[key] = (folder, candidate)
    return out


def placements(entries: Iterable[Entry], out_dir: Path) -> dict[int, Placement]:
    """The current placement of every entry that lies below `out_dir`."""
    layout: dict[int, Placement] = {}
    for entry in entries:
        try:
            parts = entry.path.relative_to(out_dir).parts
        except ValueError:
            continue
        if parts:
            layout[entry.msg.id] = (tuple(parts[:-1]), parts[-1])
    return layout


def apply_to_entries(entries: Sequence[Entry], out_dir: Path, ops: Sequence[Op]) -> list[Entry]:
    """Replay `ops` on the paths of `entries` (in place). Returns the entries that moved;
    their status is the caller's to refresh."""
    if not ops:
        return []
    before = placements(entries, out_dir)
    after = resolve_clashes(apply_ops(before, ops))
    moved: list[Entry] = []
    for entry in entries:
        key = entry.msg.id
        if key in after and after[key] != before[key]:
            folder, name = after[key]
            entry.path = out_dir.joinpath(*folder, name)
            moved.append(entry)
    return moved


@dataclass
class Arrangement:
    """The stored operations of one channel, kept per indexing strategy: the folders of
    another strategy are different folders, so each one has its own arrangement."""

    path: Path
    by_strategy: dict[str, list[Op]] = field(default_factory=dict)

    @classmethod
    def load(cls, meta_dir: Path) -> Arrangement:
        """Read ``meta_dir/arrangement.json``. A missing or unreadable file is an empty arrangement."""
        path = meta_dir / FILE_NAME
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls(path)
        except (OSError, ValueError, RecursionError) as exc:
            log.warning("Ignoring unreadable %s: %s", path, exc)
            return cls(path)
        stored = raw.get("strategies") if isinstance(raw, dict) else None
        if not isinstance(stored, dict):
            log.warning("Ignoring %s: unexpected content", path)
            return cls(path)
        by_strategy: dict[str, list[Op]] = {}
        for strategy, ops in stored.items():
            if isinstance(strategy, str) and isinstance(ops, list) and not has_lone_surrogate(strategy):
                # Half a surrogate pair names no file and could not be saved again: such an
                # operation is left out, like any other that is not an operation at all.
                kept = [
                    op
                    for op in ops
                    if isinstance(op, dict) and isinstance(op.get("op"), str) and not has_lone_surrogate(op)
                ]
                if kept:
                    by_strategy[strategy] = kept
        return cls(path, by_strategy)

    def ops_for(self, strategy: str) -> list[Op]:
        """The operations to replay for `strategy`: the stored ones that are well formed."""
        return [op for op in self.by_strategy.get(strategy, ()) if well_formed(op)]

    def set(self, strategy: str, ops: Sequence[Op]) -> None:
        if ops:
            self.by_strategy[strategy] = list(ops)
        else:
            self.by_strategy.pop(strategy, None)

    def save(self) -> None:
        """Write the file, or remove it when there is nothing left to keep."""
        if not self.by_strategy:
            self.path.unlink(missing_ok=True)
            return
        data = {"version": VERSION, "strategies": self.by_strategy}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)


__all__ = [
    "FILE_NAME",
    "Arrangement",
    "Op",
    "Placement",
    "apply_ops",
    "apply_to_entries",
    "placements",
    "resolve_clashes",
    "well_formed",
]
