"""`tgdl sync` against the histories and folders that the first tests did not build: defects
found by an independent review, each reproduced through the path a user takes (a download,
then `sync_round` or `tgdl sync`) with fake TDLib, pipeline and downloader."""

from __future__ import annotations

from pathlib import Path

import pytest
from sync_helpers import (
    A,
    channel,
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
    state,
    table_text,
)
from ui_fakes import FakeApp

from factories import doc
from tgdl import cli, sync
from tgdl.app import EXIT_ERROR, EXIT_OK, EXIT_USAGE
from tgdl.indexer.filters import MediaFilter
from tgdl.selection import Selection
from tgdl.sync import StandingFilter
from tgdl.ui.flows import SyncStatus
from tgdl.ui.flows.sync_cli import SyncOptions, list_table, sync_command


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    return make_app(monkeypatch, tmp_path)


# ─── the standing filter survives its file ────────────────────


async def test_a_filter_of_extensions_only_stays_that_filter(app: FakeApp) -> None:
    """`tgdl download CHAT --types epub --yes` leaves "epub", not "every file": the next sync
    takes the new e-books and nothing else."""
    post(app, doc("A-book.epub", "Books", size=5))
    await download(app, media_filter=MediaFilter.from_choices([], ["epub"]))
    assert state(app).filter == StandingFilter(types=(), extensions=("epub",))

    film, book = post(app, clip("A-new.mp4"), doc("A-more.epub", "Books", size=5))
    report = await one(app)
    assert app.fake_manager.runs[-1] == [book]  # not the video
    assert (report.new_files, report.filter, report.status) == (1, ".epub", SyncStatus.UPDATED)
    assert film not in app.fake_manager.runs[-1]


async def test_an_inferred_filter_of_extensions_only_stays_that_filter(app: FakeApp) -> None:
    """A channel downloaded before sync existed, of which only e-books were downloaded: its
    first sync writes "epub" down, and the second one still goes by it."""
    post(app, doc("A-book.epub", "Books", size=5))
    await download(app, media_filter=MediaFilter.from_choices([], ["epub"]))
    sync.state_path(meta(app)).unlink()  # as an earlier version left it
    assert channel(app).standing == StandingFilter(types=(), extensions=("epub",), inferred=True)

    (first,) = post(app, doc("A-more.epub", "Books", size=5))
    assert (await one(app)).first and app.fake_manager.runs[-1] == [first]

    _, book = post(app, clip("A-new.mp4"), doc("A-last.epub", "Books", size=5))
    report = await one(app)
    assert app.fake_manager.runs[-1] == [book]
    assert (report.new_files, report.filter) == (1, ".epub")


# ─── a state file this version cannot read ────────────────────


async def run(app: FakeApp, options: SyncOptions) -> int:
    """`tgdl sync ...` as `main` runs it."""
    return await app.run(lambda a: sync_command(a, options))


@pytest.mark.parametrize(
    "content",
    [
        "",  # truncated to nothing
        '{"version": 1, "paused": true, "mark": 7',  # cut short
        '{"version": 2, "paused": true, "mark": 7, "mode": "something new"}',  # a later tgdl
        '{"version": 1, "mark": "7340032"}',  # edited by hand: the mark as a text
        '{"version": 1, "mark": 7340032, "filter": {"types": ["video", "ebook"]}}',  # a type unknown here
        '{"version": 1, "mark": 7340032, "filter": {"types": "video"}}',
    ],
)
async def test_a_state_file_that_cannot_be_read_is_left_alone(app: FakeApp, content: str) -> None:
    """A paused channel whose .tgdl/sync.json cannot be read (or was written by a later
    version) is not taken for a channel that never synced: sync downloads nothing from it,
    says why, and does not write over the file."""
    await download(app)
    sync.set_paused(meta(app), True)
    post(app, clip("A-new.mp4"), doc("A-notes.pdf", "Slides", size=5))
    sync.state_path(meta(app)).write_text(content, encoding="utf-8")
    before = on_disk(app)

    assert await run(app, SyncOptions()) == EXIT_ERROR
    assert on_disk(app) == before
    assert sync.state_path(meta(app)).read_text(encoding="utf-8") == content
    assert says(app, "sync.json cannot be read")
    assert says(app, "nothing is downloaded from this channel and the file is not changed")

    # The list says so too, instead of "never synced".
    app.console.print(list_table([channel(app)]))
    assert says(app, "cannot read .tgdl/sync.json") and "never synced" not in output(app)

    # Pausing or resuming it would write over the file: refused as well.
    assert await run(app, SyncOptions(resume=("Channel A",))) == EXIT_ERROR
    assert sync.state_path(meta(app)).read_text(encoding="utf-8") == content

    # A download from the channel page writes the state anew; sync goes on from there.
    await download(app)
    assert state(app).mark is not None and not state(app).problem
    assert await run(app, SyncOptions()) == EXIT_OK


# ─── a file Telegram can no longer give ───────────────────────


def delete(app: FakeApp, message_id: int) -> None:
    """The message is deleted from the channel (the history cache still has it, as an
    incremental fetch never learns of deletions); downloading its file fails, as the real
    download managers fail it: "message N not found (deleted?)"."""
    history = app.fake_api.histories[A.id]
    history[:] = [m for m in history if m.id != message_id]
    app.fake_manager.fail.add(message_id)


async def test_a_file_whose_message_was_deleted_does_not_hold_the_channel_forever(app: FakeApp) -> None:
    """A post fetched by one sync (or by opening the channel) and deleted before its file
    was downloaded can never be downloaded: it leaves sync, instead of failing the channel
    and holding its mark in every round from then on."""
    await download(app)
    wrong, good = post(app, clip("A-wrong.mp4"), clip("A-good.mp4"))
    app.fake_manager.fail.add(wrong)
    first = await one(app)  # a file that fails for a while: it is owed
    assert (first.status, state(app).mark, state(app).retry) == (SyncStatus.FAILED, good, (wrong,))

    delete(app, wrong)  # the channel's admin deleted the post
    report = await one(app)
    assert app.fake_manager.runs[-1] == [wrong]
    assert report.status is not SyncStatus.FAILED and report.failed == 0
    assert state(app).mark == newest(app) == good
    assert says(app, "1 file is no longer in the channel (its message was deleted or lost its file)")
    assert "failed:" not in table_text([report])

    runs = len(app.fake_manager.runs)
    again = await one(app)
    assert (again.status, len(app.fake_manager.runs)) == (SyncStatus.UP_TO_DATE, runs)


async def test_a_failed_file_of_a_download_that_was_deleted_leaves_the_retry_list(app: FakeApp) -> None:
    """The same for a file the last download failed to get (the retry list)."""
    broken = app.fake_api.histories[A.id][2].id
    app.fake_manager.fail.add(broken)
    await download(app)
    assert state(app).retry == (broken,)

    delete(app, broken)
    report = await one(app)
    assert report.status is not SyncStatus.FAILED
    assert state(app).retry == ()
    assert (await one(app)).status is SyncStatus.UP_TO_DATE


# ─── texts ────────────────────────────────────────────────────


async def test_every_channel_paused_is_not_called_no_channel(app: FakeApp) -> None:
    await download(app)
    sync.set_paused(meta(app), True)
    assert await run(app, SyncOptions()) == EXIT_OK
    assert says(app, "1 paused channel left out: Channel A")
    assert says(app, "Every downloaded channel is paused: `tgdl sync --resume CHAT` puts one back.")
    assert "download from a channel once" not in output(app)


@pytest.mark.parametrize("value", ["9999999d", "9" * 400 + "s"])
def test_an_interval_too_long_for_the_clock_is_a_usage_error(
    capsys: pytest.CaptureFixture[str], value: str
) -> None:
    """`--every` with an interval no clock can add (thousands of years, or so many digits
    that it reads as infinity) used to start, then crash: at once ("cannot convert float
    infinity to integer"), or after the first round ("date value out of range")."""
    with pytest.raises(SystemExit) as stop:
        cli.build_parser().parse_args(["sync", "--every", value])
    assert stop.value.code == EXIT_USAGE
    assert "the longest interval is 365d" in capsys.readouterr().err


async def test_downloaded_files_that_belong_elsewhere_now(app: FakeApp) -> None:
    """Rule 7 on disk, after the user moved files in the tree: one downloaded before the mark
    stays where it is; one above it (downloaded by a run with options of its own, which
    leaves the mark where it was) is downloaded again at its new place and the old copy is
    left. Both are said in plain words."""
    from tgdl.store.arrangement import Arrangement

    await download(app)
    first = app.fake_api.histories[A.id][1].id  # Intro/A-one.mp4
    late, other = post(app, clip("A-late.mp4"), clip("A-other.mp4"))
    assert (await one(app, options=Selection(names=("*late*",)))).status is SyncStatus.UPDATED

    arrangement = Arrangement.load(meta(app))
    arrangement.set("by_caption", [{"op": "move", "ids": [first, late], "to": ["Moved"]}])
    arrangement.save()
    report = await one(app)
    assert sorted(app.fake_manager.runs[-1]) == sorted([late, other])
    assert report.status is SyncStatus.UPDATED
    files = sorted(p.relative_to(out_dir(app)).as_posix() for p in out_dir(app).rglob("*.mp4"))
    assert files == [
        "Intro/A-late.mp4",  # the old copy is left
        "Intro/A-one.mp4",  # below the mark: left where it is
        "Intro/A-other.mp4",
        "Intro/A-two.mp4",
        "Moved/A-late.mp4",
    ]
    assert says(
        app,
        "1 downloaded file now belongs elsewhere in the folder layout. Sync leaves it where it is; "
        "“Move downloaded files to this layout”, on the channel page, moves it.",
    )
    assert says(
        app,
        "1 file to download was downloaded before under another path: like `tgdl download --yes`, "
        "sync downloads it again at the new place and leaves the old copy.",
    )
