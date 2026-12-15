"""Hooks fired by the flows: every way a download starts fires the ``file`` events of the files
it got and one ``channel`` event; a sync round fires one ``sync`` event; nothing fires for a
download that did not start. The hooks are run by `FakeSpawn` except where a real process is
the point (then the only child is the current interpreter running a one-line script)."""

from __future__ import annotations

import asyncio
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from sync_helpers import CHATS, A, B, C, clip, download, make_app, post
from ui_fakes import (
    FakeApi,
    FakeApp,
    FakeClient,
    FakeManager,
    ScriptedPrompts,
    console_text,
    install_fake_pipeline,
    make_settings,
    tree_pick,
)

from hook_fakes import FakeSpawn, install_hooks
from tgdl import cli
from tgdl.app import EXIT_INTERRUPTED, App, HistoryMode
from tgdl.app.hooks import finish_hooks
from tgdl.hooks.process import ProcessResult
from tgdl.indexer.filters import MediaFilter
from tgdl.ui.flows import ChannelFlow, batch_flow, sync_flow
from tgdl.ui.flows.download import DownloadOptions, download_sources
from tgdl.ui.flows.sync_cli import SyncOptions, sync_once
from tgdl.ui.prompts import BACK, PromptCancelled

ALL = MediaFilter.all()


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    return make_app(monkeypatch, tmp_path)


@pytest.fixture
def spawn(app: FakeApp) -> FakeSpawn:
    fake = FakeSpawn()
    install_hooks(app, fake)
    return fake


async def settle(app: App) -> None:
    """Wait for every queued hook (what the end of a session does)."""
    assert app.hook_runner is not None
    await app.hook_runner.drain()


async def download_a(app: App) -> int:
    """The main of a session: `tgdl download "Channel A" --yes`."""
    await download(app, A)
    return 0


def file_names(spawn: FakeSpawn) -> list[str]:
    return [d["file"]["name"] for d in spawn.of("file")]


# ─── the channel page, the tree, a batch, `tgdl download` ─────


async def test_channel_page_fires_a_file_event_per_file_then_one_channel_event(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp, spawn: FakeSpawn
) -> None:
    script = ScriptedPrompts(monkeypatch, [("select", "all"), ("confirm", True), ("select", BACK)])
    await ChannelFlow(app, A, media_filter=ALL).run()
    await settle(app)
    assert not script.answers
    assert spawn.events() == ["file", "file", "file", "channel"]
    assert sorted(file_names(spawn)) == ["A-one.mp4", "A-slides.pdf", "A-two.mp4"]
    for document in spawn.of("file"):
        assert document["trigger"] == "download" and document["chat"]["title"] == "Channel A"
        assert Path(document["file"]["path"]).is_file()  # complete at its final place
    (channel,) = spawn.of("channel")
    assert channel["downloaded"] == {"count": 3, "bytes": 250}
    assert channel["failed"]["count"] == 0 and channel["cancelled"] is False
    assert sorted(r["relative_path"] for r in spawn.lists[0]) == [
        "Intro/A-one.mp4",
        "Intro/A-two.mp4",
        "Slides/A-slides.pdf",
    ]
    assert spawn.most == 1


async def test_a_retried_download_is_one_run_and_each_file_fires_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    from sync_helpers import history

    api = FakeApi(CHATS, {c.id: history(c.title[-1]) for c in CHATS})
    failing = api.histories[A.id][1].id
    app = FakeApp(make_settings(tmp_path), api, FakeManager(fail={failing}))
    spawn = FakeSpawn()
    install_hooks(app, spawn)
    ScriptedPrompts(
        monkeypatch,
        [("select", "all"), ("confirm", True), ("confirm", True), ("confirm", False), ("select", BACK)],
    )
    await ChannelFlow(app, A, media_filter=ALL).run()
    await settle(app)
    assert spawn.events() == ["file", "file", "channel"]  # the failed file fires no file event
    (channel,) = spawn.of("channel")
    assert channel["downloaded"]["count"] == 2 and channel["failed"]["count"] == 1
    failed = [r for r in spawn.lists[0] if r["status"] == "failed"]
    assert [(r["message_id"], r["error"]) for r in failed] == [(failing, "boom")]


async def test_ctrl_c_at_the_retry_question_still_fires_the_channel_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The run downloaded two files and one failed; Ctrl+C at "Retry 1 failed download?"
    goes back to the menu, and the run has ended all the same."""
    install_fake_pipeline(monkeypatch)
    from sync_helpers import history

    api = FakeApi(CHATS, {c.id: history(c.title[-1]) for c in CHATS})
    failing = api.histories[A.id][1].id
    app = FakeApp(make_settings(tmp_path), api, FakeManager(fail={failing}))
    spawn = FakeSpawn()
    install_hooks(app, spawn)
    ScriptedPrompts(monkeypatch, [("select", "all"), ("confirm", True), ("confirm", PromptCancelled())])
    with pytest.raises(PromptCancelled):
        await ChannelFlow(app, A, media_filter=ALL).run()
    await settle(app)
    assert spawn.events() == ["file", "file", "channel"]
    (channel,) = spawn.of("channel")
    assert channel["downloaded"]["count"] == 2 and channel["failed"]["count"] == 1
    assert app.channel_hooks == {}


async def test_ctrl_c_at_the_retry_question_of_verify_still_fires_the_channel_event(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp, spawn: FakeSpawn
) -> None:
    await download(app, A)
    await settle(app)
    spawn.clear()
    victim = app.settings.export_dir / str(A.id) / "Intro" / "A-one.mp4"
    victim.write_bytes(b"short")
    app.fake_manager.fail = {app.fake_api.histories[A.id][1].id}
    ScriptedPrompts(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "verify"),
            ("confirm", True),  # delete and download again
            ("confirm", PromptCancelled()),  # Ctrl+C at "Retry 1 failed download?"
        ],
    )
    with pytest.raises(PromptCancelled):
        await ChannelFlow(app, A, media_filter=ALL).run()
    await settle(app)
    (channel,) = spawn.of("channel")
    assert channel["trigger"] == "verify" and channel["failed"]["count"] == 1
    assert app.channel_hooks == {}


async def test_choosing_in_the_tree(monkeypatch: pytest.MonkeyPatch, app: FakeApp, spawn: FakeSpawn) -> None:
    ScriptedPrompts(
        monkeypatch,
        [("select", "pick"), ("tree", tree_pick("A-two.mp4")), ("confirm", True), ("select", BACK)],
    )
    await ChannelFlow(app, A, media_filter=ALL).run()
    await settle(app)
    assert spawn.events() == ["file", "channel"] and file_names(spawn) == ["A-two.mp4"]


async def test_a_declined_download_fires_nothing(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp, spawn: FakeSpawn
) -> None:
    ScriptedPrompts(monkeypatch, [("select", "all"), ("confirm", False), ("select", BACK)])
    await ChannelFlow(app, A, media_filter=ALL).run()
    await settle(app)
    assert spawn.requests == [] and app.channel_hooks == {}


async def test_nothing_to_download_fires_nothing(app: FakeApp, spawn: FakeSpawn) -> None:
    await download(app, A)
    await settle(app)
    spawn.clear()
    await download(app, A)  # everything is there already
    await settle(app)
    assert spawn.requests == []


async def test_a_batch_fires_per_channel(app: FakeApp, spawn: FakeSpawn) -> None:
    await batch_flow(app, CHATS, auto=True, media_filter=ALL)
    await settle(app)
    channels = spawn.of("channel")
    assert [c["chat"]["title"] for c in channels] == ["Channel A", "Channel B", "Channel C"]
    assert spawn.events() == (["file"] * 3 + ["channel"]) * 3  # each channel's files, then its event


async def test_several_sources_of_tgdl_download(app: FakeApp, spawn: FakeSpawn) -> None:
    options = DownloadOptions(media_filter=ALL, yes=True)
    assert await download_sources(app, ["Channel A", "Channel C"], options) == 0
    await settle(app)
    assert [c["chat"]["id"] for c in spawn.of("channel")] == [A.id, C.id]
    assert len(spawn.of("file")) == 6


async def test_a_slow_hook_never_delays_the_downloads(app: FakeApp) -> None:
    gate = asyncio.Event()
    spawn = FakeSpawn(gate=gate)
    install_hooks(app, spawn)
    results = await asyncio.wait_for(batch_flow(app, CHATS, auto=True, media_filter=ALL), 10)
    assert [r for _, r in results] == ["3 downloaded"] * 3  # every download is done...
    assert len(spawn.requests) == 1  # ...while the first hook is still running
    assert app.hook_runner is not None and app.hook_runner.pending == 12
    gate.set()
    await settle(app)
    assert len(spawn.requests) == 12 and spawn.most == 1


async def test_hooks_off_for_the_run(app: FakeApp, spawn: FakeSpawn) -> None:
    app.hooks_enabled = False  # --no-hooks
    await download(app, A)
    await finish_hooks(app)
    assert spawn.requests == [] and app.channel_hooks == {}


async def test_verify_redownloads_fire_with_their_own_trigger(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp, spawn: FakeSpawn
) -> None:
    await download(app, A)
    await settle(app)
    spawn.clear()
    victim = app.settings.export_dir / str(A.id) / "Intro" / "A-one.mp4"
    victim.write_bytes(b"short")
    ScriptedPrompts(
        monkeypatch,
        [("select", HistoryMode.CACHE), ("select", "verify"), ("confirm", True), ("select", BACK)],
    )
    await ChannelFlow(app, A, media_filter=ALL).run()
    await settle(app)
    assert spawn.events() == ["file", "channel"]
    assert {d["trigger"] for d in spawn.documents} == {"verify"}
    assert file_names(spawn) == ["A-one.mp4"]


async def test_verify_fix_that_could_delete_nothing_fires_nothing(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp, spawn: FakeSpawn
) -> None:
    """`tgdl verify --fix` finds a partial file but cannot delete it (on Windows a player has
    it open; on the drive the trash is refused): nothing is downloaded again, so no event."""
    import argparse

    await download(app, A)
    await settle(app)
    spawn.clear()
    (app.settings.export_dir / str(A.id) / "Intro" / "A-one.mp4").write_bytes(b"short")

    async def deletes_nothing(data: Any, entries: Any, failed: Any = None) -> list[Any]:
        return []

    monkeypatch.setattr(app, "reset_partial", deletes_nothing)
    args = argparse.Namespace(chat="Channel A", fix=True, strategy=None, types=None)
    assert await cli.cmd_verify(app, args) == 1  # the repair did not happen
    await settle(app)
    assert spawn.requests == [] and app.channel_hooks == {}


async def test_a_cancelled_download_still_fires_its_channel_event(app: FakeApp, spawn: FakeSpawn) -> None:
    app.fake_manager.block = True

    async def main(a: App) -> int:
        flow = asyncio.create_task(ChannelFlow(a, A, media_filter=ALL, auto=True).run())
        while not app.fake_manager.runs:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        a.interrupts.dispatch()  # first Ctrl+C: the download is cancelled gracefully
        outcome = await flow
        assert outcome is not None and outcome.cancelled
        return 0

    assert await app.run(main) == 0
    assert spawn.events() == ["file", "channel"]  # the end of the session waited for them
    (channel,) = spawn.of("channel")
    assert channel["cancelled"] is True and channel["not_started"]["count"] >= 1


async def test_the_second_ctrl_c_of_a_download_does_not_stop_the_hooks(
    app: FakeApp, spawn: FakeSpawn
) -> None:
    """The second Ctrl+C stops the download at once, and that is all it stops: the run's
    events are queued and the end of the session waits for them (docs/hooks.md › How hooks are run,
    *The end*)."""
    app.fake_manager.block = True
    app.fake_manager.cancel = lambda: None  # type: ignore[method-assign]  # one that is slow to stop

    async def main(a: App) -> int:
        flow = asyncio.create_task(ChannelFlow(a, A, media_filter=ALL, auto=True).run())
        while not app.fake_manager.runs:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        a.interrupts.dispatch()  # "Cancelling downloads… (press Ctrl+C again to stop immediately)"
        await asyncio.sleep(0.01)
        a.interrupts.dispatch()
        outcome = await flow
        assert outcome is not None and outcome.cancelled
        return 0

    assert await asyncio.wait_for(app.run(main), 15) == 0
    assert spawn.events() == ["file", "channel"] and not any(s.requested for s in spawn.stops)
    assert app.hook_runner is not None and not app.hook_runner.closed


# ─── sync ─────────────────────────────────────────────────────


async def test_sync_round_fires_files_channel_and_one_sync_event(app: FakeApp, spawn: FakeSpawn) -> None:
    for chat in CHATS:
        await download(app, chat)
    await settle(app)
    spawn.clear()
    post(app, clip("A-new.mp4", 1000))
    post(app, clip("C-new.mp4", 2000), chat=C)
    assert await sync_once(app, SyncOptions()) == 0
    # `tgdl sync` waits for its hooks before it ends the round.
    assert spawn.events() == ["file", "channel", "file", "channel", "sync"]
    assert {d["trigger"] for d in spawn.documents if d["event"] != "sync"} == {"sync"}
    (event,) = spawn.of("sync")
    assert event["started_from"] == "command" and event["interrupted"] is False
    assert [(c["chat"]["title"], c["status"], c["downloaded"]) for c in event["channels"]] == [
        ("Channel A", "updated", 1),
        ("Channel B", "up_to_date", 0),
        ("Channel C", "updated", 1),
    ]
    assert event["totals"]["downloaded"] == 2


async def test_a_dry_run_and_a_round_with_nothing_new_fire_nothing(app: FakeApp, spawn: FakeSpawn) -> None:
    for chat in CHATS:
        await download(app, chat)
    await settle(app)
    spawn.clear()
    assert await sync_once(app, SyncOptions()) == 0  # nothing new anywhere
    post(app, clip("A-new.mp4", 1000))
    assert await sync_once(app, SyncOptions(dry_run=True)) == 0
    assert spawn.requests == []


async def test_a_round_that_gives_up_on_files_fires_the_sync_event(app: FakeApp, spawn: FakeSpawn) -> None:
    """The round in which sync gives up on a file downloads nothing and fails no channel; it
    is the one moment a notification hook is most useful."""
    from tgdl import sync

    await download(app, A)
    (bad,) = post(app, clip("A-bad.mp4"))
    app.fake_manager.fail.add(bad)
    for _ in range(sync.GIVE_UP_AFTER - 1):
        assert await sync_once(app, SyncOptions(chats=("Channel A",))) == 1
    await settle(app)
    spawn.clear()
    assert await sync_once(app, SyncOptions(chats=("Channel A",))) == 0  # the fifth: given up
    (event,) = spawn.of("sync")
    (channel,) = event["channels"]
    assert (channel["status"], channel["failed"], channel["given_up"]) == ("up_to_date", 0, 1)
    assert event["totals"]["given_up"] == 1
    (request,) = [r for r in spawn.requests if json.loads(r.stdin)["event"] == "sync"]
    assert request.env["TGDL_GIVEN_UP"] == "1"
    spawn.clear()
    assert await sync_once(app, SyncOptions(chats=("Channel A",))) == 0  # nothing new: nothing
    assert spawn.of("sync") == []


async def test_a_failed_channel_fires_the_sync_event(app: FakeApp, spawn: FakeSpawn) -> None:
    for chat in CHATS:
        await download(app, chat)
    await settle(app)
    spawn.clear()
    post(app, clip("B-new.mp4", 10), chat=B)
    app.fake_manager.fail = {app.fake_api.histories[B.id][-1].id}
    assert await sync_once(app, SyncOptions()) == 1
    (event,) = spawn.of("sync")
    assert event["totals"]["failed"] == 1 and event["totals"]["failed_files"] == 1


async def test_the_sync_event_says_what_the_summary_table_says(app: FakeApp, spawn: FakeSpawn) -> None:
    """A channel whose .tgdl/sync.json cannot be read fails with that reason; a file whose
    post was deleted is no longer counted as failed: the event has the table's numbers and
    its Result column."""
    from tgdl import sync

    for chat in CHATS:
        await download(app, chat)
    await settle(app)
    spawn.clear()
    (gone,) = post(app, clip("A-gone.mp4", 10))
    post(app, clip("C-new.mp4", 20), chat=C)
    sync.state_path(app.settings.export_dir / str(B.id) / ".tgdl").write_text("{not json", encoding="utf-8")
    app.fake_manager.fail.add(gone)

    async def deleted_before_its_file_came(*args: Any, **kwargs: Any) -> Any:
        history = app.fake_api.histories[A.id]
        history[:] = [m for m in history if m.id != gone]  # the admin deleted the post
        return await original(*args, **kwargs)

    original = app.fake_api.get_message
    app.fake_api.get_message = deleted_before_its_file_came  # type: ignore[method-assign]
    assert await sync_once(app, SyncOptions()) == 1
    (event,) = spawn.of("sync")
    a, b, c = event["channels"]
    assert (a["status"], a["downloaded"], a["failed"], a["result"]) == ("up_to_date", 0, 0, "up to date")
    assert (b["status"], b["result"]) == ("failed", "failed: cannot read .tgdl/sync.json (see above)")
    assert "sync.json cannot be read" in b["error"]
    assert (c["status"], c["downloaded"], c["result"]) == ("updated", 1, "updated")
    assert event["totals"]["failed"] == 1 and event["totals"]["failed_files"] == 0


async def test_the_update_page_of_the_menu(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp, spawn: FakeSpawn
) -> None:
    for chat in CHATS:
        await download(app, chat)
    await settle(app)
    spawn.clear()
    post(app, clip("A-new.mp4", 1000))
    ScriptedPrompts(monkeypatch, [("select", "download")])
    await sync_flow(app)
    await settle(app)
    assert spawn.events() == ["file", "channel", "sync"]
    (event,) = spawn.of("sync")
    assert event["started_from"] == "menu"
    assert [c["chat"]["title"] for c in event["channels"]] == ["Channel A"]


async def test_going_back_from_the_update_page_fires_nothing(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp, spawn: FakeSpawn
) -> None:
    for chat in CHATS:
        await download(app, chat)
    await settle(app)
    spawn.clear()
    post(app, clip("A-new.mp4", 1000))
    ScriptedPrompts(monkeypatch, [("select", BACK)])
    await sync_flow(app)
    await settle(app)
    assert spawn.requests == []


# ─── the end of a session ─────────────────────────────────────


async def test_the_session_ends_with_one_summary_line(app: FakeApp) -> None:
    spawn = FakeSpawn([ProcessResult(returncode=0), ProcessResult(returncode=4, timed_out=False)])
    install_hooks(app, spawn)
    assert await app.run(download_a) == 0
    out = console_text(app.console)
    assert "1 of 4 hook runs failed (1 exited with an error) — run with --verbose to see why" in out
    assert spawn.events() == ["file", "file", "file", "channel"]


async def test_a_session_without_problems_says_so(app: FakeApp, spawn: FakeSpawn) -> None:
    assert await app.run(download_a) == 0
    assert "Hooks: 4 runs, all ended without an error." in console_text(app.console)


async def test_ctrl_c_while_waiting_for_the_hooks_stops_them(app: FakeApp) -> None:
    gate = asyncio.Event()
    spawn = FakeSpawn(gate=gate)
    install_hooks(app, spawn)

    async def main(a: App) -> int:
        await download(a, A)

        async def press_later() -> None:
            await asyncio.sleep(0.2)
            a.interrupts.dispatch()  # while the session waits for the hooks

        asyncio.get_running_loop().create_task(press_later())
        return 0

    assert await asyncio.wait_for(app.run(main), 15) == 0
    out = console_text(app.console)
    assert "Waiting for 4 hook runs to finish (Ctrl+C stops them)" in out
    assert "Stopping the hooks" in out
    assert len(spawn.requests) == 1 and spawn.stops[0].requested
    assert "1 stopped by Ctrl+C" in out and "3 events did not reach a hook" in out


async def test_a_session_stopped_at_once_drops_what_waits(app: FakeApp) -> None:
    gate = asyncio.Event()
    spawn = FakeSpawn(gate=gate)
    install_hooks(app, spawn)

    async def main(a: App) -> int:
        await download(a, A)
        a.interrupts.dispatch()  # Ctrl+C that reaches the session itself
        await asyncio.sleep(10)
        return 0

    assert await asyncio.wait_for(app.run(main), 15) == EXIT_INTERRUPTED
    assert len(spawn.requests) == 1 and spawn.stops[0].requested
    assert app.hook_runner is not None and app.hook_runner.closed


def test_a_missing_program_is_reported_once_at_the_end(app: FakeApp) -> None:
    spawn = FakeSpawn()
    install_hooks(app, spawn, {"file": ["tgdl-test-no-such-program"], "channel": [sys.executable]})
    assert asyncio.run(app.run(download_a)) == 0
    out = " ".join(console_text(app.console).split())
    assert out.count("The file hook was turned off for the rest of this run") == 1
    assert "tgdl-test-no-such-program was not found" in out
    assert spawn.events() == ["channel"]  # the other hooks still run


async def test_a_hook_turned_off_comes_back_with_the_next_round_of_sync_every(
    app: FakeApp, tmp_path: Path
) -> None:
    """`tgdl sync --every` runs for days: a program that was missing in one round (not
    installed yet, a drive not mounted) is tried again in the next, and reported again if it
    is still missing."""
    from tgdl.ui.flows.sync_cli import sync_command

    program = tmp_path / "tools" / "notify.exe"
    spawn = FakeSpawn()
    install_hooks(app, spawn, {"channel": [str(program)]})
    await download(app, A)
    rounds = 0

    async def sleep(seconds: float) -> None:
        nonlocal rounds
        rounds += 1
        post(app, clip(f"A-new-{rounds}.mp4"))
        if rounds == 2:  # installed between the second and the third round
            program.parent.mkdir()
            program.write_bytes(b"")
        if rounds == 3:
            app.interrupts.dispatch()
            await asyncio.sleep(0)

    post(app, clip("A-new-0.mp4"))
    options = SyncOptions(every=60.0)
    code = await app.run(lambda a: sync_command(a, options, sleep=sleep, clock=lambda: 0.0))
    assert code == EXIT_INTERRUPTED
    out = " ".join(console_text(app.console).split())
    assert out.count("The channel hook was turned off") == 2  # rounds 1 and 2, once each
    assert [d["event"] for d in spawn.documents] == ["channel"]  # round 3 ran it
    (event,) = spawn.of("channel")
    assert event["trigger"] == "sync" and event["downloaded"]["count"] == 1


async def test_a_post_whose_date_is_out_of_range_still_fires_its_file_event(
    app: FakeApp, spawn: FakeSpawn
) -> None:
    """An imported or damaged history can hold a date no calendar function takes (Windows
    refuses 2**36 - 1): the file event fires all the same, with that date unknown."""
    from factories import video

    for when in (2**36 - 1, -5):
        post(app, video(f"Intro odd {when}", file_name=f"A-odd{when}.mp4", size=10, date=when))
    await download(app, A)
    await settle(app)
    odd = [d for d in spawn.of("file") if d["file"]["name"].startswith("A-odd")]
    assert len(odd) == 2 and all(d["message"]["date"] is None for d in odd)
    assert all(d["time"] for d in spawn.documents)  # the time of the event itself is known
    (channel,) = spawn.of("channel")
    assert channel["downloaded"]["count"] == 5


# ─── end to end: config.json, the command line, real processes ─


def run_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, hooks: dict[str, Any], *argv: str
) -> tuple[int, str]:
    """`tgdl --root TMP download "Channel A" --yes ...` with fakes below the App only."""
    from sync_helpers import history

    import tgdl.log

    console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None, record=True)
    install_fake_pipeline(monkeypatch)
    monkeypatch.setattr(tgdl.log, "console", console)
    monkeypatch.setenv("TGDL_API_ID", "1")
    monkeypatch.setenv("TGDL_API_HASH", "0123456789abcdef0123456789abcdef")
    api = FakeApi(CHATS, {c.id: history(c.title[-1]) for c in CHATS})
    manager = FakeManager()
    monkeypatch.setattr(App, "_new_client", lambda self, settings: FakeClient())
    monkeypatch.setattr(App, "_new_api", lambda self, client: api)
    monkeypatch.setattr(App, "_new_manager", lambda self, api: manager)
    (tmp_path / "config.json").write_text(json.dumps({"hooks": hooks}), encoding="utf-8")
    code = cli.main(["--root", str(tmp_path), "download", "Channel A", "--yes", *argv])
    return code, console.export_text()


#: Appends the document it receives (one line) to argv[1], and says something.
APPEND = "import sys;open(sys.argv[1],'ab').write(sys.stdin.buffer.read());print('HOOK-SAYS-HELLO')"


def test_end_to_end_with_real_hook_processes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    got = tmp_path / "events.jsonl"
    hook = [sys.executable, "-I", "-c", APPEND, str(got)]
    code, out = run_download(monkeypatch, tmp_path, {"file": hook, "channel": hook})
    assert code == 0, out
    documents = [json.loads(line) for line in got.read_bytes().splitlines()]
    assert [d["event"] for d in documents] == ["file", "file", "file", "channel"]
    assert all(Path(d["file"]["path"]).is_file() for d in documents if d["event"] == "file")
    assert not Path(documents[-1]["files"]).exists()  # the list was removed afterwards
    assert "Hooks: 4 runs, all ended without an error." in out
    # What a hook prints goes to the session log, never to the terminal.
    assert "HOOK-SAYS-HELLO" not in out and "HOOK-SAYS-HELLO" not in capfd.readouterr().out
    (log_file,) = (tmp_path / "data" / "logs").glob("session_*.log")
    assert log_file.read_text(encoding="utf-8").count("HOOK-SAYS-HELLO") == 4


def test_no_hooks_on_the_command_line(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    got = tmp_path / "events.jsonl"
    hook = [sys.executable, "-I", "-c", APPEND, str(got)]
    code, out = run_download(monkeypatch, tmp_path, {"file": hook, "sync": hook}, "--no-hooks")
    assert code == 0, out
    assert not got.exists() and "Hooks:" not in out


def test_a_mistake_in_hooks_stops_the_run_but_no_hooks_runs_without_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A wrong `hooks` key is reported, with the key, before anything is downloaded: a
    scheduled run must not download quietly without the user's hooks. `--no-hooks` says
    to run without them, so the same mistake does not stop that run."""
    wrong = {"file": "notify.ps1 --all"}
    code, out = run_download(monkeypatch, tmp_path, wrong)
    assert code == 1
    assert "Invalid hooks.file in" in out and 'single string "notify.ps1 --all"' in out
    assert not (tmp_path / "export").exists()
    code, out = run_download(monkeypatch, tmp_path, wrong, "--no-hooks")
    assert code == 0, out
    assert "Invalid hooks" not in out and "Hooks:" not in out


def test_the_option_is_on_every_command_that_can_download() -> None:
    parser = cli.build_parser()
    for argv in (["menu"], ["download", "x"], ["sync"], ["verify", "x"]):
        assert parser.parse_args([*argv, "--no-hooks"]).no_hooks is True
        assert parser.parse_args(argv).no_hooks is False
