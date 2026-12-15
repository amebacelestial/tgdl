from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from tdlib_fakes import FakeClient

from tgdl.models import ChatKind
from tgdl.tdlib import api as api_module
from tgdl.tdlib.api import TdApi, normalize_tag
from tgdl.tdlib.client import TdError

CHAT = -1001234567890
MSG = 1_048_576  # server message ids are multiples of 2**20


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(api_module, "_sleep", fake_sleep)
    return recorded


def make_api() -> tuple[TdApi, FakeClient]:
    client = FakeClient()
    return TdApi(client), client  # type: ignore[arg-type]


def raw_message(n: int, chat_id: int = CHAT, text: str = "") -> dict[str, Any]:
    return {
        "@type": "message",
        "id": n * MSG,
        "chat_id": chat_id,
        "date": 1_700_000_000 + n,
        "content": {"@type": "messageText", "text": {"@type": "formattedText", "text": text or f"m{n}"}},
    }


def chat(chat_id: int, title: str, kind: str = "channel", supergroup_id: int = 0) -> dict[str, Any]:
    types = {
        "channel": {"@type": "chatTypeSupergroup", "supergroup_id": supergroup_id, "is_channel": True},
        "group": {"@type": "chatTypeSupergroup", "supergroup_id": supergroup_id, "is_channel": False},
        "private": {"@type": "chatTypePrivate", "user_id": chat_id},
    }
    return {"@type": "chat", "id": chat_id, "title": title, "type": types[kind]}


# ─── chats ────────────────────────────────────────────────────


async def test_list_chats_loads_main_and_archive_until_404() -> None:
    api, client = make_api()
    loads = {"chatListMain": 0, "chatListArchive": 0}

    def load_chats(req: dict[str, Any]) -> Any:
        kind = req["chat_list"]["@type"]
        loads[kind] += 1
        if kind == "chatListMain" and loads[kind] <= 2:
            return {"@type": "ok"}
        return TdError(404, "Not Found")

    chats = {
        -1001: chat(-1001, "zeta channel", "channel"),
        -1002: chat(-1002, "Alpha forum", "group", supergroup_id=2),
        42: chat(42, "bob", "private"),
        -1003: chat(-1003, "archived", "channel"),
    }
    client.handlers["loadChats"] = load_chats
    client.handlers["getChats"] = lambda req: {
        "@type": "chats",
        "total_count": 3,
        "chat_ids": [-1001, -1002, 42] if req["chat_list"]["@type"] == "chatListMain" else [-1003, -1001],
    }
    client.handlers["getChat"] = lambda req: chats[req["chat_id"]]
    client.handlers["getSupergroup"] = lambda req: {"@type": "supergroup", "id": 2, "is_forum": True}

    result = await api.list_chats()

    assert loads == {"chatListMain": 3, "chatListArchive": 1}
    assert [c.title for c in result] == ["Alpha forum", "archived", "bob", "zeta channel"]
    forum = result[0]
    assert forum.kind is ChatKind.SUPERGROUP and forum.is_forum is True
    assert result[3].kind is ChatKind.CHANNEL and result[3].is_forum is False
    assert len(client.called("getChat")) == 4  # de-duplicated ids
    assert all(c["limit"] >= 10_000 for c in client.called("getChats"))
    assert api.chat_titles[-1003] == "archived"


async def test_list_chats_survives_failing_chat_and_archive() -> None:
    api, client = make_api()

    def load_chats(req: dict[str, Any]) -> Any:
        if req["chat_list"]["@type"] == "chatListArchive":
            return TdError(400, "archive unavailable")
        return TdError(404, "Not Found")

    client.handlers["loadChats"] = load_chats
    client.handlers["getChats"] = lambda req: {"@type": "chats", "chat_ids": [1, 2]}
    client.handlers["getChat"] = lambda req: (
        chat(1, "ok", "private") if req["chat_id"] == 1 else TdError(400, "x")
    )
    assert [c.id for c in await api.list_chats()] == [1]


# ─── history ──────────────────────────────────────────────────


def history_handler(total: int, calls: list[int]) -> Any:
    """Simulates getChatHistory: the first page has a single message, later pages include the
    from_message_id message itself (to exercise de-duplication)."""

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        from_id = req["from_message_id"]
        calls.append(from_id)
        assert req["limit"] == 100 and req["offset"] == 0 and req["only_local"] is False
        if from_id == 0:
            ids = [total]
        else:
            top = from_id // MSG
            ids = list(range(top, max(top - req["limit"], 0), -1))
        return {"@type": "messages", "total_count": len(ids), "messages": [raw_message(n) for n in ids]}

    return handler


async def test_fetch_history_pages_until_exhausted(sleeps: list[float]) -> None:
    api, client = make_api()
    calls: list[int] = []
    client.handlers["getChatHistory"] = history_handler(250, calls)
    progress: list[int] = []

    messages = await api.fetch_history(CHAT, on_progress=progress.append)

    assert [m.id // MSG for m in messages] == list(range(1, 251))
    assert len({m.id for m in messages}) == 250
    assert calls[0] == 0 and calls[1] == 250 * MSG  # short first page: keep paging
    assert progress == sorted(progress) and progress[-1] == 250
    assert messages[0].text == "m1" and messages[0].chat_id == CHAT


async def test_fetch_history_stops_at_newer_than(sleeps: list[float]) -> None:
    api, client = make_api()
    calls: list[int] = []
    client.handlers["getChatHistory"] = history_handler(1000, calls)

    messages = await api.fetch_history(CHAT, newer_than=900 * MSG)

    assert [m.id // MSG for m in messages] == list(range(901, 1001))
    assert len(calls) <= 3


async def test_fetch_history_empty_page_is_retried_once(sleeps: list[float]) -> None:
    api, client = make_api()
    answers = [[], [raw_message(2), raw_message(1)], [], []]

    def handler(req: dict[str, Any]) -> dict[str, Any]:
        return {"@type": "messages", "messages": answers.pop(0) if answers else []}

    client.handlers["getChatHistory"] = handler
    messages = await api.fetch_history(CHAT)
    assert [m.id for m in messages] == [MSG, 2 * MSG]
    assert sleeps == [0.5, 0.5]


async def test_fetch_history_resolves_forward_origin_names(sleeps: list[float]) -> None:
    api, client = make_api()
    fwd_channel = raw_message(2)
    fwd_channel["forward_info"] = {
        "@type": "messageForwardInfo",
        "origin": {"@type": "messageOriginChannel", "chat_id": -1009, "message_id": 5 * MSG},
    }
    fwd_user = raw_message(1)
    fwd_user["forward_info"] = {
        "@type": "messageForwardInfo",
        "origin": {"@type": "messageOriginUser", "sender_user_id": 77},
    }
    pages = [[fwd_channel, fwd_user]]
    client.handlers["getChatHistory"] = lambda req: {
        "@type": "messages",
        "messages": pages.pop(0) if pages else [],
    }
    client.handlers["getChat"] = lambda req: chat(-1009, "Origin Channel")
    client.handlers["getUser"] = lambda req: {
        "@type": "user",
        "id": 77,
        "first_name": "Ana",
        "last_name": "Lima",
    }

    messages = await api.fetch_history(CHAT)

    by_id = {m.id // MSG: m for m in messages}
    assert by_id[2].forward_origin == "Origin Channel"
    assert by_id[2].forward_chat_id == -1009 and by_id[2].forward_message_id == 5 * MSG
    assert by_id[1].forward_origin == "Ana Lima"


async def test_flood_wait_is_absorbed_by_call(sleeps: list[float]) -> None:
    api, client = make_api()
    answers: list[Any] = [TdError(429, "Too Many Requests: retry after 3"), raw_message(1)]
    client.handlers["getMessage"] = lambda req: answers.pop(0)
    message = await api.get_message(CHAT, MSG)
    assert message is not None and message.id == MSG
    assert sleeps == [3]


async def test_get_message_missing_returns_none() -> None:
    api, client = make_api()
    client.handlers["getMessage"] = lambda req: TdError(404, "Not Found")
    assert await api.get_message(CHAT, MSG) is None
    client.handlers["getMessage"] = lambda req: TdError(400, "CHANNEL_PRIVATE")
    with pytest.raises(TdError):
        await api.get_message(CHAT, MSG)


# ─── channel info ─────────────────────────────────────────────


async def test_channel_info_forum_topics_pinned_and_usernames() -> None:
    api, client = make_api()
    client.handlers["getChat"] = lambda req: chat(CHAT, "Travel Forum", "group", supergroup_id=1234567890)
    client.handlers["getSupergroup"] = lambda req: {
        "@type": "supergroup",
        "id": 1234567890,
        "is_forum": True,
        "usernames": {
            "@type": "usernames",
            "active_usernames": ["TravelForum"],
            "disabled_usernames": [],
            "editable_username": "TravelForum",
        },
    }
    topic_pages = {
        (0, 0, 0): {
            "topics": [
                {"@type": "forumTopic", "info": {"forum_topic_id": 1, "name": "General"}},
                {"@type": "forumTopic", "info": {"forum_topic_id": 7, "name": "Beaches"}},
            ],
            "total_count": 3,
            "next_offset_date": 1700000000,
            "next_offset_message_id": 99 * MSG,
            "next_offset_forum_topic_id": 7,
        },
        (1700000000, 99 * MSG, 7): {
            "topics": [{"@type": "forumTopic", "info": {"forum_topic_id": 9, "name": "Mountains"}}],
            "total_count": 3,
            "next_offset_date": 0,
            "next_offset_message_id": 0,
            "next_offset_forum_topic_id": 0,
        },
    }
    client.handlers["getForumTopics"] = lambda req: {
        "@type": "forumTopics",
        **topic_pages[(req["offset_date"], req["offset_message_id"], req["offset_forum_topic_id"])],
    }
    pinned_pages = {
        0: {"messages": [raw_message(50), raw_message(40)], "next_from_message_id": 40 * MSG},
        40 * MSG: {"messages": [raw_message(3)], "next_from_message_id": 0},
    }
    client.handlers["searchChatMessages"] = lambda req: {
        "@type": "foundChatMessages",
        **pinned_pages[req["from_message_id"]],
    }

    info = await api.channel_info(CHAT)

    assert info.chat_id == CHAT and info.title == "Travel Forum"
    assert info.is_forum is True
    assert dict(info.topics) == {1: "General", 7: "Beaches", 9: "Mountains"}
    assert info.pinned_ids == frozenset({50 * MSG, 40 * MSG, 3 * MSG})
    assert info.usernames == ("travelforum",)
    search = client.called("searchChatMessages")[0]
    assert search["filter"] == {"@type": "searchMessagesFilterPinned"}
    assert search["topic_id"] is None and search["sender_id"] is None and search["query"] == ""


async def test_channel_info_private_channel_tolerates_errors() -> None:
    api, client = make_api()
    client.handlers["getChat"] = lambda req: chat(CHAT, "Private", "channel", supergroup_id=5)
    client.handlers["getSupergroup"] = lambda req: {"@type": "supergroup", "id": 5, "is_forum": False}
    client.handlers["searchChatMessages"] = lambda req: TdError(400, "CHAT_ADMIN_REQUIRED")
    info = await api.channel_info(CHAT)
    assert info.is_forum is False and info.topics == {} and info.pinned_ids == frozenset()
    assert info.usernames == ()
    assert client.called("getForumTopics") == []


# ─── search / tag index ───────────────────────────────────────


async def test_search_chat_messages_pages_and_dedupes(sleeps: list[float]) -> None:
    api, client = make_api()
    pages = {
        0: {"messages": [raw_message(9), raw_message(7)], "next_from_message_id": 7 * MSG},
        7 * MSG: {"messages": [raw_message(7), raw_message(2)], "next_from_message_id": 2 * MSG},
        2 * MSG: {"messages": [], "next_from_message_id": 0},
    }
    client.handlers["searchChatMessages"] = lambda req: {
        "@type": "foundChatMessages",
        **pages[req["from_message_id"]],
    }

    found = await api.search_chat_messages(CHAT, "praia", filter="searchMessagesFilterVideo")

    assert [m.id // MSG for m in found] == [2, 7, 9]
    first = client.called("searchChatMessages")[0]
    assert first["query"] == "praia" and first["limit"] == 100 and first["offset"] == 0
    assert first["filter"] == {"@type": "searchMessagesFilterVideo"}
    await api.search_chat_messages(CHAT, "x")
    assert client.called("searchChatMessages")[-1]["filter"] is None


def test_normalize_tag() -> None:
    assert normalize_tag("#Praia ") == "praia"
    assert normalize_tag("##F001") == "f001"
    assert normalize_tag("  ") == ""


async def test_build_tag_index(sleeps: list[float]) -> None:
    api, client = make_api()
    in_flight = 0
    max_in_flight = 0
    attempts: dict[str, int] = {}

    async def search(req: dict[str, Any]) -> Any:
        nonlocal in_flight, max_in_flight
        query = req["query"]
        attempts[query] = attempts.get(query, 0) + 1
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        if query == "#serra" and attempts[query] == 1:
            return TdError(429, "Too Many Requests: retry after 120")  # beyond the inline limit
        if query == "#broken":
            return TdError(400, "SEARCH_QUERY_INVALID")
        if query == "#praia":
            if req["from_message_id"] == 0:
                return {"messages": [raw_message(30), raw_message(10)], "next_from_message_id": 10 * MSG}
            return {"messages": [raw_message(10), raw_message(5, chat_id=-1)], "next_from_message_id": 0}
        n = {"#serra": 3, "#f001": 4, "#f002": 6}.get(query, 0)
        return {"messages": [raw_message(n)] if n else [], "next_from_message_id": 0}

    client.handlers["searchChatMessages"] = search
    progress: list[tuple[int, int]] = []
    tags = ["#Praia", "praia", "Serra", "", "F001", "#f002", "broken"]

    index = await api.build_tag_index(
        CHAT, tags, concurrency=2, on_progress=lambda d, t: progress.append((d, t))
    )

    assert list(index) == ["praia", "serra", "f001", "f002", "broken"]
    assert index["praia"] == (10 * MSG, 30 * MSG)  # other-chat result dropped, deduped, sorted
    assert index["serra"] == (3 * MSG,)
    assert index["f001"] == (4 * MSG,) and index["f002"] == (6 * MSG,)
    assert index["broken"] == ()
    assert attempts["#serra"] == 2
    assert attempts["#broken"] == 1 + api_module.TAG_RETRIES
    assert max(sleeps) == pytest.approx(120, abs=1)  # the shared flood pause
    assert max_in_flight <= 2
    assert progress == [(i, 5) for i in range(1, 6)]


# ─── downloads ────────────────────────────────────────────────


def file_obj(
    file_id: int,
    path: str = "",
    downloaded: int = 0,
    size: int = 100,
    active: bool = False,
    done: bool = False,
) -> dict[str, Any]:
    return {
        "@type": "file",
        "id": file_id,
        "size": size,
        "expected_size": size,
        "local": {
            "@type": "localFile",
            "path": path,
            "is_downloading_active": active,
            "is_downloading_completed": done,
            "downloaded_size": downloaded,
        },
        "remote": {"@type": "remoteFile", "unique_id": f"U{file_id}"},
    }


async def test_download_already_completed(tmp_path: Path) -> None:
    api, client = make_api()
    local = tmp_path / "cached.bin"
    local.write_bytes(b"x" * 100)
    client.handlers["downloadFile"] = lambda req: file_obj(5, str(local), 100, done=True)
    progress: list[tuple[int, int]] = []
    assert await api.download_file(5, on_progress=lambda d, t: progress.append((d, t))) == local
    assert progress == [(100, 100)]
    assert client.subscribers("updateFile") == 0
    req = client.called("downloadFile")[0]
    assert req["synchronous"] is False and req["priority"] == 16 and req["offset"] == 0 and req["limit"] == 0


async def test_download_via_update_file(tmp_path: Path) -> None:
    api, client = make_api()
    local = tmp_path / "video.mp4"
    loop = asyncio.get_running_loop()

    def start(req: dict[str, Any]) -> dict[str, Any]:
        def finish() -> None:
            local.write_bytes(b"v" * 100)
            client.emit(
                {"@type": "updateFile", "file": file_obj(99, downloaded=10, active=True)}
            )  # other file
            client.emit({"@type": "updateFile", "file": file_obj(6, downloaded=60, active=True)})
            client.emit({"@type": "updateFile", "file": file_obj(6, str(local), 100, done=True)})

        loop.call_later(0.01, finish)
        return file_obj(6, downloaded=0, active=True)

    client.handlers["downloadFile"] = start
    progress: list[tuple[int, int]] = []
    path = await api.download_file(6, priority=32, on_progress=lambda d, t: progress.append((d, t)))
    assert path == local
    assert progress == [(0, 100), (60, 100), (100, 100)]
    assert client.subscribers("updateFile") == 0


async def test_download_stopped_raises() -> None:
    api, client = make_api()
    loop = asyncio.get_running_loop()

    def start(req: dict[str, Any]) -> dict[str, Any]:
        loop.call_later(0.01, client.emit, {"@type": "updateFile", "file": file_obj(7, downloaded=30)})
        return file_obj(7, active=True)

    client.handlers["downloadFile"] = start
    with pytest.raises(TdError, match="stopped"):
        await api.download_file(7)


async def test_download_stall_cancels() -> None:
    api, client = make_api()
    api.stall_timeout = 0.05
    client.handlers["downloadFile"] = lambda req: file_obj(8, active=True)
    client.handlers["cancelDownloadFile"] = lambda req: {"@type": "ok"}
    with pytest.raises(TdError) as info:
        await api.download_file(8)
    assert info.value.code == 504
    assert client.called("cancelDownloadFile")[0]["file_id"] == 8


async def test_download_waiting_behind_another_one_is_not_a_stall(tmp_path: Path) -> None:
    """TDLib serves big downloads one after the other: a queued file receives nothing for a
    long time while the one ahead of it progresses. That must not be taken for a stall."""
    api, client = make_api()
    api.stall_timeout = 0.05
    loop = asyncio.get_running_loop()
    first, second = tmp_path / "first.bin", tmp_path / "second.bin"
    first.write_bytes(b"a" * 100)
    second.write_bytes(b"b" * 100)
    client.handlers["downloadFile"] = lambda req: file_obj(req["file_id"], active=True)
    client.handlers["cancelDownloadFile"] = lambda req: {"@type": "ok"}

    def feed() -> None:  # file 20 receives data for four stall timeouts, then both complete
        for step in range(1, 9):
            loop.call_later(
                0.025 * step,
                client.emit,
                {"@type": "updateFile", "file": file_obj(20, downloaded=10 * step, active=True)},
            )
        loop.call_later(
            0.23, client.emit, {"@type": "updateFile", "file": file_obj(20, str(first), 100, done=True)}
        )
        loop.call_later(
            0.25, client.emit, {"@type": "updateFile", "file": file_obj(21, str(second), 100, done=True)}
        )

    feed()
    paths = await asyncio.gather(api.download_file(20), api.download_file(21))
    assert paths == [first, second]
    assert client.called("cancelDownloadFile") == []


async def test_download_stalls_when_nothing_at_all_arrives() -> None:
    """Two queued downloads and no data for either: both are reported as stalled."""
    api, client = make_api()
    api.stall_timeout = 0.05
    client.handlers["downloadFile"] = lambda req: file_obj(req["file_id"], active=True)
    client.handlers["cancelDownloadFile"] = lambda req: {"@type": "ok"}
    results = await asyncio.gather(api.download_file(30), api.download_file(31), return_exceptions=True)
    assert [getattr(r, "code", None) for r in results] == [504, 504]
    assert sorted(c["file_id"] for c in client.called("cancelDownloadFile")) == [30, 31]


async def test_download_stall_leaves_no_unretrieved_exception() -> None:
    """Cancelling a stalled download makes TDLib report it as stopped; that second outcome
    must not surface as asyncio's "Future exception was never retrieved"."""
    import gc

    api, client = make_api()
    api.stall_timeout = 0.05
    loop = asyncio.get_running_loop()
    client.handlers["downloadFile"] = lambda req: file_obj(40, active=True)

    def cancel(req: dict[str, Any]) -> dict[str, Any]:
        client.emit({"@type": "updateFile", "file": file_obj(40, downloaded=0, active=False)})
        return {"@type": "ok"}

    client.handlers["cancelDownloadFile"] = cancel
    reported: list[dict[str, Any]] = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: reported.append(context))
    try:
        with pytest.raises(TdError) as info:
            await api.download_file(40)
        assert info.value.code == 504
        gc.collect()
        await asyncio.sleep(0)
    finally:
        loop.set_exception_handler(previous)
    assert reported == []


async def test_download_task_cancellation_cancels_tdlib_download() -> None:
    api, client = make_api()
    client.handlers["downloadFile"] = lambda req: file_obj(9, active=True)
    client.handlers["cancelDownloadFile"] = lambda req: {"@type": "ok"}
    task = asyncio.ensure_future(api.download_file(9))
    await asyncio.sleep(0.02)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [c["file_id"] for c in client.called("cancelDownloadFile")] == [9]
    assert client.subscribers("updateFile") == 0
