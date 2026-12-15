"""Tests for the `file_names` strategy."""

from __future__ import annotations

from textstrat_util import by_folder

from factories import doc, info, photo, text, video
from tgdl.indexer.strategies.file_names import STRATEGY


def test_module_lesson_patterns_in_names() -> None:
    msgs = [
        text("Receitas completas da casa para você"),
        (a := video(file_name="Modulo_1-Aula_01-Introducao.mp4")),
        video(file_name="Modulo.1.Aula.02.Ingredientes.mp4"),
        doc("Modulo 1 - Aula 02 - lista de compras.pdf"),
        video(file_name="M02A01 - Massas.mp4"),
        video(file_name="M02A02 - Molhos.mp4"),
        photo(""),  # no file name: follows the previous file
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("Módulo 01",): 3, ("Módulo 02",): 3}
    assert (res.contexts[a.id].caption, res.contexts[a.id].seq_hint) == ("Introducao", 1)
    assert res.score >= 0.65


def test_numeric_prefix_names() -> None:
    msgs = [
        video(file_name=n)
        for n in ("01.01 - Arrival.mp4", "01.02 - Hotel.mp4", "02.01 - Beaches.mp4", "02.02 - Trails.mp4")
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("Module 01",): 2, ("Module 02",): 2}
    assert [c.caption for c in res.contexts.values()] == ["Arrival", "Hotel", "Beaches", "Trails"]


def test_shared_prefix_groups_collections() -> None:
    names = ["Receitas Basicas - 01.mp4", "Receitas Basicas - 02.mp4", "Receitas Basicas - 03.mp4",
             "Viagem ao Sul - 01.mp4", "Viagem ao Sul - 02 - Praias.mp4"]  # fmt: skip
    msgs = [video(file_name=n) for n in names]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("Receitas Basicas",): 3, ("Viagem ao Sul",): 2}
    last = res.contexts[msgs[-1].id]
    assert (last.caption, last.seq_hint) == ("Praias", 2)
    assert res.contexts[msgs[0].id].caption == "Receitas Basicas - 01"  # nothing else: original stem


def test_single_prefix_is_one_folder() -> None:
    msgs = [video(file_name=f"Receitas Basicas - {i:02d}.mp4") for i in range(1, 5)]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert by_folder(res) == {("Receitas Basicas",): 4}
    assert [c.seq_hint for c in res.contexts.values()] == [1, 2, 3, 4]


def test_names_survive_with_own_caption() -> None:
    msgs = [
        (a := video("Cenas extras", file_name="Temporada 1 - Episodio 1 - Chegada ao porto.mp4")),
        (b := video("Noite no farol", file_name="Temporada 1 - Episodio 2 - Farol.mp4")),
        video(file_name="Temporada 2 - Episodio 1 - Tempestade.mp4"),
    ]
    res = STRATEGY.analyze(msgs, info())
    assert res is not None
    assert res.contexts[a.id].caption == "Chegada ao porto - Cenas extras"
    assert res.contexts[b.id].caption == "Noite no farol"  # one contains the other: the longer survives


def test_junk_names_return_none() -> None:
    msgs = [
        video(file_name="VID-20230101-WA0001.mp4"),
        video(file_name="IMG_4455.MOV"),
        video(file_name="3f2a9c1e-1b2c-4d5e-8f90-1234567890ab.mp4"),
        video(file_name="video_2023-05-01_12-30-00.mp4"),
        doc("document.pdf"),
    ]
    assert STRATEGY.analyze(msgs, info()) is None


def test_unstructured_names_return_none() -> None:
    msgs = [doc(n) for n in ("cardapio.pdf", "mapa da cidade.png", "lista de compras.pdf", "ingressos.pdf")]
    assert STRATEGY.analyze(msgs, info()) is None
