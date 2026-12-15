"""Strategy `caption_sections`: a table of contents deduced from the files' own captions.

Channels built with upload tools stamp every file with where it belongs:

    #F172 03. Lemon tart                              <- the file: its tag and title

    03. Recipes                                        <- section lines, general to specific
    =27. Desserts

The sections are read from those lines, file by file. The channel's hand-written menu message is
NOT the source: it does not matter how the menu is formatted, whether it is split over several
messages or whether it exists at all. The menu is only used afterwards, as a navigation resource
read line by line without any syntax rules, to (a) place the few files whose caption carries no
section line and (b) report whether it agrees with what was deduced.

How section lines are recognised, without assuming any marker syntax:

1. The first caption line is the file's title; a line equal to the file name is ignored.
2. The remaining lines are compared by position ("slot"). A slot holds section lines when most
   of its lines repeat across captions (a section has several files). Once a slot is accepted,
   every line in it is a section, even a section with a single file.
3. A slot whose line is the same on every file says nothing and is dropped.
4. Slots are ordered general to specific; the order is checked against the data (a child section
   belongs to few parents, a parent has many children) and reversed when the channel writes them
   the other way round.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import pairwise

from tgdl.indexer.strategies._menu import number_lessons, order_sections, read_menu, section_name
from tgdl.indexer.strategies.base import make_result, media_messages
from tgdl.indexer.tags import entity_hashtags, strip_hashtags
from tgdl.indexer.text import extract_caption, fold, non_empty_lines
from tgdl.models import ChannelInfo, Context, Message, StrategyResult, TocNode

log = logging.getLogger(__name__)

#: Share of a slot's lines that must repeat across captions for the slot to hold section lines.
SLOT_RECURRING_SHARE = 0.6
#: Share of the media that must end up with a section for the strategy to apply.
MIN_LABELED_SHARE = 0.6


@dataclass(slots=True)
class _Caption:
    msg: Message
    title: str | None  # first caption line without hashtags
    extras: list[str] = field(default_factory=list)  # lines below the title that may be sections
    labels: tuple[str, ...] = ()  # section path, general to specific (display form)


def _parse(msg: Message) -> _Caption:
    lines = non_empty_lines(msg.text)
    if not lines:
        return _Caption(msg, None)
    title = extract_caption(strip_hashtags(lines[0]))
    names = set()
    if msg.media is not None and msg.media.file_name:
        name = msg.media.file_name
        names = {fold(name), fold(name.rsplit(".", 1)[0])}
    extras = []
    for line in lines[1:]:
        if not strip_hashtags(line).strip():
            continue  # a line of hashtags only
        if fold(line) in names:
            continue  # the file name repeated in the caption
        extras.append(line)
    return _Caption(msg, title, extras)


def _accepted_slots(captions: Sequence[_Caption]) -> list[int]:
    """Positions (below the title) whose lines are section lines."""
    counts = Counter(fold(line) for c in captions for line in c.extras)
    depth = max((len(c.extras) for c in captions), default=0)
    accepted = []
    for slot in range(depth):
        lines = [c.extras[slot] for c in captions if len(c.extras) > slot]
        if len(lines) < 2:
            continue
        recurring = sum(1 for line in lines if counts[fold(line)] >= 2)
        if recurring < SLOT_RECURRING_SHARE * len(lines):
            continue
        accepted.append(slot)
    # A slot with one value for every file does not split anything.
    informative = [
        slot for slot in accepted if len({fold(c.extras[slot]) for c in captions if len(c.extras) > slot}) > 1
    ]
    return informative


def _is_reversed(captions: Sequence[_Caption], first: int, second: int) -> bool:
    """True when the slot written second is the more general one (parents listed after children)."""
    children: dict[str, set[str]] = {}
    parents: dict[str, set[str]] = {}
    for c in captions:
        if len(c.extras) > second:
            a, b = fold(c.extras[first]), fold(c.extras[second])
            children.setdefault(a, set()).add(b)
            parents.setdefault(b, set()).add(a)
    if not children:
        return False
    children_per_first = sum(len(v) for v in children.values()) / len(children)
    firsts_per_second = sum(len(v) for v in parents.values()) / len(parents)
    return firsts_per_second > children_per_first


class CaptionSections:
    id = "caption_sections"
    label = "Sections written in the captions"
    description = (
        "Deduces the table of contents from the section lines each file carries in its own "
        "caption; does not depend on the channel's hand-written menu message."
    )
    prior = 1.0

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        media = media_messages(messages)
        if len(media) < 2:
            return None
        captions = [_parse(m) for m in media]
        slots = _accepted_slots(captions)
        if not slots:
            return None
        if len(slots) >= 2 and _is_reversed(captions, slots[0], slots[1]):
            slots.reverse()
        for c in captions:
            c.labels = tuple(section_name(c.extras[s]) for s in slots if len(c.extras) > s)

        labeled = [c for c in captions if c.labels]
        paths = list(dict.fromkeys(c.labels for c in labeled))
        if len(labeled) < MIN_LABELED_SHARE * len(media) or len(paths) < 2:
            return None

        # Files without a section line: ask the menu (found through the hashtags it shares).
        menu = read_menu(messages)
        placed_by_menu = 0
        for c in captions:
            if c.labels:
                continue
            for tag in entity_hashtags(c.msg):
                if menu.paths.get(tag):
                    c.labels = menu.paths[tag]
                    placed_by_menu += 1
                    break

        contexts = {c.msg.id: Context(folders=c.labels, caption=c.title) for c in captions}
        number_lessons({c.msg.id: c.title for c in captions}, media, contexts)
        numbered = order_sections(contexts, media)

        notes = [
            f"{len(paths)} sections on {max(len(p) for p in paths)} level(s) deduced from the captions "
            f"of {len(labeled)} of {len(media)} files; the menu message was not used"
        ]
        stats: dict[str, object] = {
            "caption_levels": max(len(p) for p in paths),
            "files_with_section_line": len(labeled),
            "files_placed_by_menu": placed_by_menu,
        }
        if numbered:
            notes.append(f"{numbered} folder(s) numbered to keep the channel's order")
        if placed_by_menu:
            notes.append(f"{placed_by_menu} file(s) without a section line placed using the menu message")
        unplaced = sum(1 for c in captions if not c.labels)
        if unplaced:
            notes.append(f"{unplaced} file(s) without any section go to _extras")

        # Sections that come back after another one started are worth a warning.
        runs = sum(1 for prev, cur in pairwise(labeled) if prev.labels != cur.labels) + 1
        stats["section_runs"] = runs
        if runs > len(paths):
            notes.append(f"{runs - len(paths)} section(s) are interrupted by files of another section")

        # Cross-check against the menu: does its heading above a file's tag match the deduced leaf?
        checked = agreed = 0
        for c in labeled:
            for tag in entity_hashtags(c.msg):
                if menu.paths.get(tag):
                    checked += 1
                    agreed += fold(menu.paths[tag][-1]) == fold(c.labels[-1])
                    break
        if checked:
            stats.update(menu_checked=checked, menu_agreed=agreed)
            if agreed == checked:
                notes.append(f"agrees with the channel's menu message on all {checked} files it lists")
            else:
                notes.append(
                    f"differs from the channel's menu message on {checked - agreed} of {checked} files "
                    "(the captions win)"
                )

        return make_result(
            self, messages, contexts, notes=notes, extra_stats=stats, toc=self._tree(info, captions)
        )

    @staticmethod
    def _tree(info: ChannelInfo, captions: Sequence[_Caption]) -> TocNode:
        root = TocNode(title=info.title or "Table of contents")
        nodes: dict[tuple[str, ...], TocNode] = {(): root}
        for c in captions:
            if not c.labels:
                continue
            for depth in range(1, len(c.labels) + 1):
                path = c.labels[:depth]
                if path not in nodes:
                    nodes[path] = TocNode(title=path[-1], msg_id=c.msg.id)
                    nodes[path[:-1]].children.append(nodes[path])
            nodes[c.labels].media_ids.append(c.msg.id)
        return root


STRATEGY = CaptionSections()
