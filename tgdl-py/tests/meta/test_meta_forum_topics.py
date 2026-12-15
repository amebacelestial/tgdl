from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest
from meta_helpers import ctx, folders_by_caption

from factories import channel, doc, info, text, video
from tgdl.indexer.enrich import enrich
from tgdl.indexer.strategies import forum_topics
from tgdl.indexer.strategies.base import make_result
from tgdl.indexer.strategies.forum_topics import STRATEGY, topic_folder
from tgdl.models import ChannelInfo, Context, Message, StrategyResult, load_channel

TOPICS = {10: "Travel", 20: "Recipes"}


class FakeHeadings:
    """Tiny text strategy: text posts starting with "Season" open a section."""

    id = "fake_headings"
    label = "Fake headings"
    description = "test double"
    prior = 0.75

    def __init__(self) -> None:
        self.seen_infos: list[ChannelInfo] = []

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        self.seen_infos.append(info)
        section: str | None = None
        contexts: dict[int, Context] = {}
        excluded: list[int] = []
        for m in messages:
            if m.media is None and m.text.startswith("Season"):
                section = m.text
                excluded.append(m.id)
            elif m.media is not None:
                contexts[m.id] = Context(
                    folders=(section,) if section else (), caption=f"inner {m.text}", seq_hint=7
                )
        if not any(c.folders for c in contexts.values()):
            return None
        return make_result(self, messages, contexts, excluded_ids=excluded)


class Greedy:
    """Always claims a perfect structure; must never be nested (metadata/fallback ids)."""

    label = description = "test double"
    prior = 1.0

    def __init__(self, strategy_id: str) -> None:
        self.id = strategy_id

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        contexts = {m.id: Context(folders=(f"{self.id}-{i % 2}",)) for i, m in enumerate(messages) if m.media}
        return make_result(self, messages, contexts, fixed_score=1.0)


class Exploding:
    id = "exploding"
    label = description = "test double"
    prior = 0.99

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        raise RuntimeError("boom")


@pytest.fixture(autouse=True)
def empty_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never depend on the registered strategies: the registry is empty unless a test fills it."""
    monkeypatch.setattr("tgdl.indexer.strategies.all_strategies", lambda: ())


def use_registry(monkeypatch: pytest.MonkeyPatch, *strategies: object) -> None:
    monkeypatch.setattr("tgdl.indexer.strategies.all_strategies", lambda: strategies)


def test_one_folder_per_topic() -> None:
    msgs = channel(
        text("Welcome"),
        video("trip 1", topic_id=10),
        video("dish 1", topic_id=20),
        video("trip 2", topic_id=10),
        doc("rules.pdf", "rules"),  # no topic -> General
        video("misc", topic_id=30),  # unknown topic name
    )
    result = STRATEGY.analyze(msgs, info(is_forum=True, topics=TOPICS))
    assert result is not None
    assert folders_by_caption(result, msgs) == {
        "trip 1": ("Travel",),
        "trip 2": ("Travel",),
        "dish 1": ("Recipes",),
        "rules": ("General",),
        "misc": ("Topic 30",),
    }
    assert ctx(result, msgs[1]).caption == "trip 1"
    assert result.stats["topics"] == 4
    assert result.stats["nested_topics"] == 0
    assert "1 topics without a known name, shown as 'Topic <id>'" in result.notes
    assert "1 media outside any topic placed in 'General'" in result.notes
    assert any("flat folder per topic" in n for n in result.notes)


def test_topic_folder_names() -> None:
    topics = {10: "  Travel  ", 11: "   "}
    assert topic_folder(None, topics) == "General"
    assert topic_folder(10, topics) == "Travel"
    assert topic_folder(11, topics) == "Topic 11"  # blank name
    assert topic_folder(99, topics) == "Topic 99"
    assert topic_folder(1, topics) == "General"  # Telegram's General topic id
    assert topic_folder(1, {1: "Geral"}) == "Geral"


def test_topic_ids_without_forum_flag_apply() -> None:
    msgs = channel(video("a", topic_id=10), video("b", topic_id=20))
    result = STRATEGY.analyze(msgs, info(topics=TOPICS))
    assert result is not None
    assert result.stats["sections"] == 2


def test_not_applicable() -> None:
    assert STRATEGY.analyze(channel(video("a"), video("b")), info()) is None  # not a forum
    only_general = channel(video("a"), video("b"), text("t", topic_id=10))
    assert STRATEGY.analyze(only_general, info(is_forum=True, topics=TOPICS)) is None  # one topic with media
    assert STRATEGY.analyze([], info(is_forum=True)) is None


def test_nested_structure_inside_topics(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHeadings()
    use_registry(
        monkeypatch,
        Greedy("linear"),
        Greedy("by_type"),
        Greedy("albums"),
        Exploding(),
        STRATEGY,
        fake,
        Greedy("mirror"),
    )
    m1 = text("Season 1 - Basics", topic_id=10)
    m2 = text("Season 2 - Extras", topic_id=10)
    msgs = channel(
        m1,
        video("a", topic_id=10),
        video("b", topic_id=10),
        m2,
        video("c", topic_id=10),
        video("d", topic_id=10),
        text("Season X", topic_id=20),  # Recipes has too few media to be nested
        video("j1", topic_id=20),
        video("j2", topic_id=20),
    )
    result = STRATEGY.analyze(msgs, info(is_forum=True, topics=TOPICS))
    assert result is not None
    assert folders_by_caption(result, msgs) == {
        "a": ("Travel", "Season 1 - Basics"),
        "b": ("Travel", "Season 1 - Basics"),
        "c": ("Travel", "Season 2 - Extras"),
        "d": ("Travel", "Season 2 - Extras"),
        "j1": ("Recipes",),
        "j2": ("Recipes",),
    }
    assert ctx(result, msgs[1]).caption == "inner a"
    assert ctx(result, msgs[1]).seq_hint == 7
    assert ctx(result, msgs[-1]).caption == "j2"  # not nested: own caption
    assert result.excluded_ids == frozenset({m1.id, m2.id})
    assert result.stats["inner_strategies"] == {"fake_headings": 1}
    assert "Nested structure in 1 of 2 topics: fake_headings (1)" in result.notes
    assert all(not i.is_forum and not i.topics for i in fake.seen_infos)  # a topic looks like a plain channel


def test_inner_strategy_without_structure_keeps_topic_flat(monkeypatch: pytest.MonkeyPatch) -> None:
    use_registry(monkeypatch, FakeHeadings())
    msgs = channel(
        text("Season 1", topic_id=10),  # a single section is not structure worth nesting
        *(video(f"p{i}", topic_id=10) for i in range(4)),
        video("j", topic_id=20),
    )
    result = STRATEGY.analyze(msgs, info(is_forum=True, topics=TOPICS))
    assert result is not None
    assert {c.folders for c in result.contexts.values()} == {("Travel",), ("Recipes",)}
    assert result.excluded_ids == frozenset()


def test_discovery_failure_keeps_topics_flat(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken() -> tuple[()]:
        raise ImportError("half-written sibling module")

    monkeypatch.setattr("tgdl.indexer.strategies.all_strategies", broken)
    msgs = channel(*(video(f"p{i}", topic_id=10) for i in range(3)), video("j", topic_id=20))
    result = STRATEGY.analyze(msgs, info(is_forum=True, topics=TOPICS))
    assert result is not None
    assert result.stats["nested_topics"] == 0


def test_inner_candidates_exclude_metadata_and_fallbacks(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeHeadings()
    use_registry(monkeypatch, Greedy("linear"), STRATEGY, Greedy("hashtag_categories"), fake, Exploding())
    assert [s.id for s in forum_topics._inner_candidates()] == ["fake_headings", "exploding"]


def test_dump_fixture_with_enrichment(fixtures_dir: Path) -> None:
    channel_info, messages = load_channel(fixtures_dir / "meta_forum.json")
    enriched = enrich(messages, channel_info)
    result = STRATEGY.analyze(enriched, channel_info)
    assert result is not None
    by_id = {mid: (c.folders, c.caption) for mid, c in result.contexts.items()}
    assert by_id == {
        3145728: (("Landscapes",), "Episode 1 - Harbour"),  # caption propagated from the 2nd album item
        4194304: (("Landscapes",), "Episode 1 - Harbour"),
        5242880: (("Portraits",), "Lighting basics"),
        6291456: (("General",), "Rules"),
        7340032: (("Topic 33",), "Old export"),
    }
