"""Helpers for the text-strategy tests (module name kept unique across test folders)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from tgdl.models import Message, StrategyResult, TextEntity

CHAT_ID = -1001234567890
INTERNAL = "1234567890"


def sid(n: int) -> int:
    """TDLib message id of server message `n`."""
    return n << 20


def u16(s: str) -> int:
    """Length of `s` in UTF-16 code units."""
    return len(s.encode("utf-16-le")) // 2


def rich(*parts: str | tuple[str, str]) -> tuple[str, tuple[TextEntity, ...]]:
    """Build text + entities: plain strings, or (label, url) pairs rendered as textUrl entities."""
    text = ""
    entities: list[TextEntity] = []
    for part in parts:
        if isinstance(part, tuple):
            label, url = part
            entities.append(TextEntity(offset=u16(text), length=u16(label), type="textUrl", url=url))
            text += label
        else:
            text += part
    return text, tuple(entities)


def url_entities(text: str) -> tuple[TextEntity, ...]:
    """`url` entities for every https:// token in `text` (as TDLib would deliver them)."""
    out: list[TextEntity] = []
    pos = 0
    for token in text.replace("\n", " ").split(" "):
        if token.startswith("https://"):
            out.append(TextEntity(offset=u16(text[:pos]), length=u16(token), type="url"))
        pos += len(token) + 1
    return tuple(out)


def link(server_id: int, internal: str = INTERNAL) -> str:
    return f"https://t.me/c/{internal}/{server_id}"


def folders(result: StrategyResult, msgs: Iterable[Message]) -> list[tuple[str, ...]]:
    return [result.contexts[m.id].folders for m in msgs]


def by_folder(result: StrategyResult) -> dict[tuple[str, ...], int]:
    out: dict[tuple[str, ...], int] = {}
    for ctx in result.contexts.values():
        out[ctx.folders] = out.get(ctx.folders, 0) + 1
    return out


def media_of(messages: Sequence[Message]) -> list[Message]:
    return [m for m in messages if m.media is not None]
