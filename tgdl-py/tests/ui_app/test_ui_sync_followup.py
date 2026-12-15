"""`tgdl sync` against the histories an independent review built to show where its own rules
did harm, after the decisions taken about them: the mark always advances, a file that keeps
failing is given up on, the retry list is merged, an interrupted download is said, a one-off
download does not follow a channel, the mark is written when a download starts. Each case
goes through the path a user takes (a download, then a round) with fake TDLib, pipeline and
downloader."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from sync_helpers import (
    DATE,
    A,
    channel,
    clip,
    download,
    make_app,
    newest,
    on_disk,
    one,
    out_dir,
    output,
    post,
    says,
    squeezed,
    state,
    table_text,
)
from ui_fakes import FakeApp, FakeManager, ScriptedPrompts, tree_pick

from factories import doc
from tgdl import sync
from tgdl.app import EXIT_BUSY, EXIT_ERROR, EXIT_OK, HistoryMode
from tgdl.downloader.manager import DownloadEvent, DownloadJob, DownloadReport
from tgdl.indexer.filters import MediaFilter
from tgdl.selection import Selection
from tgdl.sync import StandingFilter
from tgdl.ui.flows import ChannelFlow, SyncStatus
from tgdl.ui.flows.sync import when
from tgdl.ui.flows.sync_cli import SyncOptions, exit_code, list_notes, list_table, sync_command
from tgdl.ui.flows.sync_menu import overview
from tgdl.ui.prompts import BACK

INCREMENTAL = HistoryMode.INCREMENTAL  # the channel page's question about the cached history


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    return make_app(monkeypatch, tmp_path)


async def page(monkeypatch: pytest.MonkeyPatch, app: FakeApp, *answers: tuple[str, Any]) -> ChannelFlow:
    """The channel page of the menu (its cached history brought up to date), answered in order."""
    ScriptedPrompts(monkeypatch, answers)
    flow = ChannelFlow(app, A, media_filter=MediaFilter.all(), history_mode=INCREMENTAL)
    await flow.run()
    return flow


def delete_file(app: FakeApp, name: str) -> None:
    """The user deletes a downloaded file on purpose."""
    (path,) = [p for p in out_dir(app).rglob(name) if p.is_file()]
    path.unlink()


# ─── the mark always advances ─────────────────────────────────


async def test_a_file_deleted_on_purpose_is_not_taken_again_while_another_one_fails(app: FakeApp) -> None:
    """While the mark waited for one failing file, every file above it that the user had
    deleted on purpose was downloaded again in every round."""
    await download(app)
    bad, good = post(app, clip("A-bad.mp4"), clip("A-good.mp4"))
    app.fake_manager.fail.add(bad)
    first = await one(app)
    assert (first.status, first.downloaded, first.failed) == (SyncStatus.FAILED, 1, 1)
    # The round's history is settled; what it could not get is owed.
    assert (state(app).mark, state(app).retry) == (newest(app), (bad,))

    delete_file(app, "A-good.mp4")
    report = await one(app)
    assert app.fake_manager.runs[-1] == [bad]  # not A-good.mp4 again
    assert report.status is SyncStatus.FAILED and "A-good.mp4" not in on_disk(app)

    app.fake_manager.fail.clear()
    assert (await one(app)).status is SyncStatus.UPDATED
    assert app.fake_manager.runs[-1] == [bad] and state(app).retry == ()
    assert good not in app.fake_manager.runs[-1]


# ─── the mark is written when a download starts ───────────────


async def test_the_choice_is_written_before_the_first_file_starts(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """A download from the tree that ends badly after its files came in (here the manifest
    cannot be saved: a full disk; a crash or a kill end the same way) left the old mark, and
    the next sync took the files the user had just left out in the tree."""
    await download(app)
    _, left_out = post(app, clip("A-chosen.mp4"), clip("A-left-out.mp4"))
    ScriptedPrompts(monkeypatch, [("select", "pick"), ("tree", tree_pick("A-chosen.mp4")), ("confirm", True)])

    def full_disk(*args: Any) -> None:
        raise OSError(28, "No space left on device")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(app, "record", full_disk)
        with pytest.raises(OSError):
            await ChannelFlow(app, A, media_filter=MediaFilter.all(), history_mode=INCREMENTAL).run()
    assert "A-chosen.mp4" in on_disk(app) and "A-left-out.mp4" not in on_disk(app)
    assert state(app).mark == newest(app) == left_out

    runs = len(app.fake_manager.runs)
    report = await one(app)
    assert report.status is SyncStatus.UP_TO_DATE and len(app.fake_manager.runs) == runs


# ─── the retry list is merged ─────────────────────────────────


async def test_a_narrower_download_does_not_forget_what_an_earlier_one_owes(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """A later download of fewer files replaced the retry list with its own failures: a file
    an earlier download still owed was forgotten, and sync never took it."""
    two = app.fake_api.histories[A.id][2].id  # A-two.mp4
    app.fake_manager.fail.add(two)
    await download(app)
    assert state(app).retry == (two,)

    fresh, _ = post(app, clip("A-fresh.mp4"), clip("A-other.mp4"))
    picked = tree_pick("A-fresh.mp4")
    await page(monkeypatch, app, ("select", "pick"), ("tree", picked), ("confirm", True), ("select", BACK))
    assert app.fake_manager.runs[-1] == [fresh]
    assert state(app).retry == (two,)  # still owed

    app.fake_manager.fail.clear()
    report = await one(app)
    assert app.fake_manager.runs[-1] == [two] and report.status is SyncStatus.UPDATED
    assert state(app).retry == ()


async def test_owed_files_the_new_filter_does_not_take_leave_and_are_said(app: FakeApp) -> None:
    """The retry list holds what sync can take: a file of a kind the channel's new filter
    leaves out could never be tried, and would be listed as owed for ever."""
    two = app.fake_api.histories[A.id][2].id  # A-two.mp4
    app.fake_manager.fail.add(two)
    await download(app)
    post(app, doc("A-notes.pdf", "Slides", size=5))
    await download(app, media_filter=MediaFilter.from_choices(["pdf"]))
    assert state(app).filter == StandingFilter(types=("pdf",)) and state(app).retry == ()
    assert says(
        app,
        "1 file an earlier download could not get is not of the kinds this download takes (pdf): "
        "sync no longer tries it. Download it from the channel page if you still want it.",
    )


# ─── a file that keeps failing is given up on ─────────────────


async def test_a_file_that_keeps_failing_is_given_up_on_and_said_once(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """A file that failed for ever made its channel "failed" on every scheduled run, which
    hid the real failures."""
    await download(app)
    (bad,) = post(app, clip("A-bad.mp4"))
    app.fake_manager.fail.add(bad)
    for attempt in range(1, sync.GIVE_UP_AFTER):
        report = await one(app)
        assert report.status is SyncStatus.FAILED and exit_code([report]) == EXIT_ERROR
        assert (state(app).retry, state(app).attempts) == ((bad,), {bad: attempt})

    report = await one(app)  # the fifth round in which it fails
    assert app.fake_manager.runs[-1] == [bad]
    assert (report.status, report.failed, report.given_up) == (SyncStatus.UP_TO_DATE, 0, 1)
    assert exit_code([report]) == EXIT_OK
    assert (state(app).retry, state(app).attempts, state(app).given_up) == ((), {}, (bad,))
    said = (
        "Gave up on 1 file after 5 attempts: Intro/A-bad.mp4. Download it from the channel page if "
        "you still want it."
    )
    assert says(app, said) and "up to date" in table_text([report])  # not failed

    runs = len(app.fake_manager.runs)
    again = await one(app)
    assert (again.status, again.given_up, len(app.fake_manager.runs)) == (SyncStatus.UP_TO_DATE, 0, runs)
    assert squeezed(output(app)).count(squeezed(said)) == 1  # said once
    app.console.print(list_table([channel(app)]))
    assert says(app, "gave up on 1 file")

    # Downloaded from the channel page, it is neither owed nor given up any more.
    app.fake_manager.fail.clear()
    await page(monkeypatch, app, ("select", "all"), ("confirm", True), ("select", BACK))
    assert app.fake_manager.runs[-1] == [bad]
    assert (state(app).retry, state(app).given_up) == ((), ())


async def give_up_on_a_new_file(app: FakeApp) -> int:
    """A new post whose file fails in every round, until sync gives up on it."""
    await download(app)
    (bad,) = post(app, clip("A-bad.mp4"))
    app.fake_manager.fail.add(bad)
    for _ in range(sync.GIVE_UP_AFTER):
        await one(app)
    assert state(app).given_up == (bad,)
    return bad


async def test_a_download_that_tries_a_given_up_file_again_owes_it_afresh(app: FakeApp) -> None:
    bad = await give_up_on_a_new_file(app)
    await download(app)  # `tgdl download CHAT --yes`: everything pending, A-bad.mp4 too
    assert app.fake_manager.runs[-1] == [bad]
    assert (state(app).retry, state(app).attempts, state(app).given_up) == ((bad,), {}, ())
    assert (await one(app)).status is SyncStatus.FAILED  # tried again, counted from one
    assert state(app).attempts == {bad: 1}


async def test_a_link_to_the_post_of_a_given_up_file_clears_it(app: FakeApp) -> None:
    """`tgdl download <link to its post>` is a one-off, but the file it gets is not owed or
    given up any more."""
    bad = await give_up_on_a_new_file(app)
    app.fake_manager.fail.clear()
    mark = state(app).mark
    await download(app, only=Selection.of_messages([bad]))
    assert app.fake_manager.runs[-1] == [bad]
    assert (state(app).given_up, state(app).mark) == ((), mark)


async def test_a_round_that_could_not_really_try_counts_no_attempt(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """No connection or a session error, a refusal for lack of space, a run stopped by a
    limit of the drive, an interruption: the file was not given its chance."""
    from tgdl.app import DownloadOutcome
    from tgdl.ops import space

    await download(app)
    (bad,) = post(app, clip("A-bad.mp4"))
    app.fake_manager.fail.add(bad)
    assert (await one(app)).status is SyncStatus.FAILED
    assert state(app).attempts == {bad: 1}

    async def offline(chat_id: int, message_id: int) -> Any:
        raise ConnectionError("network is down")

    with pytest.MonkeyPatch.context() as patch:  # Telegram cannot say whether it is there
        patch.setattr(app.fake_api, "get_message", offline)
        assert (await one(app)).status is SyncStatus.FAILED
    with pytest.MonkeyPatch.context() as patch:  # no room
        patch.setattr(space, "disk_volume", lambda path: space.Volume(key="full", free=1))
        assert (await one(app)).status is SyncStatus.FAILED
    real = app.download

    async def stopped(chat_id: int, entries: Any) -> DownloadOutcome:
        outcome = await real(chat_id, entries)
        outcome.stopped = "The uploads were stopped: the daily limit of Google Drive."
        return outcome

    async def interrupted(chat_id: int, entries: Any) -> DownloadOutcome:
        outcome = await real(chat_id, entries)
        outcome.cancelled = True
        return outcome

    for replacement in (stopped, interrupted):
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(app, "download", replacement)
            await one(app)
    assert (state(app).retry, state(app).attempts) == ((bad,), {bad: 1})


# ─── an interrupted download is said ──────────────────────────

STOPPED = (
    "The last download of this channel was stopped with 2 files to go; sync does not take them: "
    "continue from the channel page or with `tgdl download`."
)


async def test_a_download_stopped_with_ctrl_c_is_said_by_sync(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """Stopping was the user's decision, so sync does not take the files the download did
    not get to; but the next sync said "up to date" and nothing else."""
    manager = app.fake_manager = FakeManager(block=True)  # waits at its second file for cancel()
    app.interrupts.install()
    try:
        task = asyncio.create_task(download(app))
        while not manager.runs:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        app.interrupts.dispatch()  # Ctrl+C: stop now
        flow = await task
    finally:
        app.interrupts.uninstall()
    (outcome,) = flow.outcomes
    assert outcome.cancelled and state(app).unfinished == tuple(sorted(e.msg.id for e in outcome.not_started))

    app.fake_manager = FakeManager()
    report = await one(app)
    assert report.status is SyncStatus.UP_TO_DATE and app.fake_manager.runs == []
    assert says(app, STOPPED) and STOPPED in report.notices
    app.console.print(overview([], set(), [report], [], []))  # the menu's page
    assert says(app, f"Channel A: {STOPPED}")
    app.console.print(list_table([channel(app)]), *list_notes([channel(app)]))
    assert squeezed(output(app)).count(squeezed(STOPPED)) == 3  # the round, the menu, --list

    # A download that completes is the last one now.
    await page(monkeypatch, app, ("select", "all"), ("confirm", True), ("select", BACK))
    assert state(app).unfinished == () and channel(app).unfinished == 0
    assert (await one(app)).notices == []


class CrashingManager(FakeManager):
    """Downloads the first file, then the process dies (a kill, a crash, a power cut)."""

    async def run(
        self, jobs: Sequence[DownloadJob], on_event: Callable[[DownloadEvent], None] | None = None
    ) -> DownloadReport:
        await super().run(jobs[:1], on_event)
        raise RuntimeError("the process was killed")


async def test_a_download_that_never_ended_is_said_too(app: FakeApp) -> None:
    app.fake_manager = CrashingManager()
    with pytest.raises(RuntimeError):
        await download(app)
    assert on_disk(app) == ["A-one.mp4"]
    app.fake_manager = FakeManager()
    report = await one(app)
    assert report.status is SyncStatus.UP_TO_DATE and STOPPED in report.notices


# ─── a one-off download does not follow a channel ─────────────


async def run(app: FakeApp, options: SyncOptions) -> int:
    """`tgdl sync ...` as `main` runs it."""
    return await app.run(lambda a: sync_command(a, options))


NOT_FOLLOWED = (
    "Channel A: not followed — only some of its posts were downloaded (a link to a post, "
    "--messages, --since, --until or --pinned), so `tgdl sync` leaves it out. `tgdl sync --resume "
    "CHAT`, or any download of it that is not one of those, makes sync keep it up to date."
)


async def test_one_post_of_a_new_channel_does_not_follow_it(app: FakeApp) -> None:
    """`tgdl download <link to one post>` on a channel never downloaded left a downloaded file
    and no sync state: the next `tgdl sync` took the channel for one downloaded before sync
    existed and took everything new from it."""
    two = app.fake_api.histories[A.id][2].id
    await download(app, only=Selection.of_messages([two]))
    assert on_disk(app) == ["A-two.mp4"]
    assert (state(app).followed, state(app).mark) == (False, None)
    (fresh,) = post(app, clip("A-new.mp4"))

    assert await run(app, SyncOptions()) == EXIT_OK
    assert app.fake_manager.runs == [[two]]  # nothing taken
    assert says(app, "1 channel not followed left out: Channel A")
    assert await run(app, SyncOptions(show_list=True)) == EXIT_OK
    assert says(app, NOT_FOLLOWED)
    app.console.print(list_table([channel(app)]))
    assert says(app, "not followed") and "paused" not in squeezed(list_table_text(app))

    # Named, it is synced once, from the history it was last seen with; it stays not followed.
    assert await run(app, SyncOptions(chats=("Channel A",), dry_run=True)) == EXIT_OK
    assert says(app, "First sync of this channel: only some of its posts had been downloaded")

    assert await run(app, SyncOptions(resume=("Channel A",))) == EXIT_OK
    assert says(
        app,
        f"Followed: Channel A — `tgdl sync` keeps it up to date from now on: it takes the files of the "
        f"messages after {when(DATE)}, the newest one tgdl has seen in it, with this filter: video (the "
        "kinds of files already downloaded).",
    )
    slides = app.fake_api.histories[A.id][3].id  # the newest message when the post was downloaded
    assert (state(app).followed, state(app).mark, state(app).origin) == (True, slides, sync.ORIGIN_HISTORY)
    assert await run(app, SyncOptions()) == EXIT_OK
    assert app.fake_manager.runs[-1] == [fresh]


def list_table_text(app: FakeApp) -> str:
    from ui_fakes import console_text, make_console

    console = make_console(300)
    console.print(list_table([channel(app)]))
    return console_text(console)


async def test_the_menu_leaves_a_channel_that_is_not_followed_out(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    from sync_helpers import B

    from tgdl.ui.flows import sync_flow

    await download(app, only=Selection.of_messages([app.fake_api.histories[A.id][2].id]))
    await download(app, B)
    post(app, clip("A-new.mp4"))
    ScriptedPrompts(monkeypatch, [])
    reports = await sync_flow(app)
    assert [r.title for r in reports] == ["Channel B"]
    assert says(app, "1 channel not followed left out: Channel A")


async def test_an_ordinary_download_follows_a_channel_a_one_off_did_not(app: FakeApp) -> None:
    two = app.fake_api.histories[A.id][2].id
    await download(app, only=Selection.of_messages([two]))
    await download(app, media_filter=MediaFilter.from_choices(["video"]))
    assert (state(app).followed, state(app).mark, state(app).filter) == (
        True,
        newest(app),
        StandingFilter(types=("video",)),
    )
    (fresh,) = post(app, clip("A-new.mp4"))
    assert (await one(app)).status is SyncStatus.UPDATED and app.fake_manager.runs[-1] == [fresh]


async def test_a_one_off_leaves_a_channel_downloaded_before_sync_existed_followed(app: FakeApp) -> None:
    """Files were downloaded from it before (by a version without sync): it is still a channel
    sync keeps up to date, from the history it was last seen with."""
    from tgdl import sync as rules

    await download(app)
    rules.state_path(out_dir(app) / ".tgdl").unlink()
    (fresh,) = post(app, clip("A-new.mp4"))
    await download(app, only=Selection.of_messages([fresh]))
    assert not rules.state_path(out_dir(app) / ".tgdl").exists()
    assert channel(app).candidate and channel(app).state.followed


# ─── offline writers and a running sync ───────────────────────

SYNC_HOLDER = {"pid": 4242, "command": "tgdl sync", "started": "2026-12-14 21:03:10"}
BUSY = (
    "another tgdl is working in this library right now (tgdl sync, process 4242, since "
    "2026-12-14 21:03:10): try again when it ends."
)


class RunningSync:
    """Another tgdl, a scheduled `tgdl sync`, holds the lock of the data folder."""

    def __init__(self, app: FakeApp) -> None:
        from tgdl.store.lock import LOCK_FILE_NAME, FileLock

        self.lock = FileLock(app.settings.data_dir / LOCK_FILE_NAME)

    def __enter__(self) -> RunningSync:
        assert self.lock.acquire(SYNC_HOLDER)
        return self

    def __exit__(self, *exc: object) -> None:
        self.lock.release()


async def test_pausing_while_a_round_runs_is_refused_and_loses_nothing(app: FakeApp) -> None:
    """`--pause` read sync.json, a round finishing wrote it, `--pause` wrote it back: the
    round's mark and retry list were lost (or the pause was)."""
    await download(app)
    await app.close()
    before = (out_dir(app) / ".tgdl" / "sync.json").read_bytes()
    with RunningSync(app):
        assert await run(app, SyncOptions(pause=("Channel A",))) == EXIT_BUSY
        assert await run(app, SyncOptions(show_list=True)) == EXIT_OK  # read-only: no lock
    assert says(app, "Error: A" + BUSY[1:]) and (out_dir(app) / ".tgdl" / "sync.json").read_bytes() == before
    assert await run(app, SyncOptions(pause=("Channel A",))) == EXIT_OK and state(app).paused


async def test_the_menu_does_not_rearrange_a_channel_a_sync_is_writing_to(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """The channel opened from its cached history (offline: no Telegram session, so no lock)
    while a scheduled sync downloads into it: arranging the folders, moving files or verifying
    would rewrite the folder and the manifest under the sync."""
    await download(app)
    await app.close()
    meta_dir = out_dir(app) / ".tgdl"
    before = {p.name: p.read_bytes() for p in meta_dir.iterdir() if p.is_file()}
    rename = [{"op": "rename_dir", "path": ["Intro"], "name": "Start here"}]
    ScriptedPrompts(
        monkeypatch,
        [("select", "arrange"), ("select", "verify"), ("select", "export"), ("select", BACK)],
    )
    with RunningSync(app):
        flow = ChannelFlow(app, A, media_filter=MediaFilter.all(), history_mode=HistoryMode.CACHE)
        await flow.run()
    assert says(app, "Not done: " + BUSY)
    assert {p.name: p.read_bytes() for p in meta_dir.iterdir() if p.is_file()} == before
    assert not (meta_dir / "arrangement.json").exists()

    # Once it ended, the same page works.
    ScriptedPrompts(
        monkeypatch,
        [
            ("select", "arrange"),
            ("tree", tree_pick(confirmed=False, ops=rename)),
            ("confirm", True),  # move the downloaded files to the new folders
            ("select", BACK),
        ],
    )
    await ChannelFlow(app, A, media_filter=MediaFilter.all(), history_mode=HistoryMode.CACHE).run()
    assert (meta_dir / "arrangement.json").is_file() and (out_dir(app) / "Start here").is_dir()


async def test_export_and_verify_wait_for_the_running_sync(app: FakeApp) -> None:
    from argparse import Namespace

    from tgdl import cli

    await download(app)
    await app.close()
    before = sorted(p.name for p in out_dir(app).iterdir())
    args = Namespace(chat="Channel A", format=["md"], refresh=False, strategy=None, types=None, fix=False)
    with RunningSync(app):
        assert await app.run(lambda a: cli.cmd_export(a, args)) == EXIT_BUSY
        assert await app.run(lambda a: cli.cmd_verify(a, args)) == EXIT_BUSY
    assert sorted(p.name for p in out_dir(app).iterdir()) == before
    assert await app.run(lambda a: cli.cmd_export(a, args)) == EXIT_OK
    assert "INDEX.md" in [p.name for p in out_dir(app).iterdir()]


# ─── boundaries no test guarded ───────────────────────────────


async def test_a_file_at_the_deduced_mark_is_an_older_file_left_pending(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """`SyncFlow._skipped` counts the files up to the mark, the mark included: the newest
    message of the history the channel was last seen with is old too."""
    (extra,) = post(app, clip("A-extra.mp4"))  # the newest message, a video left out
    ScriptedPrompts(
        monkeypatch,
        [("select", "pick"), ("tree", tree_pick("A-one.mp4")), ("confirm", True), ("select", BACK)],
    )
    await ChannelFlow(app, A, media_filter=MediaFilter.from_choices(["video"])).run()
    sync.state_path(out_dir(app) / ".tgdl").unlink()  # as an earlier version left it
    assert channel(app).mark is not None and channel(app).mark.id == extra  # type: ignore[union-attr]
    (fresh,) = post(app, clip("A-fresh.mp4"))
    report = await one(app)
    assert report.first and app.fake_manager.runs[-1] == [fresh]
    assert says(app, "2 older files of that filter were never downloaded and stay pending")


async def test_a_failed_file_at_the_mark_counts_as_failed_before(app: FakeApp) -> None:
    """`report.retried` counts the owed files up to the mark, the mark included: the newest
    message of a download's history can be the file that failed."""
    slides = app.fake_api.histories[A.id][3].id  # the newest message
    app.fake_manager.fail.add(slides)
    await download(app)
    assert (state(app).mark, state(app).retry) == (slides, (slides,))
    app.fake_manager.fail.clear()
    report = await one(app)
    assert (report.new_files, report.retried) == (1, 1)
    assert says(app, "1 file (~50 B) to download, 1 of them failed before")


async def test_a_choice_that_was_not_the_selection_is_not_kept_when_its_extra_files_never_started(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """The page opens with `--name "*one*"` chosen and the user adds a file in the tree; the
    download is stopped before that file starts. The download was not the selection, so the
    name pattern does not become the channel's filter: the files not started count as chosen."""
    ScriptedPrompts(
        monkeypatch,
        [
            ("select", "pick"),
            ("tree", tree_pick("A-slides.pdf", keep=True)),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    manager = app.fake_manager = FakeManager(block=True)  # waits at its second file for cancel()
    app.interrupts.install()
    try:
        task = asyncio.create_task(
            ChannelFlow(app, A, media_filter=MediaFilter.all(), only=Selection(names=("*one*",))).run()
        )
        while not manager.runs:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        app.interrupts.dispatch()  # Ctrl+C: A-slides.pdf never starts
        await task
    finally:
        app.interrupts.uninstall()
    assert on_disk(app) == ["A-one.mp4"]
    assert state(app).filter == StandingFilter()  # every file, no name pattern


# ─── a channel folder sync cannot read ────────────────────────


async def test_a_channel_with_a_state_and_no_history_cache_is_listed_as_a_problem(app: FakeApp) -> None:
    """It was skipped without a word: by `--list` and by every round."""
    from sync_helpers import B

    await download(app)
    await download(app, B)
    (out_dir(app) / ".tgdl" / "messages.json").unlink()
    post(app, clip("A-new.mp4"))
    said = (
        f"{out_dir(app)}: it has .tgdl/sync.json but no history cache (.tgdl/messages.json), so "
        "sync cannot read it and leaves it out. Open the channel once (the menu, or `tgdl download`) "
        "to fetch its history again."
    )
    assert await run(app, SyncOptions(show_list=True)) == EXIT_OK
    assert says(app, said)
    assert await run(app, SyncOptions()) == EXIT_ERROR  # Channel B is up to date; A was not synced
    assert squeezed(output(app)).count(squeezed(said)) == 2


# ─── tgdl status tells the same ───────────────────────────────


def status_of(app: FakeApp, chat: Any = A) -> tuple[Any, str]:
    """`tgdl status CHAT`: the channel's details, and its page as text."""
    from ui_fakes import console_text, make_console

    from tgdl import library as lib
    from tgdl.ui.flows.status import details_view

    channel = lib.read_library(app.settings.export_dir).find(chat.id)
    assert channel is not None
    details = lib.channel_details(channel)
    console = make_console(300)
    console.print(details_view(details))
    return details, console_text(console)


async def test_status_tells_given_up_stopped_and_not_followed_apart(app: FakeApp) -> None:
    from sync_helpers import B, C

    from tgdl import library as lib

    bad = await give_up_on_a_new_file(app)  # Channel A
    details, page = status_of(app)
    assert (details.status.given_up, details.status.failed, details.status.sync) == (
        (bad,),
        1,
        lib.SyncMode.ACTIVE,
    )
    history = details.history
    assert history is not None and (history.wanted, history.for_sync, history.given_up) == (1, 0, 1)
    row = lib.channel_json(details.status)
    assert (row["files"]["given_up"], row["files"]["failed"], row["sync"]["followed"]) == (1, 1, True)
    assert "1 given up on by `tgdl sync` after failing in 5 rounds" in " ".join(page.split())

    manager = app.fake_manager = FakeManager(block=True)  # Channel B: stopped after its first file
    app.interrupts.install()
    try:
        task = asyncio.create_task(download(app, B))
        while not manager.runs:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        app.interrupts.dispatch()
        await task
    finally:
        app.interrupts.uninstall()
    details, page = status_of(app, B)
    assert (
        details.status.unfinished == 2
        and lib.channel_json(details.status)["sync"]["stopped_download_left"] == 2
    )
    assert "The last download of this channel was stopped with 2 files to go" in " ".join(page.split())

    app.fake_manager = FakeManager()  # Channel C: one post, never downloaded before
    await download(app, C, only=Selection.of_messages([app.fake_api.histories[C.id][1].id]))
    details, page = status_of(app, C)
    assert details.status.sync is lib.SyncMode.NOT_FOLLOWED
    assert lib.channel_json(details.status)["sync"] == {
        "state": "not_followed",
        "mark": None,
        "mark_date": None,
        "filter": None,
        "followed": False,
        "stopped_download_left": 0,
    }
    assert "not followed: only some of its posts were downloaded" in " ".join(page.split())
    from ui_fakes import console_text, make_console

    from tgdl.ui.flows.status import channels_table

    console = make_console(300)
    console.print(channels_table(lib.read_library(app.settings.export_dir).channels))
    rows = {line.split()[1]: line for line in console_text(console).splitlines() if "Channel" in line}
    assert "1 given up" in rows["A"] and "not followed" in rows["C"] and "paused" not in rows["C"]
