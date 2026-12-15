"""Strategy `tag_menu`: sections from the channel's menu, located by hashtag relations.

For channels whose captions say nothing about sections, the structure lives in the menu the owner
wrote. This strategy finds that menu by relation — the messages whose hashtags also appear
elsewhere in the channel (see `_menu`) — and reads it without assuming a format: any heading
markers, any number of menu messages placed anywhere, menus nested inside menus.

How files reach a section:

- a file carrying a menu hashtag takes that hashtag's heading path;
- a text message carrying a menu hashtag is the header of the files below it ("#B001 - Overview",
  then a PDF and a video without any hashtag). A text header whose hashtag belongs to the same
  family but was left out of the menu still opens a section, next to the previous one;
- a file without a menu hashtag follows the last message that had one.

Header sections that hold only a couple of files each (one topic = one PDF + one video) would give
hundreds of tiny folders. When at least `SMALL_SECTIONS_SHARE` of them have at most
`SMALL_SECTION_FILES` files and there is a level above, they are folded into that level and the
header's name goes into the file names. The derived table of contents keeps the header level.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass

from tgdl.indexer.strategies._menu import number_lessons, order_sections, read_menu, section_name, tag_shape
from tgdl.indexer.strategies.base import make_result, media_messages
from tgdl.indexer.tags import entity_hashtags, strip_hashtags
from tgdl.indexer.text import compose_title, extract_caption, non_empty_lines
from tgdl.models import ChannelInfo, Context, MediaKind, Message, StrategyResult, TocNode

log = logging.getLogger(__name__)

#: Share of the media the menu must place for the strategy to apply.
MIN_PLACED_SHARE = 0.5
#: A header section with at most this many files is "small"…
SMALL_SECTION_FILES = 3
#: …and header sections are folded into their parent when at least this share of them is small.
SMALL_SECTIONS_SHARE = 0.8


@dataclass(slots=True)
class _Place:
    """Where one file goes before folding is decided."""

    parent: tuple[str, ...]  # heading path from the menu
    header: int | None = None  # id of the text header the file sits under, if any
    header_title: str | None = None
    menu_title: str | None = None  # the menu's own title for the file's hashtag


def _own_title(msg: Message) -> str | None:
    lines = non_empty_lines(msg.text)
    return extract_caption(section_name(strip_hashtags(lines[0]))) if lines else None


class TagMenu:
    id = "tag_menu"
    label = "Menu found through the hashtags"
    description = (
        "Finds the channel's menu by the hashtags it shares with the rest of the channel and reads "
        "its headings without assuming a format; handles menus split over several messages, menus "
        "nested inside menus and files that sit under tagged text headers."
    )
    prior = 0.99

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        menu = read_menu(messages)
        if not menu:
            return None
        menu_ids = set(menu.message_ids)
        media = media_messages(messages)
        if len(media) < 2:
            return None
        tags_of = {msg.id: entity_hashtags(msg) for msg in messages}
        stickers = {m.id for m in media if m.media is not None and m.media.kind is MediaKind.STICKER}
        # Families of the hashtags used on text headers ("bN"): an unlisted "#B149" is one too.
        header_shapes = {
            tag_shape(tag)
            for msg in messages
            if msg.media is None and msg.id not in menu_ids
            for tag in tags_of[msg.id]
            if tag in menu.paths
        }

        # Families of the sections that have a menu of their own ("partN").
        section_shapes = {tag_shape(tag) for tag in menu.expanded}

        places: dict[int, _Place] = {}
        titles: dict[int, str | None] = {}
        unplaced: list[int] = []
        current: _Place | None = None  # where the last message with a menu hashtag pointed
        container: tuple[str, ...] | None = None  # the section the text headers are being added to
        for msg in messages:
            if msg.id in menu_ids:
                if msg.id in menu.expansions:  # the menu of one section: its headers go inside it
                    container = menu.expansions[msg.id]
                    current = _Place(container)
                if msg.media is not None:  # a menu written on a file (cover image): still a file
                    titles[msg.id] = _own_title(msg)
                    unplaced.append(msg.id)
                continue
            tags = tags_of[msg.id]
            tag = next((t for t in tags if t in menu.paths), None)
            if msg.media is None:
                if tag is not None and tag_shape(tag) in section_shapes:
                    # the title message of a section that has no menu of its own
                    path, title = menu.resolve(tag, msg.id)
                    title = title or _own_title(msg)
                    container = (*path, title) if title else path
                    current = _Place(container)
                elif tag is not None:  # a tagged text message is the header of the files below it
                    path, title = menu.resolve(tag, msg.id)
                    container = path
                    current = _Place(path, header=msg.id, header_title=title or _own_title(msg))
                elif container is not None and len(tags) == 1 and tag_shape(tags[0]) in header_shapes:
                    # a header the menu forgot: a new section beside the previous one
                    current = _Place(container, header=msg.id, header_title=_own_title(msg))
                continue
            titles[msg.id] = _own_title(msg)
            if tag is not None:
                path, title = menu.resolve(tag, msg.id)
                current = _Place(path, menu_title=title)
                container = path
                places[msg.id] = current
            elif current is not None:
                places[msg.id] = current
            else:
                unplaced.append(msg.id)

        # Fold tiny header sections (a topic = a couple of files) into the level above.
        sizes: dict[int, int] = {}
        for msg_id, place in places.items():
            if place.header is not None and msg_id not in stickers:  # stickers are decoration
                sizes[place.header] = sizes.get(place.header, 0) + 1
        small = sum(1 for n in sizes.values() if n <= SMALL_SECTION_FILES)
        fold_headers = bool(sizes) and small >= SMALL_SECTIONS_SHARE * len(sizes)

        contexts: dict[int, Context] = {}
        logical: dict[int, tuple[str, ...]] = {}  # section path for the table of contents
        by_tag = by_header = 0
        for msg_id, place in places.items():
            own = titles[msg_id]
            if place.header is None:
                by_tag += 1
                contexts[msg_id] = Context(folders=place.parent, caption=compose_title(place.menu_title, own))
                logical[msg_id] = place.parent
                continue
            by_header += 1
            section = (*place.parent, place.header_title) if place.header_title else place.parent
            logical[msg_id] = section
            if fold_headers and place.parent:
                contexts[msg_id] = Context(
                    folders=place.parent, caption=compose_title(place.header_title, own)
                )
            else:
                contexts[msg_id] = Context(folders=section, caption=own)
        for msg_id in unplaced:
            contexts[msg_id] = Context(caption=titles.get(msg_id))

        placed = [c for c in contexts.values() if c.folders]
        folders = list(dict.fromkeys(c.folders for c in placed))
        if len(placed) < MIN_PLACED_SHARE * len(media) or len(folders) < 2:
            return None
        numbered = order_sections(contexts, media)
        number_lessons(titles, media, contexts)

        on_messages = {t for msg in messages if msg.id not in menu_ids for t in tags_of[msg.id]}
        unused = [t for t in menu.order if t not in on_messages and t not in menu.expanded]
        sections = list(dict.fromkeys(logical.values()))
        notes = [
            f"menu found in {len(menu.message_ids)} message(s) through {len(menu.paths)} hashtags shared "
            f"across the channel; {len(sections)} sections on {max(len(s) for s in sections)} level(s)",
            f"{by_tag} file(s) placed by their own hashtag, {by_header} by the text header above them",
        ]
        if menu.expanded:
            notes.append(f"{len(menu.expanded)} section(s) have a menu of their own (nested menus)")
        if fold_headers and by_header:
            notes.append(
                f"{len(sizes)} header sections of at most {max(sizes.values())} files folded into "
                f"{len(folders)} folders; header names go into the file names"
            )
        if numbered:
            notes.append(f"{numbered} folder(s) numbered to keep the channel's order")
        if unused:
            notes.append(f"{len(unused)} menu hashtag(s) lead to no message")
        if unplaced:
            notes.append(f"{len(unplaced)} file(s) not reachable from the menu go to _extras")
        stats = {
            "menu_messages": len(menu.message_ids),
            "menu_tags": len(menu.paths),
            "nested_menus": len(menu.expanded),
            "menu_tags_unused": len(unused),
            "files_by_tag": by_tag,
            "files_by_header": by_header,
            "header_sections": len(sizes),
            "headers_folded": bool(fold_headers and by_header),
            "folders_numbered": numbered,
        }
        return make_result(
            self,
            messages,
            contexts,
            excluded_ids={m.id for m in messages if m.id in menu_ids and m.media is None},
            notes=notes,
            extra_stats=stats,
            toc=self._tree(info, media, logical),
        )

    @staticmethod
    def _tree(info: ChannelInfo, media: Sequence[Message], logical: dict[int, tuple[str, ...]]) -> TocNode:
        """The table of contents by section, down to the header level even when folders are folded."""
        root = TocNode(title=info.title or "Table of contents")
        nodes: dict[tuple[str, ...], TocNode] = {(): root}
        for msg in media:
            path = logical.get(msg.id)
            if not path:
                continue
            for depth in range(1, len(path) + 1):
                if path[:depth] not in nodes:
                    nodes[path[:depth]] = TocNode(title=path[depth - 1], msg_id=msg.id)
                    nodes[path[: depth - 1]].children.append(nodes[path[:depth]])
            nodes[path].media_ids.append(msg.id)
        return root


STRATEGY = TagMenu()
