"""Realistic channel dumps (tests/fixtures/text_*.json) run through every text strategy."""

from __future__ import annotations

from pathlib import Path

from textstrat_util import by_folder

from tgdl.indexer.strategies import caption_numbering, file_names, headings, reply_threads, toc_links
from tgdl.models import ChannelInfo, Message, StrategyResult, load_channel

STRATEGIES = {
    s.id: s
    for s in (
        toc_links.STRATEGY,
        headings.STRATEGY,
        caption_numbering.STRATEGY,
        file_names.STRATEGY,
        reply_threads.STRATEGY,
    )
}


def _run(
    fixtures_dir: Path, name: str
) -> tuple[ChannelInfo, list[Message], dict[str, StrategyResult | None]]:
    info, msgs = load_channel(fixtures_dir / name)
    return info, msgs, {sid: s.analyze(msgs, info) for sid, s in STRATEGIES.items()}


def test_series_with_pinned_link_toc(fixtures_dir: Path) -> None:
    _, msgs, res = _run(fixtures_dir, "text_series_toc_links.json")
    toc = res["toc_links"]
    assert toc is not None and toc.score >= 0.85
    scored = {k: r.score for k, r in res.items() if r is not None}
    assert max(scored, key=lambda k: scored[k]) == "toc_links"
    assert {"headings", "caption_numbering", "file_names"} <= set(scored)
    assert res["reply_threads"] is None
    assert by_folder(toc)[("TEMPORADA 02 – Estrada de terra", "Episódio 3 - Tempestade")] == 2
    cover = msgs[0]
    assert toc.contexts[cover.id].folders == ()  # posted before the first linked episode
    numbered = res["caption_numbering"]
    assert numbered is not None
    assert set(by_folder(numbered)) >= {("Temporada 01 - Chegada",), ("Temporada 03 - Festa",)}


def test_noisy_heading_channel(fixtures_dir: Path) -> None:
    _, _, res = _run(fixtures_dir, "text_headings_noisy.json")
    head = res["headings"]
    assert head is not None and head.score >= 0.7
    assert res["toc_links"] is None and res["caption_numbering"] is None
    folders = set(by_folder(head))
    assert ("Parte 2 - Sertão", "03 - Mirantes") in folders
    assert not any("ATENÇÃO" in part for f in folders for part in f)
    fn = res["file_names"]
    assert fn is None or fn.score < head.score / 2  # only the maps are named
