"""`tgdl.selection`: the parsers of the command line and what a selection accepts."""

from __future__ import annotations

import dataclasses
import unicodedata
from datetime import UTC, datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from factories import doc, video
from tgdl.models import Context, Entry
from tgdl.selection import (
    Selection,
    parse_message_spec,
    parse_messages,
    parse_name,
    parse_since,
    parse_size,
    parse_until,
    post_number,
)
from tgdl.ui import fmt_size

OUT = Path("export") / "-100123"
KB, MB, GB = 1024, 1024**2, 1024**3


def stamp(*parts: int) -> int:
    """Unix time of a local date-time, the way a naive bound of a selection is read."""
    return int(datetime(*parts).timestamp())  # type: ignore[arg-type]


def entry(path: str = "Season 1/01. Intro.mp4", *, id: int | None = None, **kw: object) -> Entry:
    msg = video("caption", id=id, **kw)  # type: ignore[arg-type]
    return Entry(msg=msg, ctx=Context(), path=OUT.joinpath(*path.split("/")))


# ─── parsers: dates ───────────────────────────────────────────


def test_a_date_stands_for_the_whole_day() -> None:
    assert parse_since("2026-01-31") == datetime(2026, 1, 31)
    assert parse_until("2026-01-31") == datetime(2026, 1, 31, 23, 59, 59, 999999)
    assert parse_since("  2026-01-31 ") == datetime(2026, 1, 31)  # white space around is ignored


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-01-31T18:30", datetime(2026, 1, 31, 18, 30)),
        ("2026-01-31 18:30:15", datetime(2026, 1, 31, 18, 30, 15)),
        ("2026-01-31T18:30+03:00", datetime(2026, 1, 31, 18, 30, tzinfo=timezone(timedelta(hours=3)))),
        ("2026-01-31T18:30:00Z", datetime(2026, 1, 31, 18, 30, tzinfo=UTC)),
    ],
)
def test_a_date_time_is_that_moment(text: str, expected: datetime) -> None:
    assert parse_since(text) == expected
    assert parse_until(text) == expected


@pytest.mark.parametrize("text", ["", "yesterday", "2026-13-01", "31/01/2026", "2026-01-31T25:00", "2026"])
def test_bad_dates_say_what_is_expected(text: str) -> None:
    for parse in (parse_since, parse_until):
        with pytest.raises(ValueError, match=r"invalid date .*use YYYY-MM-DD or YYYY-MM-DDTHH:MM"):
            parse(text)


# ─── parsers: message numbers ─────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("250", ((250, 250),)),
        ("120-180", ((120, 180),)),
        ("120-180,250", ((120, 180), (250, 250))),
        (" 5 - 9 , 12 ", ((5, 9), (12, 12))),
        ("7-7", ((7, 7),)),
        ("478150656", ((478150656, 478150656),)),  # a raw TDLib id is a number like any other
    ],
)
def test_message_numbers_and_ranges(text: str, expected: tuple[tuple[int, int], ...]) -> None:
    assert parse_messages(text) == expected


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("abc", "invalid message number 'abc'"),
        ("12-", "invalid message number '12-'"),
        ("-5", "invalid message number '-5'"),
        ("1-2-3", "invalid message number '1-2-3'"),
        ("12.5", "invalid message number '12.5'"),
        ("1..5", "invalid message number '1..5'"),
        ("0", "message numbers start at 1"),
        ("180-120", "invalid message range '180-120': it ends before it starts"),
        ("", "no message number given"),
        (" , ", "no message number given"),
    ],
)
def test_bad_message_numbers(text: str, problem: str) -> None:
    with pytest.raises(ValueError, match=problem):
        parse_messages(text)


# ─── parsers: sizes and names ─────────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("500MB", 500 * MB),
        ("2GB", 2 * GB),
        ("1.5g", int(1.5 * GB)),
        ("1048576", 1048576),
        ("10k", 10 * KB),
        ("10KiB", 10 * KB),
        ("3 tb", 3 * 1024**4),
        (".5m", MB // 2),
        ("100b", 100),
        (" 2 GB ", 2 * GB),
    ],
)
def test_sizes(text: str, expected: int) -> None:
    assert parse_size(text) == expected


@pytest.mark.parametrize("text", ["", "big", "-1", "1,5g", "5xb", "1.2.3g", "GB", "1e3"])
def test_bad_sizes_say_what_is_expected(text: str) -> None:
    with pytest.raises(ValueError, match=r"invalid size .*e\.g\. 500MB, 2GB or 1\.5g"):
        parse_size(text)


@pytest.mark.parametrize("text", ["9" * 400, "1" + "0" * 305 + "PB", "1" * 320 + ".5k"])
def test_a_size_too_large_to_compute_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="it is too large"):
        parse_size(text)


@pytest.mark.parametrize("text", ["0", "0MB", "0.0001b"])
def test_a_size_of_nothing_is_refused(text: str) -> None:
    with pytest.raises(ValueError, match="must be greater than 0"):
        parse_size(text)


def test_name_patterns_are_kept_as_typed() -> None:
    assert parse_name("*.pdf") == "*.pdf"
    assert parse_name("[legendado] Parte") == "[legendado] Parte"
    for blank in ("", "   "):
        with pytest.raises(ValueError, match="the name pattern is empty"):
            parse_name(blank)


# ─── message numbers and TDLib ids ────────────────────────────


def test_post_number_of_a_message_id() -> None:
    assert post_number(456 << 20) == 456  # a server message: what its link shows
    assert post_number(7) == 7  # a history with plain numbers
    assert post_number((456 << 20) + 1) == (456 << 20) + 1  # a local message has no post number
    assert post_number(0) == 0


def test_messages_are_chosen_by_post_number() -> None:
    selection = Selection(messages=((120, 180), (250, 250)))
    accepted = [
        n for n in (119, 120, 150, 180, 181, 249, 250, 251) if selection.accepts(entry(id=n << 20), OUT)
    ]
    assert accepted == [120, 150, 180, 250]


def test_a_raw_tdlib_id_is_written_with_id() -> None:
    raw = 456 << 20
    assert parse_message_spec(f"id:{raw}") == ((), frozenset({raw}))
    by_id = Selection(message_ids=parse_message_spec(f"id:{raw}")[1])
    assert by_id.accepts(entry(id=raw), OUT) and not by_id.accepts(entry(id=457 << 20), OUT)
    assert Selection(messages=parse_messages("456")).accepts(entry(id=raw), OUT)
    # Without `id:` the number is a post number: post 478150656, not message 456.
    assert not Selection(messages=parse_messages(str(raw))).accepts(entry(id=raw), OUT)
    assert Selection(messages=parse_messages(str(raw))).accepts(entry(id=raw << 20), OUT)
    # Ids that are not multiples of 2**20 are matched as they are.
    assert Selection(messages=((5, 9),)).accepts(entry(id=7), OUT)
    assert not Selection(messages=((5, 9),)).accepts(entry(id=(7 << 20) + 1), OUT)
    local = (456 << 20) + 1
    assert Selection(messages=((local, local),)).accepts(entry(id=local), OUT)


def test_large_message_numbers_are_not_taken_for_raw_ids() -> None:
    """A chat with more than a million messages: 1500000-1600000 are post numbers, although
    the raw id of post 1 (1048576) lies between them."""
    selection = Selection(messages=parse_messages("1500000-1600000"))
    assert selection.accepts(entry(id=1_550_000 << 20), OUT)
    assert not selection.accepts(entry(id=1 << 20), OUT)
    assert not selection.accepts(entry(id=1_600_001 << 20), OUT)


def test_a_range_is_always_one_of_post_numbers() -> None:
    """1048576-1600000 in a large chat: post 1 (raw id 1048576) is not part of it."""
    selection = Selection(messages=parse_messages("1048576-1600000"))
    assert selection.accepts(entry(id=1_500_000 << 20), OUT)
    assert not selection.accepts(entry(id=1 << 20), OUT)


def test_a_multiple_of_2_20_is_a_post_number_too() -> None:
    """A chat with more than 1048576 messages: `1048576` is that post, not post 1 (whose raw
    id it is), and `1048576-2097152` holds neither post 1 nor post 2."""
    one = Selection(messages=parse_messages("1048576"))
    assert one.accepts(entry(id=1_048_576 << 20), OUT)
    assert not one.accepts(entry(id=1 << 20), OUT)
    span = Selection(messages=parse_messages("1048576-2097152"))
    posts = (1, 2, 1_048_575, 1_048_576, 1_500_000, 2_097_152)
    assert [n for n in posts if span.accepts(entry(id=n << 20), OUT)] == [1_048_576, 1_500_000, 2_097_152]


@pytest.mark.parametrize(
    ("text", "ranges", "ids"),
    [
        ("id:478150656", (), {478150656}),
        ("ID: 7", (), {7}),
        ("120-180,id:478150656, 250", ((120, 180), (250, 250)), {478150656}),
        ("id:5,id:6", (), {5, 6}),
        ("250", ((250, 250),), set()),
    ],
)
def test_message_specs(text: str, ranges: tuple[tuple[int, int], ...], ids: set[int]) -> None:
    assert parse_message_spec(text) == (ranges, frozenset(ids))


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("id:", "invalid message id 'id:'"),
        ("id:x", "invalid message id 'id:x'"),
        ("id:5-9", "invalid message id 'id:5-9': id: takes one TDLib message id"),
        ("id:0", "invalid message id 'id:0': message ids start at 1"),
        ("id:5,x", "invalid message number 'x'"),
        (" , ", "no message number given"),
    ],
)
def test_bad_message_specs(text: str, problem: str) -> None:
    with pytest.raises(ValueError, match=problem):
        parse_message_spec(text)


def test_parse_messages_takes_numbers_only() -> None:
    with pytest.raises(ValueError, match="invalid message number 'id:5'"):
        parse_messages("id:5")


def test_of_messages_takes_exact_ids() -> None:
    first, second, other = entry(id=456 << 20), entry(id=457 << 20), entry(id=458 << 20)
    selection = Selection.of_messages([first.msg.id, second.msg.id])
    assert selection.filter([other, second, first], OUT) == [second, first]
    assert selection.message_ids == frozenset({456 << 20, 457 << 20})
    # Exact means exact: 456 is the id 456, not post 456.
    assert not Selection.of_messages([456]).accepts(first, OUT)
    assert Selection.of_messages([456]).accepts(entry(id=456), OUT)


def test_of_no_message_accepts_nothing() -> None:
    selection = Selection.of_messages([])
    assert not selection.is_empty and bool(selection)
    assert selection.filter([entry(), entry()], OUT) == []
    assert selection.describe() == "no message"


def test_ranges_and_exact_ids_add_up() -> None:
    selection = Selection(messages=((10, 11),), message_ids=frozenset({50 << 20}))
    accepted = [n for n in (9, 10, 11, 12, 50, 51) if selection.accepts(entry(id=n << 20), OUT)]
    assert accepted == [10, 11, 50]


# ─── dates ────────────────────────────────────────────────────


def test_since_and_until_include_their_days() -> None:
    selection = Selection(since=parse_since("2026-01-01"), until=parse_until("2026-01-31"))
    inside = [stamp(2026, 1, 1, 0, 0, 0), stamp(2026, 1, 15, 12, 0, 0), stamp(2026, 1, 31, 23, 59, 59)]
    outside = [stamp(2025, 12, 31, 23, 59, 59), stamp(2026, 2, 1, 0, 0, 0)]
    assert all(selection.accepts(entry(date=d), OUT) for d in inside)
    assert not any(selection.accepts(entry(date=d), OUT) for d in outside)


def test_a_date_time_bound_is_inclusive() -> None:
    selection = Selection(since=parse_since("2026-01-10T08:00"), until=parse_until("2026-01-10T18:30"))
    assert selection.accepts(entry(date=stamp(2026, 1, 10, 8, 0, 0)), OUT)
    assert selection.accepts(entry(date=stamp(2026, 1, 10, 18, 30, 0)), OUT)
    assert not selection.accepts(entry(date=stamp(2026, 1, 10, 7, 59, 59)), OUT)
    assert not selection.accepts(entry(date=stamp(2026, 1, 10, 18, 30, 1)), OUT)


def test_a_bound_with_an_offset_does_not_depend_on_the_local_time_zone() -> None:
    moment = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
    selection = Selection(since=parse_since("2026-01-10T15:00+03:00"))  # the same moment
    assert selection.accepts(entry(date=int(moment.timestamp())), OUT)
    assert not selection.accepts(entry(date=int(moment.timestamp()) - 1), OUT)


def test_since_after_until_is_refused() -> None:
    with pytest.raises(ValueError, match="nothing can match: since 2026-02-01 is after until 2026-01-01"):
        Selection(since=parse_since("2026-02-01"), until=parse_until("2026-01-01"))
    Selection(since=parse_since("2026-01-01"), until=parse_until("2026-01-01"))  # one day is fine


@pytest.mark.parametrize("since", ["0001-01-01", "1969-12-31", "1970-01-01"])
@pytest.mark.parametrize("until", ["3001-01-01", "9999-12-31"])
def test_bounds_far_from_every_message_are_bounds_like_any_other(since: str, until: str) -> None:
    """ "From the beginning" and "no end": local times that Windows cannot turn into a
    timestamp (1970-01-01 and earlier, the far future)."""
    message = entry(date=stamp(2026, 1, 15, 12, 0, 0))
    assert Selection(since=parse_since(since)).accepts(message, OUT)
    assert Selection(until=parse_until(until)).accepts(message, OUT)
    assert Selection(since=parse_since(since), until=parse_until(until)).accepts(message, OUT)
    assert not Selection(until=parse_until(since)).accepts(message, OUT)
    assert not Selection(since=parse_since(until)).accepts(message, OUT)
    with pytest.raises(ValueError, match=f"nothing can match: since {until} is after until {since}"):
        Selection(since=parse_since(until), until=parse_until(since))


# ─── names ────────────────────────────────────────────────────


def names(*patterns: str) -> Selection:
    return Selection(names=tuple(patterns))


def test_a_plain_name_is_a_substring_of_the_path() -> None:
    e = entry("Season 1/material/Slides Week 2.pdf")
    assert names("slides").accepts(e, OUT)  # the file name, ignoring case
    assert names("SEASON 1").accepts(e, OUT)  # a folder
    assert names("material/slides").accepts(e, OUT)  # across folders
    assert names("material\\Slides").accepts(e, OUT)  # typed the Windows way
    assert names("Season 1/").accepts(e, OUT) and not names("Season 10").accepts(e, OUT)
    assert not names("week 3").accepts(e, OUT)
    assert not names("export").accepts(e, OUT)  # only the path inside the channel folder counts


def test_a_glob_without_a_slash_is_matched_on_the_file_name() -> None:
    e = entry("Season 1/material/Slides Week 2.pdf")
    assert names("*.pdf").accepts(e, OUT)
    assert names("slides*").accepts(e, OUT)
    assert names("Slides Week ?.PDF").accepts(e, OUT)
    assert not names("*.mp4").accepts(e, OUT)
    assert not names("week*").accepts(e, OUT)  # the whole name has to match
    assert not names("season*").accepts(e, OUT)  # folders are not file names


def test_a_glob_with_a_slash_is_matched_from_a_folder_to_the_end() -> None:
    e = entry("Season 1/material/Slides Week 2.pdf")
    assert names("Season 1/*").accepts(e, OUT)  # everything below the folder
    assert names("season ?/material/*.pdf").accepts(e, OUT)
    assert names("*/material/*").accepts(e, OUT)
    assert names("Season 1\\*").accepts(e, OUT)
    assert not names("Season 2/*").accepts(e, OUT)
    assert names("material/*").accepts(e, OUT)  # from any folder, not only the first one
    assert names("material/*.pdf").accepts(e, OUT) and names("material/slides*").accepts(e, OUT)
    assert not names("terial/*").accepts(e, OUT)  # a folder starts at a /
    assert not names("material/*.mp4").accepts(e, OUT)  # ...and the pattern runs to the end
    assert not names("Season 1/slides*").accepts(e, OUT)
    assert names("Season?1/*").accepts(e, OUT)  # ? is any one character...
    assert not names("Season 1?material/*").accepts(e, OUT)  # ...except the separator
    top = entry("material/Lista 01.pdf")  # the folder at the top of the channel folder
    assert names("material/*.pdf").accepts(top, OUT)


def test_a_leading_slash_anchors_at_the_channel_folder() -> None:
    e = entry("Season 1/material/Slides Week 2.pdf")
    assert names("/Season 1/*").accepts(e, OUT) and names("\\season 1\\material\\*").accepts(e, OUT)
    assert not names("/material/*").accepts(e, OUT)
    assert names("/season 1/").accepts(e, OUT)  # without wildcards: the path starts with it
    assert not names("/material/").accepts(e, OUT) and names("material/").accepts(e, OUT)
    assert names("/*.pdf").accepts(e, OUT)  # * is any text, / included


def test_only_star_and_question_mark_are_special() -> None:
    e = entry("[legendado] Coleção 1/[pt-br] Parte 01 (final).mp4")
    assert names("[pt-br]").accepts(e, OUT)
    assert names("[pt-br]*").accepts(e, OUT)
    assert names("[legendado] coleção 1/*").accepts(e, OUT)
    assert names("*(final).mp4").accepts(e, OUT)
    assert not names("[a-z]*").accepts(e, OUT)  # not a character class
    assert not names("Parte.01").accepts(e, OUT)  # a dot is a dot


def test_names_ignore_case_accents_and_unicode_composition() -> None:
    e = entry("Coleção 1/PARTE Ação.mp4")
    assert names("coleção").accepts(e, OUT) and names("COLEÇÃO 1").accepts(e, OUT)
    assert names("parte ação*").accepts(e, OUT)
    assert names("Colec\u0327a\u0303o").accepts(e, OUT)  # letters + combining marks
    assert names("colecao").accepts(e, OUT)  # accents are ignored, as in the tree's search
    assert names("colecao 1/parte acao.mp4").accepts(e, OUT) and names("PARTE ACAO*").accepts(e, OUT)
    assert names("fábulas").accepts(entry("Fabulas/Faixa 1.mp4"), OUT)
    assert names("fabulas").accepts(entry("Fábulas/Faixa 1.mp4"), OUT)
    assert not names("colecoes").accepts(e, OUT)


def test_names_match_text_written_with_combining_marks() -> None:
    decomposed = entry(unicodedata.normalize("NFD", "Coleção/Fábulas.pdf"))
    assert names("coleção/").accepts(decomposed, OUT) and names("fábulas*").accepts(decomposed, OUT)
    assert names("colecao/fabulas.pdf").accepts(decomposed, OUT)


def test_a_slash_that_folding_makes_stays_inside_its_name() -> None:
    """Folding turns a full-width solidus into `/`: it must not split the name it is in."""
    e = entry("S1/Faixa 1／2.mp4")
    assert names("faixa*").accepts(e, OUT)  # still a glob on the whole file name
    assert names("faixa 1／2").accepts(e, OUT)
    assert not names("2.*").accepts(e, OUT) and not names("*/2.mp4").accepts(e, OUT)


def test_any_of_several_names() -> None:
    selection = names("*.pdf", "intro")
    kept = selection.filter([entry("a/Intro.mp4"), entry("a/notes.pdf"), entry("a/outro.mp4")], OUT)
    assert [e.path.name for e in kept] == ["Intro.mp4", "notes.pdf"]


def test_a_path_outside_the_folder_is_matched_as_it_is() -> None:
    stray = Entry(msg=video("x"), ctx=Context(), path=Path("elsewhere") / "Intro.mp4")
    assert names("elsewhere/intro*").accepts(stray, OUT)
    assert names("intro*").accepts(stray, OUT)


# ─── size ─────────────────────────────────────────────────────


def test_max_size_skips_larger_files_only() -> None:
    selection = Selection(max_size=parse_size("1MB"))
    assert selection.accepts(entry(size=MB), OUT)
    assert selection.accepts(entry(size=1), OUT)
    assert not selection.accepts(entry(size=MB + 1), OUT)
    assert selection.accepts(entry(size=0), OUT)  # unknown size: nothing says it is too large


# ─── everything together ──────────────────────────────────────


def test_every_criterion_must_hold() -> None:
    selection = Selection(
        since=parse_since("2026-01-01"),
        until=parse_until("2026-01-31"),
        messages=((100, 200),),
        names=("*.pdf",),
        max_size=10 * MB,
    )
    in_january = stamp(2026, 1, 15, 12, 0, 0)

    def candidate(**changes: object) -> Entry:
        values: dict[str, object] = {"path": "Docs/a.pdf", "id": 150 << 20, "date": in_january, "size": MB}
        values.update(changes)
        return entry(values.pop("path"), **values)  # type: ignore[arg-type]

    assert selection.accepts(candidate(), OUT)
    assert not selection.accepts(candidate(date=stamp(2026, 2, 1, 0, 0, 0)), OUT)
    assert not selection.accepts(candidate(date=stamp(2025, 12, 31, 23, 0, 0)), OUT)
    assert not selection.accepts(candidate(id=201 << 20), OUT)
    assert not selection.accepts(candidate(path="Docs/a.mp4"), OUT)
    assert not selection.accepts(candidate(size=11 * MB), OUT)


def test_an_empty_selection_accepts_everything() -> None:
    selection = Selection()
    assert selection.is_empty and not selection
    entries = [entry(), entry("x/y.pdf", size=0), entry(id=3)]
    assert selection.filter(entries, OUT) == entries
    assert selection.describe() == "everything"
    for one in (
        Selection(since=datetime(2026, 1, 1)),
        Selection(until=datetime(2026, 1, 1)),
        Selection(messages=((1, 2),)),
        Selection(message_ids=frozenset()),
        Selection(names=("x",)),
        Selection(max_size=1),
    ):
        assert not one.is_empty and one


def test_filter_keeps_the_order_and_changes_nothing() -> None:
    entries = [entry("b/2.mp4"), entry("a/1.pdf"), entry("c/3.pdf")]
    before = [(e.path, e.status, e.msg) for e in entries]
    assert names("*.pdf").filter(entries, OUT) == [entries[1], entries[2]]
    assert [(e.path, e.status, e.msg) for e in entries] == before


def test_a_selection_is_immutable_and_can_be_varied() -> None:
    selection = Selection(names=("*.pdf",))
    with pytest.raises(dataclasses.FrozenInstanceError):
        selection.max_size = 5  # type: ignore[misc]
    smaller = dataclasses.replace(selection, max_size=5)
    assert (smaller.names, smaller.max_size, selection.max_size) == (("*.pdf",), 5, None)
    assert hash(selection) == hash(Selection(names=("*.pdf",)))


# ─── describe ─────────────────────────────────────────────────


def test_describe_is_one_short_line() -> None:
    selection = Selection(
        since=parse_since("2026-01-01"),
        messages=parse_messages("120-180"),
        names=("*.pdf",),
        max_size=parse_size("2GB"),
    )
    assert selection.describe() == 'since 2026-01-01 · messages 120-180 · name "*.pdf" · up to 2.0 GB'


def test_describe_shows_bounds_as_they_were_meant() -> None:
    assert Selection(until=parse_until("2026-01-31")).describe() == "until 2026-01-31"
    assert Selection(until=parse_until("2026-01-31T18:30")).describe() == "until 2026-01-31 18:30"
    assert Selection(since=parse_since("2026-01-31 18:30:15")).describe() == "since 2026-01-31 18:30:15"
    assert Selection(since=parse_since("2026-01-31T00:00+03:00")).describe() == "since 2026-01-31 00:00+03:00"
    whole = Selection(since=datetime(2026, 1, 1), until=datetime.combine(datetime(2026, 1, 1), time.max))
    assert whole.describe() == "since 2026-01-01 · until 2026-01-01"


def test_describe_lists_messages_and_names() -> None:
    assert Selection(messages=parse_messages("250")).describe() == "message 250"
    assert Selection(messages=parse_messages("120-180,250")).describe() == "messages 120-180, 250"
    assert names("*.pdf", "[x] intro").describe() == 'name "*.pdf" or "[x] intro"'
    album = Selection.of_messages([457 << 20, 456 << 20, 458 << 20, 470 << 20])
    assert album.describe() == "messages 456-458, 470"
    assert Selection.of_messages([456 << 20]).describe() == "message 456"
    many = Selection.of_messages(n << 20 for n in range(1, 40, 2))  # 20 separate posts
    assert many.describe() == "messages 1, 3, 5, 7, 9, 11, … 14 more"


def test_describe_tells_ids_without_a_post_number_apart() -> None:
    """An exact id that is not the id of a server message is not post number N: it says id:N."""
    assert Selection.of_messages([7]).describe() == "message id:7"
    local = (456 << 20) + 1
    mixed = Selection(messages=((120, 180),), message_ids=frozenset({local, 456 << 20}))
    assert mixed.describe() == f"messages 120-180, 456, id:{local}"
    assert Selection(message_ids=parse_message_spec("id:478150656")[1]).describe() == "message 456"


@pytest.mark.parametrize(
    "size", [0, 1, 1023, 1024, 1536, 500 * MB, 2 * GB, int(1.5 * GB), 3 * 1024**4, 1024**5]
)
def test_sizes_are_written_like_the_rest_of_the_program_writes_them(size: int) -> None:
    assert Selection(max_size=size).describe() == f"up to {fmt_size(size)}"


def test_documents_are_entries_like_any_other() -> None:
    message = doc("Lista 01.pdf", "caption", size=2 * MB)
    e = Entry(msg=message, ctx=Context(), path=OUT / "Season 1" / "material" / "Lista 01.pdf")
    assert Selection(names=("material/",), max_size=3 * MB).accepts(e, OUT)
    assert not Selection(names=("material/",), max_size=MB).accepts(e, OUT)
