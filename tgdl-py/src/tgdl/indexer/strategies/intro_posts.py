"""Strategy `intro_posts`: a post that introduces a run of files opens a folder.

Many channels and file bots deliver a collection as "cover post, then its files": a photo with a
caption (or a plain text) whose first line is the title, followed by the documents and videos.
No keyword, numbering or hashtag is involved, so this is what is left to read when nothing else
marks the structure.

Rules (none of them tied to a format):

- *Files* are documents, videos and audio. Photos and stickers are never files; a message with
  text that is not a file (a text message, a captioned photo) is a possible *introduction*.
- A block opens at the first file after an introduction. A cover (media with a caption) or a
  bot command (a new request in a bot chat) may introduce a single file; a plain text needs at
  least two files behind it, otherwise it is a note inside the current block.
- A bot command also resets the context: what was said before the request does not introduce
  what is sent after it.
- The block's title is the first line of the nearest introduction that names something; a
  line repeated in front of several blocks ("Download:") is passed over when another one is
  available. Blocks without a usable title stay apart as "Untitled".
- Blocks are never merged, even with equal titles: two deliveries of "Section 01 ... 05" are
  two different things. Each folder carries its position ("03 Title") unless the titles number
  themselves, so the names stay the same when later posts add blocks.
- Inside a block, section numbers stated in captions or file names become subfolders when the
  sections hold several files each; otherwise the files stay together under their own names.
- A folder without videos keeps its documents in place (`Context.in_place`): there the
  documents are the content, not material attached to a video.

The strategy stands down when the introductions are numbered headings ("SEASON 2 – X":
`headings` reads those in two levels) and when the blocks cut through sections that the
captions number (the introductions are then chatter between batches of one sequence).
"""

from __future__ import annotations

import itertools
import logging
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

from tgdl.indexer.strategies._textparse import (
    Numbering,
    dedupe_seq_hints,
    file_stem,
    final_caption,
    first_line,
    guess_language,
    is_junk_file_name,
    media_caption,
    module_names,
    numbered_title,
    parse_heading_line,
    parse_numbering,
    tidy,
    toc_from_contexts,
    truncate_words,
)
from tgdl.indexer.strategies.base import make_result
from tgdl.indexer.text import fold, is_meaningful_title
from tgdl.models import VIDEO_KINDS, ChannelInfo, Context, MediaKind, Message, StrategyResult

log = logging.getLogger(__name__)

#: Media that make up the content. Photos, stickers and GIFs illustrate or decorate it.
FILE_KINDS = frozenset(
    {MediaKind.DOCUMENT, MediaKind.VIDEO, MediaKind.VIDEO_NOTE, MediaKind.AUDIO, MediaKind.VOICE}
)
MIN_BLOCKS = 2
#: Files a plain text must have behind it to open a block (a cover or a command needs one).
MIN_TEXT_RUN = 2
#: Share of the blocks that must have a title of their own.
MIN_TITLED = 0.5
#: Blocks per introduction-like post; lower means the posts are conversation, not structure.
MIN_INTRO_SHARE = 0.25
#: Share of the introductions that may be numbered headings before `headings` takes over.
MAX_HEADING_SHARE = 0.5
#: Share of the block boundaries that may fall inside one numbered section.
MAX_SPLIT_MODULES = 1 / 3
MAX_TITLE = 80
#: Inner section folders need this many numbered files and this many files per section.
MIN_INNER_FILES = 3
MIN_PER_MODULE = 1.5

_UNTITLED = {"pt": "Sem título", "es": "Sin título", "en": "Untitled"}
_COLON_RE = re.compile(r"\s*:\s+")


@dataclass(slots=True)
class _Block:
    intros: list[Message]  # the posts in front of the files, oldest first
    by_command: bool  # opened by a bot command (a request)
    members: list[Message] = field(default_factory=list)  # media of the block, message order
    title: str = ""
    anchor: int | None = None  # message that gave the title (else the first introduction)

    @property
    def files(self) -> list[Message]:
        return [m for m in self.members if _is_file(m)]


def _is_file(m: Message) -> bool:
    return m.media is not None and m.media.kind in FILE_KINDS


def _is_command(m: Message) -> bool:
    return m.media is None and any(e.type == "botCommand" and e.offset == 0 for e in m.entities)


def _is_intro(m: Message) -> bool:
    return not _is_file(m) and not _is_command(m) and bool(m.text.strip())


def _run_length(messages: Sequence[Message], start: int, enough: int) -> int:
    """Files from `start` up to the next introduction or command (counting stops at `enough`)."""
    count = 0
    for m in messages[start:]:
        if _is_file(m):
            count += 1
            if count >= enough:
                break
        elif _is_command(m) or _is_intro(m):
            break
    return count


def _split(messages: Sequence[Message]) -> tuple[list[_Block], list[Message], int]:
    """(blocks, media in front of the first block, introduction-like posts seen)."""
    blocks: list[_Block] = []
    loose: list[Message] = []
    current: _Block | None = None
    intros: list[Message] = []
    held: list[Message] = []  # non-file media waiting to know which block they belong to
    fresh = False  # a bot command was seen since the last file
    candidates = 0

    def home() -> list[Message]:
        return current.members if current is not None else loose

    for pos, m in enumerate(messages):
        if _is_command(m):
            home().extend(held)
            intros, held, fresh = [], [], True
        elif _is_file(m):
            if intros or fresh:
                strong = fresh or any(i.media is not None for i in intros)
                need = 1 if strong else MIN_TEXT_RUN
                if _run_length(messages, pos, need) >= need:
                    current = _Block(intros=intros, by_command=fresh)
                    blocks.append(current)
                home().extend(held)
                intros, held, fresh = [], [], False
            home().append(m)
        elif _is_intro(m):
            candidates += 1
            intros.append(m)
            if m.media is not None:
                held.append(m)
        elif m.media is not None:
            (held if intros or fresh else home()).append(m)
    home().extend(held)
    return blocks, loose, candidates


def _title(m: Message) -> str:
    line = _COLON_RE.sub(" - ", first_line(m.text))
    return truncate_words(tidy(line), MAX_TITLE)


def _name_blocks(blocks: Sequence[_Block]) -> int:
    """Give each block its title; returns how many got one that names something.

    The nearest introduction wins. One whose line also stands in front of other blocks is
    passed over when the block has another; a generic line ("Part 2") is still better than
    no name at all, but does not count as a title.
    """
    titles = [[(i, t) for i in reversed(b.intros) if (t := _title(i))] for b in blocks]
    seen: Counter[str] = Counter()
    for options in titles:
        seen.update({fold(t) for _, t in options})
    titled = 0
    for block, options in zip(blocks, titles, strict=True):
        naming = [(i, t) for i, t in options if is_meaningful_title(t)]
        chosen = next(((i, t) for i, t in naming if seen[fold(t)] < 2), None)
        chosen = chosen or (naming[0] if naming else None)
        titled += chosen is not None
        chosen = chosen or (options[0] if options else None)
        if chosen is not None:
            block.anchor, block.title = chosen[0].id, chosen[1]
        elif block.intros:
            block.anchor = block.intros[0].id
    return titled


def _folder_names(blocks: Sequence[_Block], untitled: str) -> list[str]:
    """One distinct folder name per block, in channel order."""
    used: Counter[str] = Counter()
    names: list[str] = []
    for block in blocks:
        base = block.title or untitled
        used[fold(base)] += 1
        names.append(base if used[fold(base)] == 1 else f"{base} ({used[fold(base)]})")
    if sum(1 for b in blocks if b.title[:1].isdigit()) * 2 >= len(blocks):
        return names  # the titles carry their own order
    width = max(2, len(str(len(blocks))))
    return [f"{position:0{width}d} {name}" for position, name in enumerate(names, start=1)]


def _numbering(m: Message) -> Numbering | None:
    """Numbering stated in the caption, or in the file name when there is no caption."""
    line = first_line(m.text)
    if line:
        return parse_numbering(line)
    if m.media is not None and m.media.file_name and not is_junk_file_name(m.media.file_name):
        return parse_numbering(file_stem(m.media.file_name))
    return None


def _cuts_modules(blocks: Sequence[_Block], numbering: dict[int, Numbering]) -> bool:
    """True when the block boundaries fall inside sections that the captions number."""
    edges: list[tuple[tuple[str, int], tuple[str, int]]] = []  # (first, last) section key per block
    for block in blocks:
        keys = [key for m in block.files if (n := numbering.get(m.id)) and (key := n.module_key) is not None]
        if keys:
            edges.append((keys[0], keys[-1]))
    known = len(edges) - 1
    if known < 2:
        return False
    inside = sum(1 for before, after in itertools.pairwise(edges) if before[1] == after[0])
    return inside / known > MAX_SPLIT_MODULES


def _inner_modules(files: Sequence[Message], numbering: dict[int, Numbering], lang: str) -> dict[int, str]:
    """Section subfolder per file of one block ({} when its files should stay together)."""
    parsed = {m.id: n for m in files if (n := numbering.get(m.id)) is not None and n.module is not None}
    if len(parsed) < max(MIN_INNER_FILES, 0.5 * len(files)):
        return {}
    keys: list[tuple[tuple[str, int], str | None]] = []
    stated: dict[tuple[str, int], Counter[str]] = {}
    for n in parsed.values():
        key = n.module_key
        assert key is not None
        keys.append((key, n.module_lang))
        if n.module_title:
            stated.setdefault(key, Counter())[n.module_title] += 1
    distinct = {key for key, _ in keys}
    if len(distinct) < 2 or len(parsed) / len(distinct) < MIN_PER_MODULE:
        return {}
    names = module_names(keys, lang, {key: c.most_common(1)[0][0] for key, c in stated.items()})
    out: dict[int, str] = {}
    current: tuple[str, int] | None = None
    for m in files:
        n = parsed.get(m.id)
        if n is not None:
            current = n.module_key
        if current is not None:
            out[m.id] = names[current]
    return out


class IntroPostsStrategy:
    id = "intro_posts"
    label = "Posts that introduce files"
    description = (
        "A post followed by a run of files (a cover photo with a caption, a text, a bot request) "
        "opens a folder named after its first line; no keyword, number or hashtag needed."
    )
    prior = 0.85

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        blocks, loose, candidates = _split(messages)
        if len(blocks) < MIN_BLOCKS or len(blocks) < MIN_INTRO_SHARE * candidates:
            return None
        titled = _name_blocks(blocks)
        if titled < MIN_TITLED * len(blocks):
            return None
        named = sum(1 for b in blocks if b.title)
        headings = sum(
            1
            for b in blocks
            if b.title and (h := parse_heading_line(b.title)) is not None and h.cls in ("P", "C", "N")
        )
        if headings > MAX_HEADING_SHARE * named:
            return None  # numbered headings: `headings` knows their levels

        media = [m for m in messages if m.media is not None]
        numbering = {m.id: n for m in media if _is_file(m) and (n := _numbering(m)) is not None}
        if _cuts_modules(blocks, numbering):
            return None  # the posts sit inside numbered sections: not a structure

        lang = guess_language(messages)
        names = _folder_names(blocks, _UNTITLED.get(lang, _UNTITLED["en"]))
        contexts: dict[int, Context] = {}
        anchors: dict[tuple[str, ...], int] = {}  # folder path -> introduction that anchors it
        with_modules = 0
        for block, name in zip(blocks, names, strict=True):
            inner = _inner_modules(block.files, numbering, lang)
            with_modules += bool(inner)
            for m in block.members:
                n = numbering.get(m.id) if m.id in inner else None
                if n is None:
                    own, seq = media_caption(m)
                else:  # the section number already names the subfolder
                    own, seq = numbered_title(n, first_line(m.text) or file_stem(m.file_name or "")), n.lesson
                folders = (name, inner[m.id]) if m.id in inner else (name,)
                contexts[m.id] = Context(folders=folders, caption=final_caption(m, own), seq_hint=seq)
            if block.anchor is not None:
                anchors[(name,)] = block.anchor
        for m in loose:
            contexts[m.id] = Context(caption=final_caption(m, media_caption(m)[0]))

        by_id = {m.id: m for m in messages}
        dedupe_seq_hints(contexts, by_id)

        # Documents are the content of a folder that holds no videos.
        with_video = {
            contexts[m.id].folders
            for m in media
            if m.id in contexts and m.media.kind in VIDEO_KINDS  # type: ignore[union-attr]
        }
        for ctx in contexts.values():
            ctx.in_place = bool(ctx.folders) and ctx.folders not in with_video

        files_in = sum(len(b.files) for b in blocks)
        covers = sum(1 for b in blocks if any(i.media is not None for i in b.intros))
        requests = sum(1 for b in blocks if b.by_command)
        notes = [
            f"{len(blocks)} posts introduce {files_in} files "
            f"({covers} with a cover, {requests} after a bot command)"
        ]
        if named < len(blocks):
            notes.append(f"{len(blocks) - named} block(s) without a title of their own")
        if with_modules:
            notes.append(f"{with_modules} block(s) split into numbered sections")
        if loose:
            notes.append(f"{len(loose)} file(s) before the first introduction go to _extras")

        result = make_result(
            self,
            messages,
            contexts,
            notes=notes,
            extra_stats={
                "blocks": len(blocks),
                "titled": titled,
                "covers": covers,
                "requests": requests,
                "blocks_with_modules": with_modules,
            },
        )
        result.toc = toc_from_contexts(info.title or self.label, messages, contexts, anchors)
        return result


STRATEGY = IntroPostsStrategy()
