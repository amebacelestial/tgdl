from __future__ import annotations

from meta_helpers import folders_by_caption

from factories import channel, doc, info, text, video
from tgdl.indexer.strategies.forward_origin import STRATEGY


def test_folder_per_origin() -> None:
    msgs = channel(
        text("daily picks"),
        video("a1", forward_origin="Viagens do Sul"),
        video("a2", forward_origin="Viagens do Sul "),
        doc("b.pdf", "b1", forward_origin="Receitas da Vila"),
        video("b2", forward_origin="Receitas da Vila"),
        video("own"),
    )
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert folders_by_caption(result, msgs) == {
        "a1": ("Viagens do Sul",),
        "a2": ("Viagens do Sul",),
        "b1": ("Receitas da Vila",),
        "b2": ("Receitas da Vila",),
        "own": (),
    }
    assert result.stats["origins"] == 2
    assert result.stats["coverage"] == 0.8
    assert any("not forwarded" in n for n in result.notes)


def test_mostly_original_content_does_not_apply() -> None:
    msgs = channel(
        video("x", forward_origin="A"), video("y", forward_origin="B"), video("z"), video("w"), video("v")
    )
    assert STRATEGY.analyze(msgs, info()) is None


def test_single_origin_does_not_apply() -> None:
    msgs = channel(video("x", forward_origin="A"), video("y", forward_origin="A"))
    assert STRATEGY.analyze(msgs, info()) is None
    assert STRATEGY.analyze(channel(text("only text", forward_origin="A")), info()) is None
