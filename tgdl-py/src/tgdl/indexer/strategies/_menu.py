"""The channel's menu, found by how hashtags relate messages to each other.

A hashtag that organises a channel appears at least twice: on the file it identifies and in the
message the owner wrote to navigate (the menu / table of contents). So the menu does not have to
be recognised by its wording or layout: it is whichever message carries several hashtags that
also appear on other messages. It may be split over any number of messages, anywhere in the
channel; they are read as one stream in message order.

The stream is then read line by line with no channel-specific syntax:

- a line without hashtags is a heading. Its depth is the number of repeated marker characters
  it starts with ("=" -> 1, "==" -> 2, "###" -> 3, "--" -> 2); a line without a marker has
  depth 1. A heading replaces every open heading of the same or greater depth;
- a line with hashtags gives each of them the current heading path. Text next to a single
  hashtag ("#A01 - Intro", "Intro #A01") is that hashtag's own title;
- menus can be nested: when a menu message repeats, alone on a line, a hashtag that an earlier
  menu message listed and that no file or header uses ("#Part001 • First Steps" in the main
  menu, then at the top of the menu of that block), the message expands that section and its
  hashtags go under it;
- a heading that ends up above every hashtag ("Use the # to navigate") names nothing and is
  dropped; so is a heading that only repeats the name of the section it sits in.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from tgdl.indexer.tags import HASHTAG_ANY_RE, entity_hashtags, line_title, normalize_tag, strip_hashtags
from tgdl.indexer.text import extract_caption, fold, non_empty_lines
from tgdl.models import VIDEO_KINDS, Context, Message

#: A menu message has at least this many hashtags…
MENU_MIN_TAGS = 2
#: …and at least this share of them also appear on other messages (at least two of them).
MENU_SHARED_SHARE = 0.5
#: A file message can also be a menu (a cover image with the menu as caption), with stricter limits.
MEDIA_MENU_MIN_TAGS = 5
MEDIA_MENU_SHARED_SHARE = 0.8
#: Characters whose repetition at the start of a heading marks its depth.
_MARKERS = "=#-*>+~"
_MARKER_RE = re.compile(rf"^\s*([{re.escape(_MARKERS)}])\1*")
#: Lines that introduce the menu rather than name a section.
_INTRO_RE = re.compile(r"[:：]\s*$")
#: Share of numbered video titles a folder needs before the numbers are used as file numbers.
NUMBERED_SHARE = 0.8
#: "03. Example", "001 _Perspective I", "006_Outline", "12 - Intro" -> (number, rest)
_LESSON_NUMBER_RE = re.compile(r"^\s*(\d{1,4})\s*[.)_\-–—:]*\s*(\S.*)$")
_DIGITS_RE = re.compile(r"\d+")
_DIGIT_SPLIT_RE = re.compile(r"(\d+)")


@dataclass(slots=True)
class Menu:
    message_ids: list[int] = field(default_factory=list)
    paths: dict[str, tuple[str, ...]] = field(default_factory=dict)  # tag -> heading path (first listing)
    titles: dict[str, str] = field(default_factory=dict)  # tag -> its own title (first listing)
    order: list[str] = field(default_factory=list)  # tags in menu order
    expanded: set[str] = field(default_factory=set)  # tags that are sections with their own menu
    #: menu message id -> path of the section that message is the menu of (nested menus)
    expansions: dict[int, tuple[str, ...]] = field(default_factory=dict)
    #: tag -> every listing as (menu message id, heading path, own title), in message order
    listings: dict[str, list[tuple[int, tuple[str, ...], str | None]]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return bool(self.paths)

    def resolve(self, tag: str, at: int) -> tuple[tuple[str, ...], str | None]:
        """Heading path and title of `tag` for a message at id `at`.

        Channels reuse hashtags ("#B119" in two different blocks). A message means the listing in
        the closest menu message before it; failing that, the first listing.
        """
        listings = self.listings[tag]
        chosen = listings[0]
        for listing in listings:
            if listing[0] <= at:
                chosen = listing
        return chosen[1], chosen[2]


def section_name(line: str) -> str:
    """Display name of a heading or section line: markers and bullets at the ends removed."""
    return line_title(line) or line.strip()


def heading_depth(line: str) -> int:
    """1 for a plain line; the length of the leading marker run otherwise ("==" -> 2)."""
    match = _MARKER_RE.match(line)
    return max(1, len(match.group(0).strip())) if match else 1


def find_menu_messages(messages: Sequence[Message]) -> list[Message]:
    """Messages that act as the channel's menu, in message order."""
    occurrences: dict[str, int] = {}
    tags_of: dict[int, list[str]] = {}
    for msg in messages:
        tags = entity_hashtags(msg)
        tags_of[msg.id] = tags
        for tag in tags:
            occurrences[tag] = occurrences.get(tag, 0) + 1

    menus = []
    for msg in messages:
        tags = tags_of[msg.id]
        min_tags, min_share = (
            (MENU_MIN_TAGS, MENU_SHARED_SHARE)
            if msg.media is None
            else (MEDIA_MENU_MIN_TAGS, MEDIA_MENU_SHARED_SHARE)
        )
        if len(tags) < min_tags:
            continue
        shared = sum(1 for tag in tags if occurrences[tag] >= 2)
        if shared >= 2 and shared >= min_share * len(tags):
            menus.append(msg)
    return menus


def read_menu(messages: Sequence[Message]) -> Menu:
    """The heading path (and own title) the menu gives each hashtag."""
    menus = find_menu_messages(messages)
    menu_ids = {m.id for m in menus}
    # Hashtags used outside the menu messages (on files or on text headers).
    outside = {tag for msg in messages if msg.id not in menu_ids for tag in entity_hashtags(msg)}

    menu = Menu()
    defined_in: dict[str, int] = {}
    main_stack: list[tuple[int, str]] = []  # headings of the menu stream, kept across messages
    for msg in menus:
        menu.message_ids.append(msg.id)
        stack = main_stack
        for line in non_empty_lines(msg.text):
            tags = [normalize_tag(t) for t in HASHTAG_ANY_RE.findall(line)]
            rest = strip_hashtags(line).strip()
            if not tags:
                if _INTRO_RE.search(line) or not section_name(line):
                    continue  # "Menu:" and decoration lines are not sections
                name = section_name(line)
                if stack and fold(stack[-1][1]) == fold(name):
                    continue  # the section's own name written again below its hashtag
                depth = heading_depth(line)
                while stack and stack[-1][0] >= depth:
                    stack.pop()
                stack.append((depth, name))
                continue
            title = extract_caption(section_name(rest)) if len(tags) == 1 else None
            tag = tags[0]
            if len(tags) == 1 and defined_in.get(tag, msg.id) != msg.id and tag not in outside:
                # This message is the menu of a section listed earlier: nest what follows under it.
                name = menu.titles.get(tag) or title or tag
                stack = [(0, part) for part in (*menu.paths[tag], name)]
                menu.expanded.add(tag)
                menu.expansions[msg.id] = tuple(part for _, part in stack)
                continue
            path = tuple(name for _, name in stack)
            for tag in tags:
                listings = menu.listings.setdefault(tag, [])
                if listings and listings[-1][0] == msg.id:
                    continue  # repeated inside one message: the first mention counts
                listings.append((msg.id, path, title))
                if tag not in menu.paths:
                    menu.paths[tag] = path
                    menu.order.append(tag)
                    defined_in[tag] = msg.id
                    if title:
                        menu.titles[tag] = title

    # A heading above every hashtag splits nothing.
    while menu.paths and all(menu.paths.values()) and len({p[0] for p in menu.paths.values()}) == 1:
        shared = next(iter(menu.paths.values()))[0]
        menu.paths = {tag: path[1:] for tag, path in menu.paths.items()}
        menu.listings = {
            tag: [(mid, path[1:] if path[:1] == (shared,) else path, title) for mid, path, title in found]
            for tag, found in menu.listings.items()
        }
        menu.expansions = {
            mid: path[1:] if path[:1] == (shared,) else path for mid, path in menu.expansions.items()
        }
    return menu


def tag_shape(tag: str) -> str:
    """Family of a hashtag: digits collapsed ("b014" -> "bN", "part002" -> "partN")."""
    return _DIGITS_RE.sub("N", tag)


def _natural_key(name: str) -> list[tuple[int, int | str]]:
    """Sort key close to what file managers do: accents and case ignored, numbers by value."""
    return [(0, int(part)) if part.isdigit() else (1, part) for part in _DIGIT_SPLIT_RE.split(fold(name))]


def order_sections(contexts: dict[int, Context], media: Sequence[Message]) -> int:
    """Number sibling folders whose names carry no order of their own; returns how many were renamed.

    Folders are created in channel order, but a file manager sorts them by name: "Getting Started",
    "Café Culture", "Old Harbours" would come out shuffled. Where fewer than half of the siblings
    start with a number and sorting by name would change their order, each gets its position as a
    prefix ("01 Getting Started"). Siblings that already number themselves are left alone.
    """
    children: dict[tuple[str, ...], list[str]] = {}
    for msg in media:
        ctx = contexts.get(msg.id)
        if ctx is None:
            continue
        for depth in range(len(ctx.folders)):
            siblings = children.setdefault(ctx.folders[:depth], [])
            if ctx.folders[depth] not in siblings:
                siblings.append(ctx.folders[depth])

    renamed: dict[tuple[str, ...], str] = {}  # full original path -> new last component
    for parent, names in children.items():
        if len(names) < 2:
            continue
        numbered = sum(1 for name in names if name[:1].isdigit())
        if numbered * 2 >= len(names) or sorted(names, key=_natural_key) == names:
            continue
        width = max(2, len(str(len(names))))
        for position, name in enumerate(names, start=1):
            renamed[(*parent, name)] = f"{position:0{width}d} {name}"
    if renamed:
        for ctx in contexts.values():
            ctx.folders = tuple(
                renamed.get(ctx.folders[: depth + 1], name) for depth, name in enumerate(ctx.folders)
            )
    return len(renamed)


def number_lessons(
    titles: dict[int, str | None], media: Sequence[Message], contexts: dict[int, Context]
) -> None:
    """Use the titles' own leading numbers as file numbers where a folder numbers its videos.

    "03. Example" in a folder whose videos are numbered without repeats becomes file 3 named
    "Example", so the file is "03. Example.mp4" rather than "03. 03. Example.mp4".
    """
    by_folder: dict[tuple[str, ...], list[Message]] = {}
    for msg in media:
        ctx = contexts.get(msg.id)
        if ctx is not None and ctx.folders and msg.media is not None and msg.media.kind in VIDEO_KINDS:
            by_folder.setdefault(ctx.folders, []).append(msg)
    for videos in by_folder.values():
        parsed = [(msg, _LESSON_NUMBER_RE.match(titles.get(msg.id) or "")) for msg in videos]
        numbered = [(msg, int(m.group(1)), m.group(2)) for msg, m in parsed if m]
        if len(numbered) < NUMBERED_SHARE * len(videos):
            continue
        numbers = [n for _, n, _ in numbered]
        if len(set(numbers)) != len(numbers):
            continue  # repeated numbers are not file numbers
        for msg, number, rest in numbered:
            ctx = contexts[msg.id]
            ctx.seq_hint = number
            ctx.caption = extract_caption(rest) or ctx.caption
