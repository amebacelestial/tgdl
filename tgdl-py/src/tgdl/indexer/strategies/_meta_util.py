"""Private helpers shared by the metadata strategies.

The leading underscore keeps this module out of strategy discovery.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import UTC, datetime

from tgdl.indexer.text import extract_caption
from tgdl.models import Context, Message

#: Strategies that organize by metadata only. `forum_topics` never nests them inside a topic.
METADATA_STRATEGY_IDS: frozenset[str] = frozenset(
    {"forum_topics", "hashtag_categories", "albums", "forward_origin", "by_date", "by_type"}
)

#: Always-available fallback layouts; they carry no structure worth nesting.
FALLBACK_STRATEGY_IDS: frozenset[str] = frozenset({"linear", "mirror"})

#: Any hashtag (Unicode letters allowed) that is not glued to a word, a URL path or an entity.
HASHTAG_RE = re.compile(r"(?<![\w/&#])#(\w+)")

_URL_LINE_RE = re.compile(r"^\s*(?:https?://|www\.|t\.me/)", re.IGNORECASE)


def caption_of(text: str | None) -> str | None:
    """Title used to name a media file, based on `extract_caption`.

    Hashtags are removed first (including non-ASCII ones such as `#café`, which
    `extract_caption` alone would only cut in half). When the first line holds nothing but
    hashtags/emoji, the next meaningful line is used instead; bare links are skipped.
    """
    if not text:
        return None
    for line in text.split("\n"):
        if _URL_LINE_RE.match(line):
            continue
        caption = extract_caption(HASHTAG_RE.sub(" ", line))
        if caption:
            return caption
    return None


def build_contexts(
    media: Iterable[Message], folder_of: Callable[[Message], tuple[str, ...]]
) -> dict[int, Context]:
    """One Context per media message; an empty folder tuple leaves the file unplaced."""
    return {m.id: Context(folders=folder_of(m), caption=caption_of(m.text)) for m in media}


def utc_datetime(timestamp: int) -> datetime:
    """Message date as an aware UTC datetime (never the local timezone)."""
    return datetime.fromtimestamp(timestamp, tz=UTC)
