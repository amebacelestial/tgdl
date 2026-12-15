"""`tgdl.selection`: forum topics, hashtags and pinned posts (`--topic`, `--tag`, `--pinned`),
which are worked out on a channel's history (`Selection.for_channel`), and what sync keeps
of them (`tgdl.sync.StandingFilter`)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from factories import doc, photo, text, video
from tgdl import sync
from tgdl.indexer.filters import MediaFilter
from tgdl.models import ChannelInfo, Context, Entry, Message, TextEntity
from tgdl.selection import (
    GENERAL_TOPIC_ID,
    Selection,
    find_topic,
    parse_since,
    parse_tag,
    parse_topic,
)

OUT = Path("export") / "-1001"
TOPICS = {12: "News", 15: "Newsletter", 20: "Fábulas", 30: "2024", 31: "Help  desk"}
FORUM = ChannelInfo(chat_id=-1001, title="Forum", is_forum=True, topics=TOPICS)
PLAIN = ChannelInfo(chat_id=-1002, title="Plain channel")


def n(number: int) -> int:
    return number << 20


def history() -> list[Message]:
    """A forum: a menu post, tagged files, an album captioned on its first file, a header post
    over an untagged file, pinned posts (one of them an album pinned by its second file)."""
    return [
        text("Menu #viagem #mapa #Navegação", id=n(1)),
        video("Intro #Viagem", file_name="intro.mp4", id=n(2), topic_id=12),
        photo("Album #Navegação", id=n(3), album_id=7, topic_id=12),
        photo("", id=n(4), album_id=7, topic_id=12),
        doc("notes.pdf", "", id=n(5), album_id=7, topic_id=12),
        text("Header #mapa", id=n(6)),
        video("Fable", file_name="fable.mp4", id=n(7), topic_id=20),
        doc("rules.pdf", "Rules", id=n(8), is_pinned=True),  # General: no topic id
        photo("Pinned album", id=n(9), album_id=8, topic_id=15),
        photo("", id=n(10), album_id=8, topic_id=15),
        video("Outro", file_name="outro.mp4", id=n(11), topic_id=15),
        doc("own.pdf", "First #a", id=n(12), album_id=9),  # an album of files with captions of their own
        doc("other.pdf", "Second #b", id=n(13), album_id=9),
    ]


INFO = dataclasses.replace(FORUM, pinned_ids=frozenset({n(10)}))


def entries(messages: list[Message]) -> list[Entry]:
    return [Entry(msg=m, ctx=Context(), path=OUT / f"{m.id >> 20}.bin") for m in messages if m.media]


def taken(selection: Selection, messages: list[Message] | None = None, info: ChannelInfo = INFO) -> list[int]:
    """The post numbers of the files `selection` takes in the channel."""
    messages = history() if messages is None else messages
    bound = selection.for_channel(messages, info)
    return [e.msg.id >> 20 for e in bound.filter(entries(messages), OUT)]


# ─── --topic ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("query", "topic"),
    [
        ("News", (12, "News")),
        ("news", (12, "News")),  # an exact name wins over "Newsletter", which contains it
        (" NEWS ", (12, "News")),
        ("letter", (15, "Newsletter")),  # a unique part is enough
        ("fabulas", (20, "Fábulas")),  # accents and case do not count
        ("FÁBULAS", (20, "Fábulas")),
        ("help desk", (31, "Help  desk")),  # nor runs of spaces
        ("12", (12, "News")),  # a number is a topic id
        ("2024", (30, "2024")),  # ... unless no topic has that id: then it is a name
        ("general", (GENERAL_TOPIC_ID, "General")),  # always there in a forum
        ("1", (GENERAL_TOPIC_ID, "General")),
    ],
)
def test_a_topic_is_found_by_name_part_or_id(query: str, topic: tuple[int, str]) -> None:
    assert find_topic(parse_topic(query), FORUM) == topic


def test_a_part_of_several_names_is_ambiguous() -> None:
    with pytest.raises(ValueError) as error:
        find_topic("new", FORUM)
    assert str(error.value) == (
        "--topic 'new' matches 2 topics: 'News' (12), 'Newsletter' (15). To take one, give more of "
        "the name, or the topic id (--topic 12); to take them all, give each one"
    )


def test_two_topics_of_the_same_name_are_told_apart_by_their_ids() -> None:
    twins = dataclasses.replace(FORUM, topics={**TOPICS, 40: "news"})
    with pytest.raises(
        ValueError,
        match=r"matches 2 topics: 'News' \(12\), 'news' \(40\)\. To take one, give "
        r"the topic id \(--topic 12\)",
    ):
        find_topic("News", twins)
    assert find_topic("40", twins) == (40, "news")


def test_an_unknown_topic_lists_the_topics() -> None:
    with pytest.raises(ValueError) as error:
        find_topic("sports", FORUM)
    assert str(error.value) == (
        "--topic 'sports': no topic of this chat has that name or id. Its topics: '2024' (30), "
        "'Fábulas' (20), 'General' (1), 'Help  desk' (31), 'News' (12), 'Newsletter' (15)"
    )
    with pytest.raises(ValueError, match="no topic of this chat has that name or id"):
        find_topic("99", FORUM)


def test_a_long_list_of_topics_is_cut() -> None:
    many = dataclasses.replace(FORUM, topics={i: f"Topic {i:03}" for i in range(2, 60)})
    with pytest.raises(ValueError) as error:
        find_topic("nothing", many)
    assert str(error.value).endswith("'Topic 020' (20), … 39 more")


def test_a_chat_that_is_no_forum_says_so() -> None:
    with pytest.raises(ValueError) as error:
        Selection(topics=("News",)).for_channel(history(), PLAIN)
    assert str(error.value) == "--topic 'News': this chat is not a forum, so it has no topics"


def test_hostile_topic_names_are_quoted_harmlessly() -> None:
    hostile = dataclasses.replace(
        FORUM, topics={12: "[bold]x[/bold]\x1b[31m", 13: "a\nb‮c", 14: "y" * 200, 15: "zero​width"}
    )
    with pytest.raises(ValueError) as error:
        find_topic("‮query\n", hostile)
    message = str(error.value)
    assert "\x1b" not in message and "‮" not in message and "\n" not in message
    assert "​" not in message and "zero\\u200bwidth" in message
    assert "[bold]x[/bold]" in message and "y" * 59 + "…" in message and "y" * 61 not in message
    found = Selection(topic_ids=((13, "a\nb‮c"),)).describe()
    assert "\n" not in found and "‮" not in found


def test_files_of_a_topic() -> None:
    assert taken(Selection(topics=("news",))) == [2, 3, 4, 5]
    assert taken(Selection(topics=("fabulas", "15"))) == [7, 9, 10, 11]  # alternatives
    assert taken(Selection(topics=("general",))) == [8, 12, 13]  # the messages without a topic


# ─── --tag ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("typed", "tag"), [("viagem", "viagem"), ("#Viagem", "viagem"), ("#tag@chan", "tag")]
)
def test_a_hashtag_is_taken_with_or_without_its_sign(typed: str, tag: str) -> None:
    assert parse_tag(typed) == tag


@pytest.mark.parametrize("typed", ["", "#", "##viagem", "two words", "#a#b", "a-b", "#x@", "#x@a b", "a,b"])
def test_what_is_not_one_hashtag_is_refused(typed: str) -> None:
    with pytest.raises(ValueError, match="one hashtag of letters, digits and _ per --tag"):
        parse_tag(typed)


@pytest.mark.parametrize("typed", ["viagem", "#VIAGEM", "ViAgEm"])
def test_hashtags_ignore_case(typed: str) -> None:
    assert taken(Selection(tags=(parse_tag(typed),))) == [2]


@pytest.mark.parametrize("typed", ["navegacao", "#NAVEGAÇÃO", "Navegação"])
def test_hashtags_ignore_accents(typed: str) -> None:
    """The other files of an album carry the caption of its first one, as Telegram shows
    them: the album is one post."""
    assert taken(Selection(tags=(parse_tag(typed),))) == [3, 4, 5]


def test_a_hashtag_only_a_menu_or_header_post_carries_takes_no_file() -> None:
    """#mapa is in the menu post and in a header post above fable.mp4; no file carries it.
    Tapping it in Telegram shows those two posts, and no file."""
    selection = Selection(tags=("mapa",))
    assert taken(selection) == []
    assert selection.unmatched(history(), INFO) == []  # messages carry it: it is not a typo
    assert Selection(tags=("vaigem",)).unmatched(history(), INFO) == [
        "No message of this channel carries #vaigem."
    ]


def test_files_of_an_album_with_captions_of_their_own_keep_their_own_hashtags() -> None:
    assert taken(Selection(tags=("a",))) == [12] and taken(Selection(tags=("b",))) == [13]


def test_hashtags_are_the_ones_telegram_marked() -> None:
    """With entities, the hashtags are what Telegram marked: `#mapa` inside a link is none."""
    marked = video("see #Mapa and https://x.org/#viagem", id=n(50), entities=(TextEntity(4, 5, "hashtag"),))
    messages = [*history(), marked]
    assert taken(Selection(tags=("mapa",)), messages) == [50]
    assert taken(Selection(tags=("viagem",)), messages) == [2]
    assert taken(Selection(tags=("viagem", "mapa")), messages) == [2, 50]  # alternatives


def test_a_hashtag_is_not_the_prefix_of_another() -> None:
    messages = [video("#f010", id=n(60)), video("#F01", id=n(61))]
    assert taken(Selection(tags=("f01",)), messages) == [61]


# ─── --pinned ─────────────────────────────────────────────────


def test_pinned_posts_and_albums() -> None:
    """rules.pdf was pinned when it was fetched; the album is pinned by its second photo,
    which only the channel's list of pinned messages says."""
    assert taken(Selection(pinned=True)) == [8, 9, 10]
    assert taken(Selection(pinned=True), info=FORUM) == [8]  # without that list: only what was fetched
    nothing = [m for m in history() if not m.is_pinned]
    assert Selection(pinned=True).unmatched(nothing, FORUM) == ["No message of this channel is pinned."]


# ─── together ─────────────────────────────────────────────────


def test_every_option_must_hold() -> None:
    assert taken(Selection(topics=("news",), tags=("navegacao",))) == [3, 4, 5]
    assert taken(Selection(topics=("news",), pinned=True)) == []
    assert taken(Selection(pinned=True, messages=((9, 9),))) == [9]
    assert taken(Selection(topics=("15",), pinned=True, names=("9.bin",))) == [9]
    assert taken(Selection(tags=("navegacao",), max_size=500_000)) == [3, 4]  # notes.pdf is larger
    early = Selection(tags=("viagem",), until=parse_since("2000-01-01"))
    assert taken(early) == []


def test_a_selection_must_be_worked_out_on_the_channel_first() -> None:
    with pytest.raises(RuntimeError, match="use for_channel first"):
        Selection(pinned=True).filter(entries(history()), OUT)
    plain = Selection(names=("*.pdf",))
    assert plain.for_channel(history(), INFO) is plain  # nothing to work out
    bound = Selection(topics=("news",)).for_channel(history(), INFO)
    assert bound.topics == () and bound.topic_ids == ((12, "News"),)
    assert bound.for_channel(history(), INFO).within == bound.within  # again: the same


def test_describe_and_emptiness() -> None:
    assert not Selection(pinned=True).is_empty and not Selection(tags=("x",)).is_empty
    assert not Selection(topics=("x",)).is_empty and not Selection(topic_ids=((1, "General"),)).is_empty
    selection = Selection(
        since=parse_since("2026-01-01"),
        topics=("new s",),
        tags=("viagem", "mapa"),
        pinned=True,
        names=("*.pdf",),
    )
    assert (
        selection.describe()
        == 'since 2026-01-01 · topic "new s" · tag #viagem or #mapa · pinned · name "*.pdf"'
    )
    bound = Selection(topics=("fabulas", "12")).for_channel(history(), INFO)
    assert bound.describe() == 'topic "Fábulas" or "News"'
    assert Selection(topic_ids=((99, ""),)).describe() == "topic id 99"


# ─── what sync keeps ──────────────────────────────────────────


def test_topics_and_hashtags_are_standing_and_pinned_is_one_off() -> None:
    bound = Selection(topics=("news",), tags=("viagem",), names=("*.mp4",)).for_channel(history(), INFO)
    standing = sync.StandingFilter.of(MediaFilter.all(), bound)
    assert standing == sync.StandingFilter(names=("*.mp4",), topics=((12, "News"),), tags=("viagem",))
    assert standing.describe() == 'every file · topic "News" · tag #viagem · name "*.mp4"'
    assert not sync.is_one_off(bound)
    assert sync.is_one_off(Selection(pinned=True)) and sync.is_one_off(Selection(tags=("x",), pinned=True))


def test_the_standing_filter_is_written_and_read_back(tmp_path: Path) -> None:
    standing = sync.StandingFilter(types=("video",), topics=((12, "News"), (1, "General")), tags=("viagem",))
    assert standing.to_dict() == {
        "types": ["video"],
        "topics": [{"id": 12, "name": "News"}, {"id": 1, "name": "General"}],
        "tags": ["viagem"],
    }
    sync.save_state(tmp_path, sync.SyncState(mark=n(5), filter=standing))
    assert sync.load_state(tmp_path).filter == standing


def test_an_older_state_file_still_loads(tmp_path: Path) -> None:
    (tmp_path / sync.SYNC_FILE_NAME).write_text(
        json.dumps({"version": 1, "mark": n(5), "filter": {"types": ["video"], "names": ["*.mp4"]}}),
        encoding="utf-8",
    )
    state = sync.load_state(tmp_path)
    assert not state.problem
    assert state.filter == sync.StandingFilter(types=("video",), names=("*.mp4",))
    assert state.filter.options() == Selection(names=("*.mp4",))


@pytest.mark.parametrize(
    "stored",
    [{"topics": [12]}, {"topics": [{"name": "News"}]}, {"topics": "News"}, {"tags": "viagem"}, {"tags": [3]}],
)
def test_a_stored_filter_that_cannot_be_read_takes_nothing(tmp_path: Path, stored: dict[str, object]) -> None:
    """A topic or hashtag sync cannot read must not turn into "every file"."""
    (tmp_path / sync.SYNC_FILE_NAME).write_text(
        json.dumps({"version": 1, "mark": n(5), "filter": {"types": ["all"], **stored}}), encoding="utf-8"
    )
    assert sync.load_state(tmp_path).problem


def test_a_run_option_replaces_its_stored_counterpart() -> None:
    standing = sync.StandingFilter(topics=((12, "News"),), tags=("viagem",))
    kept = sync.run_filter(0, standing)
    assert (kept.selection.topic_ids, kept.selection.tags, kept.overridden) == (
        ((12, "News"),),
        ("viagem",),
        False,
    )
    given = sync.run_filter(0, standing, options=Selection(topics=("fabulas",), pinned=True))
    assert (given.selection.topics, given.selection.topic_ids) == (("fabulas",), ())
    assert given.selection.tags == ("viagem",) and given.selection.pinned and given.overridden
    assert sync.run_filter(0, standing, options=Selection(tags=("mapa",))).selection.tags == ("mapa",)
