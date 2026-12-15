"""`TdApi`: usernames and links — the requests sent, the fields read, and what is never sent."""

from __future__ import annotations

import contextlib
import re
from pathlib import Path
from typing import Any

import pytest
from tdlib_fakes import FakeClient

import tgdl
from tgdl.models import ChatKind
from tgdl.tdlib.api import TdApi
from tgdl.tdlib.client import TdError
from tgdl.tdlib.normalize import (
    LINK_CHAT_INVITE,
    LINK_MESSAGE,
    LINK_PUBLIC_CHAT,
    InviteLink,
    LinkType,
    MessageLink,
    link_kind,
    normalize_invite_link,
    normalize_link_type,
    normalize_message_link,
)

CHAT = -1001234567890
MSG = 1_048_576

#: Requests that would change which chats the account is in. tgdl sends none of them, ever.
JOINING = ("joinChat", "joinChatByInviteLink", "leaveChat", "addChatMember", "createChatInviteLink")


def make_api() -> tuple[TdApi, FakeClient]:
    client = FakeClient()
    return TdApi(client), client  # type: ignore[arg-type]


def raw_chat(chat_id: int, title: str, kind: str = "channel", ref: int = 77) -> dict[str, Any]:
    types = {
        "channel": {"@type": "chatTypeSupergroup", "supergroup_id": ref, "is_channel": True},
        "group": {"@type": "chatTypeSupergroup", "supergroup_id": ref, "is_channel": False},
        "private": {"@type": "chatTypePrivate", "user_id": ref},
    }
    return {"@type": "chat", "id": chat_id, "title": title, "type": types[kind]}


def raw_message(number: int, album: int = 0, chat_id: int = CHAT) -> dict[str, Any]:
    return {
        "@type": "message",
        "id": number * MSG,
        "chat_id": chat_id,
        "date": 1_700_000_000,
        "media_album_id": str(album),  # int64: TDLib sends it as a string
        "content": {"@type": "messageText", "text": {"@type": "formattedText", "text": f"m{number}"}},
    }


def usernames(*names: str) -> dict[str, Any]:
    return {"@type": "usernames", "active_usernames": list(names), "disabled_usernames": []}


# ─── normalization ────────────────────────────────────────────


@pytest.mark.parametrize(
    ("tdlib_type", "words"),
    [
        ("internalLinkTypeMessage", LINK_MESSAGE),
        ("internalLinkTypePublicChat", LINK_PUBLIC_CHAT),
        ("internalLinkTypeChatInvite", LINK_CHAT_INVITE),
        ("internalLinkTypeStickerSet", "sticker set"),
        ("internalLinkTypeProxy", "proxy"),
        ("internalLinkTypeBotStart", "bot start"),
        ("internalLinkTypeBotStartInGroup", "bot start in group"),
        ("internalLinkTypeStory", "story"),
        ("", ""),
    ],
)
def test_a_link_kind_is_tdlibs_name_in_words(tdlib_type: str, words: str) -> None:
    assert link_kind(tdlib_type) == words


def test_link_type_keeps_what_the_next_request_takes() -> None:
    message = {"@type": "internalLinkTypeMessage", "url": "tg://resolve?domain=x&post=5"}
    assert normalize_link_type(message) == LinkType(LINK_MESSAGE, "tg://resolve?domain=x&post=5")
    public = {
        "@type": "internalLinkTypePublicChat",
        "chat_username": "somechannel",
        "draft_text": "",
        "open_profile": False,
    }
    assert normalize_link_type(public) == LinkType(LINK_PUBLIC_CHAT, "somechannel")
    invite = {"@type": "internalLinkTypeChatInvite", "invite_link": "tg:join?invite=AbC"}
    assert normalize_link_type(invite) == LinkType(LINK_CHAT_INVITE, "tg:join?invite=AbC")
    # Another kind: only its name is kept, whatever fields it has.
    assert normalize_link_type({"@type": "internalLinkTypeStickerSet", "sticker_set_name": "A"}) == LinkType(
        "sticker set"
    )
    assert normalize_link_type({}) == LinkType("")


def test_message_link_says_what_is_missing() -> None:
    found = normalize_message_link(
        {"@type": "messageLinkInfo", "is_public": True, "chat_id": CHAT, "message": raw_message(5, album=42)}
        | {"for_album": True}
    )
    assert found.chat_id == CHAT and found.for_album is True
    assert found.message is not None
    assert (found.message.id, found.message.chat_id, found.message.album_id) == (5 * MSG, CHAT, 42)
    # ?single, or no album: the link stands for the message alone.
    alone = normalize_message_link({"chat_id": CHAT, "message": raw_message(5, album=42), "for_album": False})
    assert alone.for_album is False and alone.message is not None and alone.message.album_id == 42
    # The chat is there but the message is gone (TDLib sends no message, or an empty one).
    for gone in ({"chat_id": CHAT}, {"chat_id": CHAT, "message": None}, {"chat_id": CHAT, "message": {}}):
        assert normalize_message_link(gone) == MessageLink(CHAT, None, False)
    assert normalize_message_link({"chat_id": CHAT, "message": raw_message(5, chat_id=0)}).message is None
    # A chat this account cannot open.
    assert normalize_message_link({"@type": "messageLinkInfo", "chat_id": 0}) == MessageLink(0)


def test_invite_link_info() -> None:
    raw = {"@type": "chatInviteLinkInfo", "chat_id": 0, "accessible_for": 0, "title": "Private club"}
    assert normalize_invite_link(raw) == InviteLink(0, "Private club", 0)
    member = normalize_invite_link({"chat_id": CHAT, "title": "Private club", "accessible_for": 300})
    assert member == InviteLink(CHAT, "Private club", 300)


# ─── requests ─────────────────────────────────────────────────


async def test_search_public_chat_sends_the_bare_username() -> None:
    api, client = make_api()
    client.handlers["searchPublicChat"] = lambda req: raw_chat(CHAT, "Some channel")
    chat = await api.search_public_chat(" @SomeChannel ")
    assert client.called("searchPublicChat") == [{"@type": "searchPublicChat", "username": "SomeChannel"}]
    assert (chat.id, chat.title, chat.kind) == (CHAT, "Some channel", ChatKind.CHANNEL)
    assert chat.usernames == ("somechannel",)  # it was found by that name
    assert api.chat_titles[CHAT] == "Some channel"

    client.handlers["searchPublicChat"] = lambda req: TdError(400, "USERNAME_NOT_OCCUPIED")
    with pytest.raises(TdError, match="USERNAME_NOT_OCCUPIED"):
        await api.search_public_chat("nobody_here")


async def test_link_type_message_link_and_invite_requests() -> None:
    api, client = make_api()
    client.handlers["getInternalLinkType"] = lambda req: {
        "@type": "internalLinkTypeMessage",
        "url": "tg://privatepost?channel=1234567890&post=5",
    }
    client.handlers["getMessageLinkInfo"] = lambda req: {
        "@type": "messageLinkInfo",
        "is_public": False,
        "chat_id": CHAT,
        "message": raw_message(5, album=9),
        "for_album": True,
    }
    client.handlers["checkChatInviteLink"] = lambda req: {
        "@type": "chatInviteLinkInfo",
        "chat_id": CHAT,
        "accessible_for": 0,
        "title": "Private club",
    }
    kind = await api.link_type("https://t.me/c/1234567890/5")
    assert kind == LinkType(LINK_MESSAGE, "tg://privatepost?channel=1234567890&post=5")
    info = await api.message_link_info(kind.value)
    assert info.chat_id == CHAT and info.for_album and info.message is not None and info.message.id == 5 * MSG
    invite = await api.check_invite_link("tg:join?invite=AbC")
    assert invite == InviteLink(CHAT, "Private club", 0)
    assert client.calls == [
        {"@type": "getInternalLinkType", "link": "https://t.me/c/1234567890/5"},
        {"@type": "getMessageLinkInfo", "url": "tg://privatepost?channel=1234567890&post=5"},
        {"@type": "checkChatInviteLink", "invite_link": "tg:join?invite=AbC"},
    ]


async def test_errors_of_the_link_requests_are_tdlibs() -> None:
    api, client = make_api()
    client.handlers["getInternalLinkType"] = lambda req: TdError(404, "Not Found")
    client.handlers["checkChatInviteLink"] = lambda req: TdError(400, "INVITE_HASH_EXPIRED")
    with pytest.raises(TdError) as not_a_link:
        await api.link_type("https://example.com/x")
    assert not_a_link.value.code == 404
    with pytest.raises(TdError, match="INVITE_HASH_EXPIRED"):
        await api.check_invite_link("https://t.me/+gone")


# ─── usernames cost no request ────────────────────────────────


async def test_usernames_come_from_the_updates_tdlib_sends_anyway() -> None:
    api, client = make_api()
    chats = {
        -1001: raw_chat(-1001, "Public channel", "channel", ref=11),
        -1002: raw_chat(-1002, "Private channel", "channel", ref=12),
        -1003: raw_chat(-1003, "Public group", "group", ref=13),
        42: raw_chat(42, "Some bot", "private", ref=42),
        43: raw_chat(43, "Someone", "private", ref=43),
    }
    client.handlers["getChat"] = lambda req: chats[req["chat_id"]]
    client.handlers["getSupergroup"] = lambda req: {
        "@type": "supergroup",
        "id": 13,
        "is_forum": False,
        "usernames": usernames("PublicGroup"),
    }
    # TDLib sends the supergroup / the user before any chat that refers to it.
    client.emit(
        {
            "@type": "updateSupergroup",
            "supergroup": {
                "@type": "supergroup",
                "id": 11,
                "usernames": usernames("PublicChannel", "second_name"),
            },
        }
    )
    client.emit({"@type": "updateSupergroup", "supergroup": {"@type": "supergroup", "id": 12}})
    client.emit(
        {"@type": "updateUser", "user": {"@type": "user", "id": 42, "usernames": usernames("SomeBot")}}
    )
    client.emit({"@type": "updateUser", "user": {"@type": "user", "id": 43, "usernames": None}})

    found = {chat_id: await api.get_chat(chat_id) for chat_id in chats}
    assert (
        found[-1001].usernames == ("publicchannel", "second_name")
        and found[-1001].username == "publicchannel"
    )
    assert found[-1002].usernames == () and found[-1002].username == ""
    assert found[-1003].usernames == ("publicgroup",)  # a group: its supergroup is asked for the forum flag
    assert found[42].usernames == ("somebot",) and found[43].usernames == ()
    # Not one request more than before: a getChat per chat, a getSupergroup for the group only.
    assert len(client.called("getChat")) == 5 and len(client.called("getSupergroup")) == 1

    # A username that changes later is followed.
    client.emit(
        {
            "@type": "updateSupergroup",
            "supergroup": {"@type": "supergroup", "id": 11, "usernames": usernames("renamed")},
        }
    )
    assert (await api.get_chat(-1001)).usernames == ("renamed",)


async def test_a_channel_without_known_usernames_is_asked_once() -> None:
    """A channel whose supergroup was never announced (an update missed) is asked for it,
    once: TDLib answers `getSupergroup` from its own cache. Without an answer it has no
    username, as before."""
    api, client = make_api()
    client.handlers["getChat"] = lambda req: raw_chat(-1001, "Channel")
    chat = await api.get_chat(-1001)
    assert chat.usernames == () and len(client.called("getSupergroup")) == 1
    client.handlers["getSupergroup"] = lambda req: {
        "@type": "supergroup",
        "id": 77,
        "usernames": usernames("Late"),
    }
    assert (await api.get_chat(-1001)).usernames == ("late",)
    assert (await api.get_chat(-1001)).usernames == ("late",)
    assert len(client.called("getSupergroup")) == 2  # the answer is remembered


# ─── never joins ──────────────────────────────────────────────


async def test_no_request_of_the_wrapper_joins_or_leaves_a_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every public method of `TdApi` is called against a client that answers anything; the
    requests sent are then looked at. A method added later is called too (it must take
    arguments this test can make up, or be listed here), so a join cannot slip in."""
    import inspect

    from tgdl.tdlib import api as api_module

    async def no_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(api_module, "_sleep", no_sleep)
    api, client = make_api()

    async def anything(request: dict[str, Any], timeout: float | None = 60) -> dict[str, Any]:
        client.calls.append(request)
        kind = request["@type"]
        if kind in ("loadChats", "downloadFile", "readFileRemotePart"):
            raise TdError(404, "Not Found")
        if kind == "getInternalLinkType":
            return {"@type": "internalLinkTypeChatInvite", "invite_link": "tg:join?invite=AbC"}
        if kind == "checkChatInviteLink":
            return {"@type": "chatInviteLinkInfo", "chat_id": 0, "title": "Private club"}
        if kind in ("getChat", "searchPublicChat"):
            return raw_chat(CHAT, "Channel")
        return {"@type": "ok"}

    client.invoke = anything  # type: ignore[method-assign]
    samples: dict[str, Any] = {
        "chat_id": CHAT,
        "message_id": 5 * MSG,
        "file_id": 7,
        "username": "somechannel",
        "link": "https://t.me/+AbC",
        "url": "https://t.me/c/1234567890/5",
        "invite_link": "https://t.me/+AbC",
        "query": "#tag",
        "tags": ["tag"],
        "offset": 0,
    }
    called = []
    for name, method in inspect.getmembers(api, inspect.iscoroutinefunction):
        if name.startswith("_"):
            continue
        required = [
            p.name
            for p in inspect.signature(method).parameters.values()
            if p.default is inspect.Parameter.empty and p.kind is not inspect.Parameter.VAR_KEYWORD
        ]
        assert set(required) <= samples.keys(), f"teach this test the arguments of TdApi.{name}: {required}"
        with contextlib.suppress(TdError):
            await method(**{key: samples[key] for key in required})
        called.append(name)
    assert {"search_public_chat", "link_type", "message_link_info", "check_invite_link"} <= set(called)
    sent = [request["@type"] for request in client.calls]
    assert "checkChatInviteLink" in sent and "getInternalLinkType" in sent  # the links were looked at
    assert [kind for kind in sent if kind in JOINING or "join" in kind.lower()] == []
    from tgdl.tdlib.client import REQUESTS

    assert set(sent) <= REQUESTS  # what TdClient lets through: a request it refused would be lost


#: Requests that change the account: they join or leave a chat, send from it, or mark
#: something as read or opened. Not one of them may ever reach TDLib.
CHANGING = (
    *JOINING,
    *("addChatMembers", "setChatMemberStatus", "banChatMember", "processChatJoinRequest"),
    *("sendMessage", "sendMessageAlbum", "forwardMessages", "sendChatAction", "deleteChat"),
    *("openChat", "viewMessages", "readAllChatMentions", "addRecentlyFoundChat"),
)


async def test_the_client_never_sends_a_request_that_changes_the_account(tmp_path: Path) -> None:
    """The guard is the client itself, whatever builds the request: a method added to
    `TdApi`, a raw `_call` or `invoke` anywhere in the program, a name made at run time."""
    from tdlib_fakes import FakeTdJson, ScriptedAuth

    from tgdl.tdlib.client import REQUESTS, TdClient

    fake = FakeTdJson(authorized=True)
    for name in CHANGING:
        fake.responders[name] = lambda cid, req: {"@type": "ok"}
    async with TdClient(1, "hash", tmp_path / "db", tmp_path / "files", binding=fake) as client:
        await client.start(ScriptedAuth())
        api = TdApi(client)
        for name in (*CHANGING, "".join(("join", "Chat"))):
            for send in (client.invoke, api._call):
                with pytest.raises(TdError, match="tgdl does not send"):
                    await send({"@type": name, "chat_id": CHAT})
    sent = {request["@type"] for _, request in fake.sent}
    assert sent and sent <= REQUESTS
    assert not REQUESTS & set(CHANGING)


def test_the_program_does_not_contain_a_joining_request() -> None:
    """Belt and braces: the names of the requests appear nowhere in the package."""
    pattern = re.compile("|".join(JOINING))
    package = Path(tgdl.__file__).parent
    hits = [
        f"{path.relative_to(package)}:{number}"
        for path in sorted(package.rglob("*.py"))
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]
    assert hits == []
