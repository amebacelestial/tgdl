"""Tests for the `headings` strategy."""

from __future__ import annotations

from textstrat_util import by_folder

from factories import doc, info, photo, text, video
from tgdl.indexer.strategies.headings import STRATEGY
from tgdl.models import Message

ANNOUNCEMENT = (
    "Pessoal, lembrando que a live de amanhã foi adiada para quinta-feira às 20h. "
    "Quem tiver perguntas sobre as gravações pode mandar no grupo de suporte que respondemos "
    "assim que possível. Até lá!"
)


def two_level_channel() -> tuple[list[Message], dict[str, Message]]:
    k: dict[str, Message] = {}
    msgs = [
        text("Bem-vindos ao canal!"),
        text("📚 MÓDULO 01 – Massas 📚"),
        text("Aula 1 - Introdução"),
        (k1 := video("Boas vindas")),
        doc("receita-1.pdf"),
        text("Aula 2 - Fermentação"),
        video("Fermentação parte 1"),
        video("Fermentação parte 2"),
        text(ANNOUNCEMENT),
        text("ATENÇÃO PESSOAL"),
        doc("tabela de medidas.pdf"),
        text("modulo 2 - pao caseiro"),  # no accents, lower case
        text("➡️ AULA 3: Fermento"),
        (k2 := video("")),
        video("Aula 03 - exemplos"),
        text("Aula 4 - Forno"),
        video("forno"),
        doc("forno.pdf"),
    ]
    k["first"], k["no_caption"] = k1, k2
    return msgs, k


def test_two_level_headings() -> None:
    msgs, k = two_level_channel()
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {
        ("MÓDULO 01 – Massas", "Aula 1 - Introdução"): 2,
        ("MÓDULO 01 – Massas", "Aula 2 - Fermentação"): 3,  # announcement and "ATENÇÃO" ignored
        ("modulo 2 - pao caseiro", "AULA 3 Fermento"): 2,  # ":" is not path-safe
        ("modulo 2 - pao caseiro", "Aula 4 - Forno"): 2,
    }
    assert res.score >= 0.7
    assert res.contexts[k["first"].id].caption == "Boas vindas"
    heading_ids = {m.id for m in msgs if m.media is None and m.text.startswith(("📚", "Aula", "modulo", "➡"))}
    assert heading_ids <= res.excluded_ids
    assert res.toc is not None and len(res.toc.children) == 2


def test_child_level_collapses_when_one_file_per_lesson() -> None:
    msgs = [text("TEMPORADA 1 - Começo")]
    for i in range(1, 4):
        msgs += [text(f"Episódio {i} - Tópico {i}"), video("")]
    msgs.append(text("TEMPORADA 2 - Reencontro"))
    for i in range(4, 7):
        msgs += [text(f"Episódio {i} - Tópico {i}"), video("")]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("TEMPORADA 1 - Começo",): 3, ("TEMPORADA 2 - Reencontro",): 3}
    vids = [m for m in msgs if m.media]
    assert [(res.contexts[m.id].caption, res.contexts[m.id].seq_hint) for m in vids[:3]] == [
        ("Tópico 1", 1),
        ("Tópico 2", 2),
        ("Tópico 3", 3),
    ]
    assert any("captions" in n for n in res.notes)
    assert res.score > 0.7


def test_numbered_titles_and_caps_headings() -> None:
    msgs = [
        text("VERÃO NO NORDESTE"),
        text("01 - Chegada"),
        video("a"),
        video("b"),
        text("02 - Músicas"),
        video("c"),
        video("d"),
        text("CIDADES HISTÓRICAS"),
        text("1. Igrejas"),
        video("e"),
        video("f"),
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {
        ("VERÃO NO NORDESTE", "01 - Chegada"): 2,
        ("VERÃO NO NORDESTE", "02 - Músicas"): 2,
        ("CIDADES HISTÓRICAS", "1. Igrejas"): 2,
    }


def test_toc_like_message_is_excluded_and_fills_titles() -> None:
    toc = text("Conteúdo do canal:\nTemporada 1 - Começo\nTemporada 2 - Viagem\nTemporada 3 - Retorno")
    msgs = [toc]
    for n in (1, 2, 3):
        msgs += [text(f"🎯 TEMPORADA {n}"), video(f"episódio {n}a"), video(f"episódio {n}b")]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert toc.id in res.excluded_ids
    assert set(by_folder(res)) == {
        ("TEMPORADA 1 - Começo",),
        ("TEMPORADA 2 - Viagem",),
        ("TEMPORADA 3 - Retorno",),
    }
    assert any("TOC-like" in n for n in res.notes)


def test_module_heading_listing_its_lessons_is_a_heading() -> None:
    m1 = text("MÓDULO 1 - Pães\nAula 1 - Farinha\nAula 2 - Sova\nAula 3 - Forno")
    m2 = text("MÓDULO 2 - Doces\nAula 4 - Caldas\nAula 5 - Cremes\nAula 6 - Bolos")
    msgs = [m1, video("x"), video("y"), m2, video("z"), video("w")]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("MÓDULO 1 - Pães",): 2, ("MÓDULO 2 - Doces",): 2}


def test_heading_title_on_second_line_and_photo_cover() -> None:
    msgs = [
        text("UNIDADE 1\nFotos antigas"),
        video("v1"),
        video("v2"),
        photo("Unidade 2 - Retratos"),  # module cover image opens the section
        video("v3"),
        video("v4"),
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("UNIDADE 1 - Fotos antigas",): 2, ("Unidade 2 - Retratos",): 3}


def test_media_before_first_heading_is_unplaced() -> None:
    early = video("trailer")
    msgs = [
        early,
        text("Episode 1 - Pilot"),
        video("a"),
        video("b"),
        text("Episode 2 - Arrival"),
        video("c"),
        video("d"),
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert res.contexts[early.id].folders == ()
    assert by_folder(res)[("Episode 1 - Pilot",)] == 2


def test_no_headings_returns_none() -> None:
    msgs = [
        text(ANNOUNCEMENT),
        video("Bastidores da viagem"),
        text("Bom dia! Hoje tem live às 20h, não percam."),
        video("Live gravada"),
        text("Episódio 5 já está disponível no canal"),
        doc("material.pdf"),
    ]
    assert STRATEGY.analyze(msgs, info()) is None


def test_scores_higher_on_headed_channel_than_on_unstructured_one() -> None:
    headed, _ = two_level_channel()
    stray = [
        text(ANNOUNCEMENT),
        text("01 - Introdução"),  # two stray numbered lines are not a structure
        video("a"),
        video("b"),
        text("Bom dia pessoal, tudo bem? Seguem os vídeos de hoje."),
        video("c"),
        text("02 - Avisos"),
        video("d"),
    ]
    late = [
        text(ANNOUNCEMENT),
        *[video(f"e{i}") for i in range(10)],
        text("Episódio 5 já está disponível"),  # prose, not a heading
        *[m for i in range(1, 4) for m in (text(f"0{i} - Extra {i}"), video(f"x{i}"))],
    ]
    good = STRATEGY.analyze(headed, info())
    assert good is not None and good.score >= 0.7
    assert STRATEGY.analyze(stray, info()) is None
    weak = STRATEGY.analyze(late, info())
    assert weak is not None
    assert weak.score < good.score / 3


def test_names_survive_when_child_level_collapses() -> None:
    """Collapsed lesson headings are combined with the file's own caption, never replace it."""
    msgs = [text("TEMPORADA 1 - Mar")]
    vids = []
    for i, (lesson, own) in enumerate(
        [("Partida", "cenas extras"), ("Tempestade", "Tempestade"), ("Ilha", "Episódio 03")], 1
    ):
        vids.append(video(own))
        msgs += [text(f"Episódio {i} - {lesson}"), vids[-1]]
    msgs += [text("TEMPORADA 2 - Terra"), text("Episódio 4 - Regresso"), video("")]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert [res.contexts[v.id].caption for v in vids] == [
        "Partida - cenas extras",
        "Tempestade",
        "Ilha",  # a generic own caption never replaces the lesson name
    ]
    assert [res.contexts[v.id].seq_hint for v in vids] == [1, 2, 3]
