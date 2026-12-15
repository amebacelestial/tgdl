"""High-level Telegram operations on top of :class:`~tgdl.tdlib.client.TdClient`."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, TypeVar

from tgdl.models import ChannelInfo, Chat, Message
from tgdl.tdlib.client import TdClient, TdError
from tgdl.tdlib.normalize import (
    InviteLink,
    LinkType,
    MessageLink,
    _int,
    _obj,
    _type,
    active_usernames,
    normalize_chat,
    normalize_invite_link,
    normalize_link_type,
    normalize_message,
    normalize_message_link,
)

log = logging.getLogger(__name__)

T = TypeVar("T")

#: Parallel requests when fetching many chats / names at once.
FETCH_CONCURRENCY = 16
#: getChatHistory / searchChatMessages / getForumTopics page size (TDLib maximum: 100).
PAGE_SIZE = 100
#: Upper bound on pages for any paged request (safety net against TDLib looping).
MAX_PAGES = 100_000
#: Flood waits up to this many seconds are absorbed transparently by :class:`TdApi`;
#: longer ones are raised so callers (e.g. the download manager) can report them.
MAX_INLINE_FLOOD_WAIT = 60
FLOOD_RETRIES = 5
#: A download without any progress for this long is cancelled and reported as failed.
STALL_TIMEOUT = 300.0
#: Largest part `readFileRemotePart` serves (one Telegram file chunk).
REMOTE_PART_SIZE = 1 << 20
#: Seconds to wait for one remote part before the request counts as timed out.
REMOTE_PART_TIMEOUT = 120.0


#: Retries of a hashtag search after flood waits / other errors before it is given up.
TAG_FLOOD_RETRIES = 8
TAG_RETRIES = 3


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def normalize_tag(tag: str) -> str:
    """``"#Python "`` → ``"python"``."""
    return tag.strip().lstrip("#").strip().lower()


class _SharedPause:
    """A pause shared by concurrent searches: one flood wait makes every search wait."""

    def __init__(self) -> None:
        self._until = 0.0

    def extend(self, seconds: float) -> None:
        self._until = max(self._until, asyncio.get_running_loop().time() + seconds)

    async def wait(self) -> None:
        remaining = self._until - asyncio.get_running_loop().time()
        if remaining > 0:
            await _sleep(remaining)


class TdApi:
    """Telegram operations used by the app (chats, history, channel metadata, downloads)."""

    def __init__(self, client: TdClient) -> None:
        self.client = client
        self.stall_timeout = STALL_TIMEOUT
        #: Loop time of the last byte received by any `download_file` call (0 = none yet).
        self._download_progress_at = 0.0
        self._titles: dict[int, str] = {}  # chat id (or user id) -> display name
        self._unresolvable: set[int] = set()
        self._remote_read: bool | None = None  # does this TDLib build know readFileRemotePart?
        #: Public usernames by ("supergroup" | "user", id). TDLib sends the supergroup or the
        #: user before any chat that refers to it, so they cost no request.
        self._usernames: dict[tuple[str, int], tuple[str, ...]] = {}
        client.on_update("updateSupergroup", lambda update: self._learn_usernames("supergroup", update))
        client.on_update("updateUser", lambda update: self._learn_usernames("user", update))

    @property
    def chat_titles(self) -> Mapping[int, str]:
        """Names learned so far (chat titles by chat id, user names by user id)."""
        return self._titles

    # ── plumbing ──

    async def _call(self, request: dict[str, Any], timeout: float | None = 60) -> dict[str, Any]:
        """``invoke`` that waits out short flood waits."""
        attempt = 0
        while True:
            try:
                return await self.client.invoke(request, timeout)
            except TdError as e:
                wait = e.retry_after
                if wait is None or wait > MAX_INLINE_FLOOD_WAIT or attempt >= FLOOD_RETRIES:
                    raise
                attempt += 1
                log.warning("%s: flood wait, retrying in %ss", request.get("@type"), wait)
                await _sleep(wait)

    @staticmethod
    async def _bounded(items: Iterable[T], fn: Callable[[T], Awaitable[Any]]) -> list[Any]:
        sem = asyncio.Semaphore(FETCH_CONCURRENCY)

        async def one(item: T) -> Any:
            async with sem:
                return await fn(item)

        return list(await asyncio.gather(*(one(i) for i in items)))

    # ── chats ──

    async def list_chats(self) -> list[Chat]:
        """All chats of the main and archive lists, sorted by title."""
        ids: list[int] = []
        for list_type in ("chatListMain", "chatListArchive"):
            try:
                ids.extend(await self._chat_ids(list_type))
            except TdError as e:
                if list_type == "chatListMain":
                    raise
                log.warning("Could not load archived chats: %s", e)

        async def fetch(chat_id: int) -> Chat | None:
            try:
                return await self.get_chat(chat_id)
            except TdError as e:
                log.debug("getChat %s failed: %s", chat_id, e)
                return None

        chats = [c for c in await self._bounded(dict.fromkeys(ids), fetch) if c is not None]
        chats.sort(key=lambda c: (c.title.casefold(), c.id))
        return chats

    async def _chat_ids(self, list_type: str) -> list[int]:
        chat_list = {"@type": list_type}
        for _ in range(MAX_PAGES):
            try:
                await self._call({"@type": "loadChats", "chat_list": chat_list, "limit": 100})
            except TdError as e:
                if e.code == 404:  # every chat of the list is loaded
                    break
                raise
        result = await self._call({"@type": "getChats", "chat_list": chat_list, "limit": 50_000})
        return [_int(x) for x in result.get("chat_ids") or ()]

    async def get_chat(self, chat_id: int) -> Chat:
        return await self._chat(await self._call({"@type": "getChat", "chat_id": chat_id}))

    async def _chat(self, raw: dict[str, Any]) -> Chat:
        """A TDLib ``chat`` object as a :class:`Chat`, with what the ``chat`` itself lacks: the
        forum flag of a group and the public usernames."""
        chat = normalize_chat(raw)
        self._titles[chat.id] = chat.title
        chat_type = _obj(raw.get("type"))
        usernames: tuple[str, ...] = ()
        if _type(chat_type) == "chatTypeSupergroup":
            supergroup_id = _int(chat_type.get("supergroup_id"))
            known = self._usernames.get(("supergroup", supergroup_id))
            usernames = known or ()
            if not chat_type.get("is_channel"):
                supergroup = await self._supergroup(supergroup_id)
                if supergroup is not None:
                    chat = dataclasses.replace(chat, is_forum=bool(supergroup.get("is_forum", False)))
                    usernames = active_usernames(supergroup.get("usernames"))
            elif known is None:
                # A channel whose supergroup was never announced: ask once (TDLib answers from
                # its own cache); what it says is remembered like an update.
                supergroup = await self._supergroup(supergroup_id)
                if supergroup is not None:
                    usernames = active_usernames(supergroup.get("usernames"))
                    self._usernames["supergroup", supergroup_id] = usernames
        elif _type(chat_type) == "chatTypePrivate":
            usernames = self._usernames.get(("user", _int(chat_type.get("user_id"))), ())
        return dataclasses.replace(chat, usernames=usernames) if usernames else chat

    def _learn_usernames(self, what: str, update: Mapping[str, Any]) -> None:
        """``updateSupergroup`` / ``updateUser``: remember the public usernames it carries."""
        obj = _obj(update.get(what))
        key = _int(obj.get("id"))
        if key:
            self._usernames[what, key] = active_usernames(obj.get("usernames"))

    async def _supergroup(self, supergroup_id: int) -> dict[str, Any] | None:
        try:
            return await self._call({"@type": "getSupergroup", "supergroup_id": supergroup_id})
        except TdError as e:
            log.debug("getSupergroup %s failed: %s", supergroup_id, e)
            return None

    # ── usernames and links (nothing here joins a chat: tgdl never does) ──

    async def search_public_chat(self, username: str) -> Chat:
        """The public chat with this username (``searchPublicChat``), member of it or not.

        Raises:
            TdError: no chat has the username, or it is not a valid one.
        """
        name = username.strip().lstrip("@")
        chat = await self._chat(await self._call({"@type": "searchPublicChat", "username": name}))
        return chat if chat.usernames else dataclasses.replace(chat, usernames=(name.lower(),))

    async def link_type(self, link: str) -> LinkType:
        """What a ``t.me`` / ``tg://`` link is (``getInternalLinkType``; TDLib parses the link
        itself, without the network).

        Raises:
            TdError: 404 when it is not a Telegram link.
        """
        return normalize_link_type(await self._call({"@type": "getInternalLinkType", "link": link}))

    async def message_link_info(self, url: str) -> MessageLink:
        """The chat and the message of a message link (``getMessageLinkInfo``), public or
        private. A link to a chat this account cannot open, or to a message that is gone, is
        not an error: the :class:`MessageLink` says which of the two is missing."""
        raw = await self._call({"@type": "getMessageLinkInfo", "url": url})
        return normalize_message_link(raw, self._titles)

    async def check_invite_link(self, invite_link: str) -> InviteLink:
        """What an invite link is for (``checkChatInviteLink``). Looking is all it does: the
        chat is not joined.

        Raises:
            TdError: the link is not valid (any more).
        """
        raw = await self._call({"@type": "checkChatInviteLink", "invite_link": invite_link})
        return normalize_invite_link(raw)

    # ── channel metadata ──

    async def channel_info(self, chat_id: int) -> ChannelInfo:
        """Title, forum flag and topics (forum_topic_id → name), pinned ids, public usernames."""
        raw = await self._call({"@type": "getChat", "chat_id": chat_id})
        title = normalize_chat(raw).title
        self._titles[chat_id] = title
        chat_type = _obj(raw.get("type"))
        is_forum = False
        usernames: tuple[str, ...] = ()
        if _type(chat_type) == "chatTypeSupergroup":
            supergroup = await self._supergroup(_int(chat_type.get("supergroup_id")))
            if supergroup is not None:
                is_forum = bool(supergroup.get("is_forum", False))
                usernames = active_usernames(supergroup.get("usernames"))
        topics = await self._forum_topics(chat_id) if is_forum else {}
        pinned = await self._pinned_ids(chat_id)
        return ChannelInfo(
            chat_id=chat_id,
            title=title,
            is_forum=is_forum,
            topics=topics,
            pinned_ids=frozenset(pinned),
            usernames=usernames,
        )

    async def _forum_topics(self, chat_id: int) -> dict[int, str]:
        topics: dict[int, str] = {}
        offsets = (0, 0, 0)  # offset_date, offset_message_id, offset_forum_topic_id
        try:
            for _ in range(MAX_PAGES):
                result = await self._call(
                    {
                        "@type": "getForumTopics",
                        "chat_id": chat_id,
                        "query": "",
                        "offset_date": offsets[0],
                        "offset_message_id": offsets[1],
                        "offset_forum_topic_id": offsets[2],
                        "limit": PAGE_SIZE,
                    }
                )
                batch = [t for t in result.get("topics") or () if isinstance(t, dict)]
                added = 0
                for topic in batch:
                    info = _obj(topic.get("info"))
                    topic_id = _int(info.get("forum_topic_id"))
                    if topic_id and topic_id not in topics:
                        topics[topic_id] = str(info.get("name") or "")
                        added += 1
                nxt = (
                    _int(result.get("next_offset_date")),
                    _int(result.get("next_offset_message_id")),
                    _int(result.get("next_offset_forum_topic_id")),
                )
                total = _int(result.get("total_count"))
                if not batch or not added or nxt == (0, 0, 0) or nxt == offsets:
                    break
                if total and len(topics) >= total:
                    break
                offsets = nxt
        except TdError as e:
            log.warning("Could not list forum topics of %s: %s", chat_id, e)
        return topics

    async def _pinned_ids(self, chat_id: int) -> set[int]:
        try:
            raw = await self._search_raw(chat_id, "", "searchMessagesFilterPinned")
        except TdError as e:
            log.warning("Could not list pinned messages of %s: %s", chat_id, e)
            return set()
        return {i for i in (_int(m.get("id")) for m in raw) if i}

    # ── search ──

    async def _search_raw(self, chat_id: int, query: str, filter: str | None = None) -> list[dict[str, Any]]:
        """Every page of ``searchChatMessages`` (raw messages, newest first as TDLib returns them)."""
        found: list[dict[str, Any]] = []
        from_id = 0
        for _ in range(MAX_PAGES):
            request: dict[str, Any] = {
                "@type": "searchChatMessages",
                "chat_id": chat_id,
                "topic_id": None,
                "query": query,
                "sender_id": None,
                "from_message_id": from_id,
                "offset": 0,
                "limit": PAGE_SIZE,
                "filter": {"@type": filter} if filter else None,
            }
            result = await self._call(request)
            batch = [m for m in result.get("messages") or () if isinstance(m, dict)]
            found.extend(batch)
            nxt = _int(result.get("next_from_message_id"))
            if not batch or not nxt or nxt == from_id:
                break
            from_id = nxt
        return found

    async def search_chat_messages(
        self, chat_id: int, query: str, *, filter: str | None = None
    ) -> list[Message]:
        """All messages of the chat matching ``query`` (and the optional ``searchMessagesFilter*``
        type name in ``filter``), oldest first, de-duplicated."""
        raw = await self._search_raw(chat_id, query, filter)
        await self._learn_origin_names(raw)
        found: dict[int, Message] = {}
        for item in raw:
            message_id = _int(item.get("id"))
            if message_id and message_id not in found:
                found[message_id] = normalize_message(item, self._titles)
        return sorted(found.values(), key=lambda m: m.id)

    async def build_tag_index(
        self,
        chat_id: int,
        tags: Iterable[str],
        *,
        concurrency: int = 3,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, tuple[int, ...]]:
        """Ask Telegram which messages of the chat carry each hashtag.

        Tags are normalized (no "#", lowercase). The result maps every tag to the sorted ids the
        server returns for ``"#tag"`` — not re-filtered by local entities. A tag whose search
        keeps failing maps to an empty tuple (logged). ``on_progress(done, total)`` after each tag.
        """
        wanted = list(dict.fromkeys(t for t in (normalize_tag(x) for x in tags) if t))
        total = len(wanted)
        index: dict[str, tuple[int, ...]] = {}
        done = 0
        sem = asyncio.Semaphore(max(1, concurrency))
        pause = _SharedPause()

        async def one(tag: str) -> None:
            nonlocal done
            async with sem:
                ids = await self._search_tag(chat_id, tag, pause)
            index[tag] = ids
            done += 1
            if on_progress is not None:
                try:
                    on_progress(done, total)
                except Exception:
                    log.exception("on_progress callback failed")

        await asyncio.gather(*(one(tag) for tag in wanted))
        return {tag: index[tag] for tag in wanted}

    async def _search_tag(self, chat_id: int, tag: str, pause: _SharedPause) -> tuple[int, ...]:
        flood_waits = 0
        failures = 0
        while True:
            await pause.wait()
            try:
                raw = await self._search_raw(chat_id, "#" + tag)
            except TdError as e:
                wait = e.retry_after
                if wait is not None and flood_waits < TAG_FLOOD_RETRIES:
                    flood_waits += 1
                    log.info("Tag search #%s: flood wait %ss", tag, wait)
                    pause.extend(wait)
                    continue
                failures += 1
                if wait is None and failures <= TAG_RETRIES:
                    await _sleep(min(2.0**failures, 30.0))
                    continue
                log.warning("Tag search #%s failed: %s", tag, e)
                return ()
            ids = {_int(m.get("id")) for m in raw if _int(m.get("chat_id"), chat_id) == chat_id}
            ids.discard(0)
            return tuple(sorted(ids))

    # ── messages ──

    async def fetch_history(
        self,
        chat_id: int,
        *,
        newer_than: int | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> list[Message]:
        """Whole history (or only messages with id > ``newer_than``), oldest first, de-duplicated."""
        found: dict[int, Message] = {}
        from_id = 0
        retried_empty = False
        for _ in range(MAX_PAGES):
            result = await self._call(
                {
                    "@type": "getChatHistory",
                    "chat_id": chat_id,
                    "from_message_id": from_id,
                    "offset": 0,
                    "limit": PAGE_SIZE,
                    "only_local": False,
                }
            )
            batch = [m for m in result.get("messages") or () if isinstance(m, dict)]
            if not batch:
                # TDLib occasionally answers with an empty page while it is still fetching
                # from the server; ask once more before concluding the history is exhausted.
                if retried_empty:
                    break
                retried_empty = True
                await _sleep(0.5)
                continue
            retried_empty = False
            await self._learn_origin_names(batch)
            reached_known = False
            for raw in batch:
                message_id = _int(raw.get("id"))
                if newer_than is not None and message_id <= newer_than:
                    reached_known = True
                    continue
                if message_id and message_id not in found:
                    found[message_id] = normalize_message(raw, self._titles)
            if on_progress is not None:
                try:
                    on_progress(len(found))
                except Exception:
                    log.exception("on_progress callback failed")
            oldest = min(_int(m.get("id")) for m in batch)
            if reached_known or oldest <= 0 or (from_id and oldest >= from_id):
                break
            from_id = oldest
        return sorted(found.values(), key=lambda m: m.id)

    async def _learn_origin_names(self, raw_messages: Iterable[Mapping[str, Any]]) -> None:
        """Resolve the names of forward origins (chats and users) not seen yet."""
        wanted: dict[int, str] = {}
        for raw in raw_messages:
            origin = _obj(_obj(raw.get("forward_info")).get("origin"))
            kind = _type(origin)
            if kind == "messageOriginUser":
                key, what = _int(origin.get("sender_user_id")), "user"
            elif kind == "messageOriginChat":
                key, what = _int(origin.get("sender_chat_id")), "chat"
            elif kind == "messageOriginChannel":
                key, what = _int(origin.get("chat_id")), "chat"
            else:
                continue
            if key and key not in self._titles and key not in self._unresolvable:
                wanted[key] = what
        if not wanted:
            return

        async def resolve(item: tuple[int, str]) -> None:
            key, what = item
            try:
                if what == "chat":
                    raw = await self._call({"@type": "getChat", "chat_id": key}, timeout=20)
                    if raw.get("title"):
                        self._titles[key] = str(raw["title"])
                        return
                else:
                    user = await self._call({"@type": "getUser", "user_id": key}, timeout=20)
                    name = " ".join(p for p in (user.get("first_name"), user.get("last_name")) if p).strip()
                    if name:
                        self._titles[key] = name
                        return
            except TdError as e:
                log.debug("Cannot resolve forward origin %s %s: %s", what, key, e)
            self._unresolvable.add(key)

        await self._bounded(wanted.items(), resolve)

    async def get_message(self, chat_id: int, message_id: int) -> Message | None:
        """A single message (fresh file ids), or None if it no longer exists."""
        try:
            raw = await self._call({"@type": "getMessage", "chat_id": chat_id, "message_id": message_id})
        except TdError as e:
            if e.code == 404 or "not found" in e.message.lower():
                return None
            raise
        return normalize_message(raw, self._titles)

    # ── files ──

    async def download_file(
        self,
        file_id: int,
        *,
        priority: int = 16,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> Path:
        """Download a file into TDLib's files directory and return its local path.

        Progress is reported as ``on_progress(downloaded_bytes, total_bytes)``.

        TDLib serves large downloads of equal priority mostly one after the other: a file
        started together with others may stay "active" without receiving a byte until the ones
        ahead of it finish. Waiting in that queue is not a stall, so the stall clock runs only
        while no download of this client receives data.

        Raises:
            TdError: TDLib refused or stopped the download, or nothing was received (by this
                or any other download) for ``self.stall_timeout`` seconds.
        """
        loop = asyncio.get_running_loop()
        done: asyncio.Future[Path] = loop.create_future()
        last_change = loop.time()
        last_downloaded = -1
        seen_active = False
        stopping = False  # this call is cancelling the download itself: ignore what follows

        def handle(file: Mapping[str, Any]) -> None:
            nonlocal last_change, last_downloaded, seen_active
            if done.done() or stopping:
                return
            local = _obj(file.get("local"))
            downloaded = _int(local.get("downloaded_size"))
            total = _int(file.get("size")) or _int(file.get("expected_size"))
            if downloaded != last_downloaded:
                if downloaded > last_downloaded >= 0:
                    self._download_progress_at = loop.time()
                last_downloaded = downloaded
                last_change = loop.time()
                if on_progress is not None:
                    try:
                        on_progress(downloaded, total)
                    except Exception:
                        log.exception("on_progress callback failed")
            if local.get("is_downloading_completed"):
                path = str(local.get("path") or "")
                if path:
                    done.set_result(Path(path))
                else:
                    done.set_exception(TdError(500, f"File {file_id} completed without a local path"))
            elif local.get("is_downloading_active"):
                seen_active = True
            elif seen_active:
                done.set_exception(TdError(500, f"Download of file {file_id} stopped before completion"))

        def on_update(update: dict[str, Any]) -> None:
            file = _obj(update.get("file"))
            if _int(file.get("id")) == file_id:
                handle(file)

        unsubscribe = self.client.on_update("updateFile", on_update)
        try:
            started = await self._call(
                {
                    "@type": "downloadFile",
                    "file_id": file_id,
                    "priority": priority,
                    "offset": 0,
                    "limit": 0,
                    "synchronous": False,
                }
            )
            # The call itself may already return a completed file (cached download).
            handle(started)
            while not done.done():
                await asyncio.wait({done}, timeout=min(5.0, self.stall_timeout))
                idle = loop.time() - max(last_change, self._download_progress_at)
                if not done.done() and idle > self.stall_timeout:
                    stopping = True
                    await self.cancel_download(file_id)
                    raise TdError(504, f"Download of file {file_id} stalled for {self.stall_timeout:.0f}s")
            path = done.result()
        except asyncio.CancelledError:
            stopping = True
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(self.cancel_download(file_id), 5)
            raise
        finally:
            unsubscribe()
            if done.done() and not done.cancelled():
                done.exception()  # the outcome was handled above: do not log it as never retrieved
        if not path.is_file():
            raise TdError(500, f"Downloaded file is missing on disk: {path}")
        return path

    async def cancel_download(self, file_id: int) -> None:
        """Stop an in-flight TDLib download (no-op if it is finished or unknown)."""
        try:
            await self.client.invoke(
                {"@type": "cancelDownloadFile", "file_id": file_id, "only_if_pending": False}, timeout=10
            )
        except TdError as e:
            log.debug("cancelDownloadFile %s: %s", file_id, e)

    # ── streaming reads (TDLib builds with the tdlib-stream patch only) ──

    async def supports_remote_read(self) -> bool:
        """Whether this TDLib build has ``readFileRemotePart`` (needed to stream files to a
        drive without saving them locally). The stock library answers "Unknown class"."""
        if self._remote_read is None:
            try:
                await self.client.invoke(
                    {"@type": "readFileRemotePart", "file_id": 0, "offset": 0, "count": 4096}, timeout=30
                )
                self._remote_read = True
            except TdError as e:
                self._remote_read = "unknown class" not in e.message.lower()
        return self._remote_read

    async def read_remote_part(self, file_id: int, offset: int, count: int = REMOTE_PART_SIZE) -> bytes:
        """Bytes ``offset .. offset+count-1`` of a file, read from Telegram without touching
        TDLib's file cache. Fewer bytes come back at the end of the file.

        `offset` must be a multiple of 4096 and the range must lie inside one 1 MiB chunk of
        the file; `count` is a power of two between 4096 and `REMOTE_PART_SIZE`.
        """
        response = await self._call(
            {"@type": "readFileRemotePart", "file_id": file_id, "offset": offset, "count": count},
            timeout=REMOTE_PART_TIMEOUT,
        )
        return base64.b64decode(response.get("data") or "")
