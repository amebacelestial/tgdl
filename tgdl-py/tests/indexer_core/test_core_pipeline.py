from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from factories import channel, doc, info, text, video
from tgdl.indexer import pipeline
from tgdl.indexer.filters import MediaFilter
from tgdl.indexer.pipeline import (
    analyze,
    build_entries,
    discover_strategies,
    index_channel,
    legacy_auto,
    resolve_status,
)
from tgdl.indexer.strategies.base import make_result
from tgdl.indexer.strategies.fallback import linear, mirror
from tgdl.indexer.strategies.toc_hierarchical import STRATEGY as TOC_HIERARCHICAL
from tgdl.indexer.strategies.toc_tags_contextual import STRATEGY as TOC_CONTEXTUAL
from tgdl.models import (
    ChannelInfo,
    Context,
    Entry,
    EntryStatus,
    Layout,
    Message,
    StrategyResult,
)

ALL = MediaFilter.all()


@dataclass
class Fake:
    """A strategy whose result is computed by `fn` (records the messages it saw)."""

    id: str
    prior: float
    fn: Callable[[Fake, Sequence[Message]], StrategyResult | None]
    label: str = "Fake"
    description: str = "fake strategy for tests"
    seen: list[Message] = field(default_factory=list)

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        self.seen = list(messages)
        return self.fn(self, messages)


def fixed(
    score: float, folders: tuple[str, ...] = ("A",)
) -> Callable[[Fake, Sequence[Message]], StrategyResult]:
    def fn(s: Fake, messages: Sequence[Message]) -> StrategyResult:
        contexts = {m.id: Context(folders=folders) for m in messages if m.media}
        return make_result(s, messages, contexts, fixed_score=score)

    return fn


def crash(s: Fake, messages: Sequence[Message]) -> StrategyResult:
    raise RuntimeError("boom")


def structured(contexts: dict[int, Context], excluded: frozenset[int] = frozenset()) -> StrategyResult:
    return StrategyResult(
        strategy="test",
        label="Test",
        layout=Layout.STRUCTURED,
        contexts=contexts,
        score=1.0,
        excluded_ids=excluded,
    )


def names(result: pipeline.IndexResult, out: Path) -> list[str]:
    return [e.path.relative_to(out).as_posix() for e in result.entries]


def with_media(msg: Message, **changes: object) -> Message:
    assert msg.media is not None
    return replace(msg, media=replace(msg.media, **changes))  # type: ignore[arg-type]


# ─── analyze ──────────────────────────────────────────────────


def test_crashing_strategy_is_skipped_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    msgs = channel(text("#A01 Intro"), video("Episódio 1"), video("Episódio 2"))
    with caplog.at_level(logging.ERROR, logger="tgdl.indexer.pipeline"):
        ranked = analyze(
            msgs, info(), enrich_messages=False, strategies=[Fake("crashy", 0.99, crash), TOC_CONTEXTUAL]
        )
    assert [r.strategy for r in ranked] == ["toc_tags_contextual", "linear", "mirror"]
    assert "crashy" in caplog.text


def test_zero_score_results_are_dropped_but_fallbacks_always_present() -> None:
    # Simple TOC: the section tags carry no titles, so everything stays unplaced (score 0).
    msgs = channel(text("#T01 #T02 #T03 #T04 #T05"), text("#T01"), video("a"))
    assert TOC_CONTEXTUAL.analyze(msgs, info()).score == 0  # type: ignore[union-attr]
    ranked = analyze(msgs, info(), enrich_messages=False, strategies=[TOC_CONTEXTUAL])
    assert [r.strategy for r in ranked] == ["linear", "mirror"]


def test_fallbacks_present_even_without_media() -> None:
    ranked = analyze(channel(text("hello")), info(), enrich_messages=False, strategies=[])
    assert [r.strategy for r in ranked] == ["linear", "mirror"]
    assert linear.analyze(channel(text("hello")), info()) is None


def test_ranking_by_score_then_prior() -> None:
    msgs = channel(video("a"), video("b"), doc("c.pdf"))
    low_prior = Fake("low_prior", 0.3, fixed(0.5))
    high_prior = Fake("high_prior", 0.6, fixed(0.5))
    best = Fake("best", 0.1, fixed(0.7))
    ranked = analyze(
        msgs, info(), enrich_messages=False, strategies=[low_prior, high_prior, best, mirror, linear]
    )
    assert [r.strategy for r in ranked] == ["best", "high_prior", "low_prior", "linear", "mirror"]


def test_discovery_includes_core_strategies() -> None:
    ids = {s.id for s in discover_strategies()}
    assert {"toc_hierarchical", "toc_tags_contextual", "linear", "mirror"} <= ids
    assert TOC_HIERARCHICAL.prior == 0.97 and TOC_CONTEXTUAL.prior == 0.9


def test_enrichment_is_applied_and_failures_are_tolerated(monkeypatch: pytest.MonkeyPatch) -> None:
    msgs = channel(video("a"))
    probe = Fake("probe", 0.5, fixed(0.5))

    monkeypatch.setattr(pipeline, "enrich", lambda m, i: [replace(x, text="enriched") for x in m])
    analyze(msgs, info(), strategies=[probe])
    assert [m.text for m in probe.seen] == ["enriched"]
    analyze(msgs, info(), enrich_messages=False, strategies=[probe])
    assert [m.text for m in probe.seen] == ["a"]

    def broken(m: Sequence[Message], i: ChannelInfo) -> list[Message]:
        raise RuntimeError("enrich failed")

    monkeypatch.setattr(pipeline, "enrich", broken)
    ranked = analyze(msgs, info(), strategies=[probe])
    assert ranked[0].strategy == "probe" and [m.text for m in probe.seen] == ["a"]


def test_legacy_auto_order() -> None:
    msgs = channel(video("a"))
    lin = linear.analyze(msgs, info())
    ctx = replace(lin, strategy="toc_tags_contextual")  # type: ignore[type-var]
    hier = replace(lin, strategy="toc_hierarchical")  # type: ignore[type-var]
    assert legacy_auto([None, lin, ctx, hier]).strategy == "toc_hierarchical"
    assert legacy_auto([lin, None, ctx]).strategy == "toc_tags_contextual"
    assert legacy_auto([lin]).strategy == "linear"
    with pytest.raises(ValueError):
        legacy_auto([None])


# ─── build_entries ────────────────────────────────────────────


def test_dedupe_by_unique_id_then_file_id(tmp_path: Path) -> None:
    a = video("Alpha")
    a_repost = with_media(video("Alpha again"), unique_id=a.media.unique_id)  # type: ignore[union-attr]
    b = with_media(video("Beta"), unique_id="")
    b_repost = with_media(video("Beta again"), unique_id="", file_id=b.media.file_id)  # type: ignore[union-attr]
    c = with_media(video("Gamma"), unique_id="", file_id=0)
    c2 = with_media(video("Delta"), unique_id="", file_id=0)
    msgs = channel(a, a_repost, b, b_repost, c, c2)
    result = build_entries(msgs, linear.build(msgs), tmp_path, ALL)
    assert result.duplicates == 2
    assert [e.msg.id for e in result.entries] == [a.id, b.id, c.id, c2.id]
    # Re-sequenced after dedupe (Node): no gaps.
    assert names(result, tmp_path) == [
        "_downloads/0001. Alpha.mp4",
        "_downloads/0002. Beta.mp4",
        "_downloads/0003. Gamma.mp4",
        "_downloads/0004. Delta.mp4",
    ]


def test_filter_excluded_ids_and_missing_contexts(tmp_path: Path) -> None:
    v = video("Faixa")
    d = doc("slides.pdf")
    d_repost = with_media(doc("slides.pdf", "again"), unique_id=d.media.unique_id)  # type: ignore[union-attr]
    skipped = video("TOC as video")
    loose = video("Solta")
    msgs = channel(v, d, d_repost, skipped, loose)
    result_in = structured({v.id: Context(("Album",)), d.id: Context(("Album",))}, frozenset({skipped.id}))
    result = build_entries(msgs, result_in, tmp_path, MediaFilter.from_choices(["video"]))
    assert result.duplicates == 0  # filtered-out duplicates are not counted
    assert names(result, tmp_path) == ["Album/01. Faixa.mp4", "_extras/01. Solta.mp4"]


def test_structured_sequencing_per_folder_with_seq_hint(tmp_path: Path) -> None:
    v1, v2, v3, v4, d1 = video("Um"), video("Dois"), video("Tres"), video("Quatro"), doc("a.pdf")
    msgs = channel(v1, d1, v2, v4, v3)
    contexts = {
        v1.id: Context(("A",), caption="Um"),
        d1.id: Context(("A",)),
        v2.id: Context(("A",), caption="Dois", seq_hint=5),
        v4.id: Context(("B",), caption="Quatro"),
        v3.id: Context(("A",), caption="Tres"),
    }
    result_in = structured(contexts)
    result = build_entries(msgs, result_in, tmp_path, ALL)
    assert names(result, tmp_path) == [
        "A/01. Um.mp4",
        "A/material/a.pdf",
        "A/05. Dois.mp4",
        "B/01. Quatro.mp4",
        "A/06. Tres.mp4",
    ]
    assert result_in.contexts[v1.id].seq is None  # strategy contexts are never mutated
    assert result.entries[0].ctx.seq == 1


def test_collisions_are_resolved_deterministically(tmp_path: Path) -> None:
    d1, d2, d3 = doc("Slides.pdf"), doc("slides.pdf"), doc("Slides.pdf")
    msgs = channel(d1, d2, d3)
    result_in = structured({m.id: Context(("Album",)) for m in msgs})
    first = build_entries(msgs, result_in, tmp_path, ALL)
    assert first.collisions == 2
    assert names(first, tmp_path) == [
        "Album/material/Slides.pdf",
        f"Album/material/slides [{d2.id}].pdf",
        f"Album/material/Slides [{d3.id}].pdf",
    ]
    assert names(build_entries(msgs, result_in, tmp_path, ALL), tmp_path) == names(first, tmp_path)


def test_mirror_name_clashes_get_a_suffix(tmp_path: Path) -> None:
    a, b = doc("roteiro.pdf"), doc("roteiro.pdf")
    msgs = channel(a, b)
    result = build_entries(msgs, mirror.build(msgs), tmp_path, ALL)
    assert names(result, tmp_path) == ["_mirror/roteiro.pdf", f"_mirror/roteiro [{b.id}].pdf"]


def test_status_from_disk(tmp_path: Path) -> None:
    done, partial, pending = video("done", size=5), video("partial", size=5), video("pending", size=5)
    unknown_full, unknown_empty = video("uf", size=0), video("ue", size=0)
    msgs = channel(done, partial, pending, unknown_full, unknown_empty)
    paths = {e.msg.id: e.path for e in build_entries(msgs, linear.build(msgs), tmp_path, ALL).entries}
    for msg, content in ((done, b"12345"), (partial, b"12"), (unknown_full, b"x"), (unknown_empty, b"")):
        paths[msg.id].parent.mkdir(parents=True, exist_ok=True)
        paths[msg.id].write_bytes(content)

    statuses = {e.msg.id: e.status for e in build_entries(msgs, linear.build(msgs), tmp_path, ALL).entries}
    assert statuses == {
        done.id: EntryStatus.DONE,
        partial.id: EntryStatus.PARTIAL,
        pending.id: EntryStatus.PENDING,
        unknown_full.id: EntryStatus.DONE,
        unknown_empty.id: EntryStatus.PARTIAL,  # zero bytes with unknown size (store.layout.disk_status)
    }
    assert resolve_status(Entry(msg=done, ctx=Context(), path=tmp_path)) is EntryStatus.PENDING  # a directory


# ─── index_channel ────────────────────────────────────────────


def test_index_channel_default_and_explicit_strategy(tmp_path: Path) -> None:
    msgs = channel(
        text("#A01\nIntro"), video("Episódio 1"), video("Episódio 2"), text("#A02\nFim"), video("Episódio 3")
    )
    strategies = [TOC_CONTEXTUAL, TOC_HIERARCHICAL]
    result = index_channel(msgs, info(), tmp_path, ALL, enrich_messages=False, strategies=strategies)
    assert result.strategy.strategy == "toc_tags_contextual"
    assert [c.strategy for c in result.candidates] == ["toc_tags_contextual", "linear", "mirror"]
    assert names(result, tmp_path) == [
        "Intro/01. Episódio 1.mp4",
        "Intro/02. Episódio 2.mp4",
        "Fim/01. Episódio 3.mp4",
    ]
    assert result.strategy.toc is not None and [n.title for n in result.strategy.toc.children] == [
        "Intro",
        "Fim",
    ]

    mirrored = index_channel(
        msgs, info(), tmp_path, ALL, "mirror", enrich_messages=False, strategies=strategies
    )
    assert mirrored.strategy.layout is Layout.MIRROR

    with pytest.raises(ValueError, match="unknown strategy"):
        index_channel(msgs, info(), tmp_path, ALL, "nope", enrich_messages=False, strategies=strategies)
    with pytest.raises(ValueError, match="does not apply"):
        index_channel(
            msgs, info(), tmp_path, ALL, "toc_hierarchical", enrich_messages=False, strategies=strategies
        )


def test_index_channel_can_force_a_zero_scored_strategy(tmp_path: Path) -> None:
    msgs = channel(text("#T01 #T02 #T03 #T04 #T05"), text("#T01"), video("a"))
    result = index_channel(
        msgs, info(), tmp_path, ALL, "toc_tags_contextual", enrich_messages=False, strategies=[TOC_CONTEXTUAL]
    )
    assert result.strategy.strategy == "toc_tags_contextual"
    assert names(result, tmp_path) == ["_extras/01. a.mp4"]


def test_index_channel_builds_entries_from_enriched_messages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "enrich", lambda m, i: [replace(x, text=x.text or "Herdado") for x in m])
    msgs = channel(video(""))
    result = index_channel(msgs, info(), tmp_path, ALL, "linear", strategies=[])
    assert names(result, tmp_path) == ["_downloads/0001. Herdado.mp4"]
