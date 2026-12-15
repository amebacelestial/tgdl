"""Hashtags as Telegram sees them (pure helpers for the `tag_index` strategy and the app).

Telegram attaches a ``hashtag`` text entity to every hashtag it recognises; clicking a tag
asks the server for every message of the chat carrying it. This module reads those
entities (with UTF-16-correct offsets), collects the distinct tags of a history (the list
the app sends to ``TdApi.build_tag_index``), builds the same index offline from the
entities, and compares a server index with the local one.

Tags are normalized to the form used by `ChannelInfo.tag_index`: no ``#``, case-folded,
Unicode letters/digits/underscore kept (``#Café`` -> ``café``).
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from tgdl.indexer.text import extract_caption
from tgdl.models import Message

log = logging.getLogger(__name__)

#: Characters Telegram accepts inside a hashtag besides letters/digits/underscore:
#: ZERO WIDTH NON-JOINER (Persian) and MIDDLE DOT (Catalan "l·l").
_EXTRA_TAG_CHARS = "‌·"
_TAG_CHAR = rf"[\w{_EXTRA_TAG_CHARS}]"
_TAG_BODY_RE = re.compile(rf"{_TAG_CHAR}+")

#: Approximation of Telegram's hashtag rule for messages without entities: "#" not glued to a
#: word character, a body of letters/digits/underscore that is not followed by another "#"
#: (``#ab#cd`` is not a hashtag), and at least one letter (checked in code).
HASHTAG_FALLBACK_RE = re.compile(rf"(?<!{_TAG_CHAR})#({_TAG_CHAR}++)(?!#)")
#: Any hashtag-looking token (used to strip tags out of titles, optional ``@username`` suffix).
HASHTAG_ANY_RE = re.compile(rf"#{_TAG_CHAR}+(?:@\w+)?")
_URL_RE = re.compile(r"(?:https?://|www\.|t\.me/)\S+", re.IGNORECASE)
_URL_LINE_RE = re.compile(r"^\s*(?:https?://|www\.|t\.me/)", re.IGNORECASE)


# ─── Tags of one message ──────────────────────────────────────


def normalize_tag(tag: str) -> str:
    """``"#F001"`` -> ``"f001"``; ``"#Café"`` -> ``"café"``; ``"#tag@chan"`` -> ``"tag"``.

    Leading ``#`` and whitespace are dropped, the body stops at the first character that
    cannot be part of a hashtag, and the result is case-folded. Returns "" for no body.
    """
    m = _TAG_BODY_RE.match(tag.strip().lstrip("#"))
    return m.group(0).casefold() if m else ""


def _tag_body(token: str) -> str:
    """Original-case body of a hashtag token (``"#Tag@chan"`` -> ``"Tag"``)."""
    m = _TAG_BODY_RE.match(token.lstrip("#"))
    return m.group(0) if m else ""


def _entity_tokens(msg: Message) -> list[str]:
    """Text covered by the message's ``hashtag`` entities (offsets are UTF-16 code units)."""
    hashtag_entities = [e for e in msg.entities if e.type == "hashtag" and e.length > 0]
    if not hashtag_entities:
        return []
    text = msg.text
    encoded = text.encode("utf-16-le", errors="surrogatepass")
    bmp_only = len(encoded) == 2 * len(text)  # no astral characters: str index == UTF-16 index
    tokens: list[str] = []
    for e in hashtag_entities:
        if bmp_only:
            token = text[e.offset : e.offset + e.length]
        else:
            chunk = encoded[2 * e.offset : 2 * (e.offset + e.length)]
            token = chunk.decode("utf-16-le", errors="replace")
            if not token.startswith("#"):
                # Tolerate producers that counted code points instead of UTF-16 units.
                alt = text[e.offset : e.offset + e.length]
                token = alt if alt.startswith("#") else token
        if token.startswith("#"):
            tokens.append(token)
        else:
            log.debug("message %d: hashtag entity %r does not start with '#'", msg.id, token)
    return tokens


def _regex_tokens(text: str) -> list[str]:
    """Hashtags found by `HASHTAG_FALLBACK_RE`, skipping URLs and digit/underscore-only bodies."""
    urls = [m.span() for m in _URL_RE.finditer(text)] if ("/" in text or "www." in text) else []
    tokens: list[str] = []
    for m in HASHTAG_FALLBACK_RE.finditer(text):
        body = m.group(1)
        if not any(ch.isalpha() for ch in body):
            continue  # "#1", "#2024" are not hashtags for Telegram
        if urls and any(start <= m.start() < end for start, end in urls):
            continue
        tokens.append(m.group(0))
    return tokens


def raw_hashtags(msg: Message) -> list[str]:
    """Hashtag bodies of a message in text order, original case, without ``#``, deduplicated.

    Uses the ``hashtag`` entities Telegram attached; when the message has text but no
    entities at all (old dumps, tests) a regex approximating Telegram's rule is used.
    A message with entities but no ``hashtag`` entity has no hashtags.
    """
    if not msg.text or "#" not in msg.text:
        return []
    tokens = _entity_tokens(msg) if msg.entities else _regex_tokens(msg.text)
    seen: set[str] = set()
    out: list[str] = []
    for token in tokens:
        body = _tag_body(token)
        key = body.casefold()
        if body and key not in seen:
            seen.add(key)
            out.append(body)
    return out


def entity_hashtags(msg: Message) -> list[str]:
    """Normalized hashtags of a message (see `raw_hashtags`), in text order, deduplicated."""
    return [normalize_tag(t) for t in raw_hashtags(msg)]


# ─── Tags of a history ────────────────────────────────────────


def collect_hashtags(messages: Iterable[Message]) -> list[str]:
    """Every distinct normalized tag of the history, by first appearance.

    This is the list the app sends to ``TdApi.build_tag_index``.
    """
    seen: dict[str, None] = {}
    for msg in messages:
        for tag in entity_hashtags(msg):
            seen.setdefault(tag, None)
    return list(seen)


def local_tag_index(messages: Iterable[Message]) -> dict[str, tuple[int, ...]]:
    """Offline equivalent of `ChannelInfo.tag_index`: tag -> sorted ids of the messages carrying it."""
    index: dict[str, list[int]] = {}
    for msg in messages:
        for tag in entity_hashtags(msg):
            index.setdefault(tag, []).append(msg.id)
    return {tag: tuple(sorted(set(ids))) for tag, ids in index.items()}


def normalize_index(index: Mapping[str, Iterable[int]]) -> dict[str, tuple[int, ...]]:
    """Re-key an index with `normalize_tag` (merging keys that collide) and sort/dedupe ids."""
    merged: dict[str, set[int]] = {}
    for tag, ids in index.items():
        key = normalize_tag(tag)
        if key:
            merged.setdefault(key, set()).update(int(i) for i in ids)
    return {tag: tuple(sorted(ids)) for tag, ids in merged.items()}


# ─── Server vs. local ─────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TagIndexDiff:
    """Differences between the server index and the one built from message entities."""

    server_only_tags: tuple[str, ...] = ()  # tags with results on the server but absent locally
    local_only_tags: tuple[str, ...] = ()  # tags seen in entities that the server returned nothing for
    server_extra: Mapping[str, tuple[int, ...]] = field(
        default_factory=dict
    )  # common tag -> ids only on the server
    local_extra: Mapping[str, tuple[int, ...]] = field(default_factory=dict)  # common tag -> ids only locally
    common_tags: int = 0

    @property
    def identical(self) -> bool:
        return not (self.server_only_tags or self.local_only_tags or self.server_extra or self.local_extra)

    @property
    def tags_disagreeing(self) -> int:
        """Common tags whose member sets differ."""
        return len(set(self.server_extra) | set(self.local_extra))

    @property
    def server_extra_ids(self) -> int:
        return sum(len(v) for v in self.server_extra.values())

    @property
    def local_extra_ids(self) -> int:
        return sum(len(v) for v in self.local_extra.values())

    def summary(self) -> str:
        """Short English description, e.g. "1 tag only on the server; 2 tags differ (+3/-1 messages)"."""
        if self.identical:
            return f"server and entities agree on {self.common_tags} tag(s)"
        parts: list[str] = []
        if self.server_only_tags:
            parts.append(f"{len(self.server_only_tags)} tag(s) only on the server")
        if self.local_only_tags:
            parts.append(f"{len(self.local_only_tags)} tag(s) only in entities")
        if self.tags_disagreeing:
            parts.append(
                f"{self.tags_disagreeing} tag(s) differ "
                f"(+{self.server_extra_ids} message(s) only on the server, "
                f"{self.local_extra_ids} only in entities)"
            )
        return "; ".join(parts)

    def as_stats(self) -> dict[str, int]:
        return {
            "server_only_tags": len(self.server_only_tags),
            "local_only_tags": len(self.local_only_tags),
            "tags_disagreeing": self.tags_disagreeing,
            "server_extra_ids": self.server_extra_ids,
            "local_extra_ids": self.local_extra_ids,
        }


def compare_indexes(server: Mapping[str, Sequence[int]], local: Mapping[str, Sequence[int]]) -> TagIndexDiff:
    """Compare two tag indexes (keys are normalized first; empty result sets count as absent)."""
    s = {t: set(ids) for t, ids in normalize_index(server).items() if ids}
    lo = {t: set(ids) for t, ids in normalize_index(local).items() if ids}
    server_extra: dict[str, tuple[int, ...]] = {}
    local_extra: dict[str, tuple[int, ...]] = {}
    common = [t for t in s if t in lo]
    for tag in common:
        if extra := s[tag] - lo[tag]:
            server_extra[tag] = tuple(sorted(extra))
        if extra := lo[tag] - s[tag]:
            local_extra[tag] = tuple(sorted(extra))
    return TagIndexDiff(
        server_only_tags=tuple(t for t in s if t not in lo),
        local_only_tags=tuple(t for t in lo if t not in s),
        server_extra=server_extra,
        local_extra=local_extra,
        common_tags=len(common),
    )


# ─── Titles ───────────────────────────────────────────────────

_LEAD_JUNK_RE = re.compile(r"^[^\w(\[\"'¿¡]+")
_TRAIL_JUNK_RE = re.compile(r"[\s\-–—:|•·>=_,;]+$")
_WS_RE = re.compile(r"\s+")


def strip_hashtags(text: str) -> str:
    """`text` with every hashtag token (Unicode-aware, ``@username`` suffix included) removed."""
    return HASHTAG_ANY_RE.sub(" ", text)


def line_title(line: str) -> str:
    """A title from one line: hashtags, ``=`` markers, bullets/emoji at the ends removed."""
    s = _WS_RE.sub(" ", strip_hashtags(line)).strip()
    s = _LEAD_JUNK_RE.sub("", s)
    s = _TRAIL_JUNK_RE.sub("", s)
    return s.strip()


def own_caption(text: str | None) -> str | None:
    """A media file's own caption: `extract_caption` of its first line that still says something
    once hashtags are removed (a first line made only of tags falls through to the next one).
    Bare links are skipped.
    """
    if not text:
        return None
    for line in text.split("\n"):
        if not line.strip() or _URL_LINE_RE.match(line):
            continue
        caption = extract_caption(strip_hashtags(line))
        if caption:
            caption = _LEAD_JUNK_RE.sub("", caption).strip()
            if len(caption) > 1:
                return caption
    return None


def prettify_tag(tag: str) -> str:
    """Folder-friendly form of a tag body: ``travel_notes`` -> ``travel notes``; ``F001`` stays."""
    return " ".join(tag.replace("_", " ").split()) or tag
