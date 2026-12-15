"""`tag_menu` and the menu reader: the menu is found by hashtag relations, not by its format."""

from __future__ import annotations

from factories import doc, info, photo, text, video
from tgdl.indexer.strategies._menu import find_menu_messages, heading_depth, order_sections, read_menu
from tgdl.indexer.strategies.tag_menu import STRATEGY
from tgdl.models import Context, Message


def files(n: int, start: int = 1) -> list[Message]:
    """Files whose captions say nothing about sections: just a tag and a title."""
    return [video(f"#F{i:03d} Episódio {i}") for i in range(start, start + n)]


def folders(result, msgs: list[Message]) -> list[tuple[str, ...]]:
    return [result.contexts[m.id].folders for m in msgs]


# ─── finding and reading the menu ─────────────────────────────


def test_menu_is_found_by_shared_hashtags_not_by_wording() -> None:
    episodes = files(4)
    menu = text("qualquer texto aqui\n#F001 #F002\noutra coisa\n#F003 #F004")
    announcement = text("Novidades! #aviso #importante")  # hashtags that no other message uses
    header = text("#F001 revisão")  # a single hashtag is not a menu
    found = find_menu_messages([*episodes, menu, announcement, header])
    assert [m.id for m in found] == [menu.id]


def test_heading_depth_counts_repeated_markers() -> None:
    lines = ("Temporada 1", "= Série", "== Temporada", "### Episódio", "-- item", "01- Nível")
    assert [heading_depth(s) for s in lines] == [1, 1, 2, 3, 2, 1]


def test_two_levels_with_any_marker() -> None:
    episodes = files(6)
    for marker in ("=", "#", "-", "*", ">"):
        menu = text(
            f"Menu:\n{marker} 1 Série A\n{marker * 2} 1.1 Temporada\n#F001 #F002\n"
            f"{marker * 2} 1.2 Temporada\n#F003\n"
            f"{marker} 2 Série B\n#F004\n{marker * 2} 2.1 Temporada\n#F005 #F006"
        )
        result = STRATEGY.analyze([*episodes, menu], info())
        assert result is not None, marker
        assert folders(result, episodes) == [
            ("1 Série A", "1.1 Temporada"),
            ("1 Série A", "1.1 Temporada"),
            ("1 Série A", "1.2 Temporada"),
            ("2 Série B",),
            ("2 Série B", "2.1 Temporada"),
            ("2 Série B", "2.1 Temporada"),
        ], marker
        assert result.excluded_ids == frozenset({menu.id})


def test_a_heading_above_every_hashtag_is_dropped() -> None:
    episodes = files(4)
    menu = text("Use as # para navegar\n= 1 Praias\n#F001 #F002\n= 2 Montanhas\n#F003 #F004")
    plain = text("Use as # para navegar\n#F001 #F002 #F003 #F004")
    assert read_menu([*episodes, menu]).paths["f001"] == ("1 Praias",)
    assert read_menu([*episodes, plain]).paths["f001"] == ()  # the instruction line names nothing
    assert STRATEGY.analyze([*episodes, plain], info()) is None  # so there is no structure to use


def test_menu_split_over_scattered_messages() -> None:
    first = text("0 Arquivos\n#Doc001\n\n= 1 Introdução\n#F001 #F002\n\n= 2 Praias\n#F003")
    archive = doc("extras.rar", "#Doc001")
    part_1 = files(3)
    middle = text("#F004\n\n= 3 Montanhas\n#F005 #F006")  # continues "Praias" from the first message
    part_2 = files(5, start=4)
    last = text("#F007 #F008")  # continues "Montanhas"; no heading of its own
    msgs = [first, archive, *part_1, middle, *part_2, last]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert result.contexts[archive.id].folders == ("0 Arquivos",)
    assert folders(result, part_1 + part_2) == [
        ("1 Introdução",),
        ("1 Introdução",),
        ("2 Praias",),
        ("2 Praias",),
        ("3 Montanhas",),
        ("3 Montanhas",),
        ("3 Montanhas",),
        ("3 Montanhas",),
    ]
    assert result.stats["menu_messages"] == 3
    assert result.stats["files_by_tag"] == 9  # every file reached through its own hashtag
    assert result.score > 0.9


def test_titles_next_to_a_tag_name_the_lesson() -> None:
    episodes = [video("#A01"), video("#A02 Parte 2"), video("#A03 Canção da Lua - completo")]
    menu = text("1 Música\n#A01 - Abertura\nBalada do Mar #A02\n#A03 • Canção da Lua\n2 Dança\n#B01 #B02")
    extra = [video("#B01 Valsa"), video("#B02 Tango")]
    result = STRATEGY.analyze([menu, *episodes, *extra], info())
    assert result is not None
    captions = [result.contexts[m.id].caption for m in episodes]
    assert captions == ["Abertura", "Balada do Mar - Parte 2", "Canção da Lua - completo"]
    assert folders(result, episodes) == [("1 Música",)] * 3


def test_a_cover_image_can_carry_the_menu_and_is_still_a_file() -> None:
    episodes = files(6)
    cover = photo("= 1 Parte\n#F001 #F002 #F003\n= 2 Parte\n#F004 #F005 #F006")
    result = STRATEGY.analyze([cover, *episodes], info())
    assert result is not None
    assert folders(result, episodes) == [("1 Parte",)] * 3 + [("2 Parte",)] * 3
    assert result.contexts[cover.id].folders == ()  # not placed in its first section
    assert cover.id not in result.excluded_ids  # and still downloaded


def test_lesson_numbers_from_titles() -> None:
    episodes = [video("#F001 01. Intro"), video("#F002 02. Praias"), video("#F003 01. Montanhas")]
    menu = text("= A\n#F001 #F002\n= B\n#F003")
    result = STRATEGY.analyze([menu, *episodes], info())
    assert result is not None
    assert [(result.contexts[m.id].seq_hint, result.contexts[m.id].caption) for m in episodes] == [
        (1, "Intro"),
        (2, "Praias"),
        (1, "Montanhas"),
    ]


def test_not_applicable_without_a_menu_or_with_one_section() -> None:
    assert STRATEGY.analyze(files(5), info()) is None  # every tag appears once: nothing relates
    assert STRATEGY.analyze([text("= Tudo\n#F001 #F002 #F003"), *files(3)], info()) is None
    assert not read_menu(files(5))


# ─── files under tagged text headers, nested menus ────────────────────────


def post(tag: str, title: str) -> list[Message]:
    """An item the way some channels post it: a tagged text header, then untagged files."""
    return [text(f"📄 #{tag} - {title}"), doc(f"{title}.pdf", ""), video(title)]


def nested_channel() -> tuple[list[Message], dict[str, list[Message]]]:
    """Main menu -> one menu per block -> a text header per lesson -> files without hashtags.

    Messages are created in channel order: ids grow with the position, as in a real channel.
    """
    main = text(
        "Use as # para navegar\n\n#Bloco001 • Canções Antigas\n\n#Bloco002 • Ária\n\n#Bloco003 • Corais"
    )
    block_1 = text("🧠 #Bloco001 • Canções Antigas\n\n#B001 - Prelúdio\n\n#B002 - Serenata")
    b1 = post("B001", "Prelúdio") + post("B002", "Serenata")
    # the second block reuses #B001
    block_2 = text("🧠 #Bloco002 • Árias\n\n#B003 - Valsa Lenta\n\n#B001 - Cânticos Antigos")
    b2 = post("B003", "Valsa Lenta") + post("B001", "Cânticos Antigos")
    block_3 = text("🧠 #Bloco003 • Corais")  # a title message: this block has no menu
    b3 = post("B004", "Hinos") + post("B005", "Marchas")  # headers listed in no menu
    msgs = [main, block_1, *b1, block_2, *b2, block_3, *b3]
    return msgs, {"b1": b1, "b2": b2, "b3": b3, "menus": [main, block_1, block_2]}


def media_of(msgs: list[Message]) -> list[Message]:
    return [m for m in msgs if m.media is not None]


def test_nested_menus_reused_tags_and_forgotten_headers() -> None:
    msgs, parts = nested_channel()
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    # one folder per block, named by the main menu and numbered in channel order
    assert set(folders(result, media_of(parts["b1"]))) == {("01 Canções Antigas",)}
    assert set(folders(result, media_of(parts["b2"]))) == {("02 Ária",)}  # reused #B001 stays in block 2
    assert set(folders(result, media_of(parts["b3"]))) == {("03 Corais",)}  # block without a menu
    assert result.stats["nested_menus"] == 2
    assert result.stats["files_by_header"] == 12
    assert not any("Use as #" in f for c in result.contexts.values() for f in c.folders)
    # lessons are folded into the block; their names go into the file names
    video_1 = parts["b1"][2]
    assert result.contexts[video_1.id].caption == "Prelúdio"
    reused = parts["b2"][5]
    assert result.contexts[reused.id].caption == "Cânticos Antigos"
    forgotten = parts["b3"][2]
    assert result.contexts[forgotten.id].caption == "Hinos"
    # the derived table of contents keeps the lesson level
    assert result.toc is not None
    block_1 = result.toc.children[0]
    assert block_1.title == "Canções Antigas"
    assert [n.title for n in block_1.children] == ["Prelúdio", "Serenata"]
    assert result.excluded_ids == frozenset(m.id for m in parts["menus"])


def test_section_name_repeated_below_its_hashtag_is_not_a_new_level() -> None:
    main = text("#Bloco01 • 1. Introdução\n\n#Bloco02 • 2. Culinária")
    # here the block's menu puts the hashtag alone and its name on the next line
    block_1 = text("#Bloco01\n🧠 1. Introdução\n\n#A01 • 1. Primeiros Passos\n\n#A02 • 2. Utensílios")
    first = [text("#A01\n⬇️ 1. Primeiros Passos"), *(video(f"{n}. Episódio {n}") for n in range(1, 6))]
    second = [text("#A02\n⬇️ 2. Utensílios"), *(video(f"{n}. Episódio {n}") for n in range(1, 6))]
    block_2 = text("#Bloco02\n🧠 2. Culinária\n\n#A03 • 1. Água\n\n#A04 • 2. Temperos")
    third = [text("#A03\n⬇️ 1. Água"), *(video(f"{n}. Episódio {n}") for n in range(1, 6))]
    msgs = [main, block_1, *first, *second, block_2, *third]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert set(folders(result, media_of(first))) == {("1. Introdução", "1. Primeiros Passos")}
    assert set(folders(result, media_of(second))) == {("1. Introdução", "2. Utensílios")}
    assert set(folders(result, media_of(third))) == {("2. Culinária", "1. Água")}
    assert result.stats["headers_folded"] is False  # five videos per header: headers stay as folders
    assert result.contexts[first[1].id].seq_hint == 1


def test_large_header_sections_stay_as_folders() -> None:
    menu = text("1 Programa\n#B01 Introdução\n#B02 Ensaios\n2 Extra\n#B03 Bônus")
    intro = [video(f"Intro {n}") for n in range(1, 6)]
    rehearsals = [video(f"Ensaio {n}") for n in range(1, 6)]
    bonus = [video("Bônus 1"), video("Bônus 2")]
    msgs = [menu, text("#B01"), *intro, text("#B02 material"), *rehearsals, text("#B03"), *bonus]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert set(folders(result, intro)) == {("1 Programa", "01 Introdução")}
    assert set(folders(result, rehearsals)) == {("1 Programa", "02 Ensaios")}
    assert set(folders(result, bonus)) == {("2 Extra", "Bônus")}
    assert result.stats["headers_folded"] is False


def test_files_after_a_tagged_file_follow_it() -> None:
    menu = text("= 1 Disco\n#F001\n= 2 Disco\n#F002")
    track_1, pdf, track_2 = video("#F001 Faixa 1"), doc("lista.pdf", ""), video("#F002 Faixa 2")
    result = STRATEGY.analyze([menu, track_1, pdf, track_2], info())
    assert result is not None
    assert folders(result, [track_1, pdf, track_2]) == [("1 Disco",), ("1 Disco",), ("2 Disco",)]


# ─── folder order ─────────────────────────────────────────────


def test_unnumbered_folders_get_their_channel_order() -> None:
    a, b, c = video("a"), video("b"), video("c")
    contexts = {
        a.id: Context(folders=("Música",)),
        b.id: Context(folders=("Ária",)),
        c.id: Context(("Fábulas",)),
    }
    assert order_sections(contexts, [a, b, c]) == 3
    assert [contexts[m.id].folders for m in (a, b, c)] == [("01 Música",), ("02 Ária",), ("03 Fábulas",)]


def test_folders_that_number_themselves_or_already_sort_are_left_alone() -> None:
    a, b, c = video("a"), video("b"), video("c")
    numbered = {a.id: Context(("Arquivos",)), b.id: Context(("01 Intro",)), c.id: Context(("02 Fim",))}
    assert order_sections(numbered, [a, b, c]) == 0
    sorted_already = {a.id: Context(("Ária",)), b.id: Context(("Cânticos",)), c.id: Context(("Fábulas",))}
    assert order_sections(sorted_already, [a, b, c]) == 0
    assert sorted_already[a.id].folders == ("Ária",)
