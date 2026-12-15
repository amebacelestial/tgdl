"""App: chat resolution, Ctrl+C routing, downloads, history cache + hashtag index, CLI errors."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest
from rich.console import Console
from ui_fakes import (
    FakeApi,
    FakeApp,
    FakeClient,
    FakeManager,
    chats,
    console_text,
    install_fake_tags,
    make_settings,
)

from factories import text, video
from tgdl import cli
from tgdl.app import (
    EXIT_USAGE,
    TAG_SEARCH_ALL,
    TAG_SEARCH_OFF,
    AmbiguousChatError,
    App,
    ChatNotFoundError,
    HistoryMode,
    Interrupts,
    match_chats,
    parse_chat_id,
    pick_chat,
)
from tgdl.models import Chat, Context, Entry, EntryStatus, Message

CHATS = chats("Jazz Podcast", "Jazz Classics", "Travel Notes", "jazz")


# ─── chat resolution ──────────────────────────────────────────


def test_parse_chat_id() -> None:
    assert parse_chat_id("-1001234") == -1001234
    assert parse_chat_id(" 42 ") == 42
    assert parse_chat_id("+7") == 7
    assert parse_chat_id("Jazz") is None
    assert parse_chat_id("-") is None


def test_match_by_id_and_title() -> None:
    assert match_chats(str(CHATS[2].id), CHATS) == [CHATS[2]]
    assert match_chats("travel", CHATS) == [CHATS[2]]
    assert match_chats("CLASSICS", CHATS) == [CHATS[1]]
    # several titles contain "jazz" but exactly one is equal to it (ignoring case)
    assert match_chats("JAZZ", CHATS) == [CHATS[3]]
    assert len(match_chats("jaz", CHATS)) == 3
    assert match_chats("-1", CHATS) == []


def test_pick_chat_errors() -> None:
    with pytest.raises(ChatNotFoundError):
        pick_chat("opera", CHATS)
    with pytest.raises(AmbiguousChatError) as info:
        pick_chat("jaz", CHATS)
    assert info.value.exit_code == EXIT_USAGE
    assert len(info.value.matches) == 3


async def test_resolve_chat_uses_one_client(tmp_path: Path) -> None:
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS))
    assert (await app.resolve_chat("travel")).title == "Travel Notes"
    assert (await app.resolve_chat(str(CHATS[0].id))).title == "Jazz Podcast"
    with pytest.raises(AmbiguousChatError):
        await app.resolve_chat("jaz")
    with pytest.raises(ChatNotFoundError):
        await app.resolve_chat("-999")  # not in the list, and get_chat fails
    assert len(app.clients) == 1 and app.clients[0].starts == 1
    assert app.fake_api.list_calls == 1  # chat list cached for the session
    await app.close()
    assert app.clients[0].closed


async def test_resolve_chat_prefers_local_cache(tmp_path: Path) -> None:
    from tgdl.models import ChannelInfo
    from tgdl.store.cache import MessageCache
    from tgdl.store.layout import meta_dir

    settings = make_settings(tmp_path)
    cache = MessageCache(meta_dir(settings.export_dir / "-1005"))
    cache.save(ChannelInfo(chat_id=-1005, title="Offline Channel"), [])
    app = FakeApp(settings, FakeApi(CHATS))
    chat = await app.resolve_chat("offline", prefer_local=True)
    assert chat == Chat(id=-1005, title="Offline Channel", kind=chat.kind)
    assert app.clients == []  # no login needed


async def test_run_reports_ambiguous_chat(tmp_path: Path) -> None:
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS))

    async def main(a: App) -> int:
        await a.resolve_chat("jaz")
        return 0

    assert await app.run(main) == EXIT_USAGE
    out = console_text(app.console)
    assert "3 chats match 'jaz'" in out
    assert "Jazz Podcast" in out and "Jazz Classics" in out
    assert app.clients[0].closed  # closed on exit


def test_cli_ambiguous_chat_exit_code(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """End to end through `tgdl download` with a fake TDLib layer: ambiguous → exit 2."""
    console = Console(file=io.StringIO(), width=140, force_terminal=False, color_system=None, record=True)
    import tgdl.log

    monkeypatch.setattr(tgdl.log, "console", console)
    monkeypatch.setenv("TGDL_API_ID", "1")
    monkeypatch.setenv("TGDL_API_HASH", "0123456789abcdef0123456789abcdef")
    api = FakeApi(CHATS)
    monkeypatch.setattr(App, "_new_client", lambda self, settings: FakeClient())
    monkeypatch.setattr(App, "_new_api", lambda self, client: api)
    code = cli.main(["--root", str(tmp_path), "download", "jaz", "--yes"])
    out = console.export_text()
    assert code == 2, out
    assert "Jazz Classics" in out and "Travel Notes" not in out


def test_friendly_tdlib_errors() -> None:
    from tgdl.app import friendly_error
    from tgdl.config import ConfigError
    from tgdl.tdlib.client import TdError

    assert "run `tgdl login`" in (friendly_error(TdError(401, "Unauthorized")) or "")
    assert "rate-limiting" in (friendly_error(TdError(429, "Too Many Requests: retry after 30")) or "")
    assert (friendly_error(ConfigError("bad json")) or "").startswith("Configuration problem")
    assert friendly_error(RuntimeError("bug")) is None


async def test_missing_tdjson_message(tmp_path: Path) -> None:
    class NoLibClient(FakeClient):
        async def start(self, auth: object) -> None:
            raise ImportError("No module named 'tdjson'")

    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS))
    app._new_client = lambda settings: NoLibClient()  # type: ignore[method-assign]
    assert await app.run(lambda a: a.chats()) == 1
    assert "uv sync" in console_text(app.console)


# ─── Ctrl+C routing ───────────────────────────────────────────


async def test_interrupts_cancel_task_and_consume() -> None:
    interrupts = Interrupts()

    async def body() -> str:
        interrupts.install()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            assert interrupts.consume()
            return "back to menu"
        finally:
            interrupts.uninstall()
        return "not interrupted"

    task = asyncio.create_task(body())
    await asyncio.sleep(0)
    interrupts.dispatch()
    assert await task == "back to menu"


async def test_interrupt_handler_has_priority() -> None:
    interrupts = Interrupts()
    calls: list[str] = []
    interrupts._task = asyncio.current_task()
    with interrupts.handler(lambda: calls.append("handled") or True):
        interrupts.dispatch()
    assert calls == ["handled"]
    assert not interrupts.consume()  # the task was not cancelled


# ─── downloads ────────────────────────────────────────────────


def _entries(tmp_path: Path, n: int = 3) -> list[Entry]:
    return [
        Entry(
            msg=video(f"v{i}", file_name=f"v{i}.mp4", size=100 + i),
            ctx=Context(),
            path=tmp_path / f"v{i}.mp4",
        )
        for i in range(n)
    ]


async def test_download_updates_statuses(tmp_path: Path) -> None:
    entries = _entries(tmp_path)
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS), FakeManager(fail={entries[1].msg.id}))
    outcome = await app.download(-1001, entries)
    assert [e.status for e in entries] == [EntryStatus.DONE, EntryStatus.FAILED, EntryStatus.DONE]
    assert outcome.failed == {entries[1].msg.id: "boom"}
    assert outcome.failed_entries(entries) == [entries[1]]
    assert not outcome.cancelled
    assert entries[0].path.stat().st_size == entries[0].size
    assert "2/3 downloaded" in console_text(app.console)


async def test_download_ctrl_c_cancels_gracefully(tmp_path: Path) -> None:
    entries = _entries(tmp_path, 4)
    manager = FakeManager(block=True)
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS), manager)

    async def main(a: App) -> object:
        task = asyncio.create_task(a.download(-1001, entries))
        while not manager.runs:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        a.interrupts.dispatch()  # first Ctrl+C → manager.cancel()
        return await task

    app.interrupts.install()
    try:
        outcome = await main(app)
    finally:
        app.interrupts.uninstall()
    assert manager.cancelled
    assert outcome.cancelled  # type: ignore[attr-defined]
    assert [e.status for e in entries] == [EntryStatus.DONE, *[EntryStatus.PENDING] * 3]
    assert not outcome.failed  # type: ignore[attr-defined]
    assert "(cancelled)" in console_text(app.console)


async def test_download_second_ctrl_c_stops_immediately(tmp_path: Path) -> None:
    entries = _entries(tmp_path, 4)

    class Stubborn(FakeManager):
        def cancel(self) -> None:  # ignores cancel(): only a hard stop ends it
            self.cancelled = True

    manager = Stubborn(block=True)
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS), manager)
    app.interrupts.install()
    try:
        task = asyncio.create_task(app.download(-1001, entries))
        app.interrupts._task = task  # the "main task" of this test
        while not manager.runs:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        app.interrupts.dispatch()
        app.interrupts.dispatch()
        outcome = await task
    finally:
        app.interrupts.uninstall()
    assert outcome.cancelled
    assert entries[0].status is EntryStatus.DONE
    assert len(outcome.done) == 1


# ─── history cache + hashtag index ────────────────────────────


async def test_history_is_incremental_and_tag_index_merged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_fake_tags(monkeypatch)
    chat = CHATS[0]
    m1 = text("Index #intro #setup")
    m2 = video("Episode #intro", size=10)
    api = FakeApi(CHATS, {chat.id: [m1, m2]}, tag_results={"intro": (m2.id,), "setup": (), "extra": (5,)})
    app = FakeApp(make_settings(tmp_path), api)
    app.tag_search = TAG_SEARCH_ALL  # the full cross-check mode

    data = await app.load_channel(chat)
    assert api.fetch_calls == [(chat.id, None)]
    assert sorted(api.tag_calls[0]) == ["intro", "setup"]
    assert dict(data.info.tag_index) == {"intro": (m2.id,), "setup": ()}

    m3 = video("New one #extra #intro", size=10)
    api.histories[chat.id].append(m3)
    data = await app.load_channel(chat)
    assert api.fetch_calls[-1] == (chat.id, m2.id)  # only newer messages
    assert sorted(api.tag_calls[-1]) == ["extra", "intro"]  # only tags seen in new messages
    assert len(data.messages) == 3 and data.new_messages == 1
    assert set(data.info.tag_index) == {"intro", "setup", "extra"}

    cached = await app.load_channel(chat, HistoryMode.CACHE)  # offline, index from the cache
    assert cached.from_cache and dict(cached.info.tag_index) == dict(data.info.tag_index)
    assert len(api.fetch_calls) == 2

    await app.load_channel(chat, HistoryMode.FULL)
    assert api.fetch_calls[-1] == (chat.id, None)
    assert sorted(api.tag_calls[-1]) == ["extra", "intro", "setup"]  # full refresh re-queries all

    app.tag_search = TAG_SEARCH_OFF
    calls = len(api.tag_calls)
    data = await app.load_channel(chat)
    assert len(api.tag_calls) == calls  # no server queries
    assert set(data.info.tag_index) == {"intro", "setup", "extra"}  # cached index kept


def _toc_channel(missing: tuple[str, ...] = ()) -> list[Message]:
    """A channel with a hashtag table of contents; tags in `missing` have no file."""
    tags = [f"F{n:03d}" for n in range(1, 7)]
    toc = text("Sumário:\n= 01 Introdução\n" + " ".join(f"#{t}" for t in tags))
    return [toc, *(video(f"Episódio #{t}", size=10) for t in tags if t not in missing)]


async def test_auto_mode_searches_only_toc_tags_without_files(tmp_path: Path) -> None:
    chat = CHATS[0]
    history = _toc_channel(missing=("F006",))
    api = FakeApi(CHATS, {chat.id: history}, tag_results={"f006": ()})
    app = FakeApp(make_settings(tmp_path), api)  # default mode: auto

    data = await app.load_channel(chat)
    assert api.tag_calls == [["f006"]]  # 6 tags in the channel, only the unexplained one is searched
    assert dict(data.info.tag_index) == {"f006": ()}
    assert "1 tag checked with Telegram" in console_text(app.console)

    await app.load_channel(chat)  # nothing new: the earlier answer is reused
    assert len(api.tag_calls) == 1

    late = video("Episódio atrasado #F006", size=10)  # the missing file shows up
    api.histories[chat.id].append(late)
    data = await app.load_channel(chat)
    assert len(api.tag_calls) == 1  # explained by the new message itself: no search
    assert "f006" not in data.info.tag_index  # the stale empty answer is dropped


async def test_auto_mode_makes_no_search_when_every_tag_has_files(tmp_path: Path) -> None:
    chat = CHATS[0]
    api = FakeApi(CHATS, {chat.id: _toc_channel()})
    app = FakeApp(make_settings(tmp_path), api)

    data = await app.load_channel(chat)
    assert api.tag_calls == []
    assert dict(data.info.tag_index) == {}


async def test_tag_index_failure_falls_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_fake_tags(monkeypatch)
    chat = CHATS[0]

    class Failing(FakeApi):
        async def build_tag_index(self, *args: object, **kwargs: object) -> dict[str, tuple[int, ...]]:
            from tgdl.tdlib.client import TdError

            raise TdError(400, "SEARCH_QUERY_EMPTY")

    app = FakeApp(make_settings(tmp_path), Failing(CHATS, {chat.id: [text("#a"), video("x #a", size=1)]}))
    app.tag_search = TAG_SEARCH_ALL
    data = await app.load_channel(chat)
    assert dict(data.info.tag_index) == {}
    assert "hashtag search failed" in console_text(app.console)


async def test_no_hashtags_skips_tag_step(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_fake_tags(monkeypatch)
    chat = CHATS[0]
    api = FakeApi(CHATS, {chat.id: [text("no tags here"), video("plain", size=1)]})
    app = FakeApp(make_settings(tmp_path), api)
    await app.load_channel(chat)
    assert api.tag_calls == []


async def test_account_name(tmp_path: Path) -> None:
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS))
    assert await app.account_name() == "Test User (@tester)"
