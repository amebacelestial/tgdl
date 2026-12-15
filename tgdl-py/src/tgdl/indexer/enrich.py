"""Message enrichment applied before the strategies run.

Enrichers fill in information that Telegram leaves implicit, so every strategy sees it
without re-implementing the logic. Each enricher is a small pure function
`(messages, info) -> new list of messages` that keeps the order and never mutates its
input (`Message` is frozen; changes go through `dataclasses.replace`).

Rules for adding an enricher to `ENRICHERS`:
- only derive data that is unambiguous (copying information that is already there);
- never overwrite information a message already carries;
- never decide folders: folder semantics belong to the strategies.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace

from tgdl.models import ChannelInfo, Message

Enricher = Callable[[list[Message], ChannelInfo], list[Message]]


def _has_text(msg: Message) -> bool:
    return bool(msg.text.strip())


def propagate_album_captions(messages: list[Message], info: ChannelInfo) -> list[Message]:
    """Album members without text inherit the caption of the album member that has one.

    Telegram stores an album caption on a single item (usually the first one, but not
    always). The caption (with its entities) is copied to the members whose text is empty
    or whitespace-only. When several members carry *different* captions the members are
    individually captioned, so the empty ones are ambiguous and are left untouched.
    """
    captions: dict[tuple[int, int], Message | None] = {}  # album -> captioned member (None: ambiguous)
    for msg in messages:
        if not msg.album_id or not _has_text(msg):
            continue
        key = (msg.chat_id, msg.album_id)
        if key not in captions:
            captions[key] = msg
        elif (source := captions[key]) is not None and source.text.strip() != msg.text.strip():
            captions[key] = None

    if not captions:
        return list(messages)

    result: list[Message] = []
    for msg in messages:
        source = captions.get((msg.chat_id, msg.album_id)) if msg.album_id else None
        if source is not None and not _has_text(msg):
            msg = replace(msg, text=source.text, entities=source.entities)
        result.append(msg)
    return result


#: Applied in order by `enrich`.
ENRICHERS: tuple[Enricher, ...] = (propagate_album_captions,)


def enrich(messages: Sequence[Message], info: ChannelInfo) -> list[Message]:
    """Return a new oldest-first list of messages with derived information filled in."""
    result = list(messages)
    for step in ENRICHERS:
        result = step(result, info)
    return result
