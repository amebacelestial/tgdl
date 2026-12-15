from __future__ import annotations

from dataclasses import replace

from tag_helpers import folders_of, series_channel, tdoc, tree_lines, ttext, tvideo

from factories import info
from tgdl.indexer.strategies.tag_index import STRATEGY, tags_to_verify, toc_lines
from tgdl.models import Message, StrategyResult

SECTION_1 = "01 Cidades históricas e vilarejos litorâneos"
SECTION_2 = "02 Estações de montanha"


def run(msgs: list[Message], **info_kw) -> StrategyResult:
    result = STRATEGY.analyze(msgs, info(**info_kw))
    assert result is not None
    return result


def test_strategy_metadata() -> None:
    assert STRATEGY.id == "tag_index"
    assert STRATEGY.prior == 0.98
    assert STRATEGY.label == "Telegram hashtag index"


# ─── (i) hierarchical TOC channel ─────────────────────────────


def test_hierarchical_toc_channel_offline() -> None:
    channel_info, msgs = series_channel()
    offline = replace(channel_info, tag_index={})
    result = STRATEGY.analyze(msgs, offline)
    assert result is not None
    assert result.excluded_ids == frozenset({msgs[1].id, msgs[3].id})  # the two TOC messages
    assert folders_of(result, msgs) == {
        "#Doc001": ("Arquivos",),  # TOC line above the tag names the folder
        "🎬 Aula 01 - Praia do Farol #F001": (SECTION_1,),
        "#F002 Resumo em PDF": (SECTION_1,),
        "#F003\nRua das Flores": (SECTION_1, "Roteiros"),
        "Ponte Velha #F004": (SECTION_1, "Roteiros"),
        "Episódio 05 - Estação do vale": (),  # no tag in the local copy: unplaced offline
        "Estação de inverno #F006": (SECTION_2,),
        "#F007": (SECTION_2, "Excursões"),
        "Passeios da lista 1 #F007": (SECTION_2, "Excursões"),
        "Encerramento": (),
    }
    ctx = result.contexts
    assert ctx[msgs[5].id].caption == "Aula 01 - Praia do Farol"
    assert ctx[msgs[5].id].seq_hint == 1  # "Aula 01" is an explicit lesson number
    assert ctx[msgs[7].id].caption == "Rua das Flores"  # first line is only the tag
    assert ctx[msgs[7].id].seq_hint is None
    assert ctx[msgs[11].id].caption == "lista-01"  # nothing meaningful: original file name stem
    assert result.stats["tag_source"] == "local"
    assert result.stats["toc_format"] == "hierarchical"
    assert result.stats["toc_tags"] == 10
    assert result.stats["media_tagged"] == 8
    assert result.stats["media_unplaced"] == 2
    assert "membership from message entities" in result.notes
    assert "hierarchical TOC with 10 tags in 2 message(s)" in result.notes
    assert "3 TOC tag(s) returned no media: #F005, #F008, #F009" in result.notes
    assert result.score > 0.75

    assert result.toc is not None
    assert result.toc.title == "Viagens — Série Completa"
    assert tree_lines(result.toc) == [
        "Arquivos [1]",
        SECTION_1,
        "  Aula 01 - Praia do Farol [1]",  # no TOC title: the video caption names the node
        "  Resumo em PDF [1]",
        "  Roteiros",
        "    Rua das Flores [1]",
        "    Ponte Velha [1]",
        SECTION_2,
        "  F005",  # no media and no name anywhere: the tag is the last resort
        "  Estação de inverno [1]",
        "  Excursões",
        "    Passeios da lista 1 [2]",  # the video caption wins over the PDF's file stem
        "    F008",
        "    F009",
    ]


def test_hierarchical_toc_channel_with_server_index() -> None:
    channel_info, msgs = series_channel()
    result = STRATEGY.analyze(msgs, channel_info)
    assert result is not None
    stale = msgs[9]
    assert result.contexts[stale.id].folders == (SECTION_2,)  # the server knows it carries #F005
    assert result.contexts[stale.id].caption == "Episódio 05 - Estação do vale"
    assert result.stats["tag_source"] == "server"
    assert result.stats["server_extra_ids"] == 1
    assert result.stats["media_unplaced"] == 1
    assert "membership from Telegram search (10 tags)" in result.notes
    assert any(
        n.startswith("server vs entities: 1 tag(s) differ") and n.endswith("the server wins")
        for n in result.notes
    )
    assert "2 TOC tag(s) returned no media: #F008, #F009" in result.notes
    assert result.score > 0.85


# ─── Lesson names (TOC per-tag titles) ────────────────────────


def _titled_toc_channel() -> list[Message]:
    return [
        ttext(
            "📚 Sumário\n= 01 Cidades históricas\n#F012 Praia do Farol\n#F013 Rua das Flores\n"
            "#F014 Mercado Central\n== Excursões\n#F015\n#F016 Lista de atrações",
            is_pinned=True,
        ),
        tvideo("#F012"),
        tvideo("Parte 2 #F012"),
        tvideo("Episódio 3 - Rua das Flores completo #F013"),
        tvideo("#F015 Saída"),
        tdoc("atracoes.pdf", "#F016"),
    ]


def test_toc_titles_become_lesson_names() -> None:
    msgs = _titled_toc_channel()
    result = run(msgs)
    ctx = result.contexts
    assert ctx[msgs[1].id].folders == ("01 Cidades históricas",)
    assert ctx[msgs[1].id].caption == "Praia do Farol"  # caption is only "#F012"
    assert ctx[msgs[2].id].caption == "Praia do Farol - Parte 2"
    assert ctx[msgs[3].id].caption == "Episódio 3 - Rua das Flores completo"  # already holds the title
    assert ctx[msgs[4].id].caption == "Saída"  # #F015 has no TOC title
    assert ctx[msgs[5].id].caption == "Lista de atrações"
    assert ctx[msgs[4].id].folders == ("01 Cidades históricas", "Excursões")
    assert tree_lines(result.toc) == [
        "01 Cidades históricas",
        "  Praia do Farol [2]",
        "  Rua das Flores [1]",
        "  Mercado Central",
        "  Excursões",
        "    Saída [1]",
        "    Lista de atrações [1]",
    ]


def test_toc_lines_titles_groups_and_lines() -> None:
    lines = toc_lines("Sumário:\nArquivos\n#Doc001\n= 01 Série\n#F001 Intro #F002 #F003 Fim\n#A01 • Bloco")
    assert lines.titles == {"f001": "Intro", "f003": "Fim", "a01": "Bloco"}
    assert lines.groups == {"doc001": "Arquivos"}
    assert lines.lines == [
        (False, ["doc001"]),
        (True, []),
        (False, ["f001", "f002", "f003"]),
        (False, ["a01"]),
    ]


# ─── (ii) server index vs. entities ───────────────────────────


def _block_channel() -> list[Message]:
    return [
        ttext("#B01 Episódio 1 – Introdução"),
        tvideo("Boas-vindas"),
        tdoc("slides-01.pdf"),
        ttext("#B02 Episódio 2 – Receitas"),
        tvideo("Receitas rápidas"),
        tvideo("Feijão"),
        ttext("Lembrete: live na sexta!"),
        tvideo("Molhos clássicos"),
    ]


def test_server_index_wins_over_entities() -> None:
    msgs = _block_channel()
    moved = msgs[7]  # locally it follows the #B02 header; the server says it carries #B01
    server = {
        "b01": (msgs[0].id, moved.id, 999_999_999),  # one id that is not in the history
        "b02": (msgs[3].id,),
    }
    result = run(msgs, tag_index=server)
    assert result.contexts[moved.id].folders == ("Episódio 1 – Introdução",)
    assert result.contexts[msgs[4].id].folders == ("Episódio 2 – Receitas",)
    assert result.stats["tag_source"] == "server"
    assert result.stats["server_extra_ids"] == 1
    assert result.stats["server_ids_not_in_history"] == 1
    assert "1 server result(s) are not in the local history" in result.notes
    assert any("server vs entities" in n and "the server wins" in n for n in result.notes)


def test_tags_missing_from_server_index_fall_back_to_entities() -> None:
    msgs = _block_channel()
    result = run(msgs, tag_index={"b01": (msgs[0].id,)})
    assert result.contexts[msgs[4].id].folders == ("Episódio 2 – Receitas",)
    assert result.stats["tags_filled"] == 1
    # a partial server index is the normal case: only the tags worth checking are searched
    assert result.stats["tag_source"] == "entities+server"
    assert "membership from message entities; 1 tag(s) checked with Telegram search" in result.notes


def test_tags_to_verify_lists_toc_tags_without_files() -> None:
    tags = [f"F{n:03d}" for n in range(1, 7)]
    toc = ttext("Sumário:\n= 01 Introdução\n" + " ".join(f"#{t}" for t in tags))
    msgs = [toc, *(tvideo(f"Episódio #{t}") for t in tags[:4])]  # F005 and F006 have no file
    assert tags_to_verify(msgs, info()) == ["f005", "f006"]
    assert tags_to_verify(msgs, info(), limit=1) == ["f005"]
    # an existing server index must not hide the gaps
    assert tags_to_verify(msgs, info(tag_index={"f005": ()})) == ["f005", "f006"]
    complete = [toc, *(tvideo(f"Episódio #{t}") for t in tags)]
    assert tags_to_verify(complete, info()) == []


def test_server_prefix_matches_are_dropped() -> None:
    msgs = [
        tvideo("Intro #A1"),
        tvideo("Outra #A1"),
        tvideo("Décima #A10"),
        tvideo("Décima parte 2 #A10"),
    ]
    a1, a10 = (msgs[0].id, msgs[1].id), (msgs[2].id, msgs[3].id)
    result = run(msgs, tag_index={"a1": a1 + a10, "a10": a10})  # "#a1" also matched "#A10"
    assert result.stats["prefix_matches_dropped"] == 2
    assert result.contexts[msgs[0].id].folders == ("A1",)
    assert result.contexts[msgs[2].id].folders == ("A10",)
    assert result.stats["server_extra_ids"] == 2  # still reported as a discrepancy


# ─── (iii) block headers ──────────────────────────────────────


def test_block_headers_are_inherited_by_untagged_media() -> None:
    msgs = [
        *_block_channel(),
        tvideo("#B03 Parte 1", album_id=77),
        tdoc("anexo.pdf", album_id=77),  # untagged album member follows its sibling
    ]
    result = run(msgs)
    assert folders_of(result, msgs) == {
        "Boas-vindas": ("Episódio 1 – Introdução",),
        "slides-01.pdf": ("Episódio 1 – Introdução",),
        "Receitas rápidas": ("Episódio 2 – Receitas",),
        "Feijão": ("Episódio 2 – Receitas",),
        "Molhos clássicos": ("Episódio 2 – Receitas",),  # a plain text post does not end the block
        "#B03 Parte 1": ("B03",),
        "anexo.pdf": ("B03",),
    }
    ctx = result.contexts
    assert ctx[msgs[1].id].seq_hint == 1  # header "Episódio 1" numbers the single video of its block
    assert ctx[msgs[4].id].seq_hint is None  # three videos under "Episódio 2": no hint
    assert ctx[msgs[1].id].caption == "Boas-vindas"  # the folder already holds the lesson name
    assert ctx[msgs[2].id].caption == "slides-01"
    assert result.stats["media_inherited"] == 6
    assert result.stats["block_headers"] == 2
    assert result.toc is not None
    assert [(n.title, n.msg_id, len(n.media_ids)) for n in result.toc.children] == [
        ("Episódio 1 – Introdução", msgs[0].id, 2),
        ("Episódio 2 – Receitas", msgs[3].id, 3),
        ("B03", None, 2),
    ]


def test_tagged_media_of_another_tag_ends_a_block() -> None:
    msgs = [
        ttext("#B01 Episódio 1 – Introdução"),
        tvideo("Abertura"),
        tvideo("Bônus #extra"),
        tvideo("Bônus 2 #extra"),
        tvideo("Sem tag"),
    ]
    result = run(msgs)
    assert folders_of(result, msgs) == {
        "Abertura": ("Episódio 1 – Introdução",),
        "Bônus #extra": ("extra",),
        "Bônus 2 #extra": ("extra",),
        "Sem tag": (),
    }
    assert result.stats["media_unplaced"] == 1


def test_duplicate_flat_names_are_disambiguated() -> None:
    msgs = [
        ttext("#B01 Excursões"),
        tvideo("Lista 1"),
        ttext("#B02 Excursões"),
        tvideo("Lista 2"),
    ]
    result = run(msgs)
    assert result.contexts[msgs[1].id].folders == ("Excursões (B01)",)
    assert result.contexts[msgs[3].id].folders == ("Excursões (B02)",)


# ─── (iv) multi-tag media ─────────────────────────────────────


def test_toc_tags_win_over_other_tags() -> None:
    msgs = [
        ttext("Índice\n#A01 • Introdução\n#A02 • Receitas\n#A03 • Sobremesas\n#A04 • Bebidas\n#A05 • Extras"),
        tvideo("#favoritos Seleção de favoritos #A01"),
        tvideo("Receitas #A02"),
        tvideo("#favoritos Outro favorito"),
    ]
    result = run(msgs)
    assert result.contexts[msgs[1].id].folders == ("Introdução",)  # TOC tag beats the smaller #favoritos
    assert result.contexts[msgs[2].id].folders == ("Receitas",)
    assert result.contexts[msgs[3].id].folders == ("favoritos",)


def test_most_specific_tag_wins_without_toc() -> None:
    msgs = [
        tvideo("Praias #viagens"),
        tvideo("Serras #viagens"),
        tvideo("Lagos #viagens"),
        tvideo("Ao vivo 1 #viagens #show_ao_vivo"),  # smaller set wins
        tvideo("Ao vivo 2 #show_ao_vivo"),
        tvideo("Única #viagens #unica"),  # a tag on a single message is a label
        tvideo("Empate #x #y"),  # same size: first in the caption
        tvideo("Empate 2 #y #x"),
    ]
    result = run(msgs)
    assert folders_of(result, msgs) == {
        "Praias #viagens": ("viagens",),
        "Serras #viagens": ("viagens",),
        "Lagos #viagens": ("viagens",),
        "Ao vivo 1 #viagens #show_ao_vivo": ("show ao vivo",),
        "Ao vivo 2 #show_ao_vivo": ("show ao vivo",),
        "Única #viagens #unica": ("viagens",),
        "Empate #x #y": ("x",),
        "Empate 2 #y #x": ("y",),
    }


# ─── (v) word tags, no TOC ────────────────────────────────────


def test_word_tags_become_flat_sections() -> None:
    msgs = [
        tvideo("#show_ao_vivo\nPraias e ilhas"),
        tvideo("Músicas #show_ao_vivo"),
        tdoc("lista.pdf", "#excursões Lista 1"),
        tvideo("#Excursões Mapa da lista"),
        tvideo("Sem tags"),
    ]
    result = run(msgs)
    assert folders_of(result, msgs) == {
        "#show_ao_vivo\nPraias e ilhas": ("show ao vivo",),
        "Músicas #show_ao_vivo": ("show ao vivo",),
        "#excursões Lista 1": ("excursões",),
        "#Excursões Mapa da lista": ("excursões",),
        "Sem tags": (),
    }
    assert result.contexts[msgs[0].id].caption == "Praias e ilhas"
    assert result.excluded_ids == frozenset()
    assert result.stats["toc_tags"] == 0
    assert [n.title for n in result.toc.children] == ["show ao vivo", "excursões"]


# ─── (vi) not applicable ──────────────────────────────────────


def test_announcement_tags_without_media_are_not_sections() -> None:
    msgs = [
        ttext("#aviso Live amanhã às 20h"),
        tvideo("Live 1"),
        ttext("#promo Desconto de 50%"),
        tvideo("Live 2"),
        ttext("#aviso Live cancelada"),
        ttext("#promo Última chance"),
        tvideo("Live 3"),
        ttext("#aviso Nova data"),
        ttext("#promo Black friday"),
    ]
    assert STRATEGY.analyze(msgs, info()) is None


def test_not_applicable_without_tags_or_with_one_section() -> None:
    assert STRATEGY.analyze([tvideo("Episódio 1"), tvideo("Episódio 2")], info()) is None
    assert STRATEGY.analyze([ttext("#aviso Live"), ttext("#promo X")], info()) is None
    assert STRATEGY.analyze([tvideo("A #viagens"), tvideo("B #viagens")], info()) is None
