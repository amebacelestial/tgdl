"""The tree picker's model: the tree, what is chosen in it and how it was rearranged.

Nothing here knows about the terminal.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tgdl.indexer.paths import EXTRAS_DIR, safe_component, safe_file_name
from tgdl.indexer.text import fold
from tgdl.models import Entry, EntryStatus
from tgdl.store.arrangement import Op, Placement, apply_ops, placements, resolve_clashes
from tgdl.ui import plural
from tgdl.ui.tree import build_folder_tree

SELECT = "select"
ARRANGE = "arrange"

#: Trees with more rows than this start with their folders closed.
OPEN_ROWS = 150
UNDO_LIMIT = 200

_ILLEGAL = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_SPACES = re.compile(r"\s+")


def clean_name(raw: str) -> str:
    """A name the user typed, without what a file system refuses."""
    return _SPACES.sub(" ", _ILLEGAL.sub(" ", raw)).strip(" .")


def _key(parts: Iterable[str]) -> tuple[str, ...]:
    """Folder path as the file system sees it (Windows ignores case)."""
    return tuple(p.casefold() for p in parts)


@dataclass(eq=False)
class Item:
    """One file line: a single entry, or every part of a split archive."""

    key: int  # message id of the first entry
    entries: list[Entry]
    order: int  # position in the channel
    archive_key: str | None = None

    @property
    def ids(self) -> list[int]:
        return [e.msg.id for e in self.entries]

    @property
    def pending(self) -> bool:
        return any(e.status is not EntryStatus.DONE for e in self.entries)

    @property
    def size(self) -> int:
        """Bytes choosing this item would download."""
        return sum(e.size for e in self.entries if e.status is not EntryStatus.DONE)

    @property
    def status(self) -> EntryStatus:
        statuses = {e.status for e in self.entries}
        for status in (EntryStatus.FAILED, EntryStatus.PARTIAL, EntryStatus.PENDING):
            if status in statuses:
                return status
        return EntryStatus.DONE


class _Dir:
    __slots__ = (
        "chosen",
        "chosen_size",
        "dirs",
        "files",
        "items",
        "name",
        "order",
        "partial",
        "path",
        "pending",
    )

    def __init__(self, name: str, path: tuple[str, ...]) -> None:
        self.name = name
        self.path = path
        self.dirs: dict[str, _Dir] = {}
        self.items: list[Item] = []
        self.order = 1 << 62
        self.files = 0
        self.pending = 0
        self.chosen = 0
        self.chosen_size = 0
        self.partial = 0  # chosen items of which only some parts are chosen

    def child(self, name: str) -> _Dir:
        node = self.dirs.get(name.casefold())
        if node is None:
            node = self.dirs[name.casefold()] = _Dir(name, (*self.path, name))
        return node

    def sorted_dirs(self) -> list[_Dir]:
        return sorted(self.dirs.values(), key=lambda d: (d.name == EXTRAS_DIR, d.order))


@dataclass
class Row:
    """One visible line of the tree."""

    kind: str  # "root" | "dir" | "file"
    depth: int
    path: tuple[str, ...]  # a folder: its own path; a file: the folder it is in
    name: str
    item: Item | None = None
    open: bool = False
    files: int = 0  # folders: files below
    pending: int = 0  # folders: files below still to download
    chosen: int = 0  # folders: how many of those are chosen
    size: int = 0  # folders: bytes chosen below; files: bytes to download
    state: str = "none"  # "all" | "some" | "none" | "done"
    marked: bool = False

    @property
    def ident(self) -> tuple[Any, ...]:
        return ("f", self.item.key) if self.item is not None else ("d", _key(self.path))


@dataclass
class _Snapshot:
    chosen: frozenset[int]
    stored: tuple[Op, ...]
    ops: tuple[Op, ...]
    closed: frozenset[tuple[str, ...]]
    partial: dict[int, frozenset[int]] = field(default_factory=dict)


@dataclass
class PickResult:
    """What the picker hands back. `confirmed` is False when the user went back."""

    confirmed: bool
    chosen: list[Entry]
    ops: list[Op]  # the whole arrangement to store (earlier operations included)
    arranged: bool  # whether the arrangement changed in this visit
    chosen_ids: set[int] = field(default_factory=set)


class TreeModel:
    """The tree, what is chosen in it and how it was rearranged."""

    def __init__(
        self,
        entries: Sequence[Entry],
        out_dir: Path,
        *,
        title: str = "",
        chosen: Iterable[int] | None = None,
        base: Mapping[int, Placement] | None = None,
        stored: Sequence[Op] = (),
        can_choose: bool = True,
    ) -> None:
        self.title = title or out_dir.name
        self.can_choose = can_choose
        self.mode = SELECT if can_choose else ARRANGE
        self._entries = list(entries)
        #: The strategy's own layout (before any arrangement) and the stored operations.
        self._base: dict[int, Placement] = dict(base) if base is not None else placements(entries, out_dir)
        for entry in entries:
            self._base.setdefault(entry.msg.id, ((), entry.path.name))
        self._stored: tuple[Op, ...] = tuple(stored) if base is not None else ()
        self._initial_stored = self._stored
        self._ops: tuple[Op, ...] = ()
        self.items: list[Item] = []
        self._item_of: dict[int, Item] = {}
        self._build_items(out_dir)
        self.layout: dict[int, Placement] = {}
        self.chosen: set[int] = set()
        #: Chosen items of which only some pending parts are chosen (a split archive that a
        #: choice made outside the tree cut through): item key -> the ids of those parts.
        #: Touching the item makes it whole or drops it.
        self._partial: dict[int, frozenset[int]] = {}
        #: The ids the tree opened with: what it hands back while no tick has changed.
        self._given: frozenset[int] = frozenset(chosen or ())
        for item in self.items:
            pending = {e.msg.id for e in item.entries if e.status is not EntryStatus.DONE}
            picked = pending & self._given
            if picked:
                self.chosen.add(item.key)
                if picked != pending:
                    self._partial[item.key] = frozenset(picked)
        self._initial_choice = (frozenset(self.chosen), dict(self._partial))
        self.marked: set[tuple[Any, ...]] = set()
        self.closed: set[tuple[str, ...]] = set()
        self.filter = ""
        self.rows: list[Row] = []
        self.cursor = 0
        self.message = ""
        self._undo: list[_Snapshot] = []
        self._redo: list[_Snapshot] = []
        self._relayout()
        self._refresh()
        if len(self._all_rows()) > OPEN_ROWS:
            self.collapse_all()

    # ─── construction ─────────────────────────────────────────

    def _build_items(self, out_dir: Path) -> None:
        """Group split archives the way the static tree does: per folder of the layout shown."""
        order = {id(e): n for n, e in enumerate(self._entries)}
        stack = [build_folder_tree(self._entries, out_dir)]
        while stack:
            node = stack.pop()
            stack.extend(node.folders.values())
            for file in node.files:
                first = file.entries[0]
                item = Item(first.msg.id, list(file.entries), order[id(first)], file.archive_key)
                self.items.append(item)
        self.items.sort(key=lambda i: i.order)
        self._item_of = {i.key: i for i in self.items}

    def _relayout(self) -> None:
        self.layout = resolve_clashes(apply_ops(self._base, (*self._stored, *self._ops)))

    def _declared(self) -> list[tuple[str, ...]]:
        """Folders the user created, wherever later operations took them."""
        dirs: list[tuple[str, ...]] = []
        for op in (*self._stored, *self._ops):
            kind, path = op.get("op"), tuple(op.get("path") or ())
            if kind == "new_dir" and path:
                dirs.append(path)
            elif kind == "rename_dir" and path:
                dirs = [
                    (*d[: len(path) - 1], op["name"], *d[len(path) :])
                    if _key(d[: len(path)]) == _key(path)
                    else d
                    for d in dirs
                ]
            elif kind == "move_dir" and path:
                target = tuple(op.get("to") or ())
                dirs = [
                    (*target, *d[len(path) - 1 :]) if _key(d[: len(path)]) == _key(path) else d for d in dirs
                ]
        return dirs

    def _tree(self) -> _Dir:
        root = _Dir(self.title, ())
        for item in self.items:
            folder, _name = self.layout[item.key]
            node = root
            for part in folder:
                node = node.child(part)
                node.order = min(node.order, item.order)
            node.items.append(item)
        for n, path in enumerate(self._declared()):
            node = root
            for part in path:
                node = node.child(part)
                node.order = min(node.order, (1 << 61) + n)  # empty folders come last
        self._count(root)
        return root

    def _count(self, node: _Dir) -> None:
        node.files = len(node.items)
        node.pending = sum(1 for i in node.items if i.pending)
        chosen = [i for i in node.items if i.key in self.chosen]
        node.chosen = len(chosen)
        node.chosen_size = sum(self._chosen_size(i) for i in chosen)
        node.partial = sum(1 for i in chosen if i.key in self._partial)
        for sub in node.dirs.values():
            self._count(sub)
            node.files += sub.files
            node.pending += sub.pending
            node.chosen += sub.chosen
            node.chosen_size += sub.chosen_size
            node.partial += sub.partial

    def _chosen_size(self, item: Item) -> int:
        """Bytes the chosen item would download: all of it, or its chosen parts."""
        parts = self._partial.get(item.key)
        if parts is None:
            return item.size
        return sum(e.size for e in item.entries if e.msg.id in parts)

    # ─── rows ─────────────────────────────────────────────────

    def item_name(self, item: Item) -> str:
        if item.archive_key is not None:
            return f"{item.archive_key} ({plural(len(item.entries), 'part')})"
        return self.layout[item.key][1]

    def _matches(self, item: Item, needle: str) -> bool:
        folder, _ = self.layout[item.key]
        return needle in fold(self.item_name(item)) or any(needle in fold(part) for part in folder)

    def _dir_state(self, node: _Dir) -> str:
        if node.pending == 0:
            return "done" if node.files else "none"
        if node.chosen == 0:
            return "none"
        return "all" if node.chosen == node.pending and not node.partial else "some"

    def _dir_row(self, node: _Dir, depth: int, *, kind: str = "dir", is_open: bool = True) -> Row:
        row = Row(kind, depth, node.path, node.name, open=is_open)
        row.files, row.pending, row.chosen, row.size = node.files, node.pending, node.chosen, node.chosen_size
        row.state = self._dir_state(node)
        row.marked = row.ident in self.marked
        return row

    def _file_row(self, item: Item, depth: int, path: tuple[str, ...]) -> Row:
        row = Row("file", depth, path, self.item_name(item), item=item, size=item.size)
        if not item.pending:
            row.state = "done"
        elif item.key in self.chosen:
            row.state = "some" if item.key in self._partial else "all"
        row.marked = row.ident in self.marked
        return row

    def _all_rows(self, *, respect_closed: bool = False, filtered: bool = True) -> list[Row]:
        root = self._tree()
        needle = fold(self.filter) if filtered else ""
        rows = [self._dir_row(root, 0, kind="root")]
        # Each file is matched once and a folder is shown when a file below it matches:
        # asking every folder about all the files below it made deep trees quadratic.
        matching = {i.key for i in self.items if self._matches(i, needle)} if needle else set()
        shown: set[int] = set()

        def mark(node: _Dir) -> bool:
            found = any(i.key in matching for i in node.items)
            for sub in node.dirs.values():
                found = mark(sub) or found
            if found:
                shown.add(id(node))
            return found

        if needle:
            mark(root)

        def walk(node: _Dir, depth: int) -> None:
            for sub in node.sorted_dirs():
                if needle and id(sub) not in shown:
                    continue
                is_open = bool(needle) or not respect_closed or _key(sub.path) not in self.closed
                rows.append(self._dir_row(sub, depth, is_open=is_open))
                if is_open:
                    walk(sub, depth + 1)
            for item in node.items:
                if not needle or item.key in matching:
                    rows.append(self._file_row(item, depth, node.path))

        walk(root, 1)
        return rows

    def _refresh(self, keep: tuple[Any, ...] | None = None) -> None:
        """Rebuild the visible rows, keeping the cursor on the same line when it still exists."""
        if keep is None and self.rows:
            keep = self.rows[min(self.cursor, len(self.rows) - 1)].ident
        self.rows = self._all_rows(respect_closed=True)
        if keep is not None:
            for n, row in enumerate(self.rows):
                if row.ident == keep:
                    self.cursor = n
                    break
        self.cursor = max(0, min(self.cursor, len(self.rows) - 1))

    @property
    def current(self) -> Row:
        return self.rows[self.cursor]

    # ─── moving around ────────────────────────────────────────

    def move(self, delta: int) -> None:
        self.cursor = max(0, min(self.cursor + delta, len(self.rows) - 1))

    def go_to(self, index: int) -> None:
        self.cursor = max(0, min(index, len(self.rows) - 1))

    def _is_closed(self, row: Row) -> bool:
        return row.kind == "dir" and not row.open

    def open_row(self) -> None:
        """→: open a closed folder, or step into an open one."""
        row = self.current
        if row.kind == "dir" and not row.open:
            self.closed.discard(_key(row.path))
            self._refresh()
        elif row.kind != "file" and self.cursor + 1 < len(self.rows):
            self.move(1)

    def close_row(self) -> None:
        """←: close an open folder, or jump to the folder that holds this line."""
        row = self.current
        if row.kind == "dir" and row.open and not self.filter:
            self.closed.add(_key(row.path))
            self._refresh()
            return
        parent = row.path if row.kind == "file" else row.path[:-1]
        for n in range(self.cursor - 1, -1, -1):
            other = self.rows[n]
            if other.kind != "file" and _key(other.path) == _key(parent):
                self.cursor = n
                return

    def toggle_fold(self) -> None:
        row = self.current
        if row.kind != "dir":
            return
        if row.open:
            self.close_row()
        else:
            self.open_row()

    def expand_all(self) -> None:
        self.closed.clear()
        self._refresh()

    def collapse_all(self) -> None:
        self.closed = {_key(r.path) for r in self._all_rows(filtered=False) if r.kind == "dir"}
        self.cursor = 0
        self._refresh(keep=("d", ()))

    def set_filter(self, text: str) -> None:
        self.filter = text.strip()
        self._refresh()

    # ─── undo ─────────────────────────────────────────────────

    def _snapshot(self) -> _Snapshot:
        return _Snapshot(
            frozenset(self.chosen), self._stored, self._ops, frozenset(self.closed), dict(self._partial)
        )

    def _remember(self) -> None:
        self._undo.append(self._snapshot())
        del self._undo[:-UNDO_LIMIT]
        self._redo.clear()

    def _restore(self, snap: _Snapshot) -> None:
        self.chosen = set(snap.chosen)
        self._partial = dict(snap.partial)
        self._stored, self._ops = snap.stored, snap.ops
        self.closed = set(snap.closed)
        self.marked.clear()
        self._relayout()
        self._refresh()

    def undo(self) -> bool:
        if not self._undo:
            self.message = "Nothing to undo."
            return False
        self._redo.append(self._snapshot())
        self._restore(self._undo.pop())
        self.message = "Undone."
        return True

    def redo(self) -> bool:
        if not self._redo:
            self.message = "Nothing to redo."
            return False
        self._undo.append(self._snapshot())
        self._restore(self._redo.pop())
        self.message = "Redone."
        return True

    # ─── choosing ─────────────────────────────────────────────

    def _items_under(self, row: Row) -> list[Item]:
        """Files a row stands for, limited to what the filter shows."""
        needle = fold(self.filter)
        if row.item is not None:
            return [row.item]
        prefix = _key(row.path)
        return [
            i
            for i in self.items
            if _key(self.layout[i.key][0])[: len(prefix)] == prefix
            and (not needle or self._matches(i, needle))
        ]

    def _set_chosen(self, items: Iterable[Item], on: bool) -> int:
        keys = {i.key for i in items if i.pending}
        # Choosing completes a partly chosen item; dropping drops it whole.
        changed = (keys - self.chosen) | (keys & self._partial.keys()) if on else (keys & self.chosen)
        if not changed:
            return 0
        self._remember()
        if on:
            self.chosen |= changed
        else:
            self.chosen -= changed
        for key in changed:
            self._partial.pop(key, None)
        self._refresh()
        return len(changed)

    def toggle(self) -> None:
        """Space: choose/drop the file, or everything below the folder (arranging: mark it)."""
        row = self.current
        if self.mode == ARRANGE:
            self._toggle_mark(row)
            return
        items = [i for i in self._items_under(row) if i.pending]
        if not items:
            self.message = "Already downloaded." if row.files or row.item else "Nothing to choose here."
            return
        everything = all(i.key in self.chosen and i.key not in self._partial for i in items)
        self._set_chosen(items, not everything)

    def choose_all(self) -> None:
        self._set_chosen(self._items_under(self.rows[0]), True)

    def choose_none(self) -> None:
        self._set_chosen(self._items_under(self.rows[0]), False)

    def invert(self) -> None:
        items = [i for i in self._items_under(self.rows[0]) if i.pending]
        if not items:
            return
        self._remember()
        keys = {i.key for i in items}
        self.chosen ^= keys
        for key in keys:
            self._partial.pop(key, None)
        self._refresh()

    def chosen_entries(self) -> list[Entry]:
        keep = {
            id(e)
            for i in self.items
            if i.key in self.chosen
            for e in i.entries
            if i.key not in self._partial or e.msg.id in self._partial[i.key]
        }
        return [e for e in self._entries if id(e) in keep]

    @property
    def choice_changed(self) -> bool:
        """Whether a tick differs from what the tree opened with (an undone change is none)."""
        return (frozenset(self.chosen), self._partial) != self._initial_choice

    def summary(self) -> tuple[int, int, int]:
        """(files chosen, files that can be chosen, bytes chosen)."""
        pending = [i for i in self.items if i.pending]
        chosen = [i for i in pending if i.key in self.chosen]
        return len(chosen), len(pending), sum(self._chosen_size(i) for i in chosen)

    # ─── arranging ────────────────────────────────────────────

    def _toggle_mark(self, row: Row) -> None:
        if row.kind == "root":
            self.message = "The channel folder itself cannot be moved."
            return
        self.marked.symmetric_difference_update({row.ident})
        self._refresh()

    def _folder_here(self) -> tuple[str, ...]:
        """The folder the cursor points into: the folder itself, or the one holding the file."""
        return self.current.path

    def _dir_exists(self, path: tuple[str, ...]) -> bool:
        wanted = _key(path)
        return any(r.kind == "dir" and _key(r.path) == wanted for r in self._all_rows(filtered=False))

    def _commit(self, ops: Sequence[Op], keep: tuple[Any, ...] | None = None) -> None:
        self._remember()
        self._ops = (*self._ops, *ops)
        self.marked.clear()
        self._relayout()
        self._refresh(keep)

    def _marked_sources(self) -> tuple[list[Item], list[tuple[str, ...]]]:
        """Marked files and folders, without what already travels inside a marked folder."""
        marked = [r for r in self._all_rows(filtered=False) if r.ident in self.marked]  # tree order
        dirs = [r.path for r in marked if r.kind == "dir"]
        dirs = [d for d in dirs if not any(o != d and _key(d)[: len(o)] == _key(o) for o in dirs)]
        files = [
            r.item
            for r in marked
            if r.item is not None and not any(_key(r.path)[: len(d)] == _key(d) for d in dirs)
        ]
        return files, dirs

    def _move_ops(self, target: tuple[str, ...]) -> tuple[list[Op], str]:
        files, dirs = self._marked_sources()
        ops: list[Op] = []
        arriving: set[str] = set()
        for path in dirs:
            if _key(target)[: len(path)] == _key(path):
                return [], f"“{path[-1]}” cannot go into itself."
            if _key(path[:-1]) == _key(target):
                continue  # already there
            if self._dir_exists((*target, path[-1])) or path[-1].casefold() in arriving:
                return [], f"There is already a folder named “{path[-1]}” there."
            arriving.add(path[-1].casefold())
            ops.append({"op": "move_dir", "path": list(path), "to": list(target)})
        ids = [n for item in files if _key(self.layout[item.key][0]) != _key(target) for n in item.ids]
        if ids:
            ops.append({"op": "move", "ids": ids, "to": list(target)})
        return ops, ""

    def new_folder(self, raw: str) -> bool:
        """Create a folder where the cursor is and put the marked lines into it."""
        name = safe_component(clean_name(raw))
        if not clean_name(raw):
            self.message = "The folder needs a name."
            return False
        row = self.current
        # On a marked folder the group is made beside it (to hold it), not inside it.
        parent = row.path[:-1] if row.kind == "dir" and row.marked else self._folder_here()
        path = (*parent, name)
        if self._dir_exists(path):
            self.message = f"There is already a folder named “{name}” here."
            return False
        ops: list[Op] = [{"op": "new_dir", "path": list(path)}]
        moved, error = self._move_ops(path)
        if error:
            self.message = error
            return False
        count = len(self.marked)
        self.closed.discard(_key(path))
        self._commit([*ops, *moved], keep=("d", _key(path)))
        self.message = f"Created “{name}”" + (f" with {plural(count, 'item')}." if moved else ".")
        return True

    def move_marked(self) -> bool:
        """Move the marked lines into the folder under the cursor."""
        if not self.marked:
            self.message = "Mark what to move with Space first, then press m on the destination folder."
            return False
        target = self._folder_here()
        ops, error = self._move_ops(target)
        if error:
            self.message = error
            return False
        if not ops:
            self.message = "Those are already in this folder."
            return False
        count = len(self.marked)
        self._commit(ops)
        self.message = f"Moved {plural(count, 'item')} to “{target[-1] if target else self.title}”."
        return True

    def rename_default(self) -> str | None:
        """The text to start the rename prompt with, or None when the line cannot be renamed."""
        row = self.current
        if row.kind == "root":
            self.message = "The channel folder is named after the chat."
            return None
        if row.item is not None:
            if row.item.archive_key is not None:
                self.message = "The parts of a split archive keep their names."
                return None
            return Path(row.name).stem
        return row.name

    def rename(self, raw: str) -> bool:
        row = self.current
        if self.rename_default() is None:
            return False
        if not clean_name(raw):
            self.message = "The name cannot be empty."
            return False
        if row.item is not None:
            name = safe_file_name(clean_name(raw) + Path(row.name).suffix)
            if name == row.name:
                return False
            self._commit([{"op": "rename", "id": row.item.key, "name": name}])
            self.message = f"Renamed to “{self.item_name(row.item)}”."
            return True
        name = safe_component(clean_name(raw))
        if name == row.name:
            return False
        target = (*row.path[:-1], name)
        if _key(target) != _key(row.path) and self._dir_exists(target):
            self.message = f"There is already a folder named “{name}” here."
            return False
        was_closed = _key(row.path) in self.closed
        self.closed.discard(_key(row.path))
        if was_closed:
            self.closed.add(_key(target))
        self._commit([{"op": "rename_dir", "path": list(row.path), "name": name}], keep=("d", _key(target)))
        self.message = f"Renamed to “{name}”."
        return True

    def reset_arrangement(self) -> bool:
        """Back to the folders the indexing strategy made."""
        if not self._stored and not self._ops:
            self.message = "The folders are already as the strategy made them."
            return False
        self._remember()
        self._stored, self._ops = (), ()
        self.marked.clear()
        self._relayout()
        self._refresh()
        self.message = "Back to the strategy's own folders (u undoes this)."
        return True

    @property
    def arranged(self) -> bool:
        return self._stored != self._initial_stored or bool(self._ops)

    def operations(self) -> list[Op]:
        """The arrangement to store: every operation that still places a file."""
        return [op for op in (*self._stored, *self._ops) if op.get("op") != "new_dir"]

    def placement_of(self, entry: Entry) -> Placement | None:
        return self.layout.get(entry.msg.id)

    def result(self, confirmed: bool) -> PickResult:
        if self.choice_changed:
            chosen = self.chosen_entries()
            ids = {e.msg.id for e in chosen}
        else:
            # No tick changed: the choice is exactly the one the tree was given, not the
            # lines that show it (a line can stand for several files).
            ids = set(self._given)
            chosen = [e for e in self._entries if e.msg.id in ids]
        return PickResult(confirmed, chosen, self.operations(), self.arranged, ids)
