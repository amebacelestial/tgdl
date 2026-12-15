"""Test helpers for the metadata strategies (kinds that `factories` does not build)."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

from factories import CHAT_ID
from tgdl.models import Context, Media, MediaKind, Message, StrategyResult

_next = iter(range(9_000_000, 10_000_000))


def ts(text: str) -> int:
    """Unix timestamp of an ISO date/time interpreted as UTC ("2024-03-05T10:00")."""
    return int(datetime.fromisoformat(text).replace(tzinfo=UTC).timestamp())


def media_msg(kind: MediaKind, ext: str, caption: str = "", *, file_name: str | None = None, **kw) -> Message:
    n = next(_next)
    media = Media(kind=kind, file_id=n, unique_id=f"M{n}", size=1000, ext=ext, file_name=file_name)
    return Message(
        id=kw.pop("id", None) or n,
        chat_id=CHAT_ID,
        date=kw.pop("date", 1_700_000_000),
        text=caption,
        media=media,
        **kw,
    )


def folders_by_caption(result: StrategyResult, messages: Iterable[Message]) -> dict[str, tuple[str, ...]]:
    """{message text: folders} for the media messages, for compact assertions."""
    return {m.text: result.contexts[m.id].folders for m in messages if m.media is not None}


def ctx(result: StrategyResult, msg: Message) -> Context:
    return result.contexts[msg.id]
