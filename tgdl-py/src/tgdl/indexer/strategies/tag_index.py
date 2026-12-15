"""Strategy `tag_index`: sections defined by Telegram's own hashtag index.

Clicking a hashtag in Telegram asks the server for every message of the chat carrying it.
That answer (``ChannelInfo.tag_index``, fetched by ``TdApi.build_tag_index``) defines the
members of each section; offline the same index is built from the ``hashtag`` entities
attached to the messages (`tgdl.indexer.tags.local_tag_index`).

1. Index: the server index when present (tags it has no answer for fall back to the
   entities), else the local one. Ids that are not in the history and TOC messages are
   ignored; a server hit for ``#f01`` on a message whose own tags show ``#f010`` but not
   ``#f01`` is a prefix match and is dropped.
2. Structure: when a TOC exists (`tgdl.indexer.toc`), its tags give order, hierarchy
   (``=`` / ``==`` lines -> folders ``(first level, leaf)``) and titles; the TOC
   messages are excluded. Without a TOC every tag that ends up with media is a flat section.
3. Membership: a media message belongs to the tags whose sets contain it; with several, TOC
   tags win, then the most specific tag (smallest set; a tag carried by a single message is a
   label unless the TOC lists it), then the first one in the caption. Text-only messages with
   at most `MAX_HEADER_TAGS` tags are block headers: untagged media after a header (until the
   next header or a media tagged with another tag) inherit its tag; untagged album members
   follow their tagged sibling. A tag repeated on many text posts with no media and no TOC
   entry is a label (e.g. ``#notice``) and opens no block.
4. Names (names from the channel are never dropped): the name of a tag is the text next to it on
   its TOC line, else the first meaningful line of its block header. Flat sections are named
   by it (fallbacks: the header's first line, the TOC line above the tag, the tag itself);
   in a hierarchical TOC it goes into the file caption instead
   (`compose_title(lesson, own caption)`), falling back to the original file name.
"""

from __future__ import annotations

import dataclasses
import logging
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from tgdl.indexer.paths import structured_folders
from tgdl.indexer.strategies.base import make_result
from tgdl.indexer.tags import (
    HASHTAG_FALLBACK_RE,
    compare_indexes,
    line_title,
    normalize_index,
    normalize_tag,
    own_caption,
    prettify_tag,
    raw_hashtags,
)
from tgdl.indexer.text import compose_title, fold, is_meaningful_title, sanitize
from tgdl.indexer.toc import ParsedToc, TocEntry, TocFormat, find_toc, parse_toc
from tgdl.models import VIDEO_KINDS, ChannelInfo, Context, Message, StrategyResult, TocNode

log = logging.getLogger(__name__)

#: Cap for tag lists kept in `StrategyResult.stats`.
MAX_LISTED_TAGS = 200

#: A text-only message with more tags than this is a listing (TOC fragment, announcement).
MAX_HEADER_TAGS = 3
#: A tag with no media and no TOC entry that heads more text posts than this is a label.
MAX_LABEL_REPEATS = 2
#: Fewer sections than this is no structure at all.
MIN_SECTIONS = 2
#: How many tag names a note lists before "…".
_NOTE_LIST = 5

_HIER_MARKER_RE = re.compile(r"(?:^|\s)==?(?:\s|$)|#\w+=")
_URL_LINE_RE = re.compile(r"^\s*(?:https?://|www\.|t\.me/)", re.IGNORECASE)
_TOC_HEADING_RE = re.compile(
    r"(?:sum[aá]rio|[ií]ndice|conte[uú]dos?|contenidos?|contents|table of contents|summary|menu"
    r"|tags|hashtags|navega[cç][aã]o|navegaci[oó]n|navigation|t[oó]picos|tem[aá]rio|lista de aulas)\b"
)
_LESSON_NUM_RE = re.compile(
    r"(?<!\w)(?:aula|lesson|lecture|class|clase|li[çc][ãa]o|lecci[óo]n|epis[óo]dio|episode|ep"
    r"|v[íi]deo|video)\s*(?:n[º°o]\.?\s*|#\s*|[-–:.]\s*)?(\d{1,3})(?!\d)",
    re.IGNORECASE,
)


@dataclass(slots=True)
class _Section:
    tag: str  # normalized tag
    display: str  # original spelling ("F001")
    entry: TocEntry | None = None  # TOC entry when the TOC lists the tag
    folders: tuple[str, ...] = ()
    shared_folder: bool = False  # folder comes from the TOC hierarchy / a TOC group line
    lesson: str | None = None  # the tag's name (TOC text next to the tag, or block-header line)
    header_lesson: str | None = None  # first meaningful line of the block header
    header_id: int | None = None
    header_title: str | None = None  # first line of the block header, even if generic
    media: list[int] = field(default_factory=list)


# ─── TOC lines ────────────────────────────────────────────────


def _line_tags(line: str) -> list[re.Match[str]]:
    return [m for m in HASHTAG_FALLBACK_RE.finditer(line) if any(ch.isalpha() for ch in m.group(1))]


@dataclass(slots=True)
class TocLines:
    """What the TOC text says about each tag besides what `parse_toc` extracts."""

    titles: dict[str, str] = field(default_factory=dict)  # tag -> text next to it on its line
    groups: dict[str, str] = field(default_factory=dict)  # tag -> plain line above it
    #: Lines with tags, in order: (is a ``=``/``==`` section line, its tags).
    lines: list[tuple[bool, list[str]]] = field(default_factory=list)


def toc_lines(text: str) -> TocLines:
    """Per-tag titles, group headings and tag lines from the TOC text.

    - title: the text next to the tag on its own line ("#F012 Desert Crossing"); with several
      tags on a line, the text between a tag and the next one.
    - group heading: the last plain (tag-less) line above the tag ("Extras" above "#Doc001"),
      ignoring TOC captions such as "Contents:"; ``=`` lines reset it.
    """
    out = TocLines()
    titles, groups = out.titles, out.groups
    heading: str | None = None
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        matches = _line_tags(line)
        tags = [normalize_tag(m.group(0)) for m in matches]
        if _HIER_MARKER_RE.search(line) or line.startswith("="):
            heading = None  # a ``=``/``==`` line: parse_toc owns it
            out.lines.append((True, tags))
            continue
        if not matches:
            title = line_title(line)
            heading = None if not title or _TOC_HEADING_RE.match(fold(title)) else title
            continue
        out.lines.append((False, tags))
        for i, (m, tag) in enumerate(zip(matches, tags, strict=True)):
            if heading:
                groups.setdefault(tag, heading)
            if len(matches) == 1:
                title = line_title(line)
            else:
                end = matches[i + 1].start() if i + 1 < len(matches) else len(line)
                title = line_title(line[m.end() : end])
            if len(title) > 1:
                titles.setdefault(tag, title)
    return out


def structural_tags(
    parsed: ParsedToc, lines: Sequence[tuple[bool, Sequence[str]]]
) -> tuple[dict[str, TocEntry], int]:
    """TOC tags (normalized) -> entry, in TOC order, and how many the TOC parser missed.

    A tag on a TOC line that the parser did not map (``#P009,`` with a comma; ``#Doc001`` right
    before a ``=`` line, which the token-based parser reads as a first-level tag) is still a TOC
    tag: it takes the `course`/`submodule` of a parsed tag on the same line, else of the previous
    parsed tag when no ``=`` line separates them, else none (a group line above it may name it).
    It keeps its position in the text. Tags on ``=`` lines themselves (first-level tags) are skipped.
    """
    base: dict[str, TocEntry] = {}
    for key, entry in sorted(parsed.map.items(), key=lambda kv: kv[1].global_seq):
        tag = normalize_tag(key)
        if tag:
            base.setdefault(tag, entry)
    extra: dict[str, TocEntry] = {}
    after: dict[str | None, list[str]] = {}  # base tag (None: the start) -> missed tags that follow it
    last_base: str | None = None  # in text order
    section_base: str | None = None  # last parsed tag since the last "=" line
    for is_section_line, tags in lines:
        if is_section_line:
            section_base = None
        for i, tag in enumerate(tags):
            if tag in base:
                last_base = section_base = tag
                continue
            if is_section_line or tag in extra:
                continue
            before = (tags[j] for j in range(i - 1, -1, -1) if tags[j] in base)
            later = (tags[j] for j in range(i + 1, len(tags)) if tags[j] in base)
            mate = next(before, None) or next(later, None) or section_base
            src = base[mate] if mate else TocEntry()
            extra[tag] = TocEntry(
                course=src.course, submodule=src.submodule, seq=src.seq, global_seq=src.global_seq
            )
            after.setdefault(last_base, []).append(tag)
    out: dict[str, TocEntry] = {t: extra[t] for t in after.get(None, ())}
    for tag, entry in base.items():
        out[tag] = entry
        for missed in after.get(tag, ()):
            out[missed] = extra[missed]
    return out, len(extra)


# ─── Helpers ──────────────────────────────────────────────────


def _header_names(text: str) -> tuple[str | None, str | None]:
    """(first meaningful line, first non-empty line) of a block-header message, tags removed."""
    first: str | None = None
    for line in text.split("\n"):
        if not line.strip() or _URL_LINE_RE.match(line):
            continue
        title = line_title(line)
        if len(title) < 2:
            continue
        first = first or title
        if is_meaningful_title(title):
            return title, first
    return None, first


def _lesson_number(text: str | None) -> int | None:
    m = _LESSON_NUM_RE.search(text or "")
    n = int(m.group(1)) if m else 0
    return n if n > 0 else None


def _file_stem(msg: Message) -> str:
    name = msg.media.file_name if msg.media is not None else None
    if not name:
        return ""
    stem = name.rsplit(".", 1)[0] if "." in name else name
    return " ".join(stem.replace("_", " ").split())


def media_caption(msg: Message, lesson: str | None) -> str | None:
    """`compose_title(lesson, own caption)`; the original file name stem when nothing is meaningful.

    Videos keep a generic caption next to the stem ("Episode 03 - desert crossing"); other
    files, which keep their original name anyway, just take the stem.
    """
    composed = compose_title(lesson, own_caption(msg.text))
    if composed and is_meaningful_title(composed):
        return composed
    stem = _file_stem(msg)
    if stem and is_meaningful_title(stem):
        is_video = msg.media is not None and msg.media.kind in VIDEO_KINDS
        return compose_title(composed, stem) if composed and is_video else stem
    return composed or stem or None


def _contained(name: str, other: str) -> bool:
    """`name` already appears in `other` (accent/case-insensitive, after path sanitizing)."""
    return fold(sanitize(name)) in fold(sanitize(other))


def _caption_lesson(sec: _Section) -> str | None:
    """Names of the section that its leaf folder does not show yet (they go into the caption)."""
    leaf = sec.folders[-1] if sec.folders else ""
    out: str | None = None
    for name in (sec.lesson, sec.header_lesson):
        if name and not (leaf and _contained(name, leaf)):
            out = compose_title(out, name)
    return out


def _tag_list(tags: Sequence[str]) -> str:
    shown = ", ".join(f"#{t}" for t in tags[:_NOTE_LIST])
    return shown + (", …" if len(tags) > _NOTE_LIST else "")


# ─── Strategy ─────────────────────────────────────────────────


class TagIndex:
    id = "tag_index"
    label = "Telegram hashtag index"
    description = (
        "Sections are the messages Telegram returns for each hashtag (what clicking the tag shows); "
        "titles and hierarchy from the TOC and block-header messages."
    )
    prior = 0.98

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        if not info.tag_index and not any("#" in m.text for m in messages):
            return None
        by_id = {m.id: m for m in messages}
        pos = {m.id: i for i, m in enumerate(messages)}

        # Local view: tags of each message from its entities (regex when it has none).
        local_tags: dict[int, list[str]] = {}
        display: dict[str, str] = {}
        has_entities = False
        for m in messages:
            raw = raw_hashtags(m)
            if not raw:
                continue
            has_entities = has_entities or any(e.type == "hashtag" for e in m.entities)
            norm = [normalize_tag(t) for t in raw]
            local_tags[m.id] = norm
            for key, spelling in zip(norm, raw, strict=True):
                display.setdefault(key, spelling)
        local_index: dict[str, list[int]] = {}
        for msg_id, tags in local_tags.items():
            for tag in tags:
                local_index.setdefault(tag, []).append(msg_id)

        # TOC: order, hierarchy and titles of the structural tags.
        toc = find_toc(messages, info.pinned_ids)
        parsed = parse_toc(toc.text) if toc else ParsedToc()
        lines = toc_lines(toc.text) if toc and parsed.map else TocLines()
        structural, borrowed = structural_tags(parsed, lines.lines)
        for key in parsed.map:
            display.setdefault(normalize_tag(key), key)
        excluded = frozenset(toc.msg_ids) if toc and structural else frozenset()
        toc_groups = lines.groups
        if parsed.format is not TocFormat.HIERARCHICAL and len(set(toc_groups.values())) < 2:
            toc_groups = {}  # a single caption line above a flat tag list is a preamble, not a group

        # Membership index: server answer when available, else entities.
        notes: list[str] = []
        stats: dict[str, object] = {}
        index: dict[str, list[int]]
        if info.tag_index:
            server = normalize_index(info.tag_index)
            unknown = sum(1 for ids in server.values() for i in ids if i not in by_id)
            index = {t: [i for i in ids if i in by_id] for t, ids in server.items()}
            filled = [t for t in local_index if not index.get(t)]
            for t in filled:
                index[t] = list(local_index[t])
            dropped = self._drop_prefix_matches(index, local_tags)
            if all(t in server for t in local_index):
                source = "server"
                notes.append(f"membership from Telegram search ({len(server)} tags)")
                if filled:
                    notes.append(f"{len(filled)} tag(s) missing from the server index use message entities")
            else:
                # The usual case: only the tags worth checking were sent to Telegram.
                source = "entities+server"
                notes.append(
                    f"membership from message entities; {len(server)} tag(s) checked with Telegram search"
                )
            if unknown:
                notes.append(f"{unknown} server result(s) are not in the local history")
            if dropped:
                notes.append(f"{dropped} server result(s) dropped as prefix matches of longer tags")
            stats.update(
                server_ids_not_in_history=unknown, prefix_matches_dropped=dropped, tags_filled=len(filled)
            )
            if has_entities:
                known = {t: tuple(i for i in ids if i in by_id) for t, ids in server.items()}
                checked = {t: tuple(ids) for t, ids in local_index.items() if t in server}
                diff = compare_indexes(
                    known,
                    checked if source != "server" else {t: tuple(ids) for t, ids in local_index.items()},
                )
                stats.update(diff.as_stats())
                if not diff.identical:
                    notes.append(f"server vs entities: {diff.summary()}; the server wins")
        else:
            source = "local"
            index = local_index
            notes.append("membership from message entities")
        if not index:
            return None

        members: dict[str, list[int]] = {}
        member_tags: dict[int, list[str]] = {}
        for tag, ids in index.items():
            kept = sorted((i for i in set(ids) if i not in excluded), key=pos.__getitem__)
            if not kept:
                continue
            members[tag] = kept
            for i in kept:
                member_tags.setdefault(i, []).append(tag)
        for msg_id, tags in member_tags.items():
            order = {t: n for n, t in enumerate(local_tags.get(msg_id, ()))}
            tags.sort(key=lambda t: order.get(t, len(order)))
        size = {t: len(ids) for t, ids in members.items()}
        media_count = Counter(t for t, ids in members.items() for i in ids if by_id[i].media is not None)

        def pick(tags: Sequence[str]) -> str:
            if len(tags) == 1:
                return tags[0]
            pool = [t for t in tags if t in structural]
            if not pool:
                pool = [t for t in tags if size[t] >= 2] or list(tags)
            return min(pool, key=size.__getitem__)  # min keeps the first on ties: caption order

        # Direct membership, album siblings, block headers.
        primary: dict[int, str] = {}
        album_tag: dict[int, str] = {}
        headers: dict[int, str] = {}
        text_count = Counter(t for t, ids in members.items() for i in ids if by_id[i].media is None)
        for m in messages:
            own_tags = member_tags.get(m.id)
            if not own_tags or m.id in excluded:
                continue
            if m.media is not None:
                primary[m.id] = pick(own_tags)
                if m.album_id:
                    album_tag.setdefault(m.album_id, primary[m.id])
            elif len(own_tags) <= MAX_HEADER_TAGS:
                head = pick(own_tags)
                if head in structural or media_count[head] or text_count[head] <= MAX_LABEL_REPEATS:
                    headers[m.id] = head

        assigned: dict[int, str] = {}
        tagged = inherited = 0
        current: str | None = None
        for m in messages:
            if m.id in excluded:
                continue
            if m.media is None:
                current = headers.get(m.id, current)
                continue
            if m.id in primary:
                assigned[m.id] = primary[m.id]
                tagged += 1
                if primary[m.id] != current:
                    current = None
            elif m.album_id and m.album_id in album_tag:
                assigned[m.id] = album_tag[m.album_id]
                inherited += 1
            elif current is not None:
                assigned[m.id] = current
                inherited += 1

        used = set(assigned.values())
        if len(used) < MIN_SECTIONS:
            log.debug("tag_index: %d section(s) with media, not applicable", len(used))
            return None

        # Sections in TOC order, then by first appearance.
        first_pos = {t: pos[ids[0]] for t, ids in members.items()}
        section_order = list(structural) + sorted(
            (t for t in used if t not in structural), key=first_pos.__getitem__
        )
        sections = {
            t: _Section(tag=t, display=display.get(t, t), entry=structural.get(t)) for t in section_order
        }
        for msg_id, tag in headers.items():
            sec = sections.get(tag)
            if sec is not None and (sec.header_id is None or pos[msg_id] < pos[sec.header_id]):
                sec.header_id = msg_id
        for sec in sections.values():
            if sec.header_id is not None:
                sec.header_lesson, sec.header_title = _header_names(by_id[sec.header_id].text)
            toc_title = getattr(sec.entry, "title", None) if sec.entry else None
            sec.lesson = toc_title or lines.titles.get(sec.tag) or sec.header_lesson
            self._place(sec, parsed.format, toc_groups.get(sec.tag))
        self._disambiguate(sections.values())

        # Contexts.
        media_ids = [m.id for m in messages if m.media is not None and m.id not in excluded]
        for msg_id in media_ids:
            if msg_id in assigned:
                sections[assigned[msg_id]].media.append(msg_id)
        contexts: dict[int, Context] = {}
        for msg_id in media_ids:
            msg = by_id[msg_id]
            section_tag = assigned.get(msg_id)
            if section_tag is None:
                contexts[msg_id] = Context(caption=media_caption(msg, None), seq_hint=None)
                continue
            sec = sections[section_tag]
            contexts[msg_id] = Context(
                folders=sec.folders,
                caption=media_caption(msg, _caption_lesson(sec)),
                seq_hint=_lesson_number(own_caption(msg.text)),
            )
        self._header_numbers(sections.values(), contexts, by_id)
        self._drop_duplicate_hints(contexts, by_id)

        # Notes and stats.
        unplaced = len(media_ids) - len(assigned)
        empty_toc = [sections[t].display for t in structural if not sections[t].media]
        if structural and parsed.format is not None:
            notes.append(
                f"{parsed.format.value} TOC with {len(structural)} tags in {len(excluded)} message(s)"
            )
        if borrowed:
            notes.append(f"{borrowed} TOC tag(s) missed by the TOC parser kept in place")
        if empty_toc:
            notes.append(f"{len(empty_toc)} TOC tag(s) returned no media: {_tag_list(empty_toc)}")
        notes.append(
            f"{tagged} media placed by their tags, {inherited} inherited from block headers/albums"
            + (f", {unplaced} unplaced (go to _extras)" if unplaced else "")
        )
        if headers:
            notes.append(f"{len(headers)} block header message(s)")
        stats.update(
            tag_source=source,
            tags_total=len(index),
            tags_with_media=len(media_count),
            toc_format=parsed.format.value if structural and parsed.format else None,
            toc_tags=len(structural),
            toc_tags_borrowed=borrowed,
            toc_tags_without_media=len(empty_toc),
            toc_tags_without_media_list=[t for t in structural if not sections[t].media][:MAX_LISTED_TAGS],
            media_tagged=tagged,
            media_inherited=inherited,
            media_unplaced=unplaced,
            block_headers=len(headers),
        )
        log.debug(
            "tag_index: %s index, %d sections, %d tagged, %d inherited", source, len(used), tagged, inherited
        )
        toc_tree = self._tree(
            info.title or "Hashtag index",
            [sections[t] for t in section_order],
            contexts,
            frozenset(m.id for m in messages if m.media is not None and m.media.kind in VIDEO_KINDS),
        )
        return make_result(
            self, messages, contexts, excluded_ids=excluded, notes=notes, extra_stats=stats, toc=toc_tree
        )

    # ── steps ──

    @staticmethod
    def _drop_prefix_matches(index: dict[str, list[int]], local_tags: Mapping[int, list[str]]) -> int:
        """Drop server hits for ``#x`` on messages whose own tags show a longer ``#x…`` but not ``#x``."""
        dropped = 0
        for tag, ids in index.items():
            keep: list[int] = []
            for i in ids:
                own = local_tags.get(i)
                if own and tag not in own and any(t.startswith(tag) for t in own):
                    dropped += 1
                else:
                    keep.append(i)
            index[tag] = keep
        return dropped

    @staticmethod
    def _place(sec: _Section, fmt: TocFormat | None, group: str | None) -> None:
        """Folders of a section: TOC hierarchy, else a TOC group line, else its own name."""
        entry = sec.entry
        if entry is not None and fmt is TocFormat.HIERARCHICAL:
            folders = structured_folders(entry.course, entry.module, entry.submodule)
            if folders:
                sec.folders, sec.shared_folder = folders, True
                return
        if entry is not None and entry.module:
            folders = structured_folders(None, entry.module, None)
            if folders:
                sec.folders = folders
                sec.lesson = sec.lesson or entry.module
                return
        if entry is not None and group:
            folders = structured_folders(None, group, None)
            if folders:
                sec.folders, sec.shared_folder = folders, True
                return
        for name in (sec.lesson, sec.header_title, group, prettify_tag(sec.display)):
            folders = structured_folders(None, name, None) if name else ()
            if folders:
                sec.folders = folders
                return

    @staticmethod
    def _disambiguate(sections: Iterable[_Section]) -> None:
        """Two flat sections with the same name get their tag appended: "Extras (B03)"."""
        own = [s for s in sections if s.folders and not s.shared_folder]
        counts = Counter(tuple(fold(p) for p in s.folders) for s in own)
        for s in own:
            if counts[tuple(fold(p) for p in s.folders)] > 1:
                s.folders = (*s.folders[:-1], f"{s.folders[-1]} ({s.display})")

    @staticmethod
    def _header_numbers(
        sections: Iterable[_Section], contexts: dict[int, Context], by_id: Mapping[int, Message]
    ) -> None:
        """A block header stating "Episode 7" numbers the single video of its section."""
        for sec in sections:
            n = _lesson_number(sec.header_title)
            if n is None:
                continue
            videos = [i for i in sec.media if (md := by_id[i].media) is not None and md.kind in VIDEO_KINDS]
            if len(videos) == 1 and contexts[videos[0]].seq_hint is None:
                contexts[videos[0]].seq_hint = n

    @staticmethod
    def _drop_duplicate_hints(contexts: dict[int, Context], by_id: Mapping[int, Message]) -> None:
        """File numbers that repeat inside a folder are not a sequence: drop that folder's hints."""
        seen: dict[tuple[str, ...], Counter[int]] = {}
        for msg_id, ctx in contexts.items():
            md = by_id[msg_id].media
            if ctx.seq_hint is not None and md is not None and md.kind in VIDEO_KINDS:
                seen.setdefault(ctx.folders, Counter())[ctx.seq_hint] += 1
        bad = {f for f, c in seen.items() if any(v > 1 for v in c.values())}
        if bad:
            for ctx in contexts.values():
                if ctx.folders in bad:
                    ctx.seq_hint = None

    @staticmethod
    def _tree(
        title: str, sections: Sequence[_Section], contexts: Mapping[int, Context], video_ids: frozenset[int]
    ) -> TocNode:
        """Folder nodes in section order; one node per tag under its folder (merged into the
        folder node when it is the only tag there and adds no other name).

        A tag node is titled by its name (`lesson`); without one, by the block header or the first
        meaningful caption of its media (videos first), so the names show up even when the TOC line only
        lists the tag. The tag itself ("F001") is the last resort."""

        def node_title(sec: _Section) -> str:
            if sec.lesson:
                return sec.lesson
            if sec.header_title and is_meaningful_title(sec.header_title):
                return sec.header_title
            for mid in sorted(sec.media, key=lambda i: i not in video_ids):
                caption = contexts[mid].caption if mid in contexts else None
                if caption and is_meaningful_title(caption):
                    return caption
            return sec.display

        root = TocNode(title=title)
        nodes: dict[tuple[str, ...], TocNode] = {(): root}
        tag_nodes: dict[int, _Section] = {}

        def node_for(path: tuple[str, ...]) -> TocNode:
            key = tuple(fold(p) for p in path)
            if key not in nodes:
                parent = node_for(path[:-1])
                nodes[key] = TocNode(title=path[-1])
                parent.children.append(nodes[key])
            return nodes[key]

        for sec in sections:
            node = TocNode(title=node_title(sec), msg_id=sec.header_id, media_ids=list(sec.media))
            node_for(sec.folders).children.append(node)
            tag_nodes[id(node)] = sec

        def collapse(node: TocNode) -> None:
            for child in node.children:
                collapse(child)
            if node is root or id(node) in tag_nodes or len(node.children) != 1:
                return
            child = node.children[0]
            sec = tag_nodes.get(id(child))
            if sec is None or child.children or (sec.lesson and not _contained(sec.lesson, node.title)):
                return
            node.msg_id, node.media_ids, node.children = child.msg_id, child.media_ids, []

        collapse(root)
        return root


STRATEGY = TagIndex()


def tags_to_verify(messages: Sequence[Message], info: ChannelInfo, limit: int = 25) -> list[str]:
    """Tags whose membership a Telegram search could still change (normalized, at most `limit`).

    With the whole history at hand, the hashtag entities Telegram attached to the messages
    already give the membership of every tag: a server search per tag returns the same
    messages again. The only tags worth a round trip are the ones where the local picture has
    a hole: tags listed in the table of contents for which no media was found.
    """
    result = STRATEGY.analyze(messages, dataclasses.replace(info, tag_index={}))
    if result is None:
        return []
    return list(result.stats.get("toc_tags_without_media_list", ()))[:limit]
