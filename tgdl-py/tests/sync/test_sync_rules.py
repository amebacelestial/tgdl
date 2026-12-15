"""The rules of `tgdl sync` (`tgdl.sync`): the mark, the standing filter, what is new, the
channels and `--every` durations. No App, no terminal, no network."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

import pytest

from factories import doc, photo, text, video
from tgdl import sync
from tgdl.indexer.filters import MediaFilter
from tgdl.models import ChannelInfo, Context, Entry, EntryStatus, Message
from tgdl.selection import Selection
from tgdl.store.cache import MessageCache
from tgdl.store.manifest import Manifest
from tgdl.sync import StandingFilter, SyncState

CHAT_ID = -1001


def entry(msg: Message, out: Path, status: EntryStatus = EntryStatus.PENDING) -> Entry:
    assert msg.media is not None
    return Entry(msg=msg, ctx=Context(), path=out / (msg.media.file_name or f"{msg.id}.bin"), status=status)


def make_channel(
    root: Path,
    messages: list[Message],
    downloaded: Iterable[Message] = (),
    *,
    chat_id: int = CHAT_ID,
    title: str = "Channel",
) -> Path:
    """A channel folder with a history cache and a manifest of `downloaded` files."""
    out = root / str(chat_id)
    meta = out / ".tgdl"
    meta.mkdir(parents=True)
    MessageCache(meta).save(ChannelInfo(chat_id=chat_id, title=title), messages)
    manifest = Manifest(meta)
    for msg in downloaded:
        manifest.record(entry(msg, out, EntryStatus.DONE), out, "flat")
    manifest.save()
    return out


# ─── --every ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("30m", 1800),
        ("2h", 7200),
        ("1d", 86400),
        ("1h30m", 5400),
        (" 90s ", 90),
        ("1.5h", 5400),
        ("2H 15M", 8100),
    ],
)
def test_durations(value: str, seconds: float) -> None:
    assert sync.parse_duration(value) == seconds


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("", "invalid duration ''"),
        ("soon", "invalid duration 'soon': use a number with a unit (s, m, h or d), e.g. 30m, 2h or 1d"),
        ("30", "invalid duration '30'"),
        ("10x", "invalid duration '10x'"),
        ("5m5", "invalid duration '5m5'"),
        ("m30", "invalid duration 'm30'"),
        ("30s", "invalid duration '30s': the shortest interval is 1m"),
        ("0h", "the shortest interval is 1m"),
    ],
)
def test_bad_durations_say_what_is_wrong(value: str, problem: str) -> None:
    with pytest.raises(ValueError) as error:
        sync.parse_duration(value)
    assert problem in str(error.value)


def test_durations_are_written_as_they_are_read() -> None:
    for value in ("30m", "2h", "1d", "1h 30m", "1d 2h 3m 4s"):
        assert sync.format_duration(sync.parse_duration(value)) == value


# ─── the standing filter (rule 5) ─────────────────────────────


def test_a_download_leaves_its_types_names_and_size_but_no_one_off_option() -> None:
    selection = Selection(
        since=datetime(2026, 1, 1),
        until=datetime(2026, 2, 1),
        messages=((10, 20),),
        names=("*.pdf", "[1080p]"),
        max_size=2 * 1024**3,
    )
    standing = StandingFilter.of(MediaFilter.from_choices(["pdf", "video"], ["epub"]), selection)
    assert standing == StandingFilter(
        types=("video", "pdf"), extensions=("epub",), names=("*.pdf", "[1080p]"), max_size=2 * 1024**3
    )
    assert "since" not in json.dumps(standing.to_dict()) and "messages" not in json.dumps(standing.to_dict())
    assert standing.describe() == 'video, pdf + .epub · name "*.pdf" or "[1080p]" · up to 2.0 GB'


def test_the_standing_filter_survives_the_file() -> None:
    for standing in (
        StandingFilter.of(MediaFilter.all()),
        StandingFilter.of(MediaFilter.from_choices(["video"])),
        StandingFilter.of(MediaFilter.from_choices(["archive"], ["srt", "epub"]), Selection(names=("x",))),
        StandingFilter(types=("image",), max_size=5, inferred=True),
    ):
        again = StandingFilter.from_dict(json.loads(json.dumps(standing.to_dict())))
        assert again == standing
        assert again.media_filter() == standing.media_filter()
    assert StandingFilter.of(MediaFilter.all()).media_filter() == MediaFilter.all()
    assert StandingFilter.of(MediaFilter.all()).describe() == "every file"
    video_pdf = MediaFilter.from_choices(["video", "pdf"])
    assert StandingFilter.of(video_pdf).media_filter() == video_pdf


def test_a_type_this_version_does_not_know_means_every_file() -> None:
    assert StandingFilter(types=("hologram",)).media_filter() == MediaFilter.all()


def test_the_default_types_are_those_of_a_download() -> None:
    from tgdl.ui.prompts import DEFAULT_CATEGORIES

    assert sync.DEFAULT_TYPES == DEFAULT_CATEGORIES


def test_the_filter_of_an_older_channel_is_the_kinds_it_already_has() -> None:
    movie, clip = video("a", file_name="a.mp4"), video("b", file_name="b.mkv")
    slides, book, pack = doc("slides.pdf"), doc("book.epub"), doc("pack.part1.rar")
    picture, subtitles = photo("p"), doc("subs.srt")
    messages = [text("menu"), movie, clip, slides, book, pack, picture, subtitles]

    standing = sync.infer_filter(messages, {movie.id, slides.id})
    assert standing == StandingFilter(types=("video", "pdf"), inferred=True)
    assert not standing.media_filter().accepts(picture) and not standing.media_filter().accepts(pack)

    wider = sync.infer_filter(messages, {clip.id, book.id, pack.id, picture.id})
    assert wider == StandingFilter(types=("image", "video", "archive"), extensions=("epub",), inferred=True)
    assert wider.media_filter().accepts(book) and not wider.media_filter().accepts(subtitles)
    assert wider.describe() == "image, video, archive + .epub"

    # Nothing to go by (the downloaded messages are gone from the history): the default types.
    assert sync.infer_filter(messages, {12345}) == StandingFilter(types=sync.DEFAULT_TYPES, inferred=True)


# ─── the state file ───────────────────────────────────────────


def test_the_state_file_round_trip(tmp_path: Path) -> None:
    assert sync.load_state(tmp_path) == SyncState()
    assert not sync.state_path(tmp_path).exists()  # reading creates nothing

    state = SyncState(mark=5 << 20, mark_date=1_700_000_000, origin=sync.ORIGIN_DOWNLOAD, paused=True)
    state.filter = StandingFilter(types=("video",), names=("[x]",), max_size=10)
    state.retry = (3 << 20, 4 << 20)
    state.attempts = {4 << 20: 2}
    state.given_up = (2 << 20,)
    state.extra = {"written_by": "a later version"}
    sync.save_state(tmp_path, state)
    again = sync.load_state(tmp_path)
    assert again == state and again.updated_at
    assert (
        json.loads(sync.state_path(tmp_path).read_text(encoding="utf-8"))["written_by"] == "a later version"
    )


def test_a_state_file_of_the_previous_version_is_read(tmp_path: Path) -> None:
    """What tgdl wrote before files were given up on: no counts, nothing given up."""
    sync.state_path(tmp_path).write_text(
        '{"version": 1, "paused": false, "mark": 7340032, "mark_date": 1765400000, "origin": "download",'
        ' "filter": {"types": ["video"]}, "retry": [3145728], "updated_at": "2026-12-14T21:03:10Z"}',
        encoding="utf-8",
    )
    state = sync.load_state(tmp_path)
    assert (state.problem, state.mark, state.retry, state.attempts, state.given_up) == (
        "",
        7 << 20,
        (3 << 20,),
        {},
        (),
    )
    assert state.filter == StandingFilter(types=("video",)) and state.extra == {}


def test_attempts_of_files_not_owed_and_unreadable_counts_are_dropped(tmp_path: Path) -> None:
    sync.state_path(tmp_path).write_text(
        '{"mark": 9, "retry": [3, 4], "attempts": {"3": 2, "5": 1, "x": 1, "4": "2"}, "given_up": [3, 6]}',
        encoding="utf-8",
    )
    state = sync.load_state(tmp_path)
    assert (state.retry, state.attempts, state.given_up) == ((3, 4), {3: 2}, (6,))


def test_an_unreadable_state_counts_as_none(tmp_path: Path) -> None:
    for content in ("{not json", "[1, 2]", '{"mark": "soon", "mark_date": null}'):
        sync.state_path(tmp_path).write_text(content, encoding="utf-8")
        assert sync.load_state(tmp_path).mark is None
    sync.state_path(tmp_path).write_text('{"mark": 9, "retry": [3, "x", true, -1, 3, 2]}', encoding="utf-8")
    assert sync.load_state(tmp_path).retry == (2, 3)  # what is not a message id is dropped


def test_pausing_is_stored_and_touches_nothing_else(tmp_path: Path) -> None:
    sync.save_state(tmp_path, SyncState(mark=7, mark_date=3, origin=sync.ORIGIN_SYNC, retry=(5,)))
    assert sync.set_paused(tmp_path, True) is True
    assert sync.set_paused(tmp_path, True) is False  # already paused
    state = sync.load_state(tmp_path)
    assert (state.paused, state.mark, state.mark_date, state.retry) == (True, 7, 3, (5,))
    assert sync.set_paused(tmp_path, False) is True and not sync.load_state(tmp_path).paused


# ─── the mark (rules 2, 3 and 4) ──────────────────────────────


def test_without_a_mark_it_is_the_newest_message_of_the_cached_history(tmp_path: Path) -> None:
    first, second, third = video("a", date=100), video("b", date=200), video("c", date=300)
    later = text("news", date=400)
    history = [first, second, third, later]
    out = make_channel(tmp_path, history, downloaded=[first, second])
    manifest = Manifest.load(out / ".tgdl")
    assert sync.newest_downloaded(manifest) == second.id
    # `third` was in the history the last time the channel was seen, and was not downloaded:
    # it was left out (or failed), so it is not new. Only what comes after `later` is.
    mark = sync.current_mark(SyncState(), manifest, history)
    assert (
        mark == sync.default_mark(manifest, history) == sync.Mark(later.id, 400, sync.ORIGIN_HISTORY, False)
    )
    # Never below the newest downloaded file, whatever the history says.
    assert sync.default_mark(manifest, [first]) == sync.Mark(second.id, 100, sync.ORIGIN_HISTORY, False)


def test_a_file_that_is_not_whole_is_not_a_downloaded_file(tmp_path: Path) -> None:
    whole, broken = video("a"), video("b")
    out = make_channel(tmp_path, [whole, broken], downloaded=[whole])
    manifest = Manifest.load(out / ".tgdl")
    manifest.record(entry(broken, out, EntryStatus.PARTIAL), out, "flat")
    assert sync.downloaded_ids(manifest) == [whole.id]


def test_nothing_downloaded_is_no_mark_and_no_candidate(tmp_path: Path) -> None:
    history = [video("a"), video("b")]
    out = make_channel(tmp_path, history)
    assert sync.default_mark(Manifest.load(out / ".tgdl"), history) is None
    assert sync.current_mark(SyncState(), Manifest.load(out / ".tgdl"), history) is None
    channel = sync.read_channel(out)
    assert channel is not None and not channel.candidate and channel.standing is None


def test_a_stored_mark_wins_over_the_history(tmp_path: Path) -> None:
    first, second = video("a", date=100), video("b", date=200)
    out = make_channel(tmp_path, [first, second], downloaded=[first, second])
    state = SyncState(mark=first.id, origin=sync.ORIGIN_DOWNLOAD)
    mark = sync.current_mark(state, Manifest.load(out / ".tgdl"), [first, second])
    assert mark == sync.Mark(first.id, 100, sync.ORIGIN_DOWNLOAD, stored=True)  # dated by the history


def test_a_download_puts_the_mark_on_the_newest_message_of_its_history(tmp_path: Path) -> None:
    messages = [video("a", date=100), doc("b.pdf", date=200), text("only words", date=300)]
    selection = Selection(names=("*.pdf",), max_size=500, since=datetime(2026, 1, 1))
    standing = StandingFilter.of(MediaFilter.from_choices(["pdf"]), selection)
    state = sync.remember_choice(tmp_path, messages, standing)  # before the first file starts
    assert (state.mark, state.mark_date, state.origin) == (messages[-1].id, 300, sync.ORIGIN_DOWNLOAD)
    assert state.filter == StandingFilter(types=("pdf",), names=("*.pdf",), max_size=500)
    assert sync.load_state(tmp_path) == state
    state = sync.remember_outcome(tmp_path, messages, {messages[0].id: "boom"})  # when it ends
    assert state.retry == (messages[0].id,)  # a failure is not a choice: sync tries it again
    assert sync.load_state(tmp_path) == state

    # A later download without a selection replaces the filter; the mark never moves back,
    # pausing is kept, and what the earlier download owes is still owed.
    sync.set_paused(tmp_path, True)
    state = sync.remember_choice(tmp_path, messages[:1], StandingFilter.of(MediaFilter.all()))
    state = sync.remember_outcome(tmp_path, messages[:1])
    assert state.mark == messages[-1].id and state.filter == StandingFilter() and state.paused
    assert state.retry == (messages[0].id,)


def test_the_retry_list_is_merged(tmp_path: Path) -> None:
    owed, fresh, got, gone = video("a"), video("b"), video("c"), video("d")
    history = [owed, fresh, got]  # `gone` is no longer in the history the run worked from
    sync.save_state(tmp_path, SyncState(mark=got.id, retry=(owed.id, got.id, gone.id)))
    state = sync.remember_outcome(tmp_path, history, {fresh.id: "boom"}, done={got.id})
    assert state.retry == (owed.id, fresh.id)
    # The files a new filter does not take leave it when the download starts.
    state = sync.remember_choice(tmp_path, history, StandingFilter(types=("pdf",)), leaving=[owed.id])
    assert state.retry == (fresh.id,)


@pytest.mark.parametrize(
    ("overridden", "dry_run", "expected"),
    [
        # The channel's own filter: settled, whether files failed or not (they are owed).
        (False, False, 900),
        (True, False, 500),  # options of this run only: nothing is settled
        (False, True, 500),  # a dry run moves nothing
    ],
)
def test_the_mark_after_a_round(overridden: bool, dry_run: bool, expected: int) -> None:
    assert sync.mark_after_round(500, 900, overridden=overridden, dry_run=dry_run) == expected


def test_the_mark_never_moves_back() -> None:
    assert sync.mark_after_round(500, 300, overridden=False) == 500


def test_the_first_sync_writes_down_what_it_deduced(tmp_path: Path) -> None:
    mark = sync.Mark(40, 400, sync.ORIGIN_HISTORY)
    inferred = StandingFilter(types=("video",), inferred=True)
    state = sync.adopt(tmp_path, mark, inferred)
    assert (state.mark, state.mark_date, state.origin, state.filter) == (
        40,
        400,
        sync.ORIGIN_HISTORY,
        inferred,
    )
    # It never replaces what a download stored meanwhile.
    stored = StandingFilter(types=("pdf",))
    sync.save_state(tmp_path, SyncState(mark=90, origin=sync.ORIGIN_DOWNLOAD, filter=stored))
    state = sync.adopt(tmp_path, mark, inferred)
    assert (state.mark, state.filter) == (90, stored)


def test_a_download_of_some_dates_or_messages_is_one_off() -> None:
    assert not sync.is_one_off(None) and not sync.is_one_off(Selection())
    assert not sync.is_one_off(Selection(names=("*.pdf",), max_size=10))  # what the channel has
    for selection in (
        Selection(since=datetime(2026, 1, 1)),
        Selection(until=datetime(2026, 1, 1)),
        Selection(messages=((120, 180),)),
        Selection.of_messages([5 << 20]),  # a link to a post
        Selection.of_messages([]),
        Selection(names=("x",), since=datetime(2026, 1, 1)),
    ):
        assert sync.is_one_off(selection), selection


def test_the_end_of_a_round_moves_the_mark_and_settles_the_retry_list(tmp_path: Path) -> None:
    old, retried, gone, new = video("a", date=100), video("b", date=150), video("c"), text("d", date=200)
    sync.save_state(
        tmp_path,
        SyncState(
            mark=old.id, mark_date=100, origin=sync.ORIGIN_DOWNLOAD, paused=True, retry=(retried.id, gone.id)
        ),
    )
    history = [old, retried, new]  # `gone` was deleted from the channel
    state = sync.finish_round(tmp_path, history, new.id, done={retried.id})
    assert (state.mark, state.mark_date, state.origin, state.paused) == (new.id, 200, sync.ORIGIN_SYNC, True)
    assert state.retry == () and sync.load_state(tmp_path) == state

    # A round that leaves the mark keeps what is still missing; nothing changed, nothing written.
    sync.save_state(tmp_path, SyncState(mark=new.id, retry=(retried.id,)))
    before = sync.state_path(tmp_path).read_bytes()
    assert sync.finish_round(tmp_path, history, old.id, done=set()).mark == new.id  # never back
    assert sync.state_path(tmp_path).read_bytes() == before


def test_after_a_round_with_its_own_filter_what_it_did_not_get_is_owed(tmp_path: Path) -> None:
    old, failed, stopped, taken, gone = video("a"), video("b"), video("c"), video("d"), video("e")
    history = [old, failed, stopped, taken, gone]
    sync.save_state(tmp_path, SyncState(mark=old.id, retry=(old.id,)))
    # `old` was owed and is downloaded now; `gone` was deleted from the channel.
    owed = [failed.id, stopped.id, gone.id]
    state = sync.finish_round(tmp_path, history, gone.id, done={old.id, taken.id}, gone={gone.id}, owed=owed)
    assert (state.mark, state.retry) == (gone.id, (failed.id, stopped.id))


def test_a_file_whose_own_download_keeps_failing_is_given_up_on(tmp_path: Path) -> None:
    bad, stopped = video("a"), video("b")
    history = [bad, stopped]
    owed = [bad.id, stopped.id]
    for attempt in range(1, sync.GIVE_UP_AFTER):
        state = sync.finish_round(tmp_path, history, stopped.id, set(), owed=owed, failed={bad.id})
        assert (state.retry, state.attempts, state.given_up) == ((bad.id, stopped.id), {bad.id: attempt}, ())
    # A round with options of its own counts nothing.
    state = sync.finish_round(tmp_path, history, stopped.id, set(), failed={bad.id})
    assert state.attempts == {bad.id: sync.GIVE_UP_AFTER - 1}
    state = sync.finish_round(tmp_path, history, stopped.id, set(), owed=owed, failed={bad.id})
    assert (state.retry, state.attempts, state.given_up) == ((stopped.id,), {}, (bad.id,))
    assert sync.load_state(tmp_path) == state
    # It is not new to a round any more, and a download that gets it takes it off the list.
    run = sync.run_filter(0, StandingFilter(), retry=state.retry, given_up=state.given_up)
    assert not run.is_new(bad.id) and run.is_new(stopped.id)
    assert sync.remember_outcome(tmp_path, history, done={bad.id}).given_up == ()


# ─── what one run downloads (rules 1 and 5) ───────────────────


def test_only_files_above_the_mark_are_new_and_a_left_out_file_stays_out(tmp_path: Path) -> None:
    taken, left_out, marked = video("a", file_name="a.mp4"), video("b", file_name="b.mp4"), text("mark")
    fresh, fresh_pdf = video("c", file_name="c.mp4"), doc("d.pdf")
    entries = [
        entry(taken, tmp_path, EntryStatus.DONE),
        entry(left_out, tmp_path),  # pending, but it was there at the last download
        entry(fresh, tmp_path),
        entry(fresh_pdf, tmp_path),
    ]
    run = sync.run_filter(marked.id, StandingFilter())
    assert run.selection == Selection() and run.mark == marked.id and not run.overridden
    assert [e.msg.id for e in sync.new_files(entries, run, tmp_path)] == [fresh.id, fresh_pdf.id]

    entries[2].status = EntryStatus.DONE  # downloaded by an earlier round whose mark stayed
    assert [e.msg.id for e in sync.new_files(entries, run, tmp_path)] == [fresh_pdf.id]


def test_files_a_download_failed_to_get_are_taken_below_the_mark(tmp_path: Path) -> None:
    failed, left_out, marked, fresh = video("a"), video("b"), text("mark"), video("c")
    entries = [entry(m, tmp_path) for m in (failed, left_out, fresh)]
    run = sync.run_filter(marked.id, StandingFilter(), retry=[failed.id])
    assert run.is_new(failed.id) and not run.is_new(left_out.id) and run.is_new(fresh.id)
    assert [e.msg.id for e in sync.new_files(entries, run, tmp_path)] == [failed.id, fresh.id]
    # They still have to pass the filter of the run.
    pdf_only = sync.run_filter(marked.id, StandingFilter(types=("pdf",)), retry=[failed.id])
    assert sync.new_files(entries, pdf_only, tmp_path) == []


def test_the_standing_options_restrict_what_is_new(tmp_path: Path) -> None:
    small, big, other = doc("a.pdf", size=10), doc("b.pdf", size=5000), doc("c.epub", size=10)
    entries = [entry(m, tmp_path) for m in (small, big, other)]
    standing = StandingFilter(types=("pdf",), extensions=("epub",), names=("*.pdf",), max_size=100)
    run = sync.run_filter(0, standing)
    assert run.media_filter == MediaFilter.from_choices(["pdf"], ["epub"])
    assert run.selection == Selection(names=("*.pdf",), max_size=100)
    assert [e.msg.id for e in sync.new_files(entries, run, tmp_path)] == [small.id]
    assert run.describe() == 'pdf + .epub · name "*.pdf" · up to 100 B'


def test_command_line_options_replace_their_stored_counterpart_for_the_run() -> None:
    standing = StandingFilter(types=("video",), names=("*.mp4",), max_size=100)
    only_types = sync.run_filter(7, standing, types=MediaFilter.all())
    assert only_types.media_filter == MediaFilter.all() and only_types.overridden
    assert only_types.selection == Selection(names=("*.mp4",), max_size=100)

    names = sync.run_filter(7, standing, options=Selection(names=("[x]",)))
    assert names.selection == Selection(names=("[x]",), max_size=100) and names.overridden
    assert names.media_filter == MediaFilter.from_choices(["video"])

    size = sync.run_filter(7, standing, options=Selection(max_size=9))
    assert size.selection == Selection(names=("*.mp4",), max_size=9)

    since = datetime(2026, 1, 1)
    one_off = sync.run_filter(7, standing, options=Selection(since=since, messages=((3, 4),)))
    assert one_off.selection == Selection(since=since, messages=((3, 4),), names=("*.mp4",), max_size=100)
    assert one_off.overridden and one_off.mark == 7
    assert one_off.describe() == 'video · since 2026-01-01 · messages 3-4 · name "*.mp4" · up to 100 B'

    assert not sync.run_filter(7, standing, options=Selection()).overridden  # no option at all


# ─── the channels ─────────────────────────────────────────────


def test_channels_are_read_from_their_folders(tmp_path: Path) -> None:
    export = tmp_path / "export"
    old, new = video("a", date=1_700_000_000), video("b", date=1_700_100_000)
    make_channel(export, [old, new], downloaded=[old], chat_id=-1001, title="[b] Zeta [/]")
    with_state = make_channel(export, [old, new], downloaded=[old, new], chat_id=-1002, title="alpha")
    stored = StandingFilter(types=("pdf",), names=("[x]",))
    sync.save_state(
        with_state / ".tgdl",
        SyncState(mark=new.id, mark_date=new.date, origin=sync.ORIGIN_SYNC, paused=True, filter=stored),
    )
    make_channel(export, [old], chat_id=-1003, title="Never downloaded")
    (export / "not-a-channel" / ".tgdl").mkdir(parents=True)
    (export / "-1004").mkdir()  # no history cache

    channels = sync.sync_channels(export)
    assert [(c.chat_id, c.title, c.candidate) for c in channels] == [
        (-1001, "[b] Zeta [/]", True),  # by title
        (-1002, "alpha", True),
        (-1003, "Never downloaded", False),
    ]
    zeta, alpha, _ = channels
    assert alpha.paused and alpha.standing == stored
    assert alpha.mark == sync.Mark(new.id, new.date, sync.ORIGIN_SYNC, stored=True)
    # Never synced: the newest message of its history, above its newest downloaded file.
    assert zeta.mark == sync.Mark(new.id, new.date, sync.ORIGIN_HISTORY, stored=False)
    assert (zeta.newest_file, alpha.newest_file) == (old.id, new.id)
    assert zeta.standing == StandingFilter(types=("video",), inferred=True) and not zeta.paused
    assert (zeta.on_drive, zeta.destination) == (False, str(export / "-1001"))
    assert sync.sync_channels(tmp_path / "nowhere") == []


def test_a_channel_on_the_drive_says_so(tmp_path: Path) -> None:
    sent = video("a")
    out = make_channel(tmp_path, [sent], downloaded=[sent])
    manifest = Manifest.load(out / ".tgdl")
    manifest.remote = {"provider": "gdrive", "folder_id": "F1", "folder": "tgdl/[x] Channel"}
    manifest.save()
    channel = sync.read_channel(out)
    assert channel is not None and channel.on_drive
    assert channel.destination == "Google Drive › tgdl/[x] Channel"
    # A folder that was only chosen, with nothing sent to it, is not a destination yet.
    manifest.remote = {"wanted": "Somewhere/Else"}
    manifest.save()
    channel = sync.read_channel(out)
    assert channel is not None and not channel.on_drive
