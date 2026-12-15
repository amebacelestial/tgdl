"""Source resolution: the chat, and the post, that a source names.

`tgdl.sources` reads what was typed; this module finds the chat. An id or a title goes the
way it always went (`AppBase.resolve_chat`). For an @username or a link, Telegram decides:

    @username                  searchPublicChat
    a t.me / tg:// link        getInternalLinkType says what it is, then
        a public chat          searchPublicChat
        a message              getMessageLinkInfo -> the chat, the message, whether the link
                               stands for the whole album
        an invitation          checkChatInviteLink -> the chat, when the account is in it
        anything else          refused, with TDLib's name for the kind

Nothing here joins a chat, and nothing in tgdl does. A public chat is read without joining
it; the result says when the chat is not in the user's chat list (`ResolvedSource.listed`).

With `prefer_local` (the commands that work offline) the channels already on the disk are
asked first: their cached `ChannelInfo.usernames` answer for an @username or a public link,
and the number of a private link is the chat id itself.

`resolve_sources` resolves several sources and merges the ones that name the same chat.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from tgdl.app.chats import match_chats, parse_chat_id
from tgdl.app.errors import EXIT_USAGE, AmbiguousChatError, AppError, ChatNotFoundError, friendly_error
from tgdl.models import Chat, ChatKind
from tgdl.sources import LinkedPosts, Post, Source, SourceKind, parse_source, shown, shown_source

if TYPE_CHECKING:
    from tgdl.app.base import AppBase
    from tgdl.selection import Selection
    from tgdl.tdlib.api import TdApi
    from tgdl.tdlib.client import TdError

log = logging.getLogger("tgdl.app")

NEVER_JOINS = "tgdl never joins a chat"
#: Characters of a chat title shown in a message.
TITLE_LENGTH = 120


# ─── Errors ───────────────────────────────────────────────────


class SourceError(AppError):
    """A source that was understood but cannot be used now: a chat this account cannot
    open, a post that is gone, an invitation to a chat that was not joined."""


class SourceUsageError(SourceError):
    """A text that names nothing to download from (a link of another kind, a link without
    a chat), or sources and options that cannot go together."""

    exit_code = EXIT_USAGE


# ─── One source ───────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class ResolvedSource:
    """What a source names."""

    source: Source
    chat: Chat
    #: The linked message, when the source is a link to a post.
    post: Post | None = None
    #: False when the chat is not in the user's chat list (it is read without joining).
    listed: bool = True

    @property
    def only(self) -> LinkedPosts | None:
        """What `ChannelFlow(only=...)` takes: the linked post, or None for the whole chat."""
        return LinkedPosts((self.post,)) if self.post is not None else None

    def notes(self, *, whole_chat: bool = False) -> list[str]:
        """What the user should be told, one plain line each (not markup). `whole_chat`:
        the caller works on the chat and has no use for a linked post."""
        lines = []
        if not self.listed:
            lines.append(unlisted_note(self.chat))
        if whole_chat and self.post is not None:
            lines.append(
                f"The link is to post {self.post.number}; "
                f"this command works on its whole chat, {shown_title(self.chat)}."
            )
        return lines


def unlisted_note(chat: Chat) -> str:
    return (
        f"{shown_title(chat)} is not in your chat list: Telegram lets this account read it "
        "without joining it, and tgdl does not join."
    )


def shown_title(chat: Chat) -> str:
    """The chat's title as a message or a table shows it (see `tgdl.sources.shown`)."""
    return shown(chat.title or str(chat.id), TITLE_LENGTH)


async def resolve_source(app: AppBase, text: str, *, prefer_local: bool = False) -> ResolvedSource:
    """See `AppBase.resolve_source`."""
    source = parse_source(text)
    if source.problem:
        raise SourceUsageError(source.problem)
    if source.is_query:
        return ResolvedSource(source, await app.resolve_chat(text, prefer_local=prefer_local))
    if source.comment:
        raise SourceUsageError(
            f"{shown(source.text)} is a link to a comment below a post, not something to download "
            "from: comments are in another chat. Use the link of the post itself."
        )
    if prefer_local:
        local = _resolve_locally(app, source)
        if local is not None:
            return local
    return await _resolve_online(app, source)


def _resolve_locally(app: AppBase, source: Source) -> ResolvedSource | None:
    """The channel on the disk that a reference names; None when the disk does not tell."""
    if source.kind not in (SourceKind.CHAT, SourceKind.POST):
        return None
    post = Post(source.message_id) if source.post else None
    local = app.local_channels()
    chat_id = source.chat_id
    if chat_id is not None:
        # As for a numeric id: the number is the chat, with or without a cache.
        chat = next((c for c in local if c.id == chat_id), None) or Chat(id=chat_id, title=str(chat_id))
        return ResolvedSource(source, chat, post)
    name = source.username.lower()
    named = [chat for chat in local if name in chat.usernames]
    if len(named) == 1:
        return ResolvedSource(source, named[0], post)
    if not source.link and not named:  # typed as @name: a title may start with "@"
        titled = match_chats(source.text, local)
        if len(titled) > 1:
            raise AmbiguousChatError(source.text, titled)
        if titled:
            return ResolvedSource(source, titled[0])
    return None


async def _resolve_online(app: AppBase, source: Source) -> ResolvedSource:
    from tgdl.tdlib.client import TdError
    from tgdl.tdlib.normalize import LINK_CHAT_INVITE, LINK_MESSAGE, LINK_PUBLIC_CHAT

    api = await app.api()
    post: Post | None = None
    chat_id = source.chat_id
    if not source.link:
        chat = await _public_chat(app, api, source, source.username, titles=True)
    elif source.kind is SourceKind.CHAT and chat_id is not None:
        # t.me/c/<number> with the post cut off: TDLib has no such link, but the number is
        # the chat's id.
        chat = await _open_chat(app, api, source, chat_id)
    else:
        try:
            link = await api.link_type(source.link)
        except TdError as exc:
            if not _refused(exc):
                raise
            raise SourceUsageError(
                f"Telegram does not read {shown_source(source.text)} as one of its links ({_said(exc)})."
            ) from exc
        if link.kind == LINK_PUBLIC_CHAT:
            if source.kind is not SourceKind.CHAT:
                # TDLib reads a username followed by what it cannot read (`t.me/name/0`,
                # `/+15`, `/１５`) as the chat itself: not a reason to download all of it.
                raise SourceUsageError(
                    f"{shown(source.text)} is not a link to a chat or to a post that tgdl can read: "
                    f"Telegram reads it as the whole chat @{shown(link.value)}. To download all of "
                    f"it, use https://t.me/{shown(link.value)}; a link to a post ends in its number."
                )
            chat = await _public_chat(app, api, source, link.value)
        elif link.kind == LINK_MESSAGE:
            chat, post = await _message(app, api, source, link.value)
        elif link.kind == LINK_CHAT_INVITE:
            chat = await _invitation(app, api, link.value)
        else:
            raise SourceUsageError(
                f"{shown_source(source.text)} is a Telegram link of another kind ({link.kind or 'unknown'}), "
                "not something to download from."
            )
    listed = await _listed(app, chat)
    if not listed and _closed_to(source, chat):
        raise _closed(source)
    if chat.kind is ChatKind.PRIVATE and not listed:
        raise SourceError(
            f"{shown(source.text)} is a user or a bot, not a channel or a group, and this account "
            "has no conversation with it: there is nothing to download from."
        )
    return ResolvedSource(source, chat, post, listed)


def _refused(exc: TdError) -> bool:
    """Telegram answered the question with "no" (as opposed to not answering: a flood wait,
    a session that is not authorized, a time-out)."""
    return exc.code in (400, 403, 404, 406) and exc.retry_after is None


def _said(exc: TdError) -> str:
    return f"Telegram: {shown(exc.message, TITLE_LENGTH)}"


async def _public_chat(
    app: AppBase, api: TdApi, source: Source, username: str, *, titles: bool = False
) -> Chat:
    from tgdl.tdlib.client import TdError

    try:
        return await api.search_public_chat(username)
    except TdError as exc:
        if not _refused(exc):
            raise
        if titles:  # typed as @name, and no such username: a title may start with "@"
            matches = match_chats(source.text, await app.chats())
            if len(matches) > 1:
                raise AmbiguousChatError(source.text, matches) from None
            if matches:
                return matches[0]
        raise ChatNotFoundError(
            f"No public chat has the username @{shown(username)} ({_said(exc)})."
        ) from exc


async def _open_chat(app: AppBase, api: TdApi, source: Source, chat_id: int) -> Chat:
    """The chat with this id: from the chat list, else asked from Telegram."""
    from tgdl.tdlib.client import TdError

    for chat in await app.chats():
        if chat.id == chat_id:
            return chat
    try:
        return await api.get_chat(chat_id)
    except TdError as exc:
        if not _refused(exc):
            raise
        raise _closed(source) from exc


async def _listed(app: AppBase, chat: Chat) -> bool:
    """Whether the chat is in the account's chat list."""
    return any(known.id == chat.id for known in await app.chats())


def _closed_to(source: Source, chat: Chat) -> bool:
    """A private link (`t.me/c/…`) to a chat outside the chat list that has no username: a
    private chat this account is not in. TDLib still knows one the account has left."""
    return source.chat_id is not None and not chat.usernames


def _closed(source: Source) -> SourceError:
    return SourceError(
        f"{shown(source.text)} is a link to a private chat this account is not in. "
        f"Join it in your Telegram app first; {NEVER_JOINS}."
    )


async def _message(app: AppBase, api: TdApi, source: Source, url: str) -> tuple[Chat, Post]:
    from tgdl.tdlib.client import TdError

    try:
        info = await api.message_link_info(url)
    except TdError as exc:
        if not _refused(exc):
            raise
        raise SourceError(f"Telegram cannot open {shown(source.text)} ({_said(exc)}).") from exc
    if not info.chat_id:
        if source.username:
            raise ChatNotFoundError(f"No public chat has the username @{shown(source.username)}.")
        raise _closed(source)
    message = info.message
    chat = await _open_chat(app, api, source, info.chat_id)
    if message is None:
        if _closed_to(source, chat) and not await _listed(app, chat):
            raise _closed(source)
        which = f"Post {source.post}" if source.post else "The post"
        raise SourceError(
            f"{which} of {shown_title(chat)} does not exist or was deleted ({shown(source.text)})."
        )
    return chat, Post(message.id, message.album_id if info.for_album else 0)


async def _invitation(app: AppBase, api: TdApi, invite_link: str) -> Chat:
    """The chat of an invite link, when this account is already in it. The link itself is
    never shown: it is a key to the chat."""
    from tgdl.tdlib.client import TdError

    try:
        invite = await api.check_invite_link(invite_link)
    except TdError as exc:
        if not _refused(exc):
            raise
        raise SourceError(f"That invite link does not work ({_said(exc)}).") from exc
    if invite.chat_id:
        for chat in await app.chats():
            if chat.id == invite.chat_id:
                return chat
    # `chat_id` is also set for a chat the account can read without being in it (a public
    # chat, or a private one for `accessible_for` seconds): not joined all the same.
    title = shown(invite.title, TITLE_LENGTH) or "a chat"
    raise SourceError(
        f"That invite link is for “{title}”, which this account has not joined. Join it in "
        f"your Telegram app first, then run tgdl again; {NEVER_JOINS}."
    )


def downloaded_chat_id(app: AppBase, text: str) -> int:
    """The id of the downloaded channel a source names, from the disk alone
    (`search --chat`): an id, part of a title, or an @username or link the history caches
    know."""
    source = parse_source(text)
    if source.problem:
        raise SourceUsageError(source.problem)
    chat_id = parse_chat_id(text) if source.is_query else None
    if chat_id is not None:
        return chat_id
    if source.is_query:
        matches = match_chats(text, app.local_channels())
        if len(matches) > 1:
            raise AmbiguousChatError(text, matches)
        found = matches[0] if matches else None
    else:
        local = _resolve_locally(app, source)
        found = local.chat if local is not None else None
        named = [chat for chat in app.local_channels() if source.username.lower() in chat.usernames]
        if found is None and len(named) > 1:  # one had the username before the other
            raise AmbiguousChatError(source.text, named)
    if found is None:
        raise ChatNotFoundError(f"No downloaded channel matches {shown(source.text)!r}.")
    return found.id


# ─── Several sources ──────────────────────────────────────────


@dataclass(slots=True)
class Target:
    """One chat to download from, and everything that named it."""

    chat: Chat
    #: The sources that named it, as typed, in their order.
    sources: list[str] = field(default_factory=list)
    #: The linked posts, in their order.
    posts: list[Post] = field(default_factory=list)
    #: Named as a whole chat at least once: the linked posts add nothing.
    whole: bool = False
    listed: bool = True

    def only(self, base: Selection | None = None) -> Selection | LinkedPosts | None:
        """What `ChannelFlow(only=...)` takes: `base` (the selection options of the command)
        for a whole chat, and the linked posts within `base` otherwise."""
        if self.whole or not self.posts:
            return base
        return LinkedPosts(tuple(self.posts), base)

    def conflict(self, base: Selection | None) -> str | None:
        """Why `base` (`--messages`) leaves out every post the sources link to, now that
        Telegram said which ones are part of an album; None when it may not."""
        only = self.only(base)
        return only.conflict() if isinstance(only, LinkedPosts) else None

    def describe(self) -> str:
        """`everything`, or `post 123`, `post 123 and its album`, `posts 123, 130`."""
        if self.whole or not self.posts:
            return "everything"
        return LinkedPosts(tuple(self.posts)).describe()


@dataclass(frozen=True, slots=True)
class Unresolved:
    """A source that names nothing usable, with the line that says why."""

    source: str
    error: str


@dataclass(slots=True)
class SourcePlan:
    targets: list[Target] = field(default_factory=list)
    unresolved: list[Unresolved] = field(default_factory=list)


def merge_sources(resolved: Iterable[ResolvedSource]) -> list[Target]:
    """One `Target` per chat, in the order the chats were first named."""
    targets: dict[int, Target] = {}
    for item in resolved:
        target = targets.setdefault(item.chat.id, Target(item.chat))
        target.sources.append(item.source.text)
        target.listed = target.listed and item.listed
        if item.post is None:
            target.whole = True
            continue
        ids = [post.message_id for post in target.posts]
        if item.post.message_id not in ids:
            target.posts.append(item.post)
        elif item.post.album_id:  # named alone and with its album: the album, once
            target.posts[ids.index(item.post.message_id)] = item.post
    return list(targets.values())


async def resolve_sources(app: AppBase, texts: Sequence[str], base: Selection | None = None) -> SourcePlan:
    """Resolve every source before anything else happens: the chats they name, merged, and
    the sources that name none. A problem of the session itself (no login, no TDLib) is
    raised: it is not a problem of one source.

    `base` is the selection of the command: a link to a post that `--messages` leaves out
    (with its album, now that Telegram said which posts are albums) names nothing to
    download either, and is one source that cannot be used — unless its chat is also named
    whole: then the link adds nothing, and nothing contradicts the options."""
    from tgdl.tdlib.client import TdAuthError, TdError

    await app.api()
    resolved: list[ResolvedSource] = []
    plan = SourcePlan()
    for text in texts:
        try:
            resolved.append(await resolve_source(app, text))
        except (AppError, TdError) as exc:
            if isinstance(exc, TdAuthError) or getattr(exc, "code", 0) == 401:
                raise
            log.info("Source not usable: %s", exc)
            plan.unresolved.append(Unresolved(shown_source(text), friendly_error(exc) or str(exc)))
    whole = {item.chat.id for item in resolved if item.post is None}
    usable: list[ResolvedSource] = []
    for item in resolved:
        problem = None
        if item.post is not None and item.chat.id not in whole:
            problem = LinkedPosts((item.post,), base).conflict()
        if problem is None:
            usable.append(item)
        else:
            plan.unresolved.append(Unresolved(shown_source(item.source.text), problem))
    plan.targets = merge_sources(usable)
    return plan


__all__ = [
    "NEVER_JOINS",
    "ResolvedSource",
    "SourceError",
    "SourcePlan",
    "SourceUsageError",
    "Target",
    "Unresolved",
    "downloaded_chat_id",
    "merge_sources",
    "resolve_source",
    "resolve_sources",
    "shown_title",
    "unlisted_note",
]
