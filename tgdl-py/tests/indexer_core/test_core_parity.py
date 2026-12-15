"""Parity with the legacy Node indexer: Python paths == frozen goldens (tests/golden/).

Paths are built with `Naming.LEGACY` (the default LESSON naming adds lesson names on top).

Only the documented deviation is mapped: Node's initial contextual section "SemModulo"
is `_extras` in Python. Fixtures are designed without path collisions.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tgdl.indexer.filters import MediaFilter
from tgdl.indexer.paths import Naming
from tgdl.indexer.pipeline import analyze, build_entries, legacy_auto
from tgdl.indexer.strategies.fallback import linear, mirror
from tgdl.indexer.strategies.toc_hierarchical import STRATEGY as TOC_HIERARCHICAL
from tgdl.indexer.strategies.toc_tags_contextual import STRATEGY as TOC_CONTEXTUAL
from tgdl.models import ChannelInfo, Message, StrategyResult, load_channel

TESTS = Path(__file__).resolve().parent.parent
FIXTURES = TESTS / "fixtures"
GOLDEN = TESTS / "golden"
CASES = sorted(p.stem for p in FIXTURES.glob("core_*.json"))
MODES = ("auto", "linear", "mirror")


def node_equivalent(path: str) -> str:
    """Apply the documented deviation: Node's "SemModulo" folder is `_extras` in Python."""
    head, sep, rest = path.partition("/")
    return f"_extras{sep}{rest}" if head == "SemModulo" else path


def run_mode(messages: list[Message], info: ChannelInfo, mode: str) -> StrategyResult:
    if mode == "linear":
        result = linear.analyze(messages, info)
    elif mode == "mirror":
        result = mirror.analyze(messages, info)
    else:
        result = legacy_auto(s.analyze(messages, info) for s in (TOC_HIERARCHICAL, TOC_CONTEXTUAL, linear))
    assert result is not None
    return result


def test_every_fixture_has_a_golden() -> None:
    assert CASES, "no core_*.json fixtures found"
    for name in CASES:
        golden = json.loads((GOLDEN / f"{name}.json").read_text(encoding="utf-8"))
        assert set(golden) == set(MODES), name


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("name", CASES)
def test_paths_match_legacy_indexer(name: str, mode: str, tmp_path: Path) -> None:
    info, messages = load_channel(FIXTURES / f"{name}.json")
    golden = json.loads((GOLDEN / f"{name}.json").read_text(encoding="utf-8"))[mode]

    result = run_mode(messages, info, mode)
    index = build_entries(messages, result, tmp_path, MediaFilter.all(), naming=Naming.LEGACY)

    assert index.collisions == 0
    got = [{"id": e.msg.id, "path": e.path.relative_to(tmp_path).as_posix()} for e in index.entries]
    expected = [{"id": g["id"], "path": node_equivalent(g["path"])} for g in golden]
    assert got == expected


@pytest.mark.parametrize(
    ("name", "legacy"),
    [
        ("core_hierarchical", "toc_hierarchical"),
        ("core_hier_course_tags", "toc_hierarchical"),
        ("core_blocklist", "toc_tags_contextual"),
        ("core_simple", "toc_tags_contextual"),
        ("core_contextual", "toc_tags_contextual"),
        ("core_archives", "toc_tags_contextual"),
        ("core_duplicates", "toc_tags_contextual"),
        ("core_linear", "linear"),
    ],
)
def test_legacy_auto_choice(name: str, legacy: str) -> None:
    info, messages = load_channel(FIXTURES / f"{name}.json")
    assert run_mode(messages, info, "auto").strategy == legacy


def test_ranking_prefers_hierarchical_toc_on_its_fixture() -> None:
    info, messages = load_channel(FIXTURES / "core_hierarchical.json")
    ranked = analyze(
        messages,
        info,
        enrich_messages=False,
        strategies=[linear, mirror, TOC_CONTEXTUAL, TOC_HIERARCHICAL],
    )
    assert ranked[0].strategy == "toc_hierarchical"
    assert {r.strategy for r in ranked} >= {"linear", "mirror"}
