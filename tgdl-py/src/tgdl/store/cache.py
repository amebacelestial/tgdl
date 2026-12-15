"""Message history cache (``.tgdl/messages.json``) so re-runs only fetch new messages.

The file uses the channel-dump format of :func:`tgdl.models.dump_channel`, so it can also be
read with :func:`tgdl.models.load_channel` or fed to ``tgdl analyze``.

The indexer trusts what it is given, so a cache is only used when every field has the type
its dataclass declares (a damaged or hand-edited file, a caption that is a number, an
extension that is a path); otherwise it is ignored and the history is fetched again.
"""

from __future__ import annotations

import codecs
import json
import logging
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tgdl.models import (
    ChannelInfo,
    Message,
    channel_info_from_dict,
    channel_info_to_dict,
    message_from_dict,
    message_to_dict,
)
from tgdl.safetext import has_lone_surrogate, may_hold_lone_surrogate
from tgdl.store.layout import atomic_write_text, open_settled, read_text_settled

log = logging.getLogger(__name__)

CACHE_FILE_NAME = "messages.json"
DUMP_FORMAT = "tgdl-channel-dump/1"
#: How much of the file `MessageCache.head` reads first (twice as much each time it needs more).
HEAD_CHUNK = 64 * 1024
#: ... and how much at most: a file whose messages come before the channel info, or that has
#: no info, is not parsed whole for a title (100 MB took 5 s and 400 MB of memory).
HEAD_LIMIT = 32 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class CacheHead:
    """What a history cache holds before its messages (`MessageCache.head`)."""

    format: str
    #: When the cache was last written (ISO 8601, UTC); "" when the file does not say.
    saved_at: str
    info: ChannelInfo | None


def _skip_blanks(text: str, pos: int) -> int:
    while pos < len(text) and text[pos] in " \t\r\n":
        pos += 1
    return pos


def _members_before_messages(text: str, *, complete: bool) -> dict[str, Any] | None:
    """The top-level members of the JSON object `text` begins with, up to its "messages"
    member (that one too when "info" has not come yet). None when `text` ends before that
    and is not `complete`; raises `ValueError` when it is not such an object."""
    decoder = json.JSONDecoder()
    members: dict[str, Any] = {}
    try:
        pos = _skip_blanks(text, 0)
        if text[pos] != "{":
            raise ValueError("top-level value is not an object")
        pos = _skip_blanks(text, pos + 1)
        if text[pos] == "}":
            return members
        while True:
            key, pos = decoder.raw_decode(text, pos)
            pos = _skip_blanks(text, pos)
            if not isinstance(key, str) or text[pos] != ":":
                raise json.JSONDecodeError("expected a member name and ':'", text, pos)
            pos = _skip_blanks(text, pos + 1)
            if key == "messages" and "info" in members:
                return members
            members[key], pos = decoder.raw_decode(text, pos)
            pos = _skip_blanks(text, pos)
            if text[pos] == "}":
                return members
            if text[pos] != ",":
                raise json.JSONDecodeError("expected ',' or '}'", text, pos)
            pos = _skip_blanks(text, pos + 1)
    except (IndexError, json.JSONDecodeError):
        if complete:
            raise ValueError("not a complete JSON object") from None
        return None  # the text stops in the middle: read more of the file


#: What an id, a size or a date fits in, in TDLib and in the SQLite catalog (signed 64 bits).
_INT64 = range(-(2**63), 2**63)
#: A unix timestamp that can be turned into a date.
_DATES = range(0, 2**36)
#: An extension is one short word: it ends a file name and must never be a path.
_EXT = re.compile(r"[0-9A-Za-z_+-]{1,32}")


def _int(value: object, allowed: range = _INT64) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value in allowed


def _opt_int(value: object) -> bool:
    return value is None or _int(value)


def _opt_str(value: object) -> bool:
    return value is None or isinstance(value, str)


def _problem(info: ChannelInfo | None, messages: Iterable[Message]) -> str | None:
    """What is wrong with the loaded cache (None: every field is what its type says)."""
    if info is not None and not (
        isinstance(info.title, str) and all(isinstance(name, str) for name in info.topics.values())
    ):
        return "the channel info has a field of the wrong type"
    for m in messages:
        media = m.media
        well_typed = (
            _int(m.id)
            and _int(m.chat_id)
            and _int(m.date, _DATES)
            and _int(m.album_id)
            and _int(m.edit_date)
            and isinstance(m.text, str)
            and _opt_str(m.content_type)
            and _opt_str(m.forward_origin)
            and _opt_int(m.reply_to_id)
            and _opt_int(m.topic_id)
            and _opt_int(m.forward_chat_id)
            and _opt_int(m.forward_message_id)
            and all(_int(e.offset) and _int(e.length) and isinstance(e.type, str) for e in m.entities)
            and all(_opt_str(e.url) for e in m.entities)
            and all(isinstance(b.text, str) and isinstance(b.url, str) for b in m.buttons)
            and (
                media is None
                or (
                    _int(media.file_id)
                    and _int(media.size, range(0, 2**63))
                    and _EXT.fullmatch(media.ext) is not None
                    and _opt_str(media.mime_type)
                    and _opt_str(media.file_name)
                    and _opt_int(media.duration)
                )
            )
        )
        if not well_typed:
            return f"message {m.id!r} has a field of the wrong type"
    return None


class MessageCache:
    """Cached channel history stored in a channel's meta dir."""

    def __init__(self, meta_dir: Path) -> None:
        self.meta_dir = Path(meta_dir)
        self.path = self.meta_dir / CACHE_FILE_NAME
        self._max_id: int | None = None

    @property
    def exists(self) -> bool:
        return self.path.is_file()

    @property
    def max_id(self) -> int:
        """Highest cached message id (0 when the cache is empty). Loads the cache if needed."""
        if self._max_id is None:
            self.load()
        return self._max_id or 0

    def load(self) -> tuple[ChannelInfo | None, list[Message]]:
        """Return ``(info, messages)`` oldest first. Missing/corrupt cache → ``(None, [])``."""
        self._max_id = 0
        if not self.path.is_file():
            return None, []
        try:
            text = read_text_settled(self.path)
            payload = json.loads(text)
            if not isinstance(payload, dict):
                raise ValueError("top-level value is not an object")
            if may_hold_lone_surrogate(text) and has_lone_surrogate(payload):
                raise ValueError("it holds half a surrogate pair, which is not text")
            fmt = payload.get("format", DUMP_FORMAT)
            if not str(fmt).startswith("tgdl-channel-dump/"):
                raise ValueError(f"unexpected format {fmt!r}")
            raw_info = payload.get("info")
            info = channel_info_from_dict(raw_info) if isinstance(raw_info, dict) else None
            messages = [message_from_dict(m) for m in payload.get("messages") or ()]
            if problem := _problem(info, messages):
                raise TypeError(problem)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OverflowError,
            RecursionError,
        ) as exc:
            log.warning(
                "Ignoring unreadable message cache %s (%s); history will be fetched again.", self.path, exc
            )
            return None, []
        messages = self.merge([], messages)  # dedupe + oldest first
        self._max_id = messages[-1].id if messages else 0
        log.debug("Loaded %d cached messages from %s (max id %d)", len(messages), self.path, self._max_id)
        return info, messages

    def head(self) -> CacheHead:
        """The format, the time of the last save and the channel info, without the messages.

        `save` writes them before the messages, so only the beginning of the file is read
        (more of it when the channel's hashtag index is large; all of it when the members come
        in another order, up to `HEAD_LIMIT`: past it the head is not known, format and time
        included): a fraction of a millisecond where `load` takes a tenth of a second for
        20 000 messages. Raises `OSError` when the file cannot be read and `ValueError` when
        it is not a history cache.
        """
        chunk = HEAD_CHUNK
        with open_settled(self.path) as fh:  # another tgdl may be replacing it
            size = os.fstat(fh.fileno()).st_size
            data = b""
            while True:
                if len(data) >= HEAD_LIMIT:
                    return CacheHead(DUMP_FORMAT, "", None)
                more = fh.read(min(chunk, HEAD_LIMIT) - len(data))
                data += more
                complete = not more or len(data) >= size
                text = codecs.getincrementaldecoder("utf-8")().decode(data, final=complete)
                try:
                    members = _members_before_messages(text, complete=complete)
                except RecursionError:
                    raise ValueError("nested too deeply") from None
                if members is not None:
                    break
                chunk *= 2
        if has_lone_surrogate(members):
            raise ValueError("it holds half a surrogate pair, which is not text")
        fmt = str(members.get("format", DUMP_FORMAT))
        if not fmt.startswith("tgdl-channel-dump/"):
            raise ValueError(f"unexpected format {fmt!r}")
        raw_info = members.get("info")
        try:
            info = channel_info_from_dict(raw_info) if isinstance(raw_info, dict) else None
            if problem := _problem(info, ()):
                raise TypeError(problem)
        except (KeyError, TypeError, AttributeError, OverflowError) as exc:
            raise ValueError(f"unreadable channel info ({exc})") from exc
        return CacheHead(fmt, str(members.get("saved_at") or ""), info)

    def peek_info(self) -> ChannelInfo | None:
        """The channel info alone, read as `head` reads it; None when there is no cache or it
        cannot be read (`load` treats such a file as no cache at all)."""
        if not self.path.is_file():
            return None
        try:
            return self.head().info
        except (OSError, ValueError) as exc:
            log.debug("No channel info in %s (%s)", self.path, exc)
            return None

    def save(self, info: ChannelInfo, messages: Iterable[Message]) -> None:
        """Replace the cache atomically with `messages` (stored oldest first)."""
        ordered = self.merge([], messages)
        payload = {
            "format": DUMP_FORMAT,
            "saved_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "info": channel_info_to_dict(info),
            "messages": [message_to_dict(m) for m in ordered],
        }
        atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        self._max_id = ordered[-1].id if ordered else 0
        log.debug("Saved %d messages to %s", len(ordered), self.path)

    def clear(self) -> None:
        """Delete the cache file (the next run fetches the whole history)."""
        self.path.unlink(missing_ok=True)
        self._max_id = 0

    @staticmethod
    def merge(old: Iterable[Message], new: Iterable[Message]) -> list[Message]:
        """Union by message id; objects from `new` replace those in `old`. Oldest first."""
        by_id: dict[int, Message] = {m.id: m for m in old}
        for m in new:
            by_id[m.id] = m
        return [by_id[k] for k in sorted(by_id)]
