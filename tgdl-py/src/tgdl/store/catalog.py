"""Index exports (INDEX.md, index.json, index.csv, catalog.sqlite) and catalog search.

- ``INDEX.md``, ``index.json`` and ``index.csv`` go to the channel folder.
- ``catalog.sqlite`` goes to the meta dir (``.tgdl``): tables ``channel``, ``messages`` (every
  message, including text-only ones), ``entries`` (indexed media), ``toc`` / ``toc_media``
  (the strategy's derived table of contents) and an FTS5 table ``fts`` over message text,
  caption, file names and folders (accent-insensitive).
- :func:`search` queries every ``<export_dir>/*/.tgdl/catalog.sqlite``. User text is turned
  into a safe FTS expression; when FTS5 is unavailable or the query cannot be expressed, it
  falls back to an accent/case-insensitive ``LIKE`` search.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import sqlite3
import unicodedata
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import cache
from pathlib import Path, PurePosixPath
from typing import Any

from tgdl.models import (
    ChannelInfo,
    Entry,
    EntryStatus,
    IndexResult,
    Message,
    StrategyResult,
    TocNode,
    channel_info_to_dict,
)
from tgdl.safetext import one_line, printable
from tgdl.store.layout import META_DIR_NAME, atomic_write_text, disk_status, meta_dir
from tgdl.store.manifest import Manifest, relative_posix

log = logging.getLogger(__name__)

MARKDOWN_FILE_NAME = "INDEX.md"
JSON_FILE_NAME = "index.json"
CSV_FILE_NAME = "index.csv"
CATALOG_FILE_NAME = "catalog.sqlite"
INDEX_FORMAT = "tgdl-index/1"
SCHEMA_VERSION = 1
FORMATS: tuple[str, ...] = ("md", "json", "csv", "sqlite", "html")

STATUS_ICONS: Mapping[EntryStatus, str] = {
    EntryStatus.DONE: "✅",
    EntryStatus.PENDING: "⬜",
    EntryStatus.PARTIAL: "⚠️",
    EntryStatus.FAILED: "❌",
}
#: Default snippet highlight markers (not rich markup, so they print safely).
HIGHLIGHT = ("«", "»")

_CSV_COLUMNS = ("msg_id", "date", "status", "size", "path", "folders", "caption", "file_name", "kind", "text")


class ExportError(Exception):
    """An export cannot be written without touching a downloaded file."""


class ExportStopped(Exception):
    """The export was asked to stop (Ctrl+C) before it was complete; what it wrote is whole."""


# ─── Small helpers ────────────────────────────────────────────


def human_size(n: int) -> str:
    """Bytes as a short human string (same thresholds as the Node ``fmtSize``)."""
    if not n or n <= 0:
        return "0 B"
    if n < 1024:
        return f"{n} B"
    if n < 1024**2:
        return f"{n / 1024:.1f} KB"
    if n < 1024**3:
        return f"{n / 1024**2:.1f} MB"
    return f"{n / 1024**3:.2f} GB"


def _iso(ts: int) -> str:
    """`ts` as an ISO 8601 UTC time; "" when there is none or it is not a date at all."""
    try:
        return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if ts else ""
    except (OverflowError, OSError, ValueError):
        return ""


def _now_local() -> datetime:
    return datetime.now().astimezone()


def _rel(entry: Entry, channel_dir: Path) -> str:
    return relative_posix(entry.path, channel_dir)


def _folders_text(entry: Entry) -> str:
    return " / ".join(f for f in entry.ctx.folders if f)


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted((_jsonable(v) for v in value), key=str)
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


@dataclass(slots=True)
class IndexSummary:
    entries: int = 0
    done: int = 0
    partial: int = 0
    pending: int = 0
    failed: int = 0
    total_size: int = 0
    downloaded_size: int = 0

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


def summarize(entries: Iterable[Entry]) -> IndexSummary:
    s = IndexSummary()
    for e in entries:
        s.entries += 1
        s.total_size += e.size
        if e.status is EntryStatus.DONE:
            s.done += 1
            s.downloaded_size += e.size
        elif e.status is EntryStatus.PARTIAL:
            s.partial += 1
        elif e.status is EntryStatus.FAILED:
            s.failed += 1
        else:
            s.pending += 1
    return s


def _strategy_dict(sr: StrategyResult) -> dict[str, Any]:
    return {
        "id": sr.strategy,
        "label": sr.label,
        "layout": sr.layout.value,
        "score": round(float(sr.score), 4),
        "classified": len(sr.contexts),
        "excluded": len(sr.excluded_ids),
        "stats": _jsonable(sr.stats),
        "notes": list(sr.notes),
    }


# ─── Table of contents ────────────────────────────────────────

_TOC_MAX_DEPTH = 64  # guards against pathological (or cyclic) trees


def _walk_toc(root: TocNode) -> Iterator[tuple[TocNode, int, int, int | None, int]]:
    """Pre-order walk: ``(node, node_id, depth, parent_id, position)``; ids start at 1."""
    counter = 0
    seen: set[int] = set()

    def visit(
        node: TocNode, depth: int, parent: int | None, position: int
    ) -> Iterator[tuple[TocNode, int, int, int | None, int]]:
        nonlocal counter
        if id(node) in seen or depth > _TOC_MAX_DEPTH:
            return
        seen.add(id(node))
        counter += 1
        node_id = counter
        yield node, node_id, depth, parent, position
        for i, child in enumerate(node.children):
            yield from visit(child, depth + 1, node_id, i)

    yield from visit(root, 0, None, 0)


def _toc_media_count(node: TocNode, depth: int = 0) -> int:
    if depth > _TOC_MAX_DEPTH:
        return 0
    return len(node.media_ids) + sum(_toc_media_count(c, depth + 1) for c in node.children)


def toc_to_dict(node: TocNode, depth: int = 0) -> dict[str, Any]:
    """Nested-object form of a table of contents (used by ``index.json``)."""
    return {
        "title": node.title,
        "msg_id": node.msg_id,
        "media_ids": list(node.media_ids),
        "children": [toc_to_dict(c, depth + 1) for c in node.children] if depth < _TOC_MAX_DEPTH else [],
    }


def _toc_markdown(root: TocNode) -> list[str]:
    top = root.children or [root]
    lines: list[str] = []
    for node in top:
        for sub, _node_id, depth, _parent, _pos in _walk_toc(node):
            count = _toc_media_count(sub)
            suffix = f" ({count} file{'s' if count != 1 else ''})" if count else ""
            lines.append(f"{'  ' * depth}- {_md(sub.title or '(untitled)')}{suffix}")
    return lines


# ─── Markdown ─────────────────────────────────────────────────

#: What Markdown reads as markup, and the "&" of a character reference ("&#x202e;").
_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>]|&(?=#?\w+;))")


def _md(text: str) -> str:
    """`text` as one line of plain Markdown text: a title cannot start lines of its own, and
    the document, which is read on a terminal too, holds no control characters."""
    return _MD_SPECIAL.sub(r"\\\1", one_line(text))


@dataclass
class _Node:
    dirs: dict[str, _Node] = field(default_factory=dict)
    files: list[tuple[str, Entry]] = field(default_factory=list)

    def totals(self) -> tuple[int, int]:
        count = len(self.files)
        size = sum(e.size for _, e in self.files)
        for child in self.dirs.values():
            c, s = child.totals()
            count += c
            size += s
        return count, size


def _build_tree(entries: Iterable[Entry], channel_dir: Path) -> _Node:
    root = _Node()
    for entry in entries:
        parts = PurePosixPath(_rel(entry, channel_dir)).parts
        if parts and parts[0] == "/":  # outside the channel dir: keep it readable
            parts = parts[1:]
        if not parts:
            continue
        node = root
        for part in parts[:-1]:
            node = node.dirs.setdefault(part, _Node())
        node.files.append((parts[-1], entry))
    return root


def render_markdown(
    result: IndexResult, channel_dir: Path, title: str | None = None, generated_at: datetime | None = None
) -> str:
    """The INDEX.md document as a string (see :func:`export_markdown`)."""
    title = title or channel_dir.name
    s = summarize(result.entries)
    sr = result.strategy
    when = (generated_at or _now_local()).strftime("%Y-%m-%d %H:%M")
    lines = [
        f"# {_md(title)}",
        "",
        f"- **Generated:** {when} by tgdl",
        f"- **Strategy:** {_md(sr.label)} (`{sr.strategy}`, {sr.layout.value} layout, score {sr.score:.2f})",
        f"- **Files:** {s.entries} — {s.done} downloaded, {s.partial} partial, {s.pending} pending"
        + (f", {s.failed} failed" if s.failed else ""),
        f"- **Size:** {human_size(s.total_size)} total, {human_size(s.downloaded_size)} downloaded",
    ]
    if result.duplicates or result.collisions:
        lines.append(
            f"- **Skipped duplicates:** {result.duplicates} · "
            f"**Name collisions resolved:** {result.collisions}"
        )
    lines += [
        "",
        "Legend: "
        + " · ".join(
            f"{STATUS_ICONS[st]} {label}"
            for st, label in (
                (EntryStatus.DONE, "downloaded"),
                (EntryStatus.PENDING, "pending"),
                (EntryStatus.PARTIAL, "partial (size mismatch)"),
                (EntryStatus.FAILED, "failed"),
            )
        ),
    ]
    if sr.toc is not None and (sr.toc.children or sr.toc.title):
        lines += ["", "## Table of contents", "", *_toc_markdown(sr.toc)]

    def render(node: _Node, depth: int, trail: tuple[str, ...]) -> None:
        if node.files:
            lines.append("")
        for name, entry in node.files:
            size_text = f" ({human_size(entry.size)})" if entry.size else ""
            lines.append(f"- {STATUS_ICONS.get(entry.status, '⬜')} {_md(name)}{size_text}")
        for name, child in node.dirs.items():
            path = (*trail, name)
            level = depth + 2
            heading = name if level <= 6 else "/".join(path[4:])  # keep deep levels unambiguous
            count, size = child.totals()
            lines.extend(
                [
                    "",
                    f"{'#' * min(level, 6)} 📁 {_md(heading)}",
                    "",
                    f"*{count} file{'s' if count != 1 else ''} · {human_size(size)}*",
                ]
            )
            render(child, depth + 1, path)

    if result.entries:
        render(_build_tree(result.entries, channel_dir), 0, ())
    else:
        lines += ["", "*No files matched the current filter.*"]
    return "\n".join(lines) + "\n"


def _check_not_a_download(path: Path, result: IndexResult, channel_dir: Path) -> None:
    """Stop before writing `path`, an export at the top of the channel folder, when a downloaded
    file is there: an entry of the index at that path, or a file the manifest records there (an
    earlier version of tgdl did not keep these names for the exports)."""
    if not path.exists():
        return
    name = path.name.casefold()
    if any(e.path.parent == channel_dir and e.path.name.casefold() == name for e in result.entries) or any(
        r.path.casefold() == name for r in Manifest.load(channel_dir / META_DIR_NAME).records
    ):
        raise ExportError(
            f"A downloaded file is stored at {path.name}, where the export would be written; nothing "
            "was written. Move that file first (Move downloaded files to this layout, on the channel "
            "page)."
        )


def _sweep_temporary(path: Path) -> None:
    """Remove the temporary copies of `path` (``.<name>.<pid>.tmp``, `atomic_write_text`) that
    an export killed while writing it left, when their process is gone."""
    from tgdl.store.leftovers import sweep

    sweep(path.parent, re.compile(rf"\.{re.escape(path.name)}\.(?P<pid>[0-9]+)\.tmp"))


def export_markdown(result: IndexResult, channel_dir: Path, title: str | None = None) -> Path:
    """Write ``<channel_dir>/INDEX.md``: header (title, date, counts, strategy), the table of
    contents when the strategy derived one, and the folder tree as nested headings with ✅/⬜
    status and sizes."""
    path = channel_dir / MARKDOWN_FILE_NAME
    _check_not_a_download(path, result, channel_dir)
    _sweep_temporary(path)
    atomic_write_text(path, render_markdown(result, channel_dir, title))
    log.info("Exported %s", path)
    return path


# ─── JSON / CSV ───────────────────────────────────────────────


def _entry_dict(entry: Entry, channel_dir: Path) -> dict[str, Any]:
    m = entry.msg
    return {
        "msg_id": m.id,
        "date": _iso(m.date),
        "timestamp": m.date,
        "path": _rel(entry, channel_dir),
        "status": entry.status.value,
        "size": entry.size,
        "kind": m.media.kind.value if m.media else None,
        "file_name": m.file_name,
        "caption": entry.ctx.caption,
        "folders": list(entry.ctx.folders),
        "seq": entry.ctx.seq,
        "album_id": m.album_id or None,
        "text": m.text,
    }


def build_index_payload(
    result: IndexResult, channel_dir: Path, info: ChannelInfo | None = None
) -> dict[str, Any]:
    """The ``index.json`` document as a dict."""
    return {
        "format": INDEX_FORMAT,
        "generated_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "channel": channel_info_to_dict(info) if info else None,
        "strategy": _strategy_dict(result.strategy),
        "candidates": [_strategy_dict(c) for c in result.candidates],
        "toc": toc_to_dict(result.strategy.toc) if result.strategy.toc is not None else None,
        "summary": {
            **summarize(result.entries).to_dict(),
            "duplicates": result.duplicates,
            "collisions": result.collisions,
        },
        "entries": [_entry_dict(e, channel_dir) for e in result.entries],
    }


def export_json(result: IndexResult, channel_dir: Path, info: ChannelInfo | None = None) -> Path:
    """Write ``<channel_dir>/index.json`` (channel info, strategy, candidates, table of contents,
    summary, entries)."""
    path = channel_dir / JSON_FILE_NAME
    _check_not_a_download(path, result, channel_dir)
    _sweep_temporary(path)
    payload = build_index_payload(result, channel_dir, info)
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=1) + "\n")
    log.info("Exported %s", path)
    return path


#: A spreadsheet reads a cell that starts with one of these as a formula.
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _cell(text: str) -> str:
    """`text` as a CSV cell that a spreadsheet shows and never runs: a caption such as
    ``=HYPERLINK(...)`` or ``=cmd|'/C calc'!A0`` gets an apostrophe in front."""
    return f"'{text}" if text.startswith(_FORMULA_START) else text


def export_csv(result: IndexResult, channel_dir: Path) -> Path:
    """Write ``<channel_dir>/index.csv`` (UTF-8 with BOM so spreadsheet programs detect the encoding).
    Text cells that would be read as formulas are prefixed with an apostrophe (`_cell`)."""
    path = channel_dir / CSV_FILE_NAME
    _check_not_a_download(path, result, channel_dir)
    _sweep_temporary(path)
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(_CSV_COLUMNS)
    for e in result.entries:
        d = _entry_dict(e, channel_dir)
        writer.writerow(
            [
                d["msg_id"],
                d["date"],
                d["status"],
                d["size"],
                _cell(d["path"]),
                _cell(" / ".join(d["folders"])),
                _cell(d["caption"] or ""),
                _cell(d["file_name"] or ""),
                d["kind"] or "",
                _cell(d["text"]),
            ]
        )
    atomic_write_text(path, buf.getvalue(), encoding="utf-8-sig")
    log.info("Exported %s", path)
    return path


# ─── SQLite catalog ───────────────────────────────────────────

_SCHEMA = """
CREATE TABLE channel (
    chat_id INTEGER PRIMARY KEY, title TEXT NOT NULL, is_forum INTEGER NOT NULL DEFAULT 0,
    strategy TEXT, strategy_label TEXT, layout TEXT, score REAL,
    entry_count INTEGER, message_count INTEGER, fts INTEGER NOT NULL DEFAULT 0, exported_at TEXT
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY, chat_id INTEGER, date INTEGER, text TEXT, content_type TEXT,
    kind TEXT, file_name TEXT, size INTEGER, unique_id TEXT, album_id INTEGER,
    reply_to_id INTEGER, topic_id INTEGER, forward_origin TEXT, forward_chat_id INTEGER,
    forward_message_id INTEGER, is_pinned INTEGER, buttons TEXT
);
CREATE TABLE entries (
    msg_id INTEGER PRIMARY KEY, path TEXT NOT NULL, folders TEXT, caption TEXT, seq INTEGER,
    status TEXT, size INTEGER, kind TEXT, file_name TEXT, date INTEGER
);
CREATE INDEX entries_status ON entries(status);
CREATE TABLE toc (
    id INTEGER PRIMARY KEY, parent_id INTEGER REFERENCES toc(id), title TEXT NOT NULL,
    msg_id INTEGER, position INTEGER NOT NULL, depth INTEGER NOT NULL
);
CREATE INDEX toc_parent ON toc(parent_id);
CREATE TABLE toc_media (
    toc_id INTEGER NOT NULL REFERENCES toc(id), msg_id INTEGER NOT NULL, position INTEGER NOT NULL
);
CREATE INDEX toc_media_msg ON toc_media(msg_id);
"""
_FTS_SCHEMA = (
    "CREATE VIRTUAL TABLE fts USING fts5(text, caption, file_name, folders, "
    "tokenize = 'unicode61 remove_diacritics 2')"
)
_TABLES = ("toc_media", "toc", "fts", "entries", "messages", "channel")


@cache
def fts5_available() -> bool:
    """Whether the bundled SQLite supports FTS5."""
    try:
        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE VIRTUAL TABLE t USING fts5(a)")
        return True
    except sqlite3.Error:
        return False


def catalog_path(channel_dir: Path) -> Path:
    return channel_dir / META_DIR_NAME / CATALOG_FILE_NAME


def export_sqlite(
    result: IndexResult,
    channel_dir: Path,
    messages: Iterable[Message] | None = None,
    info: ChannelInfo | None = None,
) -> Path:
    """(Re)build ``<channel_dir>/.tgdl/catalog.sqlite`` in one transaction (idempotent).

    `messages` should be the full history (text-only messages are searchable too); entry
    messages are always included. Without `info`, the chat id comes from the messages and the
    title from the folder name.

    A catalog file that is not a database any more (truncated, overwritten) is replaced: it
    holds nothing that this call does not write again.
    """
    messages = list(messages or ())  # read once: the catalog may be written twice
    try:
        return _write_catalog(result, channel_dir, messages, info)
    except sqlite3.DatabaseError as exc:
        if exc.sqlite_errorcode not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
            raise
        path = catalog_path(channel_dir)
        log.warning("Replacing the damaged catalog %s (%s)", path, exc)
        try:
            path.unlink()
            path.with_name(path.name + "-journal").unlink(missing_ok=True)
        except OSError:
            raise exc from None
        return _write_catalog(result, channel_dir, messages, info)


def _write_catalog(
    result: IndexResult, channel_dir: Path, messages: Iterable[Message], info: ChannelInfo | None
) -> Path:
    path = meta_dir(channel_dir) / CATALOG_FILE_NAME
    by_id: dict[int, Message] = {m.id: m for m in messages or ()}
    entries: dict[int, Entry] = {}
    for e in result.entries:
        by_id[e.msg.id] = e.msg  # the entry's (possibly enriched) message wins
        entries[e.msg.id] = e
    if info is None:
        chat_id = next((m.chat_id for m in by_id.values()), 0)
        info = ChannelInfo(chat_id=chat_id, title=channel_dir.name)
    use_fts = fts5_available()
    if not use_fts:
        log.info("SQLite FTS5 is not available; catalog search will use LIKE.")

    sr = result.strategy
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        for table in _TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        for statement in _SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        if use_fts:
            conn.execute(_FTS_SCHEMA)
        conn.execute(
            "INSERT INTO channel VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                info.chat_id,
                info.title or channel_dir.name,
                int(info.is_forum),
                sr.strategy,
                sr.label,
                sr.layout.value,
                float(sr.score),
                len(entries),
                len(by_id),
                int(use_fts),
                datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
        conn.executemany(
            "INSERT INTO messages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    m.id,
                    m.chat_id,
                    m.date,
                    m.text,
                    m.content_type,
                    m.media.kind.value if m.media else None,
                    m.file_name,
                    m.media.size if m.media else None,
                    m.media.unique_id if m.media else None,
                    m.album_id,
                    m.reply_to_id,
                    m.topic_id,
                    m.forward_origin,
                    m.forward_chat_id,
                    m.forward_message_id,
                    int(m.is_pinned),
                    json.dumps([{"text": b.text, "url": b.url} for b in m.buttons], ensure_ascii=False)
                    if m.buttons
                    else None,
                )
                for m in by_id.values()
            ],
        )
        conn.executemany(
            "INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    e.msg.id,
                    _rel(e, channel_dir),
                    _folders_text(e),
                    e.ctx.caption,
                    e.ctx.seq,
                    e.status.value,
                    e.size,
                    e.msg.media.kind.value if e.msg.media else None,
                    e.msg.file_name,
                    e.msg.date,
                )
                for e in entries.values()
            ],
        )
        if use_fts:
            conn.executemany(
                "INSERT INTO fts(rowid, text, caption, file_name, folders) VALUES (?,?,?,?,?)",
                [row for m in by_id.values() if (row := _fts_row(m, entries.get(m.id), channel_dir))],
            )
        if sr.toc is not None:
            toc_rows, media_rows = [], []
            for node, node_id, depth, parent, position in _walk_toc(sr.toc):
                toc_rows.append((node_id, parent, node.title, node.msg_id, position, depth))
                media_rows += [(node_id, mid, i) for i, mid in enumerate(node.media_ids)]
            conn.executemany("INSERT INTO toc VALUES (?,?,?,?,?,?)", toc_rows)
            conn.executemany("INSERT INTO toc_media VALUES (?,?,?)", media_rows)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()
    log.info("Exported %s (%d messages, %d entries)", path, len(by_id), len(entries))
    return path


def _fts_row(m: Message, entry: Entry | None, channel_dir: Path) -> tuple[int, str, str, str, str] | None:
    caption = (entry.ctx.caption or "") if entry else ""
    names: list[str] = [m.file_name] if m.file_name else []
    folders = ""
    if entry is not None:
        rel = PurePosixPath(_rel(entry, channel_dir))
        if rel.name and rel.name not in names:
            names.append(rel.name)
        raw = _folders_text(entry)
        parent = "" if str(rel.parent) == "." else str(rel.parent)
        folders = " | ".join(x for x in dict.fromkeys((raw, parent)) if x)
    file_names = " | ".join(names)
    if not (m.text or caption or file_names or folders):
        return None
    return m.id, m.text, caption, file_names, folders


def export_all(
    result: IndexResult,
    channel_dir: Path,
    messages: Iterable[Message] | None = None,
    info: ChannelInfo | None = None,
    formats: Sequence[str] = FORMATS,
    title: str | None = None,
) -> dict[str, Path]:
    """Run the requested exports (``md``, ``json``, ``csv``, ``sqlite``, ``html``); returns format →
    path (for ``html``, the entry page of the offline copy: `tgdl.store.html_archive`)."""
    unknown = [f for f in formats if f not in FORMATS]
    if unknown:
        raise ValueError(f"Unknown export format(s): {', '.join(unknown)} (choose from {', '.join(FORMATS)})")
    out: dict[str, Path] = {}
    for fmt in formats:
        if fmt == "md":
            out[fmt] = export_markdown(result, channel_dir, title or (info.title if info else None))
        elif fmt == "json":
            out[fmt] = export_json(result, channel_dir, info)
        elif fmt == "csv":
            out[fmt] = export_csv(result, channel_dir)
        elif fmt == "html":
            from tgdl.store.html_archive import export_html

            out[fmt] = export_html(result, channel_dir, messages, info, title)
        else:
            out[fmt] = export_sqlite(result, channel_dir, messages, info)
    return out


# ─── Search ───────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SearchHit:
    chat_id: int
    chat_title: str
    msg_id: int
    path: str  # POSIX, relative to the channel dir; "" for messages without a file
    snippet: str  # matched text with the highlight markers around matches
    status: str  # current disk status of the file ("done"/"partial"/"pending"); "" without a file
    date: int = 0  # unix timestamp of the message
    rank: float = 0.0  # lower is better (FTS bm25); 0 for LIKE matches
    channel_dir: Path | None = None

    @property
    def file_path(self) -> Path | None:
        if not self.path or self.channel_dir is None:
            return None
        p = Path(self.path)
        return p if p.is_absolute() else self.channel_dir.joinpath(*PurePosixPath(self.path).parts)


_WORD_RE = re.compile(r"\w+")
_OPERATORS = frozenset({"OR", "AND", "NOT"})


def _query_tokens(query: str) -> list[str]:
    """Phrases (``"..."``, only when quotes are balanced) and words, in input order."""
    if query.count('"') < 2 or query.count('"') % 2:
        return [f'"{w}"*' if w not in _OPERATORS else w for w in _WORD_RE.findall(query)]
    tokens: list[str] = []
    for i, chunk in enumerate(query.split('"')):
        words = _WORD_RE.findall(chunk)
        if i % 2:  # inside quotes
            if words:
                tokens.append('"' + " ".join(words) + '"')
        else:
            tokens.extend(f'"{w}"*' if w not in _OPERATORS else w for w in words)
    return tokens


def build_fts_query(query: str) -> str | None:
    """Turn free user text into a safe FTS5 expression.

    Balanced ``"quoted phrases"`` stay phrases; every other word becomes a quoted prefix term
    (``"word"*``), so special characters (``* ( ) : ^ - '``) can never form syntax. The
    upper-case operators ``OR`` / ``AND`` / ``NOT`` are kept only between two terms (dangling
    ones are dropped). Returns None when the text has no searchable word.
    """
    out: list[str] = []
    pending: str | None = None
    for tok in _query_tokens(query):
        if tok in _OPERATORS:
            pending = tok if out else None
            continue
        if out and pending and pending != "AND":
            out.append(pending)
        pending = None
        out.append(tok)
    return " ".join(out) or None


def fold(text: str | None) -> str:
    """Accent- and case-insensitive form of `text` ("Résumé" → "resume")."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _fold_with_map(text: str) -> tuple[str, list[int]]:
    out: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text):
        f = fold(ch)
        out.append(f)
        index.extend([i] * len(f))
    return "".join(out), index


def _one_line(text: str) -> str:
    return " ".join(text.split())


def _like_snippet(text: str, terms: Sequence[str], marks: tuple[str, str], width: int = 80) -> str | None:
    """Snippet around the first match of any term in `text`, or None if nothing matches."""
    text = _one_line(text)
    folded, index = _fold_with_map(text)
    spans: list[tuple[int, int]] = []
    for term in terms:
        start = 0
        while term and (pos := folded.find(term, start)) >= 0:
            spans.append((index[pos], index[pos + len(term) - 1] + 1))
            start = pos + len(term)
    if not spans:
        return None
    spans.sort()
    first = spans[0][0]
    lo = max(0, first - width // 3)
    hi = min(len(text), lo + width)
    out: list[str] = ["…" if lo > 0 else ""]
    cursor = lo
    for a, b in spans:
        if a < cursor or b > hi:
            continue
        out += [text[cursor:a], marks[0], text[a:b], marks[1]]
        cursor = b
    out.append(text[cursor:hi])
    if hi < len(text):
        out.append("…")
    return "".join(out)


_FTS_SQL = """
SELECT fts.rowid AS msg_id, snippet(fts, -1, ?, ?, '…', 14) AS snippet,
       bm25(fts, 1.0, 3.0, 2.0, 1.5) AS score,
       m.date AS date, e.path AS path, e.size AS size
FROM fts
LEFT JOIN messages m ON m.id = fts.rowid
LEFT JOIN entries e ON e.msg_id = fts.rowid
WHERE fts MATCH ?
ORDER BY score
LIMIT ?
"""

_LIKE_HAYSTACK = (
    "tgdl_fold(coalesce(m.text, '') || ' ' || coalesce(e.caption, '') || ' ' || "
    "coalesce(m.file_name, '') || ' ' || coalesce(e.path, '') || ' ' || coalesce(e.folders, ''))"
)


def _like_terms(query: str) -> list[str]:
    words = _WORD_RE.findall(query)
    words = [w for w in words if w not in _OPERATORS] or words
    folded = [fold(w) for w in words]
    return [w for w in folded if w] or ([fold(query.strip())] if query.strip() else [])


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search_like(
    conn: sqlite3.Connection, query: str, limit: int, marks: tuple[str, str]
) -> list[tuple[int, str, float, int, str | None, int | None]]:
    terms = _like_terms(query)
    if not terms:
        return []
    conn.create_function("tgdl_fold", 1, fold, deterministic=True)
    where = " AND ".join(f"{_LIKE_HAYSTACK} LIKE ? ESCAPE '\\'" for _ in terms)
    sql = (
        "SELECT m.id, m.date, m.text, m.file_name, e.caption, e.path, e.folders, e.size "
        "FROM messages m LEFT JOIN entries e ON e.msg_id = m.id "
        f"WHERE {where} ORDER BY m.date DESC, m.id DESC LIMIT ?"
    )
    rows = conn.execute(sql, [f"%{_escape_like(t)}%" for t in terms] + [limit]).fetchall()
    out = []
    for msg_id, date, text, file_name, caption, path, folders, size in rows:
        snippet = None
        for candidate in (text, caption, file_name, path, folders):
            if candidate and (snippet := _like_snippet(candidate, terms, marks)):
                break
        out.append((msg_id, snippet or _one_line(text or path or "")[:80], 0.0, date or 0, path, size))
    return out


def iter_catalogs(export_dir: Path) -> list[Path]:
    """Every ``<export_dir>/*/.tgdl/catalog.sqlite``, sorted."""
    if not export_dir.is_dir():
        return []
    return sorted(export_dir.glob(f"*/{META_DIR_NAME}/{CATALOG_FILE_NAME}"))


def _search_catalog(
    db: Path, query: str, chat_id: int | None, limit: int, marks: tuple[str, str]
) -> list[SearchHit]:
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        row = conn.execute("SELECT chat_id, title FROM channel LIMIT 1").fetchone()
        if row is None or (chat_id is not None and row[0] != chat_id):
            return []
        db_chat_id, title = int(row[0]), str(row[1] or "")
        has_fts = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'fts' AND lower(sql) LIKE '%fts5%'"
            ).fetchone()
            is not None
        )
        rows = None
        expr = build_fts_query(query)
        if has_fts and expr:
            try:
                rows = conn.execute(_FTS_SQL, (marks[0], marks[1], expr, limit)).fetchall()
                rows = [(r[0], _one_line(r[1] or ""), float(r[2]), r[3] or 0, r[4], r[5]) for r in rows]
            except sqlite3.OperationalError as exc:
                log.debug("FTS query %r failed on %s (%s); using LIKE", expr, db, exc)
                rows = None
        if rows is None:
            rows = _search_like(conn, query, limit, marks)
    finally:
        conn.close()

    channel_dir = db.parent.parent
    hits = []
    for msg_id, snippet, score, date, path, size in rows:
        status = ""
        if path:
            p = Path(path) if Path(path).is_absolute() else channel_dir.joinpath(*PurePosixPath(path).parts)
            status = disk_status(p, int(size or 0)).value
        hits.append(
            SearchHit(
                chat_id=db_chat_id,
                chat_title=title,
                msg_id=int(msg_id),
                path=path or "",
                snippet=snippet,
                status=status,
                date=int(date),
                rank=score,
                channel_dir=channel_dir,
            )
        )
    return hits


def search(
    export_dir: Path,
    query: str,
    chat_id: int | None = None,
    limit: int = 50,
    highlight: tuple[str, str] = HIGHLIGHT,
) -> list[SearchHit]:
    """Search every channel catalog under `export_dir` (or only `chat_id`'s).

    Matches message text, captions, file names and folder names, ignoring case and accents.
    Results are ordered by relevance (FTS) and then by date (newest first).
    """
    query = printable(query).strip()  # SQLite cannot take half a surrogate pair
    if not query or limit <= 0:
        return []
    hits: list[SearchHit] = []
    for db in iter_catalogs(Path(export_dir)):
        try:
            hits.extend(_search_catalog(db, query, chat_id, limit, highlight))
        except sqlite3.Error as exc:
            log.warning("Skipping unreadable catalog %s (%s)", db, exc)
    hits.sort(key=lambda h: (h.rank, -h.date, h.chat_id, h.msg_id))
    return hits[:limit]
