from __future__ import annotations

from dataclasses import replace

from factories import channel, photo, text, video
from tgdl.indexer.toc import (
    MAX_GAP,
    TocEntry,
    TocFormat,
    build_toc_tree,
    detect_format,
    find_toc,
    js_len,
    line_titles,
    node_caption,
    parse_blocklist,
    parse_hierarchical,
    parse_simple,
    parse_toc,
)
from tgdl.models import Context

REAL_TOC = (
    "⚠️ Atenção ⚠️\n\n"
    "Clique aqui para ver o Menu de navegação.\n"
    "Utilize as # para navegar...\n\n"
    "Sumário:\nArquivos\n#Doc001\n\n"
    "= 01 Cidades históricas e vilarejos litorâneos\n#F001 #F002 #F003\n"
    "== Endereços (lista 1)\n#F004 #F005\n"
    "= 02 Música\n#F006"
)


# ─── Format detection ─────────────────────────────────────────


def test_detect_format() -> None:
    assert detect_format(REAL_TOC) is TocFormat.HIERARCHICAL
    assert detect_format("#A01 • Intro\n#A02 · Next\n#A03 > Last") is TocFormat.BLOCKLIST
    assert detect_format("#T01 #T02 #T03 #T04 #T05") is TocFormat.SIMPLE
    assert detect_format("#T01 #T02 #T03 #T04") is None
    assert detect_format("") is None


def test_hierarchical_needs_a_standalone_marker_and_a_two_digit_tag() -> None:
    # "===" is not a marker; "=" glued to a word is not either.
    assert detect_format("=== #F01 #F02 #F03 #F04 #F05") is TocFormat.SIMPLE
    assert detect_format("= Intro #F1 #F2 #F3 #F4 #F5") is TocFormat.SIMPLE
    assert detect_format("= Intro\n#F01") is TocFormat.HIERARCHICAL


# ─── Parsers ──────────────────────────────────────────────────


def test_parse_hierarchical_real_toc() -> None:
    entries = parse_hierarchical(REAL_TOC)
    # Node quirk: "#Doc001" followed by "=" is read as a course tag, not a file tag.
    assert "DOC001" not in entries
    assert list(entries) == ["F001", "F002", "F003", "F004", "F005", "F006"]
    assert entries["F001"] == TocEntry(
        course="01 Cidades históricas e vilarejos litorâneos", submodule=None, seq=1, global_seq=1
    )
    # The trailing parenthesis is dropped by clean_title; seq restarts per section.
    assert entries["F004"] == TocEntry(
        course="01 Cidades históricas e vilarejos litorâneos",
        submodule="Endereços",
        seq=1,
        global_seq=4,
    )
    assert entries["F006"] == TocEntry(course="02 Música", seq=1, global_seq=6)


def test_parse_hierarchical_course_tag_forms() -> None:
    entries = parse_hierarchical(
        "#CS01 = Cozinha Básica\n#P001\n== Pães\n#P002\n#CS02=Cozinha Avançada\n#P003 #P004, #P005"
    )
    assert entries["P001"].course == "Cozinha Básica"
    assert (entries["P002"].course, entries["P002"].submodule) == ("Cozinha Básica", "Pães")
    assert (entries["P003"].course, entries["P003"].submodule) == ("Cozinha Avançada", None)
    assert "P004" not in entries  # "#P004," is not a whole tag token (Node behaviour)
    assert entries["P005"].seq == 2
    assert "CS01" not in entries and "CS02" not in entries


def test_parse_hierarchical_tag_before_any_section() -> None:
    entries = parse_hierarchical("#A1 = x\n#B07\n= Album\n#B08")
    assert entries["B07"].course == "x"  # "#A1" is not a course tag (one letter): file tag
    assert entries["A1"].course is None
    assert entries["B08"].course == "Album"


def test_parse_blocklist() -> None:
    entries = parse_blocklist(
        "📖 Conteúdo\n#A01 • Boas-vindas\n#A02 · Músicas (2ª ed.)\n#a03 > Projeto: show"
    )
    assert {k: (v.module, v.seq) for k, v in entries.items()} == {
        "A01": ("Boas-vindas", 1),
        "A02": ("Músicas", 2),
        "A03": ("Projeto show", 3),
    }


def test_parse_simple_later_duplicates_win() -> None:
    entries = parse_simple("#T01 #T02 #t01")
    assert list(entries) == ["T01", "T02"]
    assert entries["T01"].seq == 3


def test_parse_toc_dispatch() -> None:
    assert parse_toc(REAL_TOC).format is TocFormat.HIERARCHICAL
    parsed = parse_toc("#A01 • x\n#A02 • y")
    assert parsed.format is TocFormat.BLOCKLIST and set(parsed.map) == {"A01", "A02"}
    assert parse_toc("no tags").format is None
    assert parse_toc(None).map == {}


# ─── Finder ───────────────────────────────────────────────────


def test_find_toc_merges_fragments_across_a_gap() -> None:
    intro = text("Bem-vindos ao canal, leiam o menu abaixo")
    part1 = text("= 01 Intro\n#F001 #F002 #F003 #F004 #F005")
    arrows = text("⬇️⬇️")
    media = video("solta")
    part2 = text("= 02 Next\n#F006 #F007")
    after = text("Bom proveito a todos!")
    msgs = channel(intro, part1, arrows, media, part2, after, video("Episódio #F001"))
    toc = find_toc(msgs)
    assert toc is not None
    assert toc.msg_ids == (part1.id, part2.id)
    assert toc.text == part1.text + "\n" + part2.text


def test_find_toc_gap_limit() -> None:
    part1 = text("#F001 #F002 #F003 #F004 #F005 #F006")
    gap = [photo() for _ in range(MAX_GAP + 1)]
    part2 = text("#F007 #F008")
    toc = find_toc(channel(part1, *gap, part2))
    assert toc is not None and toc.msg_ids == (part1.id,)
    toc = find_toc(channel(part1, *gap[:MAX_GAP], part2))
    assert toc is not None and toc.msg_ids == (part1.id, part2.id)


def test_find_toc_needs_min_tags() -> None:
    assert find_toc(channel(text("#F001 #F002 #F003 #F004"), video("#F001"))) is None
    # Tags in media captions never anchor a TOC.
    assert find_toc(channel(video("#F001 #F002 #F003 #F004 #F005"))) is None


def test_find_toc_prefers_pinned_message() -> None:
    big = text("#X001 #X002 #X003 #X004 #X005 #X006 #X007 #X008")
    sep = text("Separator message that is long enough")
    pinned = text("#F001 #F002 #F003 #F004 #F005")
    msgs = channel(big, sep, pinned)
    assert find_toc(msgs).msg_ids == (big.id,)  # type: ignore[union-attr]
    assert find_toc(msgs, frozenset({pinned.id})).msg_ids == (pinned.id,)  # type: ignore[union-attr]
    # The Message.is_pinned flag counts as well.
    msgs2 = channel(big, sep, replace(pinned, is_pinned=True))
    assert find_toc(msgs2).msg_ids == (pinned.id,)  # type: ignore[union-attr]


def test_pinned_message_without_enough_tags_is_ignored() -> None:
    big = text("#X001 #X002 #X003 #X004 #X005")
    pinned = text("Regras do canal #R01")
    msgs = channel(big, text("Separator message that is long enough"), pinned)
    assert find_toc(msgs, frozenset({pinned.id})).msg_ids == (big.id,)  # type: ignore[union-attr]


# ─── Helpers ──────────────────────────────────────────────────


def test_js_len_counts_utf16_units() -> None:
    assert js_len("abc") == 3
    assert js_len("🙂") == 2
    assert js_len("é") == 1


def test_node_caption_keeps_a_lone_astral_character() -> None:
    assert node_caption("🙂") == "🙂"  # Node: "🙂".length == 2 > 1
    assert node_caption("x") is None
    assert node_caption("#F001") is None
    assert node_caption("") is None
    assert node_caption("Episódio 1: Intro #F001 ✅\nsecond line") == "Episódio 1 Intro"
    assert node_caption("  🙂  #F001") == "🙂"


def test_build_toc_tree() -> None:
    contexts = {1: Context(folders=("A", "B")), 2: Context(folders=("A",)), 3: Context()}
    root = build_toc_tree("Root", contexts, seed=[("Z",), ("A", "B")], anchors={("A", "B"): 99})
    assert [c.title for c in root.children] == ["Z", "A"]
    a = root.children[1]
    assert a.media_ids == [2]
    assert a.children[0].title == "B" and a.children[0].msg_id == 99 and a.children[0].media_ids == [1]
    assert root.media_ids == [3]


def test_line_titles_edge_cases() -> None:
    titles = line_titles(
        "= 01 Season #F009\n"  # header lines never give titles
        "== Sub\n#F010\n"  # a lone tag after a header line has no title
        "#F011 #F012 #F013\n"  # tags only
        "Intro #F014 #F015\n"  # text before several tags is ambiguous
        "Mirante (vídeo) #F016 (parte 1)\n"  # trailing parentheses dropped by clean_title
        "#F017 = 02 Next season\n"  # a standalone "=" starts a course, not a title
        "#Ab01=Receitas\n"  # glued course form: title recorded for a tag that is not a file tag
        "#F018 – Mapa — final –"
    )
    assert titles == {"F016": "Mirante", "AB01": "Receitas", "F018": "Mapa — final"}
