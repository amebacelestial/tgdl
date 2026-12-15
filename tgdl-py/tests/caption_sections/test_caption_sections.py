"""`caption_sections`: the table of contents deduced from the files' own captions."""

from __future__ import annotations

from factories import doc, info, text, video
from tgdl.indexer.strategies.caption_sections import STRATEGY
from tgdl.models import Message


def episode(tag: str, title: str, *sections: str) -> Message:
    """A video stamped the way upload tools do it: tag + title, blank line, section lines."""
    return video(f"#{tag} {title}\n\n" + "\n".join(sections))


def two_level_series() -> list[Message]:
    return [
        episode("F001", "01. Boas-vindas", "01. Boas Vindas"),
        episode("F002", "02. Como assistir", "01. Boas Vindas"),
        episode("F003", "01. Por tras das cameras", "02. Pre-Estreia", "=03. Bastidores"),
        episode("F004", "02. Cenarios e figurinos", "02. Pre-Estreia", "=03. Bastidores"),
        episode("F005", "01. Primeiro ensaio", "02. Pre-Estreia", "=04. Ensaios"),
        episode("F006", "02. Ensaio geral", "02. Pre-Estreia", "=04. Ensaios"),
        episode("F007", "01. Sessao de abertura", "03. Estreia", "=25. Sessoes"),
        episode("F008", "02. Sessao extra", "03. Estreia", "=25. Sessoes"),
        episode("F009", "01. Palavras finais", "04. Encerramento"),  # a section with a single file
    ]


def folders(result, msgs: list[Message]) -> list[tuple[str, ...]]:
    return [result.contexts[m.id].folders for m in msgs]


def test_two_levels_are_deduced_without_any_menu_message() -> None:
    msgs = two_level_series()
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert folders(result, msgs) == [
        ("01. Boas Vindas",),
        ("01. Boas Vindas",),
        ("02. Pre-Estreia", "03. Bastidores"),  # the "=" marker is not part of the name
        ("02. Pre-Estreia", "03. Bastidores"),
        ("02. Pre-Estreia", "04. Ensaios"),
        ("02. Pre-Estreia", "04. Ensaios"),
        ("03. Estreia", "25. Sessoes"),
        ("03. Estreia", "25. Sessoes"),
        ("04. Encerramento",),  # kept although no other file repeats this line
    ]
    assert result.score == 1.0
    assert any("the menu message was not used" in n for n in result.notes)
    assert result.toc is not None
    assert [n.title for n in result.toc.children] == [
        "01. Boas Vindas",
        "02. Pre-Estreia",
        "03. Estreia",
        "04. Encerramento",
    ]
    assert [n.title for n in result.toc.children[1].children] == ["03. Bastidores", "04. Ensaios"]


def test_lesson_numbers_come_from_the_titles() -> None:
    msgs = two_level_series()
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    ctx = result.contexts[msgs[3].id]
    assert (ctx.seq_hint, ctx.caption) == (2, "Cenarios e figurinos")  # not "02. 02. Cenarios…"


def test_repeated_numbers_are_not_used_as_lesson_numbers() -> None:
    msgs = [
        episode("F001", "2024 Retrospectiva", "Lives"),
        episode("F002", "2024 Planejamento", "Lives"),
        episode("F003", "01. Intro", "Especiais"),
        episode("F004", "02. Final", "Especiais"),
    ]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert result.contexts[msgs[0].id].seq_hint is None
    assert result.contexts[msgs[0].id].caption == "2024 Retrospectiva"
    assert result.contexts[msgs[3].id].seq_hint == 2


def test_menu_split_over_several_messages_is_only_a_cross_check() -> None:
    series = two_level_series()
    archive = doc("Extras-001.rar", "#Doc001\n\nExtras-001.rar")  # file name line, no section line
    menu_1 = text("Menu\n\nArquivos\n#Doc001\n\n= 01. Boas Vindas\n#F001 #F002\n\n== 03. Bastidores\n#F003")
    menu_2 = text(
        "#F004\n\n== 04. Ensaios\n#F005 #F006\n\n== 25. Sessoes\n#F007 #F008\n\n= 04. Encerramento\n#F009"
    )
    msgs = [archive, *series, menu_1, menu_2]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    # the sections are the same as without the menu…
    assert folders(result, series) == folders(STRATEGY.analyze(series, info()), series)
    # …the menu only places the file that has no section line, and is compared with the result
    assert result.contexts[archive.id].folders == ("Arquivos",)
    assert result.stats["files_placed_by_menu"] == 1
    assert (result.stats["menu_checked"], result.stats["menu_agreed"]) == (9, 9)  # #F004 continues in menu_2
    assert not result.excluded_ids


def test_disagreement_with_the_menu_is_reported_and_the_captions_win() -> None:
    series = two_level_series()
    wrong_menu = text(
        "Menu\n\n= Um nome\n#F001 #F002 #F003 #F004\n= Outro nome\n#F005 #F006 #F007 #F008 #F009"
    )
    result = STRATEGY.analyze([*series, wrong_menu], info())
    assert result is not None
    assert folders(result, series)[0] == ("01. Boas Vindas",)
    assert any("differs from the channel's menu message on 9 of 9 files" in n for n in result.notes)


def test_a_line_shared_by_every_file_is_not_a_section() -> None:
    msgs = [
        episode("F001", "Episodio 1", "Serie Completa", "Temporada A"),
        episode("F002", "Episodio 2", "Serie Completa", "Temporada A"),
        episode("F003", "Episodio 3", "Serie Completa", "Temporada B"),
        episode("F004", "Episodio 4", "Serie Completa", "Temporada B"),
    ]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert folders(result, msgs) == [("Temporada A",), ("Temporada A",), ("Temporada B",), ("Temporada B",)]


def test_children_written_before_parents_are_reordered() -> None:
    msgs = [
        episode("F001", "Episodio 1", "Bastidores", "Pre-Estreia"),
        episode("F002", "Episodio 2", "Bastidores", "Pre-Estreia"),
        episode("F003", "Episodio 3", "Ensaios", "Pre-Estreia"),
        episode("F004", "Episodio 4", "Sessoes", "Estreia"),
        episode("F005", "Episodio 5", "Entrevistas", "Estreia"),
        episode("F006", "Episodio 6", "Entrevistas", "Estreia"),
    ]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    # parents first; folders without numbers of their own are numbered in channel order
    assert folders(result, msgs)[0] == ("01 Pre-Estreia", "Bastidores")
    assert folders(result, msgs)[3] == ("02 Estreia", "01 Sessoes")
    assert folders(result, msgs)[-1] == ("02 Estreia", "02 Entrevistas")


def test_numbered_sections_keep_their_names() -> None:
    msgs = two_level_series()
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert not any("numbered to keep" in n for n in result.notes)
    assert result.contexts[msgs[0].id].folders == ("01. Boas Vindas",)


def test_free_text_captions_do_not_apply() -> None:
    msgs = [video(f"Episodio {n}\n\nNeste episodio falamos sobre o assunto numero {n}.") for n in range(1, 8)]
    assert STRATEGY.analyze(msgs, info()) is None
    assert STRATEGY.analyze([video("Episodio 1"), video("Episodio 2"), video("Episodio 3")], info()) is None


def test_a_single_section_does_not_apply() -> None:
    msgs = [episode(f"F{n:03d}", f"Episodio {n}", "Unica temporada") for n in range(1, 6)]
    assert STRATEGY.analyze(msgs, info()) is None
