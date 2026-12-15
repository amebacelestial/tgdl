"""Strategy `reply_threads`: media replying to a text message belong to that message's section.

- media replying to a text-only message: the first line of that message is the folder;
- media replying to a media message inherit its section (chains resolved transitively,
  cycles guarded);
- a section text that itself replies to another text message gets it as parent folder;
- album members share the section of the placed member.

Only meaningful when replies are common (>= 30% of media reply to a known message).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence

from tgdl.indexer.strategies._textparse import (
    dedupe_seq_hints,
    final_caption,
    first_line,
    media_caption,
    tidy,
    truncate_words,
)
from tgdl.indexer.strategies.base import make_result, media_messages
from tgdl.models import ChannelInfo, Context, Message, StrategyResult

log = logging.getLogger(__name__)

MIN_REPLY_RATIO = 0.3
MAX_DEPTH = 64
MAX_LEVELS = 3


class ReplyThreadsStrategy:
    id = "reply_threads"
    label = "Reply threads"
    description = "Media replying to a text message are grouped under that message's first line."
    prior = 0.60

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        media = media_messages(messages)
        if len(media) < 3:
            return None
        by_id = {m.id: m for m in messages}
        replies = [m for m in media if m.reply_to_id is not None and m.reply_to_id in by_id]
        if len(replies) < 2 or len(replies) / len(media) < MIN_REPLY_RATIO:
            return None

        def root_text(m: Message) -> Message | None:
            """Follow replies through media messages up to the first text-only message."""
            seen = {m.id}
            cur = m
            for _ in range(MAX_DEPTH):
                if cur.reply_to_id is None or cur.reply_to_id in seen:
                    return None
                nxt = by_id.get(cur.reply_to_id)
                if nxt is None:
                    return None
                if nxt.media is None:
                    return nxt
                seen.add(nxt.id)
                cur = nxt
            return None

        path_cache: dict[int, tuple[str, ...]] = {}

        def section_path(t: Message) -> tuple[str, ...]:
            if t.id in path_cache:
                return path_cache[t.id]
            names: list[str] = []
            seen: set[int] = set()
            cur: Message | None = t
            while cur is not None and cur.id not in seen and len(names) < MAX_LEVELS:
                seen.add(cur.id)
                name = truncate_words(tidy(first_line(cur.text)))
                if name:
                    names.append(name)
                parent = by_id.get(cur.reply_to_id) if cur.reply_to_id is not None else None
                cur = parent if parent is not None and parent.media is None else None
            path = tuple(reversed(names))
            path_cache[t.id] = path
            return path

        folders: dict[int, tuple[str, ...]] = {}
        sections: set[int] = set()
        for m in media:
            t = root_text(m)
            if t is not None and (path := section_path(t)):
                folders[m.id] = path
                sections.add(t.id)
        if not folders:
            return None

        album_folder: dict[int, tuple[str, ...]] = {}
        for m in media:
            if m.album_id and m.id in folders:
                album_folder.setdefault(m.album_id, folders[m.id])
        from_albums = 0
        for m in media:
            if m.id not in folders and m.album_id in album_folder:
                folders[m.id] = album_folder[m.album_id]
                from_albums += 1

        contexts: dict[int, Context] = {}
        for m in media:
            own, seq = media_caption(m)
            caption = final_caption(m, own)  # the replied text is the leaf folder
            contexts[m.id] = Context(folders=folders.get(m.id, ()), caption=caption, seq_hint=seq)
        dedupe_seq_hints(contexts, by_id)

        notes = [
            f"{len(replies)}/{len(media)} media are replies; "
            f"{len(sections)} sections from replied text messages"
        ]
        if from_albums:
            notes.append(f"{from_albums} album members placed with their album")
        return make_result(
            self,
            messages,
            contexts,
            excluded_ids=sections,
            notes=notes,
            extra_stats={"replies": len(replies)},
        )


STRATEGY = ReplyThreadsStrategy()
