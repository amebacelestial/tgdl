"""Contextual tags (Node "contextual" mode).

Text-only messages carrying a file tag (``#A01``) open a section; the media that follow
belong to it. The section title comes from the TOC (blocklist/simple/hierarchical) when
the tag is listed there, otherwise from the message itself.

Names from the channel are never dropped: the TOC title of the section tag and the text of the
section message are folded into the captions of the section's media when they are not
already the folder name.

Deviation from Node: media before the first section get empty folders (``_extras``)
instead of Node's ``SemModulo`` folder.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from tgdl.indexer.paths import structured_folders
from tgdl.indexer.strategies.base import make_result
from tgdl.indexer.text import clean_title, compose_title, first_file_tag, is_meaningful_title
from tgdl.indexer.toc import (
    ParsedToc,
    build_toc_tree,
    find_toc,
    js_len,
    js_trim,
    lesson_caption,
    node_caption,
    parse_toc,
    same_name,
)
from tgdl.models import ChannelInfo, Context, Message, StrategyResult

log = logging.getLogger(__name__)


def _title_line(text: str) -> str | None:
    lines = [s for s in (js_trim(line) for line in text.split("\n")) if s]
    return next((s for s in lines if not s.startswith("#") and js_len(s) > 2), None)


def section_title(text: str, tag: str) -> str:
    """Title of a section message: first line not starting with '#' and longer than 2 (Node)."""
    title = _title_line(text)
    return clean_title(title) if title else tag


def header_name(text: str) -> str | None:
    """The name a section message gives: the text on its tag line, else its title line."""
    name = node_caption(text)
    if not name and (line := _title_line(text)):
        name = clean_title(line) or None
    return name if is_meaningful_title(name) else None


class TocTagsContextual:
    id = "toc_tags_contextual"
    label = "Section tags"
    description = "Text messages with a #tag open a section for the media that follow (titles from the TOC)."
    prior = 0.9

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        toc = find_toc(messages, info.pinned_ids)
        parsed = parse_toc(toc.text) if toc else ParsedToc()
        excluded = frozenset(toc.msg_ids) if toc else frozenset()

        course: str | None = None
        module: str | None = None
        submodule: str | None = None
        tags_found = 0
        before_first = 0
        lesson: str | None = None  # names of the current section that are not its folder
        contexts: dict[int, Context] = {}
        anchors: dict[tuple[str, ...], int] = {}

        for msg in messages:
            if msg.id in excluded:
                continue
            if msg.media is None:
                tag = first_file_tag(msg.text)
                if not tag:
                    continue
                tags_found += 1
                entry = parsed.map.get(tag)
                if entry is not None:
                    course = entry.course or course
                    module = entry.module or module
                    submodule = entry.submodule or submodule
                else:
                    module = section_title(msg.text, tag)
                    submodule = None
                folders = structured_folders(course, module, submodule)
                anchors.setdefault(folders, msg.id)
                leaf = folders[-1] if folders else None
                lesson = None
                for name in (entry.title if entry else None, header_name(msg.text)):
                    if name and not same_name(name, leaf):
                        lesson = compose_title(lesson, name)
                continue
            if tags_found == 0:
                before_first += 1
            contexts[msg.id] = Context(
                folders=structured_folders(course, module, submodule),
                caption=lesson_caption(lesson, node_caption(msg.text), msg.file_name),
            )

        if tags_found == 0:
            return None
        notes = [f"{tags_found} section message(s) with tags"]
        if parsed.format is not None:
            notes.append(f"titles from a {parsed.format.value} TOC ({len(parsed.map)} tags)")
        if before_first:
            notes.append(f"{before_first} media before the first section go to _extras")
        log.debug("toc_tags_contextual: %d tags, %d media", tags_found, len(contexts))
        result = make_result(
            self,
            messages,
            contexts,
            excluded_ids=excluded,
            notes=notes,
            extra_stats={
                "toc_format": parsed.format.value if parsed.format else None,
                "section_messages": tags_found,
            },
        )
        result.toc = build_toc_tree(info.title or "Sections", contexts, seed=anchors, anchors=anchors)
        return result


STRATEGY = TocTagsContextual()
