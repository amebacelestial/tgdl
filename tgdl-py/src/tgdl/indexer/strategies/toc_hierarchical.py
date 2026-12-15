"""Hierarchical table of contents (Node "hierarchical" mode).

A TOC with ``= Title`` (first level) / ``== Title`` (second level) lines and file tags
(``#F001``); each media message is placed by direct lookup of the first file tag of its
caption. The caption combines the name written next to the tag in the TOC with the file's
own caption.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from tgdl.indexer.paths import structured_folders
from tgdl.indexer.strategies.base import make_result
from tgdl.indexer.text import first_file_tag
from tgdl.indexer.toc import (
    TocFormat,
    build_toc_tree,
    find_toc,
    lesson_caption,
    node_caption,
    parse_toc,
    same_name,
)
from tgdl.models import ChannelInfo, Context, Message, StrategyResult

log = logging.getLogger(__name__)


class TocHierarchical:
    id = "toc_hierarchical"
    label = "Table of contents (levels and tags)"
    description = (
        "TOC with '=' (first level) / '==' (second level) lines; media matched by the #tag in their caption."
    )
    prior = 0.97

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        toc = find_toc(messages, info.pinned_ids)
        if toc is None:
            return None
        parsed = parse_toc(toc.text)
        if parsed.format is not TocFormat.HIERARCHICAL or not parsed.map:
            return None

        excluded = frozenset(toc.msg_ids)
        contexts: dict[int, Context] = {}
        unmatched = 0
        for msg in messages:
            if msg.media is None or msg.id in excluded:
                continue
            tag = first_file_tag(msg.text)
            entry = parsed.map.get(tag) if tag else None
            folders: tuple[str, ...] = ()
            lesson: str | None = None
            if entry is None:
                unmatched += 1
            else:
                folders = structured_folders(entry.course, entry.module, entry.submodule)
                leaf = folders[-1] if folders else None
                lesson = None if same_name(entry.title, leaf) else entry.title
            caption = lesson_caption(lesson, node_caption(msg.text), msg.file_name)
            contexts[msg.id] = Context(folders=folders, caption=caption)

        titled = sum(1 for e in parsed.map.values() if e.title)
        notes = [
            f"TOC with {len(parsed.map)} tags in {len(toc.msg_ids)} message(s), {titled} named in the TOC"
        ]
        if unmatched:
            notes.append(f"{unmatched} media without a TOC tag go to _extras")
        log.debug("toc_hierarchical: %d media, %d unmatched", len(contexts), unmatched)
        result = make_result(
            self,
            messages,
            contexts,
            excluded_ids=excluded,
            notes=notes,
            extra_stats={
                "toc_format": parsed.format.value,
                "toc_tags": len(parsed.map),
                "unmatched": unmatched,
            },
        )
        seed = [structured_folders(e.course, e.module, e.submodule) for e in parsed.map.values()]
        result.toc = build_toc_tree(info.title or "Table of contents", contexts, seed=seed)
        return result


STRATEGY = TocHierarchical()
