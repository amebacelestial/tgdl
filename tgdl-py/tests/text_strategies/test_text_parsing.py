"""Unit tests for the private text-parsing helpers."""

from __future__ import annotations

import pytest
from textstrat_util import rich, u16

from factories import text
from tgdl.indexer.strategies._textparse import (
    MessageLink,
    extract_links,
    file_stem,
    find_kw_numbers,
    fold,
    group_lesson_runs,
    guess_language,
    is_junk_file_name,
    module_names,
    parse_heading_line,
    parse_message_link,
    parse_number,
    parse_numbering,
    utf16_span,
)
from tgdl.models import LinkButton, TextEntity


def test_fold_keeps_length_and_strips_accents() -> None:
    for s in ("ÁLBUM 02 – Canções", "Canção ª º", "📚 Faixa", "İstanbul"):
        assert len(fold(s)) == len(s)
    assert fold("ÁLBUM Ção") == "album cao"


@pytest.mark.parametrize(
    ("token", "original", "expected"),
    [("12", None, 12), ("IV", "IV", 4), ("xx", "XX", 20), ("vi", "vi", None), ("dois", None, 2),
     ("TRÊS", None, 3), ("twelve", None, 12), ("diez", None, 10), ("dos", None, None)],
)  # fmt: skip
def test_parse_number(token: str, original: str | None, expected: int | None) -> None:
    assert parse_number(token, original) == expected


def test_find_kw_numbers_variants() -> None:
    found = find_kw_numbers("1ª Aula do MÓDULO II, depois Primeiro Capítulo")
    assert [(k.family, k.number) for k in found] == [("lesson", 1), ("module", 2), ("chapter", 1)]
    found = find_kw_numbers("2ª Temporada, Episódio IV")
    assert [(k.family, k.number) for k in found] == [("season", 2), ("episode", 4)]
    assert find_kw_numbers("episódio um pouco diferente") == []  # spelled number followed by prose
    assert find_kw_numbers("temporadas 1 a 5") == []  # plural is a listing, not a heading


@pytest.mark.parametrize(
    ("line", "module", "lesson", "title"),
    [
        ("Módulo 2 - Aula 3 - Título", 2, 3, "Título"),
        ("Mod 02 | Aula 07: Receitas", 2, 7, "Receitas"),
        ("MODULO 3 AULA 2 sem acento", 3, 2, "sem acento"),
        ("M02A03 Intro", 2, 3, "Intro"),
        ("M2 A3", 2, 3, ""),
        ("M02E05 - Final", 2, 5, "Final"),
        ("S01E02 Pilot", 1, 2, "Pilot"),
        ("[02.03] Canções", 2, 3, "Canções"),
        ("02.03 - Canções", 2, 3, "Canções"),
        ("2.3 Receitas", 2, 3, "Receitas"),
        ("1x02 Episode", 1, 2, "Episode"),
        ("Aula 05 - Pães", None, 5, "Pães"),
        ("05 - Ensaios", None, 5, "Ensaios"),
        ("▶️ AULA 07: Ensaios 🔥", None, 7, "Ensaios"),
        ("Aula 3 do Módulo 2 - Revisão", 2, 3, "Revisão"),
        ("Aula 5 - Revisão do Módulo 1", None, 5, "Revisão do Módulo 1"),
        ("Aula 3 - Parte 2", None, 3, "Parte 2"),
        ("Parte 2 - Live", None, 2, "Live"),
        ("Clase 4: Postres", None, 4, "Postres"),
        ("Lesson Four - Harbors", None, 4, "Harbors"),
        ("Temporada 2 - Episódio 3 - Bastidores", 2, 3, "Bastidores"),
        ("Episódio 3 da Temporada 2 - Entrevista", 2, 3, "Entrevista"),
    ],
)
def test_parse_numbering(line: str, module: int | None, lesson: int | None, title: str) -> None:
    n = parse_numbering(line)
    assert n is not None
    assert (n.module, n.lesson, n.title) == (module, lesson, title)


@pytest.mark.parametrize(
    "line",
    [
        "1.5 horas de conteúdo",
        "01.02.2023 live",
        "3 dicas para viajar",
        "Bom dia pessoal",
        "2.5 GB de material",
        "",
    ],
)
def test_parse_numbering_rejects(line: str) -> None:
    assert parse_numbering(line) is None


def test_parse_numbering_module_title_and_prefix() -> None:
    n = parse_numbering("Podcast Viagens - Temporada 2 - Entrevistas - Episódio 3 - Bastidores")
    assert n is not None
    assert (n.prefix, n.module_title, n.title) == ("Podcast Viagens", "Entrevistas", "Bastidores")


@pytest.mark.parametrize(
    ("line", "cls", "number"),
    [
        ("📚 MÓDULO 02 – Canções", "P", 2),
        ("➡️ Unidade 2", "P", 2),
        ("1º Módulo", "P", 1),
        ("Semana III", "P", 3),
        ("🎬 TEMPORADA 02 – Bastidores", "P", 2),
        ("Aula 4", "C", 4),
        ("Episódio 4", "C", 4),
        ("lesson 4 - harbors", "C", 4),
        ("01 - Introdução", "N", 1),
        ("1. Intro", "N", 1),
        ("SABORES DO MAR", "T", None),
    ],
)
def test_parse_heading_line(line: str, cls: str, number: int | None) -> None:
    h = parse_heading_line(line)
    assert h is not None
    assert (h.cls, h.number) == (cls, number)


@pytest.mark.parametrize("line", ["ATENÇÃO PESSOAL", "Bom dia!", "#Temporada2", "━━━━━━", "OK", "x" * 120])
def test_parse_heading_line_rejects(line: str) -> None:
    assert parse_heading_line(line) is None


def test_heading_with_prose_is_flagged() -> None:
    h = parse_heading_line("Episódio 5 já está disponível")
    assert h is not None and h.spaced_lower
    h2 = parse_heading_line("Episódio 5 - Já disponível")
    assert h2 is not None and not h2.spaced_lower


def test_file_stem_and_junk() -> None:
    assert file_stem("Temporada_1.Episodio_02.mp4") == "Temporada 1 Episodio 02"
    assert file_stem("01.02 - Viagens.mp4") == "01.02 - Viagens"
    assert file_stem("01_02_intro.mkv") == "01.02 intro"
    for junk in (
        "IMG_1234.JPG",
        "VID-20230101-WA0001.mp4",
        "video_2023-05-01_12-30-00.mp4",
        "3f2a9c1e-1b2c-4d5e-8f90-1234567890ab.pdf",
        "123456789.mp4",
        "a1b2c3d4e5f6a7b8.mp4",
        None,
    ):
        assert is_junk_file_name(junk), junk  # fmt: skip
    for good in (
        "Receitas Basicas - 01.mp4",
        "01.mp4",
        "Temporada 1 - Episodio 2.mp4",
        "video clipe 3 - praias.mp4",
    ):
        assert not is_junk_file_name(good), good


def test_utf16_span_with_emoji() -> None:
    s = "📚👉 Faixa 1"
    start, end = utf16_span(s, u16("📚👉 "), u16("Faixa 1"))
    assert s[start:end] == "Faixa 1"


def test_extract_links_entities_raw_and_buttons() -> None:
    body, ents = rich(
        "🔥🔥 ", ("Faixa 1", "https://t.me/c/1234567890/5"), "\nFaixa 2 https://t.me/c/1234567890/9"
    )
    m = text(body, entities=ents, buttons=(LinkButton("Faixa 3", "https://t.me/c/1234567890/12"),))
    spans = extract_links(m)
    assert [s.label for s in spans] == ["Faixa 1", "https://t.me/c/1234567890/9", "Faixa 3"]
    assert spans[-1].button


def test_extract_links_url_entity_after_emoji() -> None:
    body = "🎯🎯 https://t.me/c/1234567890/77"
    m = text(body, entities=(TextEntity(offset=u16("🎯🎯 "), length=u16(body) - u16("🎯🎯 "), type="url"),))
    (span,) = extract_links(m)
    assert span.url == "https://t.me/c/1234567890/77"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://t.me/c/1234567890/45", MessageLink("c:1234567890", 45)),
        ("t.me/c/1234567890/7/45", MessageLink("c:1234567890", 45)),
        ("https://t.me/DiarioDeViagem/45?single", MessageLink("u:diariodeviagem", 45)),
        ("https://telegram.me/s/diariodeviagem/45", MessageLink("u:diariodeviagem", 45)),
        ("tg://privatepost?channel=1234567890&post=45", MessageLink("c:1234567890", 45)),
        ("tg://resolve?domain=diariodeviagem&post=45", MessageLink("u:diariodeviagem", 45)),
        ("https://t.me/joinchat/AAAA", None),
        ("https://t.me/diariodeviagem", None),
        ("https://example.com/45", None),
    ],
)
def test_parse_message_link(url: str, expected: MessageLink | None) -> None:
    assert parse_message_link(url) == expected


def test_group_lesson_runs() -> None:
    assert group_lesson_runs([1, 2, 3, 1, 2]) == [0, 0, 0, 1, 1]
    assert group_lesson_runs([1, 2, 4, 3, 5]) == [0, 0, 0, 0, 0]  # out-of-order noise
    assert group_lesson_runs([None, 1, None, 2, 1]) == [None, 0, 0, 0, 1]
    assert group_lesson_runs([3, 3, 4, 1]) == [0, 0, 0, 1]


def test_module_names_are_consistent() -> None:
    keys = [(("module", 2), None), (("module", 10), "en"), (("module", 2), None)]
    names = module_names(keys, "pt", {("module", 2): "Canções"})
    assert names == {("module", 2): "Módulo 02 - Canções", ("module", 10): "Módulo 10"}


def test_guess_language() -> None:
    assert guess_language([text("Neste episódio você vai conhecer as praias do litoral com a gente")]) == "pt"
    assert guess_language([text("In this episode you will hear the story of the album")]) == "en"
    assert guess_language([text("En este episodio los viajeros cuentan con el guía")]) == "es"
