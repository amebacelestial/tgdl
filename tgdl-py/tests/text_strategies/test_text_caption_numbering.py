"""Tests for the `caption_numbering` strategy."""

from __future__ import annotations

from textstrat_util import by_folder

from factories import doc, info, photo, text, video
from tgdl.indexer.strategies.caption_numbering import STRATEGY


def test_module_and_lesson_numbers() -> None:
    msgs = [
        text("Bem-vindos! Neste canal você vai conhecer a nossa cozinha."),
        (v1 := video("Módulo 1 - Aula 1 - Introdução")),
        video("Modulo 1 - Aula 2 - Utensílios"),
        (pdf := doc("roteiro.pdf")),  # no caption: inherits the module of the previous lesson
        text("MÓDULO 02 – Sobremesas"),
        (v3 := video("Mod 02 | Aula 02: Caramelização")),  # out of order on purpose
        video("MÓDULO 2 - AULA 1 - Pudim"),
        video("modulo 2 aula 3 sorvete"),
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("Módulo 01",): 3, ("Módulo 02 - Sobremesas",): 3}
    assert (res.contexts[v1.id].caption, res.contexts[v1.id].seq_hint) == ("Introdução", 1)
    assert (res.contexts[v3.id].caption, res.contexts[v3.id].seq_hint) == ("Caramelização", 2)
    assert res.contexts[pdf.id].folders == ("Módulo 01",)
    assert res.score >= 0.75
    assert res.stats["module_mode"] is True


def test_compact_forms_in_english_channel() -> None:
    msgs = [
        text("Welcome to the channel, this is the place where you watch the show"),
        video("S01E01 Pilot"),
        video("S01E02 The plan"),
        video("S02E01 Return"),
        video("S02E02 Ending"),
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("Season 01",): 2, ("Season 02",): 2}


def test_mixed_compact_and_dotted_forms_share_module_folders() -> None:
    msgs = [
        video("M01A01 Boas vindas"),
        video("[01.02] Bagagem"),
        video("M02A01 Praias"),
        video("2.2 Trilhas"),
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("Module 01",): 2, ("Module 02",): 2}
    assert [c.seq_hint for c in res.contexts.values()] == [1, 2, 1, 2]


def test_lesson_only_numbering_is_one_folder_not_one_per_lesson() -> None:
    msgs = [video(f"Episódio {i:02d} - Tema {i}") for i in (1, 2, 3, 5, 4, 6)]
    res = STRATEGY.analyze(msgs, info(title="Podcast de Viagens"))
    assert res is not None
    assert by_folder(res) == {("Podcast de Viagens",): 6}
    assert [c.seq_hint for c in res.contexts.values()] == [1, 2, 3, 5, 4, 6]
    assert res.score < 0.5  # a single folder is a weak structure


def test_lesson_restarts_split_into_parts_named_by_headings() -> None:
    msgs = [
        text("VERÃO NO LITORAL"),
        *[video(f"Episódio {i} - Litoral {i}") for i in (1, 2, 3)],
        text("INVERNO NA SERRA"),
        *[video(f"Episódio {i} - Serra {i}") for i in (1, 2, 3, 4)],
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("VERÃO NO LITORAL",): 3, ("INVERNO NA SERRA",): 4}


def test_file_name_fallback_when_caption_is_empty() -> None:
    msgs = [video(file_name=f"Temporada_{m}_Episodio_{a}.mp4") for m in (1, 2) for a in (1, 2)]
    msgs.append(video(file_name="IMG_1234.mp4"))
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("Season 01",): 2, ("Season 02",): 3}  # IMG_1234 follows the last episode
    assert any("from file names" in n for n in res.notes)


def test_names_survive() -> None:
    """Names from the channel are never dropped and never replaced by a generic "Episódio 03"."""
    msgs = [
        (a := video("Vida no Campo - Episódio 03 - Parte 2")),
        (b := video("Episódio 04", file_name="colheita de uva.mp4")),  # generic caption: file name wins
        (c := video("Episódio 05")),  # nothing meaningful anywhere: keep the generic caption
        video("Episódio 06 - Feira da cidade"),
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert res.contexts[a.id].caption == "Vida no Campo - Parte 2"
    assert res.contexts[a.id].seq_hint == 3
    assert res.contexts[b.id].caption == "colheita de uva"
    assert res.contexts[c.id].caption == "Episódio 05"


def test_chapter_numbers_one_file_each_are_lessons() -> None:
    msgs = [doc(f"cap{i}.mp3", f"Capítulo {i} - Parte da história") for i in range(1, 6)]
    res = STRATEGY.analyze(msgs, info(title="Livro"))
    assert res is not None
    assert by_folder(res) == {("Livro",): 5}
    assert [c.seq_hint for c in res.contexts.values()] == [1, 2, 3, 4, 5]


def test_unnumbered_captions_return_none() -> None:
    msgs = [
        video("Live de ontem"),
        video("Bastidores da gravação"),
        photo("Foto do cenário"),
        video("Episódio 3 - Ensaio"),
        doc("material.pdf"),
    ]
    assert STRATEGY.analyze(msgs, info()) is None
    assert STRATEGY.analyze([video("Episódio 1"), video("Episódio 2")], info()) is None  # too few
