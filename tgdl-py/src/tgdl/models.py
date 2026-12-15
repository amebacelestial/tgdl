"""Data models shared by every layer.

This module is the CONTRACT between tdlib/, indexer/, downloader/, store/, ops/ and ui/.
Do not import other tgdl modules from here.

Conventions:
- `Message` and `Media` are immutable (frozen). Use `dataclasses.replace` to "modify".
- Text is stored raw (as received from Telegram); cleaning for file names happens
  in `tgdl.indexer.text`.
- `TextEntity` offsets are UTF-16 code units (as TDLib delivers them).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

# ─── Media ────────────────────────────────────────────────────


class MediaKind(StrEnum):
    PHOTO = "photo"
    VIDEO = "video"
    VIDEO_NOTE = "video_note"
    ANIMATION = "animation"
    AUDIO = "audio"
    VOICE = "voice"
    DOCUMENT = "document"
    STICKER = "sticker"


#: Kinds treated as "document" in the structured layout (they go into the
#: `material/` subfolder). Mirrors `isDoc` from the Node version, where
#: Document/Audio/VoiceNote/Animation/Sticker carried `media.document`.
DOCUMENT_LIKE_KINDS: frozenset[MediaKind] = frozenset(
    {MediaKind.DOCUMENT, MediaKind.AUDIO, MediaKind.VOICE, MediaKind.ANIMATION, MediaKind.STICKER}
)

#: Kinds treated as "video" (numbered sequentially inside their folder).
VIDEO_KINDS: frozenset[MediaKind] = frozenset({MediaKind.VIDEO, MediaKind.VIDEO_NOTE})


@dataclass(frozen=True, slots=True)
class TextEntity:
    offset: int  # UTF-16 code units
    length: int  # UTF-16 code units
    type: str  # short TDLib name without prefix: "textUrl", "url", "hashtag", "bold", "mention"...
    url: str | None = None  # only for "textUrl"


@dataclass(frozen=True, slots=True)
class LinkButton:
    """An inline-keyboard URL button attached to a message (e.g. "Next episode ➡")."""

    text: str
    url: str


@dataclass(frozen=True, slots=True)
class Media:
    kind: MediaKind
    file_id: int  # TDLib file id (valid only for the current session/database)
    unique_id: str  # remote.unique_id — stable across sessions; used for dedup
    size: int  # bytes; 0 if unknown
    ext: str  # extension without dot, lowercase
    mime_type: str | None = None
    file_name: str | None = None  # original file name (document/video/audio/animation), if any
    duration: int | None = None  # seconds (video/audio)


@dataclass(frozen=True, slots=True)
class Message:
    id: int
    chat_id: int
    date: int  # unix timestamp
    text: str = ""  # caption (media) or text (text message)
    entities: tuple[TextEntity, ...] = ()
    media: Media | None = None
    content_type: str = ""  # TDLib content type, e.g. "messageVideo", "messageText"
    album_id: int = 0  # media_album_id; 0 = not in an album
    reply_to_id: int | None = None  # id of the replied-to message (same chat only)
    topic_id: int | None = None  # forum topic id (messageTopicForum.forum_topic_id)
    is_pinned: bool = False
    forward_origin: str | None = None  # human-readable origin name, if forwarded
    forward_chat_id: int | None = None  # origin chat id when forwarded from a channel/chat post
    forward_message_id: int | None = None  # origin message id (TDLib id) when known
    buttons: tuple[LinkButton, ...] = ()  # inline-keyboard URL buttons, row by row
    edit_date: int = 0

    @property
    def has_media(self) -> bool:
        return self.media is not None

    @property
    def file_name(self) -> str | None:
        return self.media.file_name if self.media else None


# ─── Chats ────────────────────────────────────────────────────


class ChatKind(StrEnum):
    CHANNEL = "channel"
    SUPERGROUP = "supergroup"
    GROUP = "group"
    PRIVATE = "private"
    SECRET = "secret"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class Chat:
    id: int
    title: str
    kind: ChatKind = ChatKind.UNKNOWN
    is_forum: bool = False
    #: Active public usernames, lowercase, without "@" (the first is the main one). Empty for
    #: a private chat, and when Telegram's data about the chat was not at hand.
    usernames: tuple[str, ...] = ()

    @property
    def username(self) -> str:
        """The main public username, without "@"; empty when the chat has none."""
        return self.usernames[0] if self.usernames else ""


@dataclass(frozen=True, slots=True)
class ChannelInfo:
    """Channel metadata handed to the indexing strategies."""

    chat_id: int
    title: str = ""
    is_forum: bool = False
    topics: Mapping[int, str] = field(default_factory=dict)  # forum_topic_id -> topic name
    pinned_ids: frozenset[int] = frozenset()
    usernames: tuple[str, ...] = ()  # active public usernames, lowercase, without "@"
    #: Telegram's own hashtag index for this chat: tag (lowercase, no "#") -> ids of the messages
    #: the server returns when searching "#tag" in the chat (what clicking the tag shows).
    #: Empty when not fetched (e.g. offline dumps); strategies then fall back to entities.
    tag_index: Mapping[str, tuple[int, ...]] = field(default_factory=dict)


# ─── Indexing ────────────────────────────────────────────────


class Layout(StrEnum):
    STRUCTURED = "structured"  # folders + per-folder numbered videos + original names for the rest
    LINEAR = "linear"  # _downloads/NNNN. caption.ext (global sequence)
    MIRROR = "mirror"  # _mirror/original_name


@dataclass(slots=True)
class Context:
    """Where and how a media file is saved (decided by a strategy)."""

    folders: tuple[str, ...] = ()  # folder hierarchy (raw text; sanitized when building paths)
    caption: str | None = None  # cleaned title used to name the file
    seq_hint: int | None = None  # real file number, when the strategy knows it
    seq: int | None = None  # final sequence number (assigned by the pipeline)
    #: Documents are this folder's content, not attachments to a video: they are saved in
    #: the folder itself instead of its `material/` subfolder.
    in_place: bool = False


@dataclass(slots=True)
class TocNode:
    """A node of a table of contents derived by a strategy (shown in the UI and exported)."""

    title: str
    msg_id: int | None = None  # message that anchors this section, if any
    children: list[TocNode] = field(default_factory=list)
    media_ids: list[int] = field(default_factory=list)  # media placed directly in this section


@dataclass(slots=True)
class StrategyResult:
    strategy: str  # strategy id, e.g. "toc_hierarchical"
    label: str  # human-readable label for the UI
    layout: Layout
    contexts: dict[int, Context]  # msg_id -> Context (only classified media messages)
    score: float  # 0..1 confidence; used to rank strategies
    excluded_ids: frozenset[int] = frozenset()  # e.g. the messages that make up the table of contents
    stats: dict[str, Any] = field(default_factory=dict)  # sections, coverage, ...
    notes: list[str] = field(default_factory=list)  # warnings/diagnostics for the UI and the log
    toc: TocNode | None = None  # derived table of contents (root node), when the strategy builds one


class EntryStatus(StrEnum):
    PENDING = "pending"  # not on disk
    DONE = "done"  # on disk and size matches (or size unknown)
    PARTIAL = "partial"  # on disk but size differs from the expected one
    FAILED = "failed"  # download attempt failed in this session


@dataclass(slots=True)
class Entry:
    msg: Message
    ctx: Context
    path: Path  # absolute destination path
    status: EntryStatus = EntryStatus.PENDING

    @property
    def size(self) -> int:
        return self.msg.media.size if self.msg.media else 0

    @property
    def done(self) -> bool:
        return self.status is EntryStatus.DONE


@dataclass(slots=True)
class IndexResult:
    entries: list[Entry]
    strategy: StrategyResult  # strategy that was applied
    candidates: list[StrategyResult]  # every applicable strategy, best first
    duplicates: int = 0  # media skipped as duplicates (same unique_id)
    collisions: int = 0  # path clashes resolved with a suffix
    #: Where the strategy itself put every file, before the user's own arrangement
    #: (message id -> (folders, file name)); None when that step did not run.
    base_layout: dict[int, tuple[tuple[str, ...], str]] | None = None
    arranged: int = 0  # files the user's arrangement placed somewhere else


# ─── Serialization (fixtures, channel dumps, cache) ───────────


def message_to_dict(m: Message) -> dict[str, Any]:
    d: dict[str, Any] = {
        "id": m.id,
        "chat_id": m.chat_id,
        "date": m.date,
        "text": m.text,
    }
    if m.entities:
        d["entities"] = [
            {"offset": e.offset, "length": e.length, "type": e.type, **({"url": e.url} if e.url else {})}
            for e in m.entities
        ]
    if m.media:
        md = m.media
        d["media"] = {
            "kind": md.kind.value,
            "file_id": md.file_id,
            "unique_id": md.unique_id,
            "size": md.size,
            "ext": md.ext,
            "mime_type": md.mime_type,
            "file_name": md.file_name,
            "duration": md.duration,
        }
    for key, default in (
        ("content_type", ""),
        ("album_id", 0),
        ("reply_to_id", None),
        ("topic_id", None),
        ("is_pinned", False),
        ("forward_origin", None),
        ("forward_chat_id", None),
        ("forward_message_id", None),
        ("edit_date", 0),
    ):
        value = getattr(m, key)
        if value != default:
            d[key] = value
    if m.buttons:
        d["buttons"] = [{"text": b.text, "url": b.url} for b in m.buttons]
    return d


def message_from_dict(d: Mapping[str, Any]) -> Message:
    media = None
    if md := d.get("media"):
        media = Media(
            kind=MediaKind(md["kind"]),
            file_id=int(md.get("file_id", 0)),
            unique_id=str(md.get("unique_id", "")),
            size=int(md.get("size", 0) or 0),
            ext=str(md.get("ext", "bin")),
            mime_type=md.get("mime_type"),
            file_name=md.get("file_name"),
            duration=md.get("duration"),
        )
    entities = tuple(
        TextEntity(offset=e["offset"], length=e["length"], type=e["type"], url=e.get("url"))
        for e in d.get("entities", ())
    )
    return Message(
        id=int(d["id"]),
        chat_id=int(d.get("chat_id", 0)),
        date=int(d.get("date", 0)),
        text=d.get("text", "") or "",
        entities=entities,
        media=media,
        content_type=d.get("content_type", ""),
        album_id=int(d.get("album_id", 0) or 0),
        reply_to_id=d.get("reply_to_id"),
        topic_id=d.get("topic_id"),
        is_pinned=bool(d.get("is_pinned", False)),
        forward_origin=d.get("forward_origin"),
        forward_chat_id=d.get("forward_chat_id"),
        forward_message_id=d.get("forward_message_id"),
        buttons=tuple(LinkButton(text=b.get("text", ""), url=b["url"]) for b in d.get("buttons", ())),
        edit_date=int(d.get("edit_date", 0) or 0),
    )


def channel_info_to_dict(info: ChannelInfo) -> dict[str, Any]:
    return {
        "chat_id": info.chat_id,
        "title": info.title,
        "is_forum": info.is_forum,
        "topics": {str(k): v for k, v in info.topics.items()},
        "pinned_ids": sorted(info.pinned_ids),
        "usernames": list(info.usernames),
        "tag_index": {tag: list(ids) for tag, ids in info.tag_index.items()},
    }


def channel_info_from_dict(d: Mapping[str, Any]) -> ChannelInfo:
    return ChannelInfo(
        chat_id=int(d.get("chat_id", 0)),
        title=d.get("title", ""),
        is_forum=bool(d.get("is_forum", False)),
        topics={int(k): v for k, v in (d.get("topics") or {}).items()},
        pinned_ids=frozenset(int(x) for x in d.get("pinned_ids", ())),
        usernames=tuple(str(u).lower() for u in d.get("usernames", ())),
        tag_index={
            str(tag).lower(): tuple(sorted(int(i) for i in ids))
            for tag, ids in (d.get("tag_index") or {}).items()
        },
    )


def dump_channel(path: Path, info: ChannelInfo, messages: Iterable[Message]) -> None:
    """Write a channel dump (the format used by test fixtures and `tgdl dump`)."""
    payload = {
        "format": "tgdl-channel-dump/1",
        "info": channel_info_to_dict(info),
        "messages": [message_to_dict(m) for m in messages],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")


def load_channel(path: Path) -> tuple[ChannelInfo, list[Message]]:
    """Read a channel dump. Messages come back oldest first."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    info = channel_info_from_dict(payload.get("info", {}))
    messages = [message_from_dict(m) for m in payload.get("messages", [])]
    messages.sort(key=lambda m: m.id)
    return info, messages
