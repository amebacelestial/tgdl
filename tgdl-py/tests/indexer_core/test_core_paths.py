from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from factories import audio, doc, photo, video
from tgdl.indexer.paths import (
    MAX_COMPONENT,
    MAX_PATH,
    build_path,
    collision_path,
    folder_parts,
    safe_component,
    safe_file_name,
    split_name,
    structured_folders,
    without_own_extension,
)
from tgdl.models import Context, Layout, MediaKind, Message

OUT = Path("C:/out")


def rel(msg: Message, ctx: Context, layout: Layout = Layout.STRUCTURED, out: Path = OUT) -> str:
    return build_path(msg, ctx, layout, out).relative_to(out).as_posix()


def units(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


# ─── Node rules ───────────────────────────────────────────────


def test_structured_video_naming() -> None:
    folders = ("Série", "Temporada 1")
    assert (
        rel(video("01. Intro #F001"), Context(folders, caption="01. Intro", seq=3))
        == "Série/Temporada 1/03. Intro.mp4"
    )
    # No caption: fallback to the first text line (numbering stripped, tags removed).
    assert (
        rel(video("12. Fallback title\nmore"), Context(folders, seq=1))
        == "Série/Temporada 1/01. Fallback title.mp4"
    )
    # Nothing usable: "NN. Aula.ext"; no seq -> 01.
    assert rel(video("#F001"), Context(folders)) == "Série/Temporada 1/01. Aula.mp4"
    assert rel(video("x"), Context(folders, caption="Big", seq=123)) == "Série/Temporada 1/123. Big.mp4"


def test_structured_documents_and_others() -> None:
    folders = ("Série",)
    assert rel(doc("Encarte #F002.pdf"), Context(folders)) == "Série/material/Encarte .pdf"
    assert rel(audio("a", file_name="faixa.mp3"), Context(folders)) == "Série/material/faixa.mp3"
    p = photo("Mapa")
    assert rel(p, Context(folders)) == f"Série/{p.id}.jpg"
    no_name = doc("x.pdf")
    assert no_name.media is not None
    no_name = replace(no_name, media=replace(no_name.media, file_name=None))
    assert rel(no_name, Context(folders)) == f"Série/material/{no_name.id}.pdf"
    # Python uses media.file_name for every kind (Node only had it for documents).
    assert p.media is not None
    named_photo = replace(p, media=replace(p.media, file_name="foto.png"))
    assert rel(named_photo, Context(folders)) == "Série/foto.png"


def test_empty_folders_go_to_extras() -> None:
    assert rel(video("Episódio"), Context()) == "_extras/01. Episódio.mp4"
    assert rel(doc("a.pdf"), Context(("#TAG01", "🔥"))) == "_extras/material/a.pdf"
    assert folder_parts(["  Intro  #F001 ", "", "✅"]) == ("Intro",)


def test_linear_layout() -> None:
    assert rel(video("1. Intro: <x>"), Context(caption="1. Intro: <x>", seq=7), Layout.LINEAR) == (
        "_downloads/0007. 1. Intro x.mp4"
    )
    assert rel(video(""), Context(seq=12), Layout.LINEAR) == "_downloads/0012.mp4"
    assert rel(photo("x"), Context(caption="🔥", seq=1), Layout.LINEAR) == "_downloads/0001.jpg"


def test_mirror_layout() -> None:
    assert rel(doc("Faixa: 1?.pdf"), Context(), Layout.MIRROR) == "_mirror/Faixa 1.pdf"
    v = video("x")
    assert rel(v, Context(), Layout.MIRROR) == f"_mirror/{v.id}.mp4"
    tagged = doc("#A01.pdf")
    assert rel(tagged, Context(), Layout.MIRROR) == "_mirror/.pdf"  # Node: sanitize strips the tag


def test_structured_folders_rule() -> None:
    assert structured_folders("Série", "Episódio 1", "Parte A") == ("Série", "Episódio 1 - Parte A")
    assert structured_folders(None, "Episódio 1", None) == ("Episódio 1",)
    assert structured_folders("Série", None, "Parte A") == ("Série", "Parte A")
    assert structured_folders(None, None, None) == ()
    # A part that sanitizes to nothing is dropped before joining (Node).
    assert structured_folders("", "🔥", "Parte #X01 A") == ("Parte A",)


def test_build_path_is_pure(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_path(video("Episódio"), Context(("A", "B")), Layout.STRUCTURED, out)
    assert not out.exists()


# ─── Windows safety ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "safe"),
    [
        ("CON", "CON_"),
        ("con", "con_"),
        ("NUL.txt", "NUL_.txt"),
        ("COM1.tar.gz", "COM1_.tar.gz"),
        ("lpt9.pdf", "lpt9_.pdf"),
        ("AUX .txt", "AUX_ .txt"),
        ("CONSOLE.txt", "CONSOLE.txt"),
        ("PRN1.txt", "PRN1.txt"),
        ("report.", "report"),
        ("name. . ", "name"),
        ("...", "_"),
    ],
)
def test_safe_file_name(name: str, safe: str) -> None:
    assert safe_file_name(name) == safe


def test_reserved_and_trailing_dots_in_folders() -> None:
    assert safe_component("aux") == "aux_"
    assert safe_component("Episódio 1...") == "Episódio 1"
    assert rel(doc("con.pdf"), Context(("PRN", "Intro. "))) == "PRN_/Intro/material/con_.pdf"
    assert rel(video("x"), Context(("...",))) == "_extras/01. x.mp4"


def test_component_cap_keeps_extension() -> None:
    long_folder = "Pasta " * 50
    long_name = "Nome muito longo " * 20 + ".pdf"
    path = build_path(doc(long_name), Context((long_folder,)), Layout.STRUCTURED, OUT)
    folder, _material, name = path.relative_to(OUT).parts
    assert units(folder) <= MAX_COMPONENT and folder.startswith("Pasta Pasta")
    assert units(name) <= MAX_COMPONENT and name.endswith(".pdf") and name.startswith("Nome muito longo")
    assert not name.endswith(" .pdf")


def test_split_archive_suffix_survives_shortening() -> None:
    name = safe_file_name("Album " * 40 + "Final.7z.001")
    assert name.endswith(".7z.001") and units(name) <= MAX_COMPONENT


def test_truncation_never_splits_surrogate_pairs() -> None:
    name = safe_file_name("🙂" * 200 + ".mp4")
    assert name.endswith(".mp4") and units(name) <= MAX_COMPONENT
    name.encode("utf-8")  # would raise on a lone surrogate


def test_total_path_length_guard() -> None:
    out = Path("C:/" + "/".join(["d" * 40] * 2))
    folders = ("F" * 60, "G" * 60)
    msg = video("Título " * 30)
    path = build_path(msg, Context(folders, caption=msg.text, seq=4), Layout.STRUCTURED, out)
    assert units(str(path)) <= MAX_PATH
    assert path.name.startswith("04. Título") and path.name.endswith(".mp4")
    assert path.parent == out / folders[0] / folders[1]  # folders are never shortened per file


def test_split_name() -> None:
    assert split_name("01. Intro.mp4") == ("01. Intro", ".mp4")
    assert split_name("Album.7z.001") == ("Album", ".7z.001")
    assert split_name("01. Faixa") == ("01. Faixa", "")
    assert split_name("README") == ("README", "")
    assert split_name(".pdf") == (".pdf", "")


# ─── Collisions ───────────────────────────────────────────────


def test_collision_path() -> None:
    p = OUT / "Série" / "01. Faixa.mp4"
    assert collision_path(p, 123) == OUT / "Série" / "01. Faixa [123].mp4"
    assert collision_path(p, 123, 2) == OUT / "Série" / "01. Faixa [123-2].mp4"
    assert collision_path(OUT / "x.7z.001", 5) == OUT / "x [5].7z.001"
    assert collision_path(OUT / "README", 5) == OUT / "README [5]"


def test_collision_path_respects_length_limits() -> None:
    long_name = safe_file_name("A" * 300 + ".mp4")
    p = collision_path(OUT / long_name, 987654321)
    assert p.name.endswith(" [987654321].mp4") and units(p.name) <= MAX_COMPONENT


def test_video_note_is_numbered_like_a_video() -> None:
    v = video("Nota")
    assert v.media is not None
    note = replace(v, media=replace(v.media, kind=MediaKind.VIDEO_NOTE))
    assert rel(note, Context(("A",), caption="Nota", seq=2)) == "A/02. Nota.mp4"


# ─── Captions that are file names; documents kept in place ────


def test_caption_that_is_the_file_name_does_not_double_the_extension() -> None:
    episode = video("Episodio_01_-_Abertura.mp4", file_name="Episodio_01_-_Abertura.mp4")
    ctx = Context(folders=("Série",), caption="Episodio_01_-_Abertura.mp4", seq=1)
    assert rel(episode, ctx) == "Série/01. Episodio_01_-_Abertura.mp4"
    # Stray dots in front of the extension go with it.
    dotted = Context(folders=("Série",), caption="Parte 09 - Bastidores..mp4", seq=9)
    assert rel(video("x", file_name="p9.mp4"), dotted) == "Série/09. Parte 09 - Bastidores.mp4"
    # Another extension is part of the name, not the file's own.
    other = Context(folders=("Série",), caption="Abrindo o roteiro.txt", seq=2)
    assert rel(video("x"), other) == "Série/02. Abrindo o roteiro.txt.mp4"


def test_document_named_by_its_own_caption_gets_no_prefix() -> None:
    archive = doc("SECTION 01. Intro.rar", "SECTION 01. Intro.rar")
    assert (
        rel(archive, Context(folders=("Série",), caption="Intro.rar"))
        == "Série/material/SECTION 01. Intro.rar"
    )
    # A caption that says something else is still kept in front of the name.
    named = Context(folders=("Série",), caption="Lista de músicas.pdf")
    assert rel(doc("lista1.pdf"), named) == "Série/material/Lista de músicas - lista1.pdf"


def test_without_own_extension() -> None:
    media = doc("pack.ZIP").media
    assert media is not None
    assert without_own_extension("Brush pack.zip", media) == "Brush pack"
    assert without_own_extension("Brush pack.Zip .", media) == "Brush pack"
    assert without_own_extension("Brush pack", media) == "Brush pack"
    assert without_own_extension("Brush pack.pdf", media) == "Brush pack.pdf"  # not this file's extension
    assert without_own_extension(".zip", media) == ".zip"  # nothing would be left
    assert without_own_extension(None, media) is None


def test_documents_in_place_skip_the_material_folder() -> None:
    archive = doc("SECTION 01. Intro.zip")
    assert rel(archive, Context(folders=("Série",))) == "Série/material/SECTION 01. Intro.zip"
    assert rel(archive, Context(folders=("Série",), in_place=True)) == "Série/SECTION 01. Intro.zip"
    # Videos and the other layouts are not affected by the flag.
    assert rel(video("Intro"), Context(folders=("Série",), seq=1, in_place=True)) == "Série/01. Intro.mp4"
    assert rel(archive, Context(in_place=True), Layout.MIRROR) == "_mirror/SECTION 01. Intro.zip"


# ─── names Windows or tgdl keep for themselves ────────────────


@pytest.mark.parametrize(
    ("name", "safe"),
    [
        ("CONIN$", "CONIN$_"),
        ("conout$", "conout$_"),
        ("CONIN$.txt", "CONIN$_.txt"),
        ("ConOut$ .tar.gz", "ConOut$_ .tar.gz"),
        ("CONIN$ notes.txt", "CONIN$ notes.txt"),  # only the device name itself
        ("CLOCK$.txt", "CLOCK$.txt"),  # not a device since Windows NT
    ],
)
def test_console_buffers_are_reserved_names(name: str, safe: str, tmp_path: Path) -> None:
    """``CONIN$`` and ``CONOUT$`` are devices like ``CON``, with any extension: a file of
    that name cannot be created and a folder of that name fails."""
    assert safe_file_name(name) == safe
    assert safe_component(name) == safe
    (tmp_path / safe).mkdir()
    (tmp_path / safe / safe).write_bytes(b"x")
    assert [p.name for p in (tmp_path / safe).iterdir()] == [safe]


def test_console_buffer_names_in_paths() -> None:
    ctx = Context(folders=("CONOUT$", "conin$ "))
    assert rel(doc("CONIN$.pdf"), ctx) == "CONOUT$_/conin$_/material/CONIN$_.pdf"
    assert rel(doc("CONOUT$"), Context(), Layout.MIRROR) == "_mirror/CONOUT$_"


@pytest.mark.parametrize("name", [".tgdl", ".TGDL", ".tgdl. ", " .Tgdl"])
def test_no_folder_takes_the_name_of_the_metadata_folder(name: str) -> None:
    """``<channel>/.tgdl`` holds the manifest, the history and the catalog; reorganizing and
    verifying leave alone whatever is below a folder of that name. A forum topic, an album
    or a forwarded channel called ".tgdl" gets another folder."""
    from tgdl.store.layout import META_DIR_NAME

    assert META_DIR_NAME == ".tgdl"
    for ctx in (Context(folders=(name,)), Context(folders=("Series", name)), Context(folders=(name, "x"))):
        for msg in (doc("manifest.json"), video("episode")):
            parts = [p.casefold() for p in Path(rel(msg, ctx)).parts]
            assert META_DIR_NAME not in parts, parts
    folder = name.strip().rstrip(" .") + "_"
    assert rel(doc("manifest.json"), Context(folders=(name,))) == f"{folder}/material/manifest.json"
    assert safe_component(".tgdl files") == ".tgdl files" and safe_file_name(".tgdl.txt") == ".tgdl.txt"


def test_no_file_takes_the_name_of_the_metadata_folder() -> None:
    assert safe_file_name(".tgdl") == ".tgdl_"
    assert rel(doc(".tgdl"), Context(folders=("Series",), in_place=True)) == "Series/.tgdl_"
