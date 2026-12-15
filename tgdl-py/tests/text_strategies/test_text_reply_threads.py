"""Tests for the `reply_threads` strategy."""

from __future__ import annotations

from textstrat_util import by_folder

from factories import doc, info, photo, text, video
from tgdl.indexer.strategies.reply_threads import STRATEGY


def test_media_grouped_under_replied_text() -> None:
    s1 = text("🎬 Episódio 1 - Abertura da série\nAssista e baixe o material abaixo.")
    s2 = text("Episódio 2 - Vizinhos")
    v1 = video("Intro", reply_to_id=s1.id)
    pdf1 = doc("slides.pdf", reply_to_id=v1.id)  # reply to a media message: inherits its section
    v2 = video("Parte 1", reply_to_id=s2.id, album_id=77)
    v3 = video("Parte 2", album_id=77)  # album member without reply
    v4 = video("Parte 3", reply_to_id=s2.id)
    loose = video("Live avulsa")
    msgs = [s1, v1, pdf1, s2, v2, v3, v4, loose]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {
        ("Episódio 1 - Abertura da série",): 2,
        ("Episódio 2 - Vizinhos",): 3,
        (): 1,
    }
    assert res.contexts[v2.id].caption == "Parte 1"
    assert {s1.id, s2.id} <= res.excluded_ids
    assert res.score > 0.4


def test_parent_text_chain_gives_two_levels() -> None:
    season = text("TEMPORADA 1 - Origens")
    episode = text("Episódio 1 - Chegada", reply_to_id=season.id)
    msgs = [
        season,
        episode,
        video("a", reply_to_id=episode.id),
        video("b", reply_to_id=episode.id),
        video("c"),
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res)[("TEMPORADA 1 - Origens", "Episódio 1 - Chegada")] == 2


def test_reply_cycles_are_guarded() -> None:
    a = video("a", id=10 << 20, reply_to_id=11 << 20)
    b = video("b", id=11 << 20, reply_to_id=10 << 20)
    t = text("Seção", id=12 << 20)
    c = video("c", id=13 << 20, reply_to_id=t.id)
    res = STRATEGY.analyze([a, b, t, c], info())
    assert res is not None
    assert res.contexts[a.id].folders == () and res.contexts[c.id].folders == ("Seção",)


def test_few_replies_return_none() -> None:
    s = text("Episódio 1")
    msgs = [s, video("a", reply_to_id=s.id), *[video(f"v{i}") for i in range(6)], photo("x")]
    assert STRATEGY.analyze(msgs, info()) is None
    assert STRATEGY.analyze([video("a"), video("b"), video("c")], info()) is None
