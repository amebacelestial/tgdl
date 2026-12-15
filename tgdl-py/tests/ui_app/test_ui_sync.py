"""Keeping downloaded channels up to date: `SyncFlow` and `sync_round` with fake TDLib,
pipeline and downloader. What a download leaves behind (the mark, the standing filter) and
what a sync round then takes."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest
from sync_helpers import (
    CHATS,
    DATE,
    VIDEO,
    A,
    B,
    C,
    channel,
    channels,
    clip,
    download,
    make_app,
    meta,
    newest,
    on_disk,
    one,
    out_dir,
    output,
    post,
    says,
    snapshot,
    state,
    table_text,
)
from ui_fakes import (
    FakeApi,
    FakeApp,
    FakeManager,
    ScriptedPrompts,
    chats,
    install_fake_pipeline,
    make_settings,
    tree_pick,
)

from factories import doc, text, video
from tgdl import sync
from tgdl.app import EXIT_ERROR, EXIT_INTERRUPTED, EXIT_OK
from tgdl.downloader.manager import DownloadEvent, DownloadEventKind, DownloadJob, DownloadReport
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Message
from tgdl.selection import Selection, parse_since, post_number
from tgdl.sync import StandingFilter
from tgdl.ui.flows import ChannelFlow, SyncFlow, SyncReport, SyncStatus, sync_round
from tgdl.ui.flows.sync import first_sync_text, short_reason, when
from tgdl.ui.flows.sync_cli import exit_code
from tgdl.ui.prompts import BACK


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    return make_app(monkeypatch, tmp_path)


# ─── what a download leaves behind (rules 2 and 5) ────────────


async def test_a_download_leaves_the_mark_and_its_filter(app: FakeApp) -> None:
    assert sync.sync_channels(app.settings.export_dir) == []
    await download(app, media_filter=VIDEO)
    left = state(app)
    # The newest message of the history, whether it was downloaded or not (here: the pdf).
    assert (left.mark, left.origin) == (newest(app), sync.ORIGIN_DOWNLOAD)
    assert left.filter == StandingFilter(types=("video",)) and not left.paused
    found = channel(app)
    assert found.candidate and found.mark is not None and found.mark.stored
    assert (found.title, found.on_drive, found.destination) == ("Channel A", False, str(out_dir(app)))


async def test_a_download_with_failures_moves_the_mark_and_leaves_them_to_sync(app: FakeApp) -> None:
    broken = app.fake_api.histories[A.id][2].id
    app.fake_manager.fail.add(broken)
    flow = await download(app)
    assert flow.outcomes and list(flow.outcomes[0].failed) == [broken]
    assert state(app).mark == newest(app) and state(app).retry == (broken,)

    # A failure is not a choice: the next sync tries the file again, below the mark.
    app.fake_manager.fail.clear()
    (fresh,) = post(app, clip("A-three.mp4"))
    report = await one(app)
    assert app.fake_manager.runs[-1] == [broken, fresh]
    assert (report.new_files, report.retried, report.status) == (2, 1, SyncStatus.UPDATED)
    assert says(app, "2 files (~90 B) to download, 1 of them failed before · 1 new message since")
    assert (state(app).mark, state(app).retry) == (newest(app), ())


async def test_a_cancelled_download_leaves_what_it_did_not_start(app: FakeApp) -> None:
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
    assert flow.outcomes[0].cancelled and flow.outcomes[0].not_started
    # Started, so the choice stands; stopping was the user's decision, not a failure.
    assert (state(app).mark, state(app).retry) == (newest(app), ())
    app.fake_manager = FakeManager()
    assert (await one(app)).status is SyncStatus.UP_TO_DATE


async def test_the_options_of_a_download_become_the_standing_filter(app: FakeApp) -> None:
    await download(app, media_filter=VIDEO, only=Selection(names=("*.mp4",), max_size=100))
    assert state(app).filter == StandingFilter(types=("video",), names=("*.mp4",), max_size=100)

    nothing = Selection(names=("*.mp4",), messages=((1, 2),))
    await download(app, B, media_filter=VIDEO, only=nothing)  # no file matches: no download
    assert not sync.state_path(meta(app, B)).exists()

    # Dates or messages are a part of the channel for once: nothing of it is kept, and the
    # channel, never downloaded before, is not followed (rule 8); named or resumed, it
    # starts from what it had when it was downloaded (rule 3).
    one_off = Selection(names=("*.mp4",), since=parse_since("2020-01-01"))
    await download(app, C, media_filter=VIDEO, only=one_off)
    assert on_disk(app, C) == ["C-one.mp4", "C-two.mp4"]
    assert state(app, C) == sync.SyncState(followed=False, updated_at=state(app, C).updated_at)
    found = channel(app, C)
    assert found.candidate and found.mark is not None and not found.mark.stored and not found.followed


async def test_a_download_of_some_messages_leaves_sync_as_it_was(app: FakeApp) -> None:
    """`tgdl download CHAT --messages N --yes`, or a link to one post: the channel's newer
    posts were not offered, so the next sync still takes them."""
    await download(app, media_filter=VIDEO)
    before = sync.state_path(meta(app)).read_bytes()
    number = post_number(app.fake_api.histories[A.id][3].id)  # --messages N
    fresh = post(app, clip("A-three.mp4"), clip("A-four.mp4"))

    await download(app, media_filter=MediaFilter.all(), only=Selection(messages=((number, number),)))
    assert "A-slides.pdf" in on_disk(app)
    linked = Selection.of_messages([fresh[0]])  # what a link to a post selects
    await download(app, media_filter=MediaFilter.all(), only=linked)
    assert "A-three.mp4" in on_disk(app)
    assert sync.state_path(meta(app)).read_bytes() == before  # mark, filter and retry list as they were

    report = await one(app)
    assert app.fake_manager.runs[-1] == [fresh[1]]  # A-three.mp4 is there already
    assert (report.new_messages, report.status) == (2, SyncStatus.UPDATED)
    assert state(app).filter == StandingFilter(types=("video",))


async def test_a_download_that_never_started_leaves_nothing(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    script = ScriptedPrompts(monkeypatch, [("select", "all"), ("confirm", False), ("select", BACK)])
    await ChannelFlow(app, A, media_filter=MediaFilter.all()).run()
    assert not script.answers and app.fake_manager.runs == []
    assert not sync.state_path(meta(app)).exists()
    assert not channel(app).candidate  # known, but nothing was downloaded: sync leaves it alone
    assert channels(app) == []


async def test_a_download_from_the_channel_page_counts(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    ScriptedPrompts(monkeypatch, [("select", "all"), ("confirm", True), ("select", BACK)])
    await ChannelFlow(app, A, media_filter=VIDEO).run()
    assert (state(app).mark, state(app).filter) == (newest(app), StandingFilter(types=("video",)))


async def test_a_selection_that_was_changed_on_the_page_is_not_a_standing_option(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    # The page opens with --name "*.pdf" chosen; the user picks a video in the tree instead.
    ScriptedPrompts(
        monkeypatch,
        [("select", "pick"), ("tree", tree_pick("A-one.mp4")), ("confirm", True), ("select", BACK)],
    )
    await ChannelFlow(app, A, media_filter=MediaFilter.all(), only=Selection(names=("*.pdf",))).run()
    assert on_disk(app) == ["A-one.mp4"]
    assert state(app).filter == StandingFilter()  # every file, no name pattern


# ─── what a round takes (rules 1, 4 and 5) ────────────────────


async def test_sync_downloads_what_came_in_after_the_last_download(app: FakeApp) -> None:
    await download(app)
    before = newest(app)
    assert await one(app) == SyncReport(channel(app), filter="every file")  # nothing new at all
    new = post(app, text("Intro news"), clip("A-three.mp4", 10), doc("A-notes.pdf", "Slides", size=5))
    report = await one(app)
    assert app.fake_manager.runs[-1] == new[1:]
    assert (report.new_messages, report.new_files, report.size) == (3, 2, 15)
    assert (report.downloaded, report.failed, report.status) == (2, 0, SyncStatus.UPDATED)
    assert report.paths == ["Intro/A-three.mp4", "Slides/A-notes.pdf"]
    assert on_disk(app) == ["A-notes.pdf", "A-one.mp4", "A-slides.pdf", "A-three.mp4", "A-two.mp4"]
    assert (state(app).mark, state(app).origin) == (newest(app), sync.ORIGIN_SYNC)
    # Only the new messages were asked of Telegram.
    assert app.fake_api.fetch_calls[-2:] == [(A.id, before), (A.id, before)]
    assert says(app, f"2 new files (~15 B) to download · 3 new messages since {when(DATE)} · every file")
    assert says(app, "2/2 downloaded")


async def test_a_partial_choice_is_respected(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    ScriptedPrompts(
        monkeypatch,
        [("select", "pick"), ("tree", tree_pick("A-one.mp4")), ("confirm", True), ("select", BACK)],
    )
    await ChannelFlow(app, A, media_filter=MediaFilter.all()).run()
    assert on_disk(app) == ["A-one.mp4"]

    (new,) = post(app, clip("A-three.mp4"))
    report = await one(app)
    assert app.fake_manager.runs[-1] == [new] and report.new_files == 1
    # What was left out then stays out: it is older than the mark.
    assert on_disk(app) == ["A-one.mp4", "A-three.mp4"]
    assert (await one(app)).status is SyncStatus.UP_TO_DATE


async def test_the_standing_filter_is_applied(app: FakeApp) -> None:
    await download(app, media_filter=VIDEO, only=Selection(names=("*.mp4",), max_size=100))
    assert on_disk(app) == ["A-two.mp4"]  # A-one.mp4 is over the limit
    new = post(
        app,
        clip("A-three.mp4", 10),
        clip("A-four.mkv", 10),  # not the name
        clip("A-five.mp4", 500),  # over the size limit
        doc("A-notes.pdf", "Slides", size=5),  # not the type
    )
    report = await one(app)
    assert app.fake_manager.runs[-1] == [new[0]]
    assert (report.new_messages, report.new_files, report.downloaded) == (4, 1, 1)
    assert report.filter == 'video · name "*.mp4" · up to 100 B'
    assert on_disk(app) == ["A-three.mp4", "A-two.mp4"]
    assert state(app).mark == newest(app)  # what the filter leaves out is settled too
    assert state(app).filter == StandingFilter(types=("video",), names=("*.mp4",), max_size=100)


async def test_command_line_options_hold_for_one_run_and_move_no_mark(app: FakeApp) -> None:
    await download(app, media_filter=VIDEO)
    mark = state(app).mark
    film, notes = post(app, clip("A-three.mp4"), doc("A-notes.pdf", "Slides", size=5))

    report = await one(app, types=MediaFilter.from_choices(["pdf"]))
    assert app.fake_manager.runs[-1] == [notes]  # the old A-slides.pdf is below the mark
    assert (report.status, report.filter) == (SyncStatus.UPDATED, "pdf")
    assert state(app).mark == mark and state(app).filter == StandingFilter(types=("video",))
    assert says(app, "This run had options of its own, so the mark was not moved")

    # Had the mark moved, the video would never be taken.
    report = await one(app)
    assert app.fake_manager.runs[-1] == [film] and report.filter == "video"
    assert state(app).mark == newest(app)

    # A selection option of the command line: the same.
    extra, _ = post(app, clip("A-extra.mp4"), clip("A-other.mp4"))
    mark = state(app).mark
    report = await one(app, options=Selection(names=("*extra*",)))
    assert app.fake_manager.runs[-1] == [extra] and report.filter == 'video · name "*extra*"'
    assert state(app).mark == mark
    assert (await one(app)).new_files == 1  # A-other.mp4


async def test_failed_files_are_owed_and_tried_again(app: FakeApp) -> None:
    await download(app)
    bad, _ = post(app, clip("A-three.mp4"), clip("A-four.mp4"))
    app.fake_manager.fail.add(bad)

    report = await one(app)
    assert (report.new_files, report.downloaded, report.failed) == (2, 1, 1)
    assert (report.status, report.error) == (SyncStatus.FAILED, "1 of 2 files not downloaded")
    # The mark moves on all the same: the file that failed is owed, not held up by the mark.
    assert (state(app).mark, state(app).retry) == (newest(app), (bad,))
    assert says(app, "1 file could not be downloaded: the next sync tries again.")
    assert exit_code([report]) == EXIT_ERROR

    app.fake_manager.fail.clear()
    report = await one(app)
    assert app.fake_manager.runs[-1] == [bad]  # the other one is there already
    assert (report.status, report.downloaded, report.retried) == (SyncStatus.UPDATED, 1, 1)
    assert state(app).retry == () and exit_code([report]) == EXIT_OK


async def test_messages_without_files_move_the_mark(app: FakeApp) -> None:
    await download(app)
    post(app, text("Intro news"), text("Intro more news"))
    report = await one(app)
    assert (report.new_messages, report.new_files, report.status) == (2, 0, SyncStatus.UP_TO_DATE)
    assert state(app).mark == newest(app)
    assert says(app, f"Up to date: 2 new messages since {when(DATE)}, no file to download")
    assert (await one(app)).new_messages == 0


# ─── channels downloaded before sync existed (rule 3) ─────────


async def older_channel(app: FakeApp, chat: Any = A, **kw: Any) -> None:
    """A channel as an earlier version left it: files and a manifest, no sync state."""
    await download(app, chat, **kw)
    sync.state_path(meta(app, chat)).unlink()


async def test_the_first_sync_starts_after_the_history_the_channel_was_last_seen_with(app: FakeApp) -> None:
    slides = app.fake_api.histories[A.id][3]
    await older_channel(app, media_filter=VIDEO)
    found = channel(app)
    assert found.candidate and found.mark == sync.Mark(slides.id, DATE, sync.ORIGIN_HISTORY, False)
    assert found.standing == StandingFilter(types=("video",), inferred=True)

    film, _ = post(app, clip("A-three.mp4"), doc("A-notes.pdf", "Slides", size=5))
    report = await one(app)
    assert report.first and app.fake_manager.runs[-1] == [film]  # videos only: what it already has
    assert report.new_messages == 2
    assert first_sync_text(found.mark, found.standing) == (
        "First sync of this channel: it was downloaded before sync existed, so sync takes the files "
        f"of the messages after {when(DATE)}, the newest one tgdl had seen in it, with this filter: "
        "video (the kinds of files already downloaded). A download from the channel page or "
        "`tgdl download` sets both from then on."
    )
    assert says(app, first_sync_text(found.mark, found.standing))
    # It is written down: from now on the channel has a mark and a filter of its own.
    left = state(app)
    assert (left.mark, left.origin) == (newest(app), sync.ORIGIN_SYNC)
    assert left.filter == StandingFilter(types=("video",), inferred=True)
    assert not (await one(app)).first


async def test_the_first_sync_respects_an_earlier_partial_choice(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """The newest downloaded file is not the mark: what was left out after it stays out."""
    ScriptedPrompts(
        monkeypatch,
        [("select", "pick"), ("tree", tree_pick("A-one.mp4")), ("confirm", True), ("select", BACK)],
    )
    await ChannelFlow(app, A, media_filter=VIDEO).run()
    sync.state_path(meta(app)).unlink()  # as an earlier version left it
    (fresh,) = post(app, clip("A-three.mp4"))

    report = await one(app)
    assert app.fake_manager.runs[-1] == [fresh]  # not A-two.mp4, left out in the tree
    assert report.first and on_disk(app) == ["A-one.mp4", "A-three.mp4"]
    # The user is told what stays behind, so a file that should have come can still be had.
    assert says(
        app,
        "1 older file of that filter was never downloaded and stays pending: download it from the "
        "channel page if you want it.",
    )
    assert (await one(app)).status is SyncStatus.UP_TO_DATE and not (await one(app)).first


async def test_a_first_sync_that_fails_owes_what_it_did_not_get(app: FakeApp) -> None:
    await older_channel(app)
    bad, *rest = post(app, clip("A-three.mp4"), clip("A-four.mp4"), clip("A-five.mp4"))
    app.fake_manager.fail.add(bad)
    report = await one(app)
    assert (report.downloaded, report.failed, report.first) == (2, 1, True)
    # The next run starts after A-five.mp4, and A-three.mp4 is owed: it is tried again.
    assert (state(app).mark, state(app).origin, state(app).retry) == (rest[-1], sync.ORIGIN_SYNC, (bad,))

    app.fake_manager.fail.clear()
    report = await one(app)
    assert app.fake_manager.runs[-1] == [bad] and not report.first
    assert state(app).mark == newest(app) == rest[-1] and state(app).retry == ()


async def test_the_deduced_mark_is_written_before_the_new_messages_are_fetched(app: FakeApp) -> None:
    """Checking an older channel and then not downloading (the menu's Back) must not let the
    new messages pass for the history the channel was last seen with."""
    await older_channel(app)
    (fresh,) = post(app, clip("A-three.mp4"))
    start = channel(app).mark
    assert start is not None and not start.stored
    flow = SyncFlow(app, channel(app))
    await flow.check()  # and nothing else
    assert [e.msg.id for e in flow.wanted] == [fresh]
    assert (state(app).mark, state(app).origin) == (start.id, sync.ORIGIN_HISTORY)
    again = SyncFlow(app, channel(app))
    await again.check()
    assert [e.msg.id for e in again.wanted] == [fresh]


async def test_a_channel_with_nothing_downloaded_is_refused(app: FakeApp) -> None:
    await app.load_channel(A)  # a history cache, as `tgdl export` leaves one
    found = channel(app)
    assert not found.candidate
    (report,) = await sync_round(app, [found])
    assert report.status is SyncStatus.FAILED and "Nothing was ever downloaded" in report.error
    assert app.fake_manager.runs == []


# ─── a dry run ────────────────────────────────────────────────


async def test_a_dry_run_changes_nothing(app: FakeApp) -> None:
    await download(app)
    await older_channel(app, B)  # its first sync would write the mark down
    names = [f"A-new{n}.mp4" for n in range(1, 8)]
    post(app, *(clip(name, 3) for name in names))
    post(app, clip("B-new.mp4", 4), chat=B)
    before = snapshot(app.settings.root)
    runs = list(app.fake_manager.runs)

    reports = await sync_round(app, channels(app), dry_run=True)
    assert snapshot(app.settings.root) == before
    assert app.fake_manager.runs == runs
    assert [(r.title, r.status, r.new_files, r.size, r.downloaded) for r in reports] == [
        ("Channel A", SyncStatus.PLANNED, 7, 21, 0),
        ("Channel B", SyncStatus.PLANNED, 1, 4, 0),
    ]
    assert exit_code(reports) == EXIT_OK
    out = output(app)
    assert says(app, "Would download 7 new files (~21 B) · 7 new messages since")
    assert says(app, f"to {out_dir(app)}")
    assert all(f"Intro/{name}" in out for name in names[:5])
    assert "A-new6.mp4" not in out and "… and 2 more" in out
    assert says(app, "First sync of this channel")
    table = table_text(reports, "Dry run summary")
    assert "would download 7 files (~21 B)" in table and "would download 1 file (~4 B)" in table

    # The real round then finds the same files.
    reports = await sync_round(app, channels(app))
    assert [(r.status, r.downloaded) for r in reports] == [(SyncStatus.UPDATED, 7), (SyncStatus.UPDATED, 1)]


# ─── a round over several channels ────────────────────────────


async def downloaded_three(app: FakeApp) -> None:
    for chat in CHATS:
        await download(app, chat)
        post(app, clip(f"{chat.title[-1]}-new.mp4", 10), chat=chat)


async def test_a_channel_that_does_not_fit_fails_and_the_others_go_on(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    from tgdl.ops import space

    await downloaded_three(app)
    mark = state(app, B).mark

    def volume(path: Path) -> space.Volume:
        tight = str(B.id) in str(path)
        return space.Volume(key="tight" if tight else "roomy", free=3 if tight else 1 << 40)

    monkeypatch.setattr(space, "disk_volume", volume)
    reports = await sync_round(app, channels(app))
    assert [(r.title, r.status, r.downloaded) for r in reports] == [
        ("Channel A", SyncStatus.UPDATED, 1),
        ("Channel B", SyncStatus.FAILED, 0),
        ("Channel C", SyncStatus.UPDATED, 1),
    ]
    assert reports[1].error.startswith("Not enough free space in")  # in full in its block
    assert says(app, f"Error: {reports[1].error}")
    # The summary stays short: the long text (a path, advice) was printed above it.
    assert "failed: not enough free space (see above)" in table_text(reports)
    assert "--no-space-check" not in table_text(reports)
    assert on_disk(app, B) == ["B-one.mp4", "B-slides.pdf", "B-two.mp4"]
    assert state(app, B).mark == mark and state(app, C).mark == newest(app, chat=C)
    assert exit_code(reports) == EXIT_ERROR

    app.space_check = False  # --no-space-check
    assert (await one(app, B)).status is SyncStatus.UPDATED


def test_the_summary_gives_the_first_sentence_of_an_error() -> None:
    assert (
        short_reason("Telegram error 400: CHAT_INVALID. Check the chat id.")
        == "Telegram error 400: CHAT_INVALID"
    )
    assert short_reason("x" * 100) == "x" * 69 + "…"
    assert short_reason("first line\nsecond line") == "first line"


async def test_a_channel_that_breaks_does_not_stop_the_round(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    await downloaded_three(app)
    fetch = app.fake_api.fetch_history

    async def broken(chat_id: int, **kw: Any) -> list[Message]:
        if chat_id == A.id:
            raise RuntimeError("history [gone] [/]")
        return await fetch(chat_id, **kw)

    monkeypatch.setattr(app.fake_api, "fetch_history", broken)
    reports = await sync_round(app, channels(app))
    assert [r.status for r in reports] == [SyncStatus.FAILED, SyncStatus.UPDATED, SyncStatus.UPDATED]
    assert reports[0].error == "RuntimeError: history [gone] [/]"
    assert "failed: RuntimeError: history [gone] [/]" in table_text(reports)
    assert "Unexpected error: RuntimeError: history [gone] [/]" in output(app)


async def test_ctrl_c_ends_the_round_and_the_next_one_takes_what_is_missing(app: FakeApp) -> None:
    await downloaded_three(app)
    more, last = post(app, clip("A-more.mp4"), clip("A-last.mp4"))
    manager = app.fake_manager = FakeManager(block=True)  # waits at its second file for cancel()
    app.interrupts.install()
    try:
        task = asyncio.create_task(sync_round(app, channels(app)))
        while not manager.runs:
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        app.interrupts.dispatch()  # Ctrl+C
        reports = await task
    finally:
        app.interrupts.uninstall()
    assert [(r.title, r.status, r.downloaded) for r in reports] == [("Channel A", SyncStatus.INTERRUPTED, 1)]
    assert exit_code(reports) == EXIT_INTERRUPTED
    assert "interrupted" in table_text(reports)
    # What the round did not get to is owed: the next sync takes it.
    assert (state(app).mark, state(app).retry) == (newest(app), (more, last))
    app.fake_manager = FakeManager()
    report = await one(app)
    assert app.fake_manager.runs[-1] == [more, last] and report.status is SyncStatus.UPDATED


async def test_the_session_default_does_not_move_a_channel_to_the_drive(app: FakeApp) -> None:
    await download(app)
    post(app, clip("A-three.mp4"))
    app.drive = True  # `"drive": true` in config.json, or the menu in drive mode
    report = await one(app)
    assert report.status is SyncStatus.UPDATED and "A-three.mp4" in on_disk(app)
    assert app.drive is True  # as it was


# ─── the output ───────────────────────────────────────────────


class ChattyManager(FakeManager):
    """Reports progress as a real download does: many times per file."""

    async def run(
        self, jobs: Sequence[DownloadJob], on_event: Callable[[DownloadEvent], None] | None = None
    ) -> DownloadReport:
        emit = on_event or (lambda e: None)
        for job in jobs:
            for step in range(2000):
                emit(DownloadEvent(DownloadEventKind.PROGRESS, job.key, downloaded=step, total=5000))
        return await super().run(jobs, on_event)


async def test_a_round_reads_well_in_a_log_file(app: FakeApp) -> None:
    """Not a terminal (a scheduled run, a redirected output): one compact block per channel
    and no progress bar redrawn thousands of times."""
    await downloaded_three(app)
    post(app, *(clip(f"A-extra{n}.mp4", 5000) for n in range(20)))
    app.fake_manager = ChattyManager()
    assert not app.console.is_terminal
    start = len(output(app).splitlines())

    reports = await sync_round(app, channels(app))
    assert [r.downloaded for r in reports] == [21, 1, 1]
    lines = [line for line in output(app).splitlines()[start:] if line.strip()]
    assert len(lines) <= 8 * len(CHATS), lines
    assert sum("Overall" in line for line in lines) == len(CHATS)  # the bar, once, when it ended
    raw = app.console.file.getvalue()  # type: ignore[attr-defined]
    assert "\r" not in raw and "\x1b" not in raw
    block = "\n".join(lines)
    assert "[1/3] Channel A" in block and "[3/3] Channel C" in block
    assert "21 new files (~97.7 KB) to download · 21 new messages since" in " ".join(block.split())
    assert "21/21 downloaded" in block

    table = table_text(reports)
    for word in ("Sync summary", "Channel", "New messages", "New files", "Downloaded", "Failed", "Result"):
        assert word in table
    row = next(line for line in table.splitlines() if "Channel A" in line)
    assert row.split() == [
        "│",
        "Channel",
        "A",
        "│",
        "21",
        "│",
        "21",
        "│",
        "21",
        "│",
        "0",
        "│",
        "updated",
        "│",
    ]


BRACKETS = "[bold]Rock[/] [red]live[/red] [1080p]"


async def test_names_with_brackets_are_shown_as_they_are(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    (chat,) = chats(BRACKETS)
    messages = [video("[HD] one", file_name="[HD] one [x].mp4", size=10)]
    app = FakeApp(make_settings(tmp_path), FakeApi([chat], {chat.id: messages}))
    await download(app, chat, only=Selection(names=("[HD]*",)))
    post(app, video("[HD] two", file_name="[HD] two [b].mp4", size=10), chat=chat)

    (planned,) = await sync_round(app, [channel(app, chat)], dry_run=True)
    assert planned.paths == ["[HD]/[HD] two [b].mp4"]
    (report,) = await sync_round(app, [channel(app, chat)], options=Selection(names=("[HD] t*[/]*",)))
    assert report.status is SyncStatus.UP_TO_DATE  # no such name: nothing to download
    (report,) = await sync_round(app, [channel(app, chat)])
    assert report.status is SyncStatus.UPDATED
    out = output(app)
    assert f"[1/1] {BRACKETS}" in out
    assert "[HD]/[HD] two [b].mp4" in out
    assert 'every file · name "[HD]*"' in out and 'every file · name "[HD] t*[/]*"' in out
    table = table_text([planned, report])
    assert BRACKETS in table and "would download 1 file" in table


# ─── two steps: what the menu uses ────────────────────────────


async def test_check_then_download(app: FakeApp) -> None:
    await download(app)
    (new,) = post(app, clip("A-three.mp4"))
    mark = state(app).mark
    flow = SyncFlow(app, channel(app))
    report = await flow.check()
    assert (report.new_files, report.status) == (1, SyncStatus.UP_TO_DATE)  # nothing happened yet
    assert [e.msg.id for e in flow.wanted] == [new]
    assert len(app.fake_manager.runs) == 1 and state(app).mark == mark
    await flow.download()
    assert report.status is SyncStatus.UPDATED and state(app).mark == newest(app)
