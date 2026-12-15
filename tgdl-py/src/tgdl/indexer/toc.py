"""Table-of-contents (TOC) detection and parsing.

Faithful port of the Node version (indexer/toc.js) plus a preference for pinned
messages when choosing the TOC anchor. Reusable by any strategy.

Formats:
- hierarchical: ``= Title`` (first level) / ``== Title`` (second level) lines followed by file
  tags (``#F001``); ``#Ab01 = Title`` and ``#Ab01=Title`` set the first level too.
- blocklist: ``#A01 • Title`` lines (bullets ``•``, ``·`` or ``>``).
- simple: just a list of at least `TOC_MIN_TAGS` file tags.

JS semantics are kept where they matter: whitespace is the ECMAScript ``\\s`` set,
string lengths are UTF-16 code units, ``\\d`` is ``[0-9]`` and ``[A-Za-z]`` is never
case-folded.

Names from the channel are never dropped: on top of Node, every entry also gets the per-tag
`title` written next to it in the TOC ("#F001 Desert Crossing", "Desert Crossing #F001",
or a title line followed by a line holding only the tag). `course`/`module`/`submodule` are
computed exactly as in Node.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum

from tgdl.indexer.archive import split_name
from tgdl.indexer.text import (
    clean_title,
    compose_title,
    count_file_tags,
    extract_caption,
    extract_file_tags,
    fold,
    is_meaningful_title,
    sanitize,
)
from tgdl.models import Context, Message, TocNode

log = logging.getLogger(__name__)

#: Minimum number of file tags in a single message for it to anchor a TOC.
TOC_MIN_TAGS = 5
#: Maximum number of consecutive skippable messages between two TOC fragments.
MAX_GAP = 5

# ECMAScript WhiteSpace + LineTerminator (what JS `\s` and `String.prototype.trim` use).
JS_WS_CHARS = "\t\n\v\f\r                  　﻿"
_WS = f"[{JS_WS_CHARS}]"
_WS_SPLIT_RE = re.compile(f"{_WS}+")

_HIER_MARKER_RE = re.compile(f"(?:^|{_WS})==?(?:{_WS}|$)", re.MULTILINE)
_HIER_TAG_RE = re.compile(r"#[A-Za-z]+[0-9]{2,}")
_BLOCK_DETECT_RE = re.compile(f"#[A-Za-z0-9_]+[0-9]+{_WS}*[•·>]{_WS}*[^\\n\\r\\u2028\\u2029]+")
_BLOCK_ENTRY_RE = re.compile(f"#([A-Za-z0-9_]+[0-9]+){_WS}*[•·>]{_WS}*([^\\n\\r\\u2028\\u2029]+)")
_FILE_TAG_TOKEN_RE = re.compile(r"#[A-Za-z]+[0-9]+\Z")
_COURSE_TAG_TOKEN_RE = re.compile(r"#[A-Za-z]{2,}[0-9]+\Z")
_COMBINED_COURSE_RE = re.compile(r"(#[A-Za-z]{2,}[0-9]+)=(.*)\Z", re.DOTALL)
_TAG_IN_LINE_RE = re.compile(r"#([A-Za-z]+[0-9]+)(?![A-Za-z0-9_])")
_MARKER_LINE_RE = re.compile(f"==?(?:{_WS}|$)")
_MARKER_SPLIT_RE = re.compile(f"(?:^|{_WS})==?(?:{_WS}|$)")
_EDGE_SEP_RE = re.compile(r"^[\s\-–—·•>:|»→~=,;.]+|[\s\-–—·•>:|»→~=,;]+$")


# ─── JS compatibility helpers ─────────────────────────────────


def js_len(s: str) -> int:
    """Length in UTF-16 code units (JavaScript `String.length`)."""
    return len(s.encode("utf-16-le")) // 2


def js_trim(s: str) -> str:
    """JavaScript `String.prototype.trim`."""
    return s.strip(JS_WS_CHARS)


def node_caption(text: str | None) -> str | None:
    """Node `extractCaption`: first caption line without tags/emoji, None if too short.

    Wraps `text.extract_caption`, which counts code points; Node counts UTF-16 units,
    so a caption reduced to a single astral character (e.g. an emoji outside the
    stripped set) is kept by Node and must be kept here too.
    """
    caption = extract_caption(text)
    if caption is not None or not text:
        return caption
    # Cleaning is per character/tag, so appending " ab" yields "<cleaned> ab" (or "ab").
    probe = extract_caption(text.split("\n", 1)[0] + " ab") or ""
    cleaned = probe[:-3] if probe.endswith(" ab") else ""
    return cleaned if js_len(cleaned) > 1 else None


# ─── Data ─────────────────────────────────────────────────────


class TocFormat(StrEnum):
    HIERARCHICAL = "hierarchical"
    BLOCKLIST = "blocklist"
    SIMPLE = "simple"


@dataclass(frozen=True, slots=True)
class TocEntry:
    """Where a file tag sits in the TOC."""

    course: str | None = None  # "= ..." line (hierarchical)
    module: str | None = None  # entry title (blocklist)
    submodule: str | None = None  # "== ..." line (hierarchical)
    seq: int = 0  # position inside its section (1-based)
    global_seq: int = 0  # position in the whole TOC (1-based)
    title: str | None = None  # the name written next to the tag, if any


@dataclass(frozen=True, slots=True)
class TocMatch:
    """The TOC text (fragments joined with newlines) and the ids of its messages."""

    text: str
    msg_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class ParsedToc:
    map: dict[str, TocEntry] = field(default_factory=dict)  # upper-case tag without '#' -> entry
    format: TocFormat | None = None


# ─── Names from the channel ───────────────────────────────────


def _clean_segment(text: str) -> str | None:
    s = clean_title(_EDGE_SEP_RE.sub("", text))
    s = _EDGE_SEP_RE.sub("", s)
    return s or None


def line_titles(text: str) -> dict[str, str]:
    """Per-tag names written in a TOC, by upper-case tag (first one wins).

    Recognised on one line: "#F001 Desert Crossing", "#F001 - Desert", "#F001 • Desert"
    (text after each tag up to the next tag or a standalone `=`/`==`), and "Desert #F001"
    (text before the only tag of the line). A line holding only one tag takes the previous
    non-empty line when that line has no tags and is not a `=`/`==` header
    ("01. Desert Crossing" newline "#F001"). Lines starting with `=`/`==` give no titles.
    """
    titles: dict[str, str] = {}
    prev: str | None = None  # previous line usable as a title for a lone tag
    for raw in text.split("\n"):
        line = js_trim(raw)
        if not line:
            continue
        is_header = _MARKER_LINE_RE.match(line) is not None
        matches = list(_TAG_IN_LINE_RE.finditer(line))
        if matches and not is_header:
            for idx, m in enumerate(matches):
                end = matches[idx + 1].start() if idx + 1 < len(matches) else len(line)
                after = _MARKER_SPLIT_RE.split(line[m.end() : end], maxsplit=1)[0]
                if (title := _clean_segment(after)) is not None:
                    titles.setdefault(m.group(1).upper(), title)
            if len(matches) == 1:
                m = matches[0]
                tag = m.group(1).upper()
                before = _clean_segment(line[: m.start()])
                alone = before is None and not js_trim(line[m.end() :])
                if tag not in titles and before is not None:
                    titles[tag] = before
                elif tag not in titles and alone and prev is not None:
                    titles[tag] = prev
        prev = None if matches or is_header else _clean_segment(line)
    return titles


def file_title(file_name: str | None) -> str | None:
    """Readable stem of an original file name ("Desert_Crossing.mp4" -> "Desert Crossing")."""
    if not file_name:
        return None
    stem, _ = split_name(file_name)
    return clean_title(stem.replace("_", " ")) or None


def same_name(a: str | None, b: str | None) -> bool:
    """True when two names are the same once sanitized and accent/case-folded."""
    return bool(a) and bool(b) and fold(sanitize(a)) == fold(sanitize(b))


def lesson_caption(lesson: str | None, caption: str | None, file_name: str | None) -> str | None:
    """Caption for a media file that keeps every name (see "Names from the channel are never dropped").

    `compose_title(lesson, caption)`; when there is no `lesson` and the caption is not
    meaningful ("Episode 03", "#F001"), the original file-name stem is used instead if it is.
    Parts that sanitize to nothing (emoji only) are ignored.
    """
    lesson = lesson if lesson and sanitize(lesson) else None
    caption = caption if caption and sanitize(caption) else None
    if lesson is None and not is_meaningful_title(caption):
        stem = file_title(file_name)
        if stem and is_meaningful_title(stem):
            return stem
    return compose_title(lesson, caption)


# ─── Format detection ─────────────────────────────────────────


def detect_format(text: str | None) -> TocFormat | None:
    """Node detectFormat."""
    if not text:
        return None
    if _HIER_MARKER_RE.search(text) and _HIER_TAG_RE.search(text):
        return TocFormat.HIERARCHICAL
    if _BLOCK_DETECT_RE.search(text):
        return TocFormat.BLOCKLIST
    if count_file_tags(text) >= TOC_MIN_TAGS:
        return TocFormat.SIMPLE
    return None


# ─── Parsers ──────────────────────────────────────────────────


def _is_file_tag(token: str) -> bool:
    return _FILE_TAG_TOKEN_RE.match(token) is not None


def _is_course_tag(token: str) -> bool:
    return _COURSE_TAG_TOKEN_RE.match(token) is not None


def parse_hierarchical(text: str) -> dict[str, TocEntry]:
    """Node parseHierarchical: token stream of `=`, `==`, first-level tags and file tags."""
    result: dict[str, TocEntry] = {}
    tokens = [t for t in _WS_SPLIT_RE.split(text) if t]
    n = len(tokens)
    course: str | None = None
    submodule: str | None = None
    seq_in_section = 0
    global_seq = 0
    i = 0

    def is_structural(token: str) -> bool:
        return token in ("=", "==") or _is_file_tag(token)

    def collect_title(first: list[str] | None = None) -> str:
        nonlocal i
        parts = list(first or [])
        while i < n and not is_structural(tokens[i]):
            parts.append(tokens[i])
            i += 1
        return clean_title(" ".join(parts))

    while i < n:
        token = tokens[i]
        combined = _COMBINED_COURSE_RE.match(token)
        if combined:
            i += 1
            rest = js_trim(combined.group(2))
            course = collect_title([rest] if rest else None)
            submodule = None
            seq_in_section = 0
        elif _is_course_tag(token) and i + 1 < n and tokens[i + 1] == "=":
            i += 2
            course = collect_title()
            submodule = None
            seq_in_section = 0
        elif token == "==":
            i += 1
            submodule = collect_title()
            seq_in_section = 0
        elif token == "=":
            i += 1
            course = collect_title()
            submodule = None
            seq_in_section = 0
        elif _is_file_tag(token):
            seq_in_section += 1
            global_seq += 1
            result[token[1:].upper()] = TocEntry(
                course=course or None,
                module=None,
                submodule=submodule or None,
                seq=seq_in_section,
                global_seq=global_seq,
            )
            i += 1
        else:
            i += 1
    titles = line_titles(text)
    return {tag: replace(entry, title=titles.get(tag)) for tag, entry in result.items()}


def parse_blocklist(text: str) -> dict[str, TocEntry]:
    """Node parseBlockList: one entry per ``#Tag • Title`` match."""
    result: dict[str, TocEntry] = {}
    for seq, m in enumerate(_BLOCK_ENTRY_RE.finditer(text), start=1):
        title = clean_title(m.group(2)) or None
        result[m.group(1).upper()] = TocEntry(module=title, seq=seq, global_seq=seq, title=title)
    return result


def parse_simple(text: str) -> dict[str, TocEntry]:
    """Node parseSimple: every file tag, numbered in order (later duplicates win)."""
    result: dict[str, TocEntry] = {}
    titles = line_titles(text)
    for seq, tag in enumerate(extract_file_tags(text), start=1):
        result[tag] = TocEntry(seq=seq, global_seq=seq, title=titles.get(tag))
    return result


_PARSERS: dict[TocFormat, Callable[[str], dict[str, TocEntry]]] = {
    TocFormat.HIERARCHICAL: parse_hierarchical,
    TocFormat.BLOCKLIST: parse_blocklist,
    TocFormat.SIMPLE: parse_simple,
}


def parse_toc(text: str | None) -> ParsedToc:
    """Detect the TOC format and parse it (Node parseTOC)."""
    if not text:
        return ParsedToc()
    fmt = detect_format(text)
    if fmt is None:
        log.debug("unrecognised TOC format")
        return ParsedToc()
    entries = _PARSERS[fmt](text)
    log.debug("TOC format %s with %d entries", fmt, len(entries))
    return ParsedToc(map=entries, format=fmt)


# ─── TOC finder (multi-message, gap-tolerant) ─────────────────


def is_toc_fragment(msg: Message) -> bool:
    """A text message that looks like part of a TOC (Node isTOCFragment)."""
    if msg.media is not None:
        return False
    return bool(_HIER_MARKER_RE.search(msg.text)) or count_file_tags(msg.text) >= 2


def is_skippable(msg: Message) -> bool:
    """A message that may sit between TOC fragments (Node isSkippable)."""
    if msg.media is not None:
        return True
    t = js_trim(msg.text)
    return js_len(t) < 10 and count_file_tags(t) == 0


def _pick_anchor(messages: Sequence[Message], pinned_ids: Collection[int]) -> int:
    # A pinned text message with enough tags wins (the most tags among pinned ones).
    best_idx, best = -1, 0
    for idx, m in enumerate(messages):
        if m.media is None and (m.is_pinned or m.id in pinned_ids):
            score = count_file_tags(m.text)
            if score >= TOC_MIN_TAGS and score > best:
                best_idx, best = idx, score
    if best_idx >= 0:
        return best_idx
    # Node: the text message with the most tags (first one on ties).
    for idx, m in enumerate(messages):
        if m.media is None:
            score = count_file_tags(m.text)
            if score > best:
                best_idx, best = idx, score
    return best_idx if best >= TOC_MIN_TAGS else -1


def find_toc(messages: Sequence[Message], pinned_ids: Collection[int] = frozenset()) -> TocMatch | None:
    """Find the TOC: an anchor message plus neighbouring fragments (Node findTOCMessage).

    The anchor is a pinned text message with at least `TOC_MIN_TAGS` tags if any,
    otherwise the text message with the most tags (it needs `TOC_MIN_TAGS` too).
    Fragments before/after it are merged while at most `MAX_GAP` consecutive
    skippable messages (media, very short text) separate them.
    """
    msgs = list(messages)
    anchor = _pick_anchor(msgs, pinned_ids)
    if anchor < 0:
        return None

    indices = {anchor}
    for step in (-1, 1):
        gap = 0
        idx = anchor + step
        while 0 <= idx < len(msgs):
            m = msgs[idx]
            if is_toc_fragment(m):
                indices.add(idx)
                gap = 0
            elif is_skippable(m):
                gap += 1
                if gap > MAX_GAP:
                    break
            else:
                break
            idx += step

    parts = [msgs[idx] for idx in sorted(indices)]
    log.debug("TOC anchor %d merged from %d message(s)", msgs[anchor].id, len(parts))
    return TocMatch(text="\n".join(m.text for m in parts), msg_ids=tuple(m.id for m in parts))


# ─── Derived TOC tree ─────────────────────────────────────────


def build_toc_tree(
    title: str,
    contexts: Mapping[int, Context],
    *,
    seed: Iterable[tuple[str, ...]] = (),
    anchors: Mapping[tuple[str, ...], int] | None = None,
) -> TocNode:
    """A `TocNode` tree from folder hierarchies (for `StrategyResult.toc`).

    `seed` folder paths are created first (e.g. TOC order, even when empty); media are
    then attached to the node of their folders in message order (no folders: the root).
    `anchors` maps a folder path to the message that opens that section.
    """
    root = TocNode(title=title)
    nodes: dict[tuple[str, ...], TocNode] = {(): root}
    anchors = anchors or {}

    def node_for(path: tuple[str, ...]) -> TocNode:
        if path in nodes:
            return nodes[path]
        parent = node_for(path[:-1])
        node = TocNode(title=path[-1], msg_id=anchors.get(path))
        parent.children.append(node)
        nodes[path] = node
        return node

    for path in seed:
        node_for(tuple(path))
    for msg_id, ctx in contexts.items():
        node_for(tuple(ctx.folders)).media_ids.append(msg_id)
    return root
