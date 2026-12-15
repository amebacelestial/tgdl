"""Builders for synthetic messages used across the test suite.

Usage:
    from factories import text, video, doc, photo, channel

    msgs = channel(
        text("= 01 Intro #F001 #F002"),
        video("Episódio 1 #F001"),
        doc("slides.pdf", "#F001"),
    )
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable

from tgdl.models import ChannelInfo, Media, MediaKind, Message, TextEntity

CHAT_ID = -1001234567890
_ids = itertools.count(1)


def _next_id() -> int:
    # TDLib message ids are multiples of 2**20 for server messages.
    return next(_ids) * 1_048_576


def _media(kind: MediaKind, ext: str, file_name: str | None, size: int, mime: str | None) -> Media:
    n = next(_ids)
    return Media(
        kind=kind,
        file_id=n,
        unique_id=f"U{n}",
        size=size,
        ext=ext,
        mime_type=mime,
        file_name=file_name,
    )


def text(body: str, *, entities: Iterable[TextEntity] = (), **kw) -> Message:
    return Message(
        id=kw.pop("id", None) or _next_id(),
        chat_id=CHAT_ID,
        date=kw.pop("date", 1_700_000_000),
        text=body,
        entities=tuple(entities),
        content_type="messageText",
        **kw,
    )


def video(
    caption: str = "", *, file_name: str | None = None, size: int = 10_000_000, ext: str = "mp4", **kw
) -> Message:
    return Message(
        id=kw.pop("id", None) or _next_id(),
        chat_id=CHAT_ID,
        date=kw.pop("date", 1_700_000_000),
        text=caption,
        media=_media(MediaKind.VIDEO, ext, file_name, size, "video/mp4"),
        content_type="messageVideo",
        **kw,
    )


def doc(file_name: str, caption: str = "", *, size: int = 1_000_000, **kw) -> Message:
    ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else "bin"
    return Message(
        id=kw.pop("id", None) or _next_id(),
        chat_id=CHAT_ID,
        date=kw.pop("date", 1_700_000_000),
        text=caption,
        media=_media(MediaKind.DOCUMENT, ext, file_name, size, None),
        content_type="messageDocument",
        **kw,
    )


def photo(caption: str = "", *, size: int = 200_000, **kw) -> Message:
    return Message(
        id=kw.pop("id", None) or _next_id(),
        chat_id=CHAT_ID,
        date=kw.pop("date", 1_700_000_000),
        text=caption,
        media=_media(MediaKind.PHOTO, "jpg", None, size, "image/jpeg"),
        content_type="messagePhoto",
        **kw,
    )


def audio(caption: str = "", *, file_name: str | None = None, size: int = 3_000_000, **kw) -> Message:
    return Message(
        id=kw.pop("id", None) or _next_id(),
        chat_id=CHAT_ID,
        date=kw.pop("date", 1_700_000_000),
        text=caption,
        media=_media(MediaKind.AUDIO, "mp3", file_name, size, "audio/mpeg"),
        content_type="messageAudio",
        **kw,
    )


def channel(*messages: Message) -> list[Message]:
    """Messages are already created in chronological order; returned oldest first."""
    return list(messages)


def info(**kw) -> ChannelInfo:
    kw.setdefault("chat_id", CHAT_ID)
    kw.setdefault("title", "Test Channel")
    return ChannelInfo(**kw)
