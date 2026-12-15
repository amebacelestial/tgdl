"""Chat resolution: the chat a CHAT argument (a numeric id or part of a title) names."""

from __future__ import annotations

from collections.abc import Sequence

from tgdl.app.errors import AmbiguousChatError, ChatNotFoundError
from tgdl.models import Chat

# ─── Chat resolution ──────────────────────────────────────────


def parse_chat_id(query: str) -> int | None:
    text = query.strip()
    if text.startswith(("-", "+")):
        sign, digits = text[0], text[1:]
    else:
        sign, digits = "", text
    if digits.isdigit():
        return int(sign + digits) if sign == "-" else int(digits)
    return None


def match_chats(query: str, chats: Sequence[Chat]) -> list[Chat]:
    """Chats matching `query`: a numeric id (exact) or a case-insensitive title substring.

    When several titles contain the query but exactly one is equal to it (ignoring case),
    that one wins.
    """
    chat_id = parse_chat_id(query)
    if chat_id is not None:
        return [c for c in chats if c.id == chat_id]
    needle = query.strip().casefold()
    if not needle:
        return []
    found = [c for c in chats if needle in (c.title or "").casefold()]
    if len(found) > 1:
        exact = [c for c in found if (c.title or "").casefold() == needle]
        if len(exact) == 1:
            return exact
    return found


def pick_chat(query: str, chats: Sequence[Chat]) -> Chat:
    """Exactly one chat for `query`, else ChatNotFoundError / AmbiguousChatError."""
    matches = match_chats(query, chats)
    if not matches:
        raise ChatNotFoundError(f"No chat matches {query!r}. Run `tgdl chats` to list your chats.")
    if len(matches) > 1:
        raise AmbiguousChatError(query, matches)
    return matches[0]
