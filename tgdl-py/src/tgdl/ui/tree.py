"""Folder-tree preview of an index (rich Tree) and the derived table of contents.

The tree is built from `Entry.path` relative to the channel output folder. Split archives
(`x.part1.rar`, `x.7z.001`, `x.r00`, ...) inside one folder are collapsed into a single
"📦 name (N parts)" item, both here and in the interactive picker (`tgdl.ui.treepick`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from rich.console import Console, Group
from rich.table import Table
from rich.text import Text
from rich.tree import Tree

from tgdl.models import Entry, EntryStatus, TocNode
from tgdl.ui import fmt_size, plural

# ─── Split-archive detection (port of ../indexer/archive.js) ──

ARCHIVE_EXTS = frozenset(
    {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "lzma", "zst", "lz4", "tgz"}
    | {"tbz2", "txz", "cab", "iso", "img", "dmg", "jar", "war", "ear", "apk", "ipa"}
)

_SPLIT_NUMBERED = re.compile(r"^(.+\.([a-z0-9]+))\.(\d{2,4})$", re.IGNORECASE)  # x.7z.001
_SPLIT_PART = re.compile(r"^(.+?)\.part(\d+)\.([a-z0-9]+)$", re.IGNORECASE)  # x.part1.rar
_SPLIT_R = re.compile(r"^(.+?)\.r(\d{2,3})$", re.IGNORECASE)  # x.r00
_SPLIT_Z = re.compile(r"^(.+?)\.z(\d{2,3})$", re.IGNORECASE)  # x.z01


def split_archive_key(file_name: str) -> tuple[str, int] | None:
    """Group key and part number of a split-archive part, or None for anything else.

    'Album.part02.rar' -> ('Album.rar', 2); 'data.7z.001' -> ('data.7z', 1);
    'old.r01' -> ('old.rar', 1). Only archive base extensions are considered, like Node.
    """
    if m := _SPLIT_NUMBERED.match(file_name):
        if m.group(2).lower() in ARCHIVE_EXTS:
            return m.group(1), int(m.group(3))
        return None
    if m := _SPLIT_PART.match(file_name):
        ext = m.group(3).lower()
        if ext in ARCHIVE_EXTS:
            return f"{m.group(1)}.{ext}", int(m.group(2))
        return None
    if m := _SPLIT_R.match(file_name):
        return f"{m.group(1)}.rar", int(m.group(2))
    if m := _SPLIT_Z.match(file_name):
        return f"{m.group(1)}.zip", int(m.group(2))
    return None


# ─── Tree model ───────────────────────────────────────────────

#: Folder of media no strategy could place (`tgdl.indexer.paths.EXTRAS_DIR`).
EXTRAS_FOLDER = "_extras"


@dataclass
class FileItem:
    """One visible file: a single entry, or every part of a split archive."""

    name: str
    entries: list[Entry]
    archive_key: str | None = None

    @property
    def is_archive_group(self) -> bool:
        return self.archive_key is not None

    @property
    def total(self) -> int:
        return len(self.entries)

    @property
    def done(self) -> int:
        return sum(1 for e in self.entries if e.status is EntryStatus.DONE)

    @property
    def size(self) -> int:
        return sum(e.size for e in self.entries)

    @property
    def pending_size(self) -> int:
        return sum(e.size for e in self.entries if e.status is not EntryStatus.DONE)

    @property
    def label(self) -> str:
        if self.archive_key is not None:
            return f"📦 {self.archive_key} ({plural(len(self.entries), 'part')})"
        return self.name


@dataclass
class FolderNode:
    name: str
    folders: dict[str, FolderNode] = field(default_factory=dict)
    files: list[FileItem] = field(default_factory=list)
    total: int = 0
    done: int = 0
    pending_size: int = 0

    def walk_entries(self) -> Iterable[Entry]:
        for sub in self.folders.values():
            yield from sub.walk_entries()
        for item in self.files:
            yield from item.entries

    @property
    def pending(self) -> int:
        return self.total - self.done


def _relative_parts(path: Path, out_dir: Path) -> tuple[str, ...]:
    try:
        return path.relative_to(out_dir).parts
    except ValueError:
        return (str(path.parent), path.name)


def build_folder_tree(entries: Iterable[Entry], out_dir: Path) -> FolderNode:
    """Nest entries by folder (insertion order kept) and group split archives per folder."""
    root = FolderNode(name=out_dir.name or str(out_dir))
    raw_files: dict[int, tuple[FolderNode, list[Entry]]] = {}
    for entry in entries:
        parts = _relative_parts(entry.path, out_dir)
        node = root
        for part in parts[:-1]:
            node = node.folders.setdefault(part, FolderNode(name=part))
        raw_files.setdefault(id(node), (node, []))[1].append(entry)

    for node, folder_entries in raw_files.values():
        node.files = _group_files(folder_entries)
    if EXTRAS_FOLDER in root.folders:  # unclassified media: shown after the real sections
        root.folders[EXTRAS_FOLDER] = root.folders.pop(EXTRAS_FOLDER)
    _aggregate(root)
    return root


def _group_files(entries: list[Entry]) -> list[FileItem]:
    items: list[FileItem] = []
    groups: dict[str, tuple[FileItem, list[tuple[int, Entry]]]] = {}
    for entry in entries:
        name = entry.path.name
        split = split_archive_key(entry.msg.file_name or name) or split_archive_key(name)
        if split is None:
            items.append(FileItem(name=name, entries=[entry]))
            continue
        key, seq = split
        if key not in groups:
            item = FileItem(name=key, entries=[], archive_key=key)
            groups[key] = (item, [])
            items.append(item)
        groups[key][1].append((seq, entry))
    # Old-style multi-volume sets have a main volume named like the key ("x.rar" + "x.r00",
    # "x.zip" + "x.z01"): fold it into its group (first volume for rar, last one for zip).
    if groups:
        folded: list[FileItem] = []
        for item in items:
            group = None
            if not item.is_archive_group:
                original = item.entries[0].msg.file_name or item.name
                group = groups.get(original) or groups.get(item.name)
            if group is not None:
                seq = 10**6 if item.name.lower().endswith(".zip") else -1
                group[1].append((seq, item.entries[0]))
                continue
            folded.append(item)
        items = folded
    for item, parts in groups.values():
        item.entries = [e for _, e in sorted(parts, key=lambda p: p[0])]
    return items


def _aggregate(node: FolderNode) -> None:
    total = done = pending_size = 0
    for sub in node.folders.values():
        _aggregate(sub)
        total += sub.total
        done += sub.done
        pending_size += sub.pending_size
    for item in node.files:
        total += item.total
        done += item.done
        pending_size += item.pending_size
    node.total, node.done, node.pending_size = total, done, pending_size


# ─── Rendering ────────────────────────────────────────────────

_STATUS_STYLE: dict[EntryStatus, tuple[str, str, str]] = {
    # status: (icon, icon style, name style)
    EntryStatus.DONE: ("✔", "green", "dim"),
    EntryStatus.PENDING: ("↓", "cyan", ""),
    EntryStatus.PARTIAL: ("◐", "yellow", "yellow"),
    EntryStatus.FAILED: ("✖", "red", "red"),
}


def _folder_label(node: FolderNode) -> Text:
    label = Text.assemble(("📁 ", ""), (node.name, "bold"), (f"  {node.done}/{node.total} files", "grey62"))
    if node.pending_size:
        label.append(f" · {fmt_size(node.pending_size)} pending", style="cyan")
    return label


def _file_label(item: FileItem) -> Text:
    if item.is_archive_group:
        all_done = item.done == item.total
        label = Text.assemble(
            (item.label, "dim" if all_done else "bold"),
            (f"  {item.done}/{item.total} done", "grey62"),
        )
        if item.pending_size:
            label.append(f" · {fmt_size(item.pending_size)} pending", style="cyan")
        return label
    entry = item.entries[0]
    icon, icon_style, name_style = _STATUS_STYLE.get(entry.status, ("?", "", ""))
    label = Text.assemble((f"{icon} ", icon_style), (item.name, name_style))
    if entry.size:
        label.append(f"  {fmt_size(entry.size)}", style="grey50")
    if entry.status is EntryStatus.PARTIAL:
        label.append("  (partial)", style="yellow")
    elif entry.status is EntryStatus.FAILED:
        label.append("  (failed)", style="red")
    return label


def _more_files_label(items: Sequence[FileItem]) -> Text:
    count = sum(i.total for i in items)
    done = sum(i.done for i in items)
    pending_size = sum(i.pending_size for i in items)
    text = f"… {count} more {'file' if count == 1 else 'files'} ({done} done, {count - done} pending"
    if pending_size:
        text += f", {fmt_size(pending_size)}"
    return Text(text + ")", style="grey50 italic")


def _more_folders_label(nodes: Sequence[FolderNode]) -> Text:
    total = sum(n.total for n in nodes)
    done = sum(n.done for n in nodes)
    return Text(
        f"… {plural(len(nodes), 'more folder')} ({total} files, {total - done} pending)",
        style="grey50 italic",
    )


def _fill(branch: Tree, node: FolderNode, max_files: int, max_folders: int) -> None:
    subfolders = list(node.folders.values())
    for sub in subfolders[:max_folders]:
        _fill(branch.add(_folder_label(sub)), sub, max_files, max_folders)
    if len(subfolders) > max_folders:
        branch.add(_more_folders_label(subfolders[max_folders:]))
    shown = node.files if len(node.files) <= max_files else node.files[:max_files]
    for item in shown:
        branch.add(_file_label(item))
    if len(node.files) > len(shown):
        branch.add(_more_files_label(node.files[len(shown) :]))


def render_tree(
    entries: Sequence[Entry],
    out_dir: Path,
    *,
    max_files_per_folder: int = 15,
    max_subfolders: int = 60,
    title: str | None = None,
) -> Tree:
    """Rich tree of the planned layout: folders with done/total and pending size, file status.

    Folders with more than `max_files_per_folder` files show the first ones and a collapsed
    "… N more files" line; the same applies to subfolders beyond `max_subfolders`.
    """
    root = build_folder_tree(entries, out_dir)
    root_label = Text.assemble(("📁 ", ""), (title or root.name, "bold"))
    root_label.append(f"  {root.done}/{root.total} files", style="grey62")
    tree = Tree(root_label, guide_style="grey50")
    _fill(tree, root, max(1, max_files_per_folder), max(1, max_subfolders))
    return tree


@dataclass(frozen=True)
class TreeStats:
    total: int
    done: int
    pending: int
    pending_size: int
    archive_groups: int
    archive_parts: int


def tree_stats(entries: Sequence[Entry], out_dir: Path | None = None) -> TreeStats:
    root = build_folder_tree(entries, out_dir or Path("."))
    groups = parts = 0
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.folders.values())
        for item in node.files:
            if item.is_archive_group:
                groups += 1
                parts += item.total
    return TreeStats(
        total=root.total,
        done=root.done,
        pending=root.pending,
        pending_size=root.pending_size,
        archive_groups=groups,
        archive_parts=parts,
    )


def render_summary(
    entries: Sequence[Entry],
    *,
    duplicates: int = 0,
    collisions: int = 0,
    out_dir: Path | None = None,
) -> Text:
    """One-line summary: done, pending (+ size), split archives, duplicates, collisions."""
    stats = tree_stats(entries, out_dir)
    text = Text("  ")
    text.append("✔ ", style="green")
    text.append(f"{stats.done} downloaded", style="dim")
    text.append("   ")
    text.append("↓ ", style="cyan")
    text.append(f"{stats.pending} pending")
    if stats.pending_size:
        text.append(f" (~{fmt_size(stats.pending_size)})", style="grey62")
    if stats.archive_groups:
        text.append(f"   📦 {plural(stats.archive_groups, 'split archive')} ({stats.archive_parts} parts)")
    if duplicates:
        text.append(f"   {plural(duplicates, 'duplicate')} skipped", style="grey62")
    if collisions:
        text.append(f"   {plural(collisions, 'name collision')} resolved", style="grey62")
    return text


def render_outline(entries: Sequence[Entry], out_dir: Path, *, max_rows: int = 12) -> Table:
    """The top-level folders at a glance: one line each with done/total and what is pending.

    Folders beyond `max_rows` are summed up in one last line, so the outline always fits
    above a menu; the whole tree is `render_tree` (or the interactive picker).
    """
    root = build_folder_tree(entries, out_dir)
    table = Table.grid(padding=(0, 2))
    table.add_column(no_wrap=True, overflow="ellipsis", max_width=70)
    table.add_column(justify="right", style="grey62", no_wrap=True)
    table.add_column(style="cyan", no_wrap=True)

    def row(name: str, done: int, total: int, pending_size: int) -> None:
        if total and done == total:
            state = Text("downloaded", style="green")
        else:
            state = Text(f"{fmt_size(pending_size)} pending" if pending_size else f"{total - done} pending")
        table.add_row(Text(name), f"{done}/{total} files", state)

    folders = list(root.folders.values())
    shown = folders if len(folders) <= max_rows else folders[: max(1, max_rows - 1)]
    for node in shown:
        row(f"📁 {node.name}", node.done, node.total, node.pending_size)
    rest = folders[len(shown) :]
    if rest:
        total = sum(n.total for n in rest)
        done = sum(n.done for n in rest)
        row(f"…  {plural(len(rest), 'more folder')}", done, total, sum(n.pending_size for n in rest))
    if root.files:
        total = sum(i.total for i in root.files)
        done = sum(i.done for i in root.files)
        label = "at the top level" if folders else "(no folders)"
        row(
            f"📄 {plural(len(root.files), 'file')} {label}",
            done,
            total,
            sum(i.pending_size for i in root.files),
        )
    return table


def print_tree(
    entries: Sequence[Entry],
    out_dir: Path,
    *,
    duplicates: int = 0,
    collisions: int = 0,
    title: str | None = None,
    max_files_per_folder: int = 15,
    console: Console | None = None,
) -> None:
    """Print the tree followed by the summary line."""
    if console is None:
        from tgdl.log import console as shared_console

        console = shared_console
    tree = render_tree(entries, out_dir, max_files_per_folder=max_files_per_folder, title=title)
    summary = render_summary(entries, duplicates=duplicates, collisions=collisions, out_dir=out_dir)
    console.print(Group(Text(""), tree, Text(""), summary, Text("")))


# ─── Derived table of contents ────────────────────────────────


def _toc_media_total(node: TocNode) -> int:
    return len(node.media_ids) + sum(_toc_media_total(c) for c in node.children)


def _toc_label(node: TocNode) -> Text:
    label = Text(node.title or "(untitled)", style="bold" if node.children else "")
    total = _toc_media_total(node)
    direct = len(node.media_ids)
    if node.children and total != direct:
        label.append(f"  {plural(direct, 'file')}, {total} in total", style="grey62")
    elif total:
        label.append(f"  {plural(total, 'file')}", style="grey62")
    if node.msg_id is not None:
        label.append(f"  msg {node.msg_id}", style="dim")
    return label


def render_toc(toc: TocNode, *, max_children: int = 60, title: str | None = None) -> Tree:
    """Rich tree of a strategy's derived table of contents (`StrategyResult.toc`).

    Sections show their media counts (direct, and in total when they have subsections) and the
    anchoring message id, dimmed. Nodes with more than `max_children` children are collapsed.
    """
    root_label = _toc_label(toc)
    if title or not toc.title:
        root_label = Text.assemble(("📑 ", ""), (title or "Table of contents", "bold"))
        total = _toc_media_total(toc)
        if total:
            root_label.append(f"  {plural(total, 'file')}", style="grey62")
    tree = Tree(root_label, guide_style="grey50")

    def fill(branch: Tree, node: TocNode, depth: int) -> None:
        children = node.children
        for child in children[:max_children]:
            sub = branch.add(_toc_label(child))
            if depth < 30:  # guard against pathological depth
                fill(sub, child, depth + 1)
        if len(children) > max_children:
            rest = children[max_children:]
            files = sum(_toc_media_total(c) for c in rest)
            branch.add(
                Text(
                    f"… {plural(len(rest), 'more section')} ({plural(files, 'file')})", style="grey50 italic"
                )
            )

    fill(tree, toc, 0)
    return tree


def toc_size(toc: TocNode) -> int:
    """Number of sections below the root."""
    return sum(1 + toc_size(c) for c in toc.children)


__all__ = [
    "FileItem",
    "FolderNode",
    "TreeStats",
    "build_folder_tree",
    "print_tree",
    "render_outline",
    "render_summary",
    "render_toc",
    "render_tree",
    "split_archive_key",
    "toc_size",
    "tree_stats",
]
