"""Usernames of channels reach `tgdl chats`, the chat list of the App and the history cache:
the updates TDLib sends right after the login are heard, and a channel whose usernames were
never announced is asked for them once (`getSupergroup`, answered from TDLib's own cache).

The App runs over a real `TdClient` with the fake TDLib binding: nothing connects."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

from rich.console import Console
from tdlib_fakes import FakeTdJson, ScriptedAuth, auth_state

from tgdl.app import App
from tgdl.config import Settings
from tgdl.tdlib.client import TdClient


def usernames(*names: str) -> dict[str, Any]:
    return {"@type": "usernames", "active_usernames": list(names), "disabled_usernames": []}


def channel(chat_id: int, title: str, supergroup_id: int) -> dict[str, Any]:
    kind = {"@type": "chatTypeSupergroup", "supergroup_id": supergroup_id, "is_channel": True}
    return {"@type": "chat", "id": chat_id, "title": title, "type": kind}


def fake_tdlib() -> FakeTdJson:
    """An authorized session with two channels. Right after `setTdlibParameters` — before the
    session is ready — TDLib announces the supergroup of the first one, as it does on login;
    the second one is never announced."""
    fake = FakeTdJson(authorized=True)
    chats = {-1001: channel(-1001, "Announced", 11), -1002: channel(-1002, "Never announced", 12)}

    def parameters(cid: int, req: dict[str, Any]) -> list[dict[str, Any]]:
        announced = {"@type": "supergroup", "id": 11, "usernames": usernames("AnnouncedChannel")}
        return [
            {"@type": "updateSupergroup", "supergroup": announced},
            auth_state("authorizationStateReady"),
            {"@type": "ok", "@extra": req["@extra"]},
        ]

    fake.responders["setTdlibParameters"] = parameters
    fake.responders["loadChats"] = lambda cid, req: {"@type": "error", "code": 404, "message": "Not Found"}
    fake.responders["getChats"] = lambda cid, req: {"@type": "chats", "chat_ids": list(chats)}
    fake.responders["getChat"] = lambda cid, req: chats[req["chat_id"]]
    fake.responders["getSupergroup"] = lambda cid, req: {
        "@type": "supergroup",
        "id": req["supergroup_id"],
        "is_forum": False,
        "usernames": usernames("QuietChannel") if req["supergroup_id"] == 12 else None,
    }
    return fake


class TdlibApp(App):
    """A real App whose TDLib client talks to the fake binding."""

    def __init__(self, root: Path, fake: FakeTdJson) -> None:
        settings = Settings(
            api_id=12345,
            api_hash="0123456789abcdef0123456789abcdef",
            root=root,
            data_dir=root / "data",
            export_dir=root / "export",
        )
        console = Console(file=io.StringIO(), force_terminal=False, color_system=None)
        super().__init__(settings, console=console, auth=ScriptedAuth())
        self.fake = fake

    def _new_client(self, settings: Settings) -> TdClient:
        return TdClient(1, "hash", settings.tdlib_db_dir, settings.tdlib_files_dir, binding=self.fake)


async def test_usernames_announced_during_the_login_are_heard(tmp_path: Path) -> None:
    fake = fake_tdlib()
    app = TdlibApp(tmp_path, fake)
    try:
        found = {chat.id: chat for chat in await app.chats()}
    finally:
        await app.close()
    assert found[-1001].usernames == ("announcedchannel",)
    # Announced: no request was needed for it.
    assert [req["supergroup_id"] for req in fake.requests("getSupergroup")] == [12]


async def test_a_channel_never_announced_is_asked_once(tmp_path: Path) -> None:
    fake = fake_tdlib()
    app = TdlibApp(tmp_path, fake)
    try:
        found = {chat.id: chat for chat in await app.chats()}
        api = await app.api()
        again = await api.get_chat(-1002)
    finally:
        await app.close()
    assert found[-1002].usernames == ("quietchannel",) and again.usernames == ("quietchannel",)
    assert [req["supergroup_id"] for req in fake.requests("getSupergroup")] == [12]  # once, then known
