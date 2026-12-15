"""Tests for the `intro_posts` strategy: a post that introduces a run of files opens a folder."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from factories import doc, info, photo, text, video
from tgdl.indexer.filters import MediaFilter
from tgdl.indexer.pipeline import analyze, index_channel
from tgdl.indexer.strategies.intro_posts import STRATEGY
from tgdl.models import MediaKind, Message, TextEntity

OUT = Path("C:/out")


def command(body: str = "/start") -> Message:
    """What the user sends to a bot: a message that starts with a bot command."""
    return text(body, entities=[TextEntity(0, len(body.split()[0]), "botCommand")])


def sticker() -> Message:
    base = photo("")
    assert base.media is not None
    return replace(base, media=replace(base.media, kind=MediaKind.STICKER, ext="webp", size=2074))


def cover(title: str) -> Message:
    return photo(f"{title}\n\n🎨 Artist: Someone\n🔊 Audio: Original\n📁 Extras: Available")


def bot_chat() -> tuple[list[Message], dict[str, Message]]:
    """A file bot: every request is answered with a cover post and the album's archives."""
    k: dict[str, Message] = {}
    msgs = [
        command(),
        (c1 := cover("Harbor Lights in a Quiet Town")),
        (a1 := doc("SECTION 01. Morning Fog.zip")),
        doc("SECTION 02. Fishing Boats.zip"),
        (m1 := doc("Bonus Materials.zip")),
        sticker(),
        command(),
        cover("Rain and Neon: From Dusk to Dawn"),
        (b1 := doc("SECTION 01. Wet Streets.zip", "SECTION 01. Wet Streets.zip")),
        doc("SECTION 02. Night Markets.zip", "SECTION 02. Night Markets.zip"),
        doc("Bonus Materials.zip", "Bonus Materials.zip"),
        text("THAT IS ALL OF IT. ENJOY THE FILES!!"),
        sticker(),
        command(),
        text("Please click on your desired language button to get the files for the album:"),
        command(),
        text("🇺🇸🇬🇧 🇯🇵"),
        (u1 := doc("SECTION 01. Getting Started.zip", "SECTION 01. Getting Started.zip")),
        doc("SECTION 02. Street Corners.zip", "SECTION 02. Street Corners.zip"),
        text("Note: this version has the original audio as a second channel, see the screenshot."),
        (shot := photo("")),
        sticker(),
        (late := doc("7&10.2.zip", "7&10.2.zip")),
        command(),
        cover("Mountain Trails"),
        (d1 := doc("SECTION 01. Summer Peaks.zip")),
    ]
    k.update(c1=c1, a1=a1, m1=m1, b1=b1, u1=u1, shot=shot, late=late, d1=d1)
    return msgs, k


def folders_of(result, *messages: Message) -> list[tuple[str, ...]]:
    return [result.contexts[m.id].folders for m in messages]


def paths(msgs: list[Message], strategy_id: str | None = None) -> dict[int, str]:
    index = index_channel(msgs, info(title="Bot"), OUT, MediaFilter.all(), strategy_id)
    return {e.msg.id: e.path.relative_to(OUT).as_posix() for e in index.entries}


def test_each_request_becomes_one_folder_named_after_its_cover() -> None:
    msgs, k = bot_chat()
    result = STRATEGY.analyze(msgs, info(title="Bot"))
    assert result is not None
    assert folders_of(result, k["c1"], k["a1"], k["m1"]) == [("01 Harbor Lights in a Quiet Town",)] * 3
    assert folders_of(result, k["b1"]) == [("02 Rain and Neon - From Dusk to Dawn",)]
    assert folders_of(result, k["d1"]) == [("04 Mountain Trails",)]
    assert result.stats["blocks"] == 4 and result.stats["titled"] == 3
    assert result.score == STRATEGY.prior  # every file placed, several files per folder


def test_sections_with_the_same_number_are_never_merged() -> None:
    msgs, k = bot_chat()
    result = STRATEGY.analyze(msgs, info(title="Bot"))
    assert result is not None
    section_one = folders_of(result, k["a1"], k["b1"], k["u1"], k["d1"])
    assert len(set(section_one)) == 4  # "SECTION 01" of four different albums


def test_block_without_a_title_stays_apart_and_notes_do_not_split_it() -> None:
    msgs, k = bot_chat()
    result = STRATEGY.analyze(msgs, info(title="Bot"))
    assert result is not None
    # The language prompt was said before the second request: it does not name the block. The
    # note, its screenshot and the single late file stay in the block they were sent in.
    assert folders_of(result, k["u1"], k["shot"], k["late"]) == [("03 Untitled",)] * 3
    assert any("without a title" in note for note in result.notes)


def test_it_outranks_caption_numbering_and_builds_plain_paths() -> None:
    msgs, k = bot_chat()
    ranked = analyze(msgs, info(title="Bot"))
    assert ranked[0].strategy == "intro_posts"
    assert "file_names" in [r.strategy for r in ranked]  # numbering alone is still offered, ranked lower
    out = paths(msgs)
    # No material/ level (the archives are the content) and no doubled names.
    assert out[k["a1"].id] == "01 Harbor Lights in a Quiet Town/SECTION 01. Morning Fog.zip"
    assert out[k["b1"].id] == "02 Rain and Neon - From Dusk to Dawn/SECTION 01. Wet Streets.zip"
    assert out[k["m1"].id] == "01 Harbor Lights in a Quiet Town/Bonus Materials.zip"
    assert out[k["c1"].id] == "01 Harbor Lights in a Quiet Town/Harbor Lights in a Quiet Town.jpg"
    assert out[k["late"].id] == "03 Untitled/7&10.2.zip"
    assert not any("/material/" in p for p in out.values())


def test_table_of_contents_is_anchored_on_the_introductions() -> None:
    msgs, k = bot_chat()
    result = STRATEGY.analyze(msgs, info(title="Bot"))
    assert result is not None and result.toc is not None
    titles = [(node.title, node.msg_id) for node in result.toc.children]
    assert titles[0] == ("01 Harbor Lights in a Quiet Town", k["c1"].id)
    assert [t for t, _ in titles][2] == "03 Untitled"
    assert len(result.toc.children[0].media_ids) == 5  # cover, three archives, sticker


def channel_with_covers() -> tuple[list[Message], dict[str, Message]]:
    """A channel (no commands): cover photo, videos and a PDF, a closing line, next cover."""
    k: dict[str, Message] = {}
    msgs = [
        text("Welcome to the channel!"),
        cover("Coastal Roads"),
        (v1 := video("Leaving the city")),
        video("First stop"),
        (p1 := doc("route.pdf")),
        text("That is all for this trip, enjoy!"),
        cover("Island Hopping"),
        (v2 := video("Ferry ride")),
        video("Harbor walk"),
    ]
    k.update(v1=v1, p1=p1, v2=v2)
    return msgs, k


def test_channel_covers_and_material_next_to_videos() -> None:
    msgs, k = channel_with_covers()
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    # The nearest post names the block: the cover, not the closing line of the previous one.
    assert folders_of(result, k["v1"], k["v2"]) == [("01 Coastal Roads",), ("02 Island Hopping",)]
    out = paths(msgs, "intro_posts")
    assert out[k["v1"].id] == "01 Coastal Roads/01. Leaving the city.mp4"
    assert out[k["p1"].id] == "01 Coastal Roads/material/route.pdf"  # videos here: the PDF is material


def test_plain_text_needs_two_files_but_a_cover_needs_one() -> None:
    msgs = [
        text("Studio Tour"),
        (a := doc("tour-part1.zip")),
        (b := doc("tour-part2.zip")),
        text("Small fix for page 12"),  # one file behind it: a note, not a new block
        (c := doc("page12.pdf")),
        cover("Sample Pack"),  # a cover may introduce a single file
        (d := doc("samples.zip")),
    ]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert folders_of(result, a, b, c) == [("01 Studio Tour",)] * 3
    assert folders_of(result, d) == [("02 Sample Pack",)]


def test_a_line_repeated_before_every_block_is_not_its_title() -> None:
    msgs = [
        cover("Night Photography"),
        text("📥 Download:"),
        (a := doc("night-1.zip")),
        doc("night-2.zip"),
        cover("Color and Light"),
        text("📥 Download:"),
        (b := doc("color-1.zip")),
        doc("color-2.zip"),
    ]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert folders_of(result, a, b) == [("01 Night Photography",), ("02 Color and Light",)]


def test_equal_titles_stay_two_folders() -> None:
    msgs = [
        cover("Street Portraits"),
        (a := doc("SECTION 01. Intro.zip")),
        doc("SECTION 02. Faces.zip"),
        cover("Street Portraits"),  # e.g. the same album in another language
        (b := doc("SECTION 01. Intro.zip")),
        doc("SECTION 02. Faces.zip"),
    ]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert folders_of(result, a, b) == [("01 Street Portraits",), ("02 Street Portraits (2)",)]


def test_numbered_modules_become_subfolders_inside_a_block() -> None:
    def series(name: str) -> list[Message]:
        return [
            cover(name),
            video("Temporada 1 - Episódio 1 - Abertura"),
            video("Temporada 1 - Episódio 2 - Ferramentas"),
            video("Temporada 2 - Episódio 1 - Prática"),
            video("Temporada 2 - Episódio 2 - Revisão"),
        ]

    msgs = [*series("Série da Costa"), *series("Série da Serra")]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert folders_of(result, msgs[1], msgs[3], msgs[6], msgs[9]) == [
        ("01 Série da Costa", "Temporada 01"),
        ("01 Série da Costa", "Temporada 02"),
        ("02 Série da Serra", "Temporada 01"),
        ("02 Série da Serra", "Temporada 02"),
    ]
    assert result.contexts[msgs[2].id].caption == "Ferramentas"
    assert result.contexts[msgs[2].id].seq_hint == 2


def test_stands_down_for_numbered_headings() -> None:
    msgs = [
        text("TEMPORADA 01 – Começo"),
        video("Boas vindas"),
        video("Noite de estreia"),
        text("TEMPORADA 02 – Viagem"),
        video("Partida"),
        video("Chegada"),
    ]
    assert STRATEGY.analyze(msgs, info()) is None  # `headings` reads these better


def test_stands_down_when_posts_sit_inside_numbered_modules() -> None:
    msgs = [text("Bom dia, seguem os vídeos de hoje")]
    for module in (1, 1, 2, 2, 3):  # every batch continues the module of the previous one
        msgs += [
            text(f"Mais um lote, bom proveito ({len(msgs)})"),
            video(f"Módulo {module} - Aula {len(msgs)} - Tema"),
            video(f"Módulo {module} - Aula {len(msgs) + 1} - Tema"),
        ]
    assert STRATEGY.analyze(msgs, info()) is None


def test_conversation_is_not_structure() -> None:
    msgs: list[Message] = []
    for i in range(12):
        msgs.append(text(f"mensagem solta número {i} sobre qualquer assunto"))
    msgs += [
        text("segue o material"),
        doc("a.pdf"),
        doc("b.pdf"),
        text("e mais este"),
        doc("c.pdf"),
        doc("d.pdf"),
    ]
    assert STRATEGY.analyze(msgs, info()) is None  # 2 blocks among 14 posts: chatter


def test_needs_two_blocks_and_mostly_titled() -> None:
    assert STRATEGY.analyze([cover("Only One"), doc("a.zip"), doc("b.zip")], info()) is None
    untitled = [command(), doc("a.zip"), doc("b.zip"), command(), doc("c.zip"), doc("d.zip")]
    assert STRATEGY.analyze(untitled, info()) is None


def test_generic_line_still_names_a_block() -> None:
    msgs = [
        cover("Concert Recordings"),
        (a := doc("concert-1.zip")),
        doc("concert-2.zip"),
        text("Extras"),
        (b := doc("extra-1.zip")),
        doc("extra-2.zip"),
        text("Parte 2"),  # says little, but it is what the channel called it
        (c := doc("part2-1.zip")),
        doc("part2-2.zip"),
    ]
    result = STRATEGY.analyze(msgs, info())
    assert result is not None
    assert folders_of(result, a, b, c) == [("01 Concert Recordings",), ("02 Extras",), ("03 Parte 2",)]
    assert result.stats["titled"] == 2
