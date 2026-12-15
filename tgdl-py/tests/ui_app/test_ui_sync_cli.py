"""`tgdl sync` as a command: which channels it takes, `--pause`/`--resume`/`--list`,
`--every`, exit codes, another tgdl already running, and the parser. Fake TDLib, pipeline
and downloader; the clock and the waiting of `--every` are injected, nothing really waits."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from library_helpers import sample_library
from rich.console import Console
from sync_helpers import (
    CHATS,
    DATE,
    VIDEO,
    A,
    B,
    C,
    clip,
    download,
    make_app,
    meta,
    on_disk,
    out_dir,
    output,
    post,
    says,
    snapshot,
    squeezed,
    state,
)
from ui_fakes import (
    FakeApi,
    FakeApp,
    ScriptedPrompts,
    chats,
    console_text,
    install_fake_pipeline,
    make_console,
    make_settings,
)

from factories import video
from tgdl import cli, sync
from tgdl.app import EXIT_BUSY, EXIT_ERROR, EXIT_INTERRUPTED, EXIT_OK, EXIT_USAGE
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Chat, ChatKind, Message
from tgdl.selection import Selection, post_number
from tgdl.store.lock import LOCK_FILE_NAME, FileLock
from tgdl.ui.flows import sync_flow
from tgdl.ui.flows.sync import when
from tgdl.ui.flows.sync_cli import SyncOptions, list_table, sync_command
from tgdl.ui.prompts import BACK

NOW = datetime(2026, 12, 14, 21, 0, 0)
HOLDER = {"pid": 4242, "command": "tgdl menu", "started": "2026-12-14 21:03:10"}
BUSY_LINE = "Not synced: another tgdl is running (tgdl menu, process 4242, since 2026-12-14 21:03:10)."


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    return make_app(monkeypatch, tmp_path)


async def run(app: FakeApp, options: SyncOptions, **kw: Any) -> int:
    """`tgdl sync ...` as `main` runs it: through `App.run` (Ctrl+C routing, friendly errors)."""
    kw.setdefault("now", lambda: NOW)
    task = asyncio.create_task(app.run(lambda a: sync_command(a, options, **kw)))
    return await task


async def three_with_news(app: FakeApp) -> dict[str, int]:
    """The three channels downloaded, then one new video in each."""
    new: dict[str, int] = {}
    for chat in CHATS:
        await download(app, chat)
        (new[chat.title],) = post(app, clip(f"{chat.title[-1]}-new.mp4"), chat=chat)
    return new


def lines(app: FakeApp, start: int = 0) -> list[str]:
    return [line for line in output(app).splitlines()[start:] if line.strip()]


# ─── which channels ───────────────────────────────────────────


async def test_without_chats_every_channel_that_is_not_paused(app: FakeApp) -> None:
    await three_with_news(app)
    sync.set_paused(meta(app, B), True)
    start = len(output(app).splitlines())

    assert await run(app, SyncOptions()) == EXIT_OK
    assert "A-new.mp4" in on_disk(app, A) and "C-new.mp4" in on_disk(app, C)
    assert "B-new.mp4" not in on_disk(app, B)
    out = "\n".join(lines(app, start))
    assert "Sync 2026-12-14 21:00:00 — 2 channels" in out
    assert "1 paused channel left out: Channel B" in out
    assert "[1/2] Channel A" in out and "[2/2] Channel C" in out
    assert "Sync summary" in out
    assert app.clients and all(client.closed for client in app.clients)  # App.run closed the session


async def test_named_channels_are_found_offline_paused_or_not(app: FakeApp) -> None:
    await three_with_news(app)
    sync.set_paused(meta(app, B), True)
    listed = app.fake_api.list_calls

    assert await run(app, SyncOptions(chats=("channel b", str(C.id)))) == EXIT_OK
    assert "B-new.mp4" in on_disk(app, B) and "C-new.mp4" in on_disk(app, C)
    assert "A-new.mp4" not in on_disk(app, A)
    assert app.fake_api.list_calls == listed  # the chat list of the account was never asked for
    assert state(app, B).paused  # naming a channel does not resume it


async def test_a_name_that_is_no_downloaded_channel_is_a_usage_error(app: FakeApp) -> None:
    await download(app, A)
    await app.load_channel(B)  # known (a history cache), but nothing downloaded from it
    assert await run(app, SyncOptions(chats=("nowhere [x]",))) == EXIT_USAGE
    assert says(app, "Error: No downloaded channel matches 'nowhere [x]'. `tgdl sync --list` shows")
    assert await run(app, SyncOptions(chats=("Channel B",))) == EXIT_USAGE
    assert says(app, "Error: Nothing was ever downloaded from 'Channel B', so there is nothing to keep")
    assert await run(app, SyncOptions(chats=("Channel",))) == EXIT_USAGE  # A and B both match
    assert says(app, "2 chats match 'Channel'")
    assert app.fake_manager.runs == [[m.id for m in app.fake_api.histories[A.id] if m.media]]


async def test_channels_are_named_by_username_or_link_offline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    rock = Chat(id=-1001, title="Rock [live]", kind=ChatKind.CHANNEL, usernames=("rockchannel",))
    jazz = Chat(id=-1002, title="Jazz", kind=ChatKind.CHANNEL)
    histories = {chat.id: [clip(f"{chat.title[0]}-old.mp4")] for chat in (rock, jazz)}
    app = FakeApp(make_settings(tmp_path), FakeApi([rock, jazz], histories))
    for chat in (rock, jazz):
        await download(app, chat)
        post(app, clip(f"{chat.title[0]}-new.mp4"), chat=chat)

    assert await run(app, SyncOptions(chats=("@RockChannel",))) == EXIT_OK
    assert "R-new.mp4" in on_disk(app, rock) and "J-new.mp4" not in on_disk(app, jazz)
    assert await run(app, SyncOptions(chats=("https://t.me/rockchannel/7",))) == EXIT_OK  # its chat
    assert await run(app, SyncOptions(pause=("t.me/rockchannel",))) == EXIT_OK
    assert state(app, rock).paused
    assert app.fake_api.link_calls == []  # Telegram was never asked about a name

    assert await run(app, SyncOptions(chats=("@nobody",))) == EXIT_USAGE
    assert says(app, "Error: No downloaded channel matches '@nobody'. `tgdl sync --list` shows")
    assert await run(app, SyncOptions(chats=("https://t.me/+AbCdEf",))) == EXIT_USAGE  # an invitation
    assert says(app, "Error: No downloaded channel matches 'https://t.me/+AbCdEf'.")


async def test_nothing_downloaded_yet_is_not_an_error(app: FakeApp) -> None:
    assert await run(app, SyncOptions()) == EXIT_OK
    assert says(app, "No downloaded channel to keep up to date: download from a channel once, first.")
    assert app.clients == []  # nothing to do: Telegram was not even started


# ─── --pause, --resume, --list ────────────────────────────────


BRACKETS = "[bold]Rock[/] [red]live[/red] [1080p]"


async def test_pause_resume_and_list(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_fake_pipeline(monkeypatch)
    loud, quiet, never = chats(BRACKETS, "Quiet", "Never")
    histories = {
        loud.id: [video("[HD] one", file_name="[HD] one.mp4", size=10)],
        quiet.id: [video("Intro q", file_name="q.mp4", size=10)],
        never.id: [video("Intro n", file_name="n.mp4", size=10)],
    }
    app = FakeApp(make_settings(tmp_path), FakeApi([loud, quiet, never], histories))
    await download(app, loud, media_filter=VIDEO, only=Selection(names=("[HD]*",), max_size=1 << 30))
    await download(app, quiet)
    sync.state_path(meta(app, quiet)).unlink()  # downloaded before sync existed
    await app.load_channel(never)  # seen, never downloaded: not a candidate
    clients = len(app.clients)
    start = len(output(app).splitlines())

    assert await run(app, SyncOptions(pause=("rock",))) == EXIT_OK
    assert state(app, loud).paused
    assert await run(app, SyncOptions(pause=(str(loud.id),), show_list=True)) == EXIT_OK
    out = "\n".join(lines(app, start))
    assert f"Paused: {BRACKETS} — `tgdl sync` leaves it out until `tgdl sync --resume`." in out
    assert f"Already paused: {BRACKETS}" in out
    assert "Channels kept up to date by sync" in out
    wide = make_console(400)
    wide.print(list_table([c for c in sync.sync_channels(app.settings.export_dir) if c.candidate]))
    rows = {
        row.split("│")[2].strip(): [cell.strip() for cell in row.split("│")[1:-1]]
        for row in console_text(wide).splitlines()
        if row.startswith("│") and "Channel" not in row
    }
    assert sorted(rows) == sorted([BRACKETS, "Quiet"])  # never downloaded: not listed
    assert rows[BRACKETS][2:] == [
        str(out_dir(app, loud)),
        when(DATE),
        "paused",
        'video · name "[HD]*" · up to 1.0 GB',
    ]
    assert rows["Quiet"][3:] == [
        f"{when(DATE)} (never synced: the history it was last seen with)",
        "no",
        "video (kinds already downloaded)",
    ]

    assert await run(app, SyncOptions(resume=(BRACKETS,))) == EXIT_OK
    assert await run(app, SyncOptions(resume=(BRACKETS,))) == EXIT_OK
    assert not state(app, loud).paused
    assert says(app, f"Resumed: {BRACKETS} — `tgdl sync` keeps it up to date.")
    assert says(app, f"Was not paused: {BRACKETS}")
    assert len(app.clients) == clients  # all of it offline: Telegram was never started


async def test_list_without_any_channel(app: FakeApp) -> None:
    assert await run(app, SyncOptions(show_list=True)) == EXIT_OK
    assert says(app, "No downloaded channel yet: sync keeps up to date what was downloaded once.")


# ─── exit codes ───────────────────────────────────────────────


async def test_exit_codes(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    await three_with_news(app)
    assert await run(app, SyncOptions()) == EXIT_OK  # updated
    assert await run(app, SyncOptions()) == EXIT_OK  # up to date
    post(app, clip("A-more.mp4"))
    assert await run(app, SyncOptions(dry_run=True)) == EXIT_OK  # a dry run that found files
    fetch = app.fake_api.fetch_history

    async def broken(chat_id: int, **kw: Any) -> list[Message]:
        if chat_id == B.id:
            raise RuntimeError("history gone")
        return await fetch(chat_id, **kw)

    monkeypatch.setattr(app.fake_api, "fetch_history", broken)
    assert await run(app, SyncOptions()) == EXIT_ERROR  # one channel failed, the others went on
    assert "A-more.mp4" in on_disk(app, A)


# ─── another tgdl is running ──────────────────────────────────


async def test_a_sync_that_finds_tgdl_running_ends_at_once_with_one_line(app: FakeApp) -> None:
    await three_with_news(app)
    await app.close()
    before = snapshot(app.settings.export_dir)
    lock = FileLock(app.settings.data_dir / LOCK_FILE_NAME)
    assert lock.acquire(HOLDER)  # the other tgdl
    clients = len(app.clients)
    start = len(output(app).splitlines())
    try:
        assert await run(app, SyncOptions()) == EXIT_BUSY
        assert await run(app, SyncOptions(chats=("Channel A",), dry_run=True)) == EXIT_BUSY
    finally:
        lock.release()
    assert lines(app, start) == [BUSY_LINE, BUSY_LINE]
    assert len(app.clients) == clients  # TDLib's database was not touched
    assert snapshot(app.settings.export_dir) == before

    assert await run(app, SyncOptions()) == EXIT_OK  # the other one ended: this one runs


def test_the_command_line_reports_it_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None, record=True)
    import tgdl.log

    monkeypatch.setattr(tgdl.log, "console", console)
    lock = FileLock(tmp_path / "data" / LOCK_FILE_NAME)
    assert lock.acquire(HOLDER)
    try:
        assert cli.main(["--root", str(tmp_path), "sync"]) == EXIT_BUSY == 3
    finally:
        lock.release()
    assert console.export_text().strip() == BUSY_LINE
    assert cli.main(["--root", str(tmp_path), "sync"]) == EXIT_OK  # nothing downloaded there yet


async def test_other_commands_refuse_too_and_say_who_is_there(app: FakeApp) -> None:
    lock = FileLock(app.settings.data_dir / LOCK_FILE_NAME)
    assert lock.acquire({**HOLDER, "command": "tgdl sync"})
    try:
        assert await app.run(lambda a: download(a, A)) == EXIT_BUSY
    finally:
        lock.release()
    assert says(
        app,
        "Error: Another tgdl is already running (tgdl sync, process 4242, since 2026-12-14 21:03:10). "
        "Only one at a time can use the Telegram session: close it, or wait until it ends.",
    )
    assert app.clients == []


# ─── --every ──────────────────────────────────────────────────


class FlakyApp(FakeApp):
    """A FakeApp whose connection can be made to fail (the network is down)."""

    offline = False

    def _new_client(self, settings: Any) -> Any:
        client = super()._new_client(settings)
        if self.offline:

            async def refuse(auth: Any) -> None:
                raise RuntimeError("network is down")

            client.start = refuse
        return client


def ticking(*values: float) -> Callable[[], float]:
    """A stopwatch that reads `values` one after the other."""
    seen = iter(values)
    return lambda: next(seen)


async def test_every_runs_rounds_until_ctrl_c_and_survives_failing_rounds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    from sync_helpers import history

    app = FlakyApp(
        make_settings(tmp_path), FakeApi(CHATS[:2], {c.id: history(c.title[-1]) for c in CHATS[:2]})
    )
    await download(app, A)
    await download(app, B)
    await app.close()
    (first,) = post(app, clip("A-first.mp4"))
    waits: list[float] = []
    free_between_rounds: list[bool] = []
    fetch = app.fake_api.fetch_history

    async def broken(chat_id: int, **kw: Any) -> list[Message]:
        if chat_id == A.id:
            raise RuntimeError("channel [A] is unavailable")
        return await fetch(chat_id, **kw)

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        lock = FileLock(app.settings.data_dir / LOCK_FILE_NAME)
        free_between_rounds.append(lock.acquire())  # the menu could be used meanwhile
        lock.release()
        if len(waits) == 1:  # round 2: the network is down
            post(app, clip("A-second.mp4"))
            app.offline = True
        elif len(waits) == 2:  # round 3: channel A errors, B has something new
            app.offline = False
            monkeypatch.setattr(app.fake_api, "fetch_history", broken)
            post(app, clip("B-new.mp4"), chat=B)
        else:  # Ctrl+C while waiting for round 4
            app.interrupts.dispatch()
            await asyncio.sleep(0)

    options = SyncOptions(every=1800.0)
    code = await run(app, options, sleep=sleep, clock=ticking(0, 100, 1800, 1800, 3600, 3700))
    assert code == EXIT_INTERRUPTED
    assert waits == [1700, 1800, 1700]  # from the start of one round to the start of the next
    assert free_between_rounds == [True, True, True]
    assert app.fake_manager.runs[-2:] == [[first], [app.fake_api.histories[B.id][-1].id]]
    assert "A-first.mp4" in on_disk(app, A) and "A-second.mp4" not in on_disk(app, A)
    assert "B-new.mp4" in on_disk(app, B)
    out = output(app)
    assert out.count("Sync 2026-12-14 21:00:00 — 2 channels") == 3
    assert "Unexpected error: RuntimeError: network is down" in out  # round 2, reported
    assert "failed: RuntimeError: channel [A] is unavailable" in out  # round 3, reported
    assert out.count("Next round at 21:") == 3 and "(every 30m). Ctrl+C stops." in out
    assert out.rstrip().endswith("Sync stopped.")
    assert all(client.closed for client in app.clients)


async def test_every_skips_a_round_while_tgdl_is_running(app: FakeApp) -> None:
    await download(app, A)
    await app.close()
    (fresh,) = post(app, clip("A-new.mp4"))
    lock = FileLock(app.settings.data_dir / LOCK_FILE_NAME)
    assert lock.acquire(HOLDER)
    rounds = 0

    async def sleep(seconds: float) -> None:
        nonlocal rounds
        rounds += 1
        if rounds == 1:
            lock.release()  # the menu was closed meanwhile
        else:
            app.interrupts.dispatch()
            await asyncio.sleep(0)

    code = await run(app, SyncOptions(every=60.0), sleep=sleep, clock=ticking(0, 0, 60, 60))
    assert code == EXIT_INTERRUPTED and rounds == 2
    assert BUSY_LINE in output(app)
    assert app.fake_manager.runs[-1] == [fresh]


async def test_every_with_a_name_that_is_no_channel_stops_at_once(app: FakeApp) -> None:
    async def sleep(seconds: float) -> None:
        raise AssertionError("no round may be waited for")

    assert await run(app, SyncOptions(chats=("nowhere",), every=60.0), sleep=sleep) == EXIT_USAGE


# ─── the parser ───────────────────────────────────────────────


def parse(*argv: str) -> argparse.Namespace:
    return cli.build_parser().parse_args(list(argv))


def test_the_options_of_sync() -> None:
    args = parse("sync")
    assert (args.chats, args.dry_run, args.every, args.list, args.pause, args.resume) == (
        [],
        False,
        None,
        False,
        None,
        None,
    )
    args = parse(
        "sync", "Channel A", "-100123", "--dry-run", "--types", "video", "--name", "[x]*", "--max-size", "2GB"
    )
    assert args.chats == ["Channel A", "-100123"] and args.dry_run
    assert cli.media_filter_from_args(args.types) == MediaFilter.from_choices(["video"])
    assert cli.selection_from_args(args) == Selection(names=("[x]*",), max_size=2 << 30)
    assert parse("sync", "--every", "1h30m").every == 5400
    assert parse("sync", "--pause", "A", "--pause", "B", "--resume", "C").pause == ["A", "B"]
    assert parse("sync", "--list", "--no-space-check", "--no-tag-search").list


@pytest.mark.parametrize(
    ("argv", "problem"),
    [
        (["sync", "--every", "10s"], "the shortest interval is 1m"),
        (["sync", "--every", "soon"], "invalid duration 'soon'"),
        (["sync", "--types", "video", "b@d"], "argument --types: invalid file type 'b@d'"),
        (["sync", "--list", "Channel"], "--list, --pause and --resume do not sync"),
        (["sync", "--pause", "A", "--dry-run"], "--list, --pause and --resume do not sync"),
        (["sync", "--resume", "A", "--every", "1h"], "--list, --pause and --resume do not sync"),
        (["sync", "--list", "--name", "x"], "--list, --pause and --resume do not sync"),
        (["sync", "--since", "2026-02-01", "--until", "2026-01-01"], "nothing can match"),
    ],
)
def test_usage_errors_end_before_anything_runs(
    capsys: pytest.CaptureFixture[str], argv: list[str], problem: str
) -> None:
    with pytest.raises(SystemExit) as stop:
        cli.main(argv)
    assert stop.value.code == EXIT_USAGE
    assert problem in capsys.readouterr().err


def test_the_help_of_sync(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        parse("sync", "--help")
    text = " ".join(capsys.readouterr().out.split())
    for words in (
        "--dry-run",
        "--every DURATION",
        "--pause CHAT",
        "--resume CHAT",
        "--list",
        "--no-space-check",
        "3 another tgdl is running, nothing was done",
        "130 interrupted",
    ):
        assert words in text


def test_sync_is_a_command_of_the_session_log() -> None:
    assert "sync" in cli.FILE_LOG_COMMANDS and cli.HANDLERS["sync"] is cli.cmd_sync


async def test_the_command_hands_its_options_over(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[SyncOptions] = []

    async def fake(app: Any, options: SyncOptions) -> int:
        seen.append(options)
        return 0

    import tgdl.ui.flows.sync_cli as sync_cli

    monkeypatch.setattr(sync_cli, "sync_command", fake)
    args = parse("sync", "A", "--every", "2h", "--types", "pdf", "--max-size", "1k", "--since", "2026-01-01")
    assert await cli.cmd_sync(None, args) == 0  # type: ignore[arg-type]
    (options,) = seen
    assert (options.chats, options.every, options.dry_run) == (("A",), 7200.0, False)
    assert options.types == MediaFilter.from_choices(["pdf"])
    assert options.selection is not None and options.selection.max_size == 1024
    assert options.selection.since == datetime(2026, 1, 1)


# ─── dates no calendar of this system has ─────────────────────

#: Mark dates of a damaged sync.json (`tgdl status` shows them as unknown).
DAMAGED_MARK_DATES = ["-5", "99999999999999", "1e30"]
#: The history cache takes post dates up to 2**36 s (the year 4147); Windows' calendar stops at
#: the year 3000.
BEYOND_THE_CALENDAR = 2**36 - 1


def damage_mark_date(meta_dir: Path, value: str) -> None:
    path = sync.state_path(meta_dir)
    data = json.loads(path.read_text("utf-8"))
    data["mark_date"] = "@"
    path.write_text(json.dumps(data).replace('"@"', value), "utf-8")


def recording(monkeypatch: pytest.MonkeyPatch) -> Console:
    console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None, record=True)
    import tgdl.log

    monkeypatch.setattr(tgdl.log, "console", console)
    return console


@pytest.mark.parametrize("value", DAMAGED_MARK_DATES)
def test_list_with_a_mark_date_no_calendar_has(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str
) -> None:
    """`tgdl sync --list` failed with "Unexpected error: OSError: [Errno 22] Invalid argument"
    (OverflowError for 1e30) on such a sync.json. The mark is named by its post instead."""
    console = recording(monkeypatch)
    sample = sample_library(tmp_path)
    damage_mark_date(sample.folder(sample.alpha) / ".tgdl", value)
    assert cli.main(["--root", str(tmp_path), "sync", "--list"]) == EXIT_OK
    out = console.export_text()
    assert "Unexpected error" not in out and "Channels kept up to date by sync" in out
    assert f"message {post_number(sample.alpha.messages[2].id)}" in out


def test_list_and_resume_with_posts_dated_beyond_the_calendar(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A channel without a stored mark is dated by its newest post: `--list`, and `--resume`
    of a channel sync did not follow (which says where sync starts), failed the same way."""
    console = recording(monkeypatch)
    sample = sample_library(tmp_path)
    gamma = sample.folder(sample.gamma) / ".tgdl"
    cache = json.loads((gamma / "messages.json").read_text("utf-8"))
    for message in cache["messages"]:
        message["date"] = BEYOND_THE_CALENDAR
    (gamma / "messages.json").write_text(json.dumps(cache), "utf-8")
    sync.save_state(gamma, sync.SyncState(followed=False))  # only one-off downloads were made
    assert cli.main(["--root", str(tmp_path), "sync", "--list"]) == EXIT_OK
    assert cli.main(["--root", str(tmp_path), "sync", "--resume", "Gamma"]) == EXIT_OK
    out = squeezed(console.export_text())
    newest = f"message {post_number(sample.gamma.messages[-1].id)}"
    assert "Unexpectederror" not in out and squeezed(newest) in out
    followed = "Followed: Gamma — `tgdl sync` keeps it up to date from now on: it takes the files"
    assert squeezed(f"{followed} of the messages after {newest}, the newest one tgdl has seen in it") in out


@pytest.mark.parametrize("value", DAMAGED_MARK_DATES)
async def test_a_round_with_a_mark_date_no_calendar_has(app: FakeApp, value: str) -> None:
    """The round's own line ("1 new message since <date>") failed the channel the same way."""
    await download(app)
    damage_mark_date(meta(app), value)
    post(app, clip("A-new.mp4"))
    assert await run(app, SyncOptions()) == EXIT_OK
    assert "A-new.mp4" in on_disk(app)
    assert says(app, f"1 new message after message {post_number(app.fake_api.histories[A.id][-2].id)}")


@pytest.mark.parametrize("value", DAMAGED_MARK_DATES)
async def test_the_update_page_with_a_mark_date_no_calendar_has(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp, value: str
) -> None:
    await download(app)
    damage_mark_date(meta(app), value)
    post(app, clip("A-new.mp4"))
    script = ScriptedPrompts(monkeypatch, [("select", BACK)])
    reports = await sync_flow(app)  # Back: nothing downloaded
    assert not script.answers and "New in your channels" in output(app)
    assert [(r.status, r.error) for r in reports] == [("up to date", "")]
    assert says(app, f"1 new message after message {post_number(app.fake_api.histories[A.id][-2].id)}")
