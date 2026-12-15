"""Strategy `headings`: short text-only heading messages start sections (no tags needed).

Recognized headings (accent-insensitive, any case, emoji/bullets around):

- keyword + number: "SEASON 02 – Islands", "📚 Unit 2", "Episode 4", "Second Episode", "Part II"
  (the keywords also in Portuguese and Spanish: "Temporada 2", "Episódio 4");
  season/part/chapter/unit/week/... keywords rank above episode/day/topic/session/...;
- numbered titles: "01 - Introduction", "1. Intro", "2) Setup";
- short upper-case lines: "MOUNTAIN TRAILS" (announcement words are rejected).

Up to two levels: parent headings (or upper-case titles) are the folder, child headings the
subfolder. When child sections hold about one file each, the child level is collapsed: the
heading becomes the file caption and its number the sequence hint. Messages listing many
headings (a table of contents) are excluded instead of opening a section.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace

from tgdl.indexer.strategies._textparse import (
    Heading,
    dedupe_seq_hints,
    final_caption,
    find_kw_numbers,
    has_url,
    media_caption,
    parse_heading_line,
    tidy,
    toc_from_contexts,
)
from tgdl.indexer.strategies.base import make_result
from tgdl.indexer.text import non_empty_lines
from tgdl.models import ChannelInfo, Context, MediaKind, Message, StrategyResult

log = logging.getLogger(__name__)

MIN_TOC_LINES = 3  # heading-like lines that make a message a table of contents


def _content_lines(text: str) -> list[str]:
    lines = non_empty_lines(text)
    while lines and not any(ch.isalnum() for ch in lines[0]):
        lines.pop(0)
    return lines


def _classify_text(m: Message, toc_titles: dict[tuple[str, int], str]) -> tuple[str | None, Heading | None]:
    """("toc", None), ("heading", h) or (None, None) for a text-only message."""
    text = m.text or ""
    lines = _content_lines(text)
    if not lines:
        return None, None
    if text.lower().count("t.me/") >= 3:
        return "toc", None  # a link index: `toc_links` territory
    parsed = [parse_heading_line(ln) if len(ln) <= 100 else None for ln in lines[:60]]
    first = parsed[0]
    n_heads = sum(1 for p in parsed if p is not None and p.cls in "PCN")
    module_list = (
        first is not None
        and first.cls == "P"
        and all(p is None or p.cls in "CN" for p in parsed[1:])
        and sum(1 for p in parsed[1:] if p is not None) >= 2
        and len(lines) <= 40
    )
    if n_heads >= MIN_TOC_LINES and not module_list:
        for p in parsed:
            if p is not None and p.family is not None and p.number is not None and p.title:
                toc_titles.setdefault((p.family, p.number), p.title)
        return "toc", None
    if first is None:
        return None, None
    if first.cls in "PC":
        if first.spaced_lower:
            return None, None
        if not module_list and (len(lines) > 8 or len(text) > 700):
            return None, None
    else:
        if len(lines) > 3 or len(text) > 200 or has_url(text):
            return None, None
        if first.cls == "T" and len(lines) > 2:
            return None, None
    if not first.title and len(lines) > 1 and not module_list:
        second = tidy(lines[1])
        if 2 <= len(second) <= 80 and parse_heading_line(lines[1]) is None and not has_url(lines[1]):
            first = replace(first, name=f"{first.name} - {second}", title=second)
    return "heading", first


def _photo_heading(m: Message) -> Heading | None:
    """A cover photo captioned "SEASON 2 - Islands" opens a section (and belongs to it)."""
    lines = _content_lines(m.text or "")
    if not lines or len(lines) > 6:
        return None
    h = parse_heading_line(lines[0])
    if h is None or h.cls != "P" or h.spaced_lower or len(find_kw_numbers(lines[0])) != 1:
        return None
    return h


class HeadingsStrategy:
    id = "headings"
    label = "Heading messages"
    description = (
        'Short text-only heading messages ("SEASON 2 – Islands", "Episode 3", "01 - Intro") '
        "start sections, up to two levels."
    )
    prior = 0.75

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        heads: dict[int, Heading] = {}  # position -> heading
        toc_ids: list[int] = []
        toc_titles: dict[tuple[str, int], str] = {}
        for pos, m in enumerate(messages):
            if m.media is None:
                if not m.text:
                    continue
                kind, h = _classify_text(m, toc_titles)
                if kind == "toc":
                    toc_ids.append(m.id)
                elif h is not None:
                    heads[pos] = h
            elif m.media.kind is MediaKind.PHOTO and m.text and (h := _photo_heading(m)) is not None:
                heads[pos] = h
        if len(heads) < 2:
            return None
        classes = Counter(h.cls for h in heads.values())
        if not (classes["P"] or classes["C"]) and len(heads) < 3:
            return None  # two stray numbered/upper-case lines are not a structure

        # Fill missing titles from a TOC-like listing ("Season 2 - Islands" listed, "SEASON 2" posted).
        for pos, h in heads.items():
            if h.title or h.family is None or h.number is None:
                continue
            if title := toc_titles.get((h.family, h.number)):
                heads[pos] = replace(h, name=f"{h.name} - {title}", title=title)

        level = self._levels(heads)
        excluded = set(toc_ids)
        excluded.update(messages[p].id for p in heads if messages[p].media is None)

        top: str | None = None
        top_head: Heading | None = None
        sub: str | None = None
        sub_head: Heading | None = None
        media_since_top = 0
        anchors: dict[tuple[str, ...], int] = {}
        placed: list[tuple[Message, str | None, str | None, Heading | None]] = []
        for pos, m in enumerate(messages):
            h = heads.get(pos)
            if h is not None:
                if level(h) == 0:
                    if (
                        top is not None
                        and top_head is not None
                        and media_since_top == 0
                        and not top_head.title
                        and top_head.cls in "PC"
                        and h.cls in "TN"
                    ):
                        top = f"{top} - {h.title or h.name}"  # "SEASON 2" then "ISLANDS"
                    else:
                        top, top_head = h.name, h
                    sub, sub_head, media_since_top = None, None, 0
                    anchors.setdefault((top,), m.id)
                else:
                    sub, sub_head = h.name, h
                    path = (top, sub) if top else (sub,)
                    anchors.setdefault(path, m.id)
            if m.media is not None and m.id not in excluded:
                placed.append((m, top, sub, sub_head))
                media_since_top += 1

        sub_sections = Counter((t, s) for _, t, s, _ in placed if s is not None)
        collapse = bool(sub_sections) and sum(sub_sections.values()) / len(sub_sections) < 1.5

        contexts: dict[int, Context] = {}
        for m, t, s, sh in placed:
            own, seq = media_caption(m)
            lesson: str | None = None  # None while the second-level heading is the leaf folder
            folders: tuple[str, ...]
            if collapse:
                folders = (t,) if t else ()
                if sh is not None:
                    lesson = sh.title or sh.name
                    if seq is None and sh.cls in "CN":
                        seq = sh.number
            else:
                folders = tuple(x for x in (t, s) if x)
            caption = final_caption(m, own, lesson)
            contexts[m.id] = Context(folders=folders, caption=caption, seq_hint=seq)
        by_id = {m.id: m for m in messages}
        dedupe_seq_hints(contexts, by_id)

        n_top = sum(1 for h in heads.values() if level(h) == 0)
        notes = [f"{len(heads)} heading messages ({n_top} top-level, {len(heads) - n_top} second-level)"]
        if toc_ids:
            notes.append(f"{len(toc_ids)} TOC-like messages excluded")
        if collapse:
            notes.append("Second-level headings used as file captions (about one file per heading)")
            anchors = {k: v for k, v in anchors.items() if len(k) == 1}
        result = make_result(
            self,
            messages,
            contexts,
            excluded_ids=excluded,
            notes=notes,
            extra_stats={"headings": len(heads), "collapsed_child_level": collapse},
        )
        result.toc = toc_from_contexts(info.title or "Headings", messages, contexts, anchors)
        return result

    @staticmethod
    def _levels(heads: dict[int, Heading]) -> Callable[[Heading], int]:
        """Return a function mapping a heading to its level (0 = folder, 1 = subfolder)."""
        present = {h.cls for h in heads.values()}
        p_families: list[str] = []
        for _, h in sorted(heads.items()):
            if h.cls == "P" and h.family is not None and h.family not in p_families:
                p_families.append(h.family)
        has_top = "P" in present or "T" in present

        def level(h: Heading) -> int:
            if h.cls == "P":
                return 0 if (len(p_families) <= 1 or h.family == p_families[0]) else 1
            if h.cls == "T":
                return 0
            return 1 if has_top else 0

        return level


STRATEGY = HeadingsStrategy()
