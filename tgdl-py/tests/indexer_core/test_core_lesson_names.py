"""LESSON naming: lesson names from TOC lines, section headers, captions and original file
names survive into the paths (ARCHITECTURE: "Names from the channel are never dropped")."""

from __future__ import annotations

from pathlib import Path

from factories import channel, doc, info, photo, text, video
from tgdl.indexer.filters import MediaFilter
from tgdl.indexer.paths import MAX_COMPONENT, Naming, build_path
from tgdl.indexer.pipeline import build_entries
from tgdl.indexer.strategies.fallback import linear, mirror
from tgdl.indexer.strategies.toc_hierarchical import STRATEGY as TOC_HIERARCHICAL
from tgdl.indexer.strategies.toc_tags_contextual import STRATEGY as TOC_CONTEXTUAL
from tgdl.indexer.toc import lesson_caption, parse_toc
from tgdl.models import Context, Layout, Message, StrategyResult

OUT = Path("C:/out")
ALL = MediaFilter.all()

TOC = (
    "📚 Menu\n"
    "= 01 Cidades históricas\n"
    "#F001 Praia do Farol\n"
    "#F002 - Rua das Flores\n"
    "Ponte Velha #F003\n"
    "01. Mercado Central\n#F004\n"
    "== Excursões\n"
    "#F005 • Lista de excursões\n"
    "#F006\n"
    "#F007 Excursões"
)


def paths(msgs: list[Message], result: StrategyResult | None, naming: Naming = Naming.LESSON) -> list[str]:
    assert result is not None
    entries = build_entries(msgs, result, OUT, ALL, naming=naming).entries
    return [e.path.relative_to(OUT).as_posix() for e in entries]


def test_toc_entries_keep_per_tag_titles_without_changing_folders() -> None:
    parsed = parse_toc(TOC)
    assert {tag: e.title for tag, e in parsed.map.items()} == {
        "F001": "Praia do Farol",
        "F002": "Rua das Flores",
        "F003": "Ponte Velha",
        "F004": "01. Mercado Central",
        "F005": "Lista de excursões",
        "F006": None,
        "F007": "Excursões",
    }
    # Node's course/submodule are untouched: the skipped title words stay out of them.
    assert parsed.map["F004"].course == "01 Cidades históricas" and parsed.map["F004"].submodule is None
    assert parsed.map["F006"].submodule == "Excursões"


def test_hierarchical_lesson_names_survive() -> None:
    msgs = channel(
        text(TOC),
        video("#F001"),  # caption is only the tag: the TOC title names the file
        video("Parte 2 #F001"),
        doc("lista01.pdf", "#F002"),  # PDF gets its lesson name in front
        doc("praia-do-farol-resumo.pdf", "#F001"),  # name already in the file name
        video("Ponte Velha #F003"),
        video("#F004"),
        photo("Mapa da região #F001"),
        video("Saída #F006"),
        video("Regresso #F007"),  # title equals the leaf folder: not repeated
    )
    folder = "01 Cidades históricas"
    assert paths(msgs, TOC_HIERARCHICAL.analyze(msgs, info())) == [
        f"{folder}/01. Praia do Farol.mp4",
        f"{folder}/02. Praia do Farol - Parte 2.mp4",
        f"{folder}/material/Rua das Flores - lista01.pdf",
        f"{folder}/material/praia-do-farol-resumo.pdf",
        f"{folder}/03. Ponte Velha.mp4",
        f"{folder}/04. Mercado Central.mp4",
        f"{folder}/Praia do Farol - Mapa da região.jpg",
        f"{folder}/Excursões/01. Saída.mp4",
        f"{folder}/Excursões/02. Regresso.mp4",
    ]
    # The legacy policy still names them exactly like the Node version.
    legacy = paths(msgs, TOC_HIERARCHICAL.analyze(msgs, info()), Naming.LEGACY)
    assert legacy[0] == f"{folder}/01. Aula.mp4"
    assert legacy[2] == f"{folder}/material/lista01.pdf"
    assert legacy[6].endswith(f"/{msgs[7].id}.jpg")


def test_contextual_section_names_survive() -> None:
    msgs = channel(
        text("#A01 • Boas-vindas\n#A02 • Pães\n#A03 • Sobremesas\n#A04 • Saladas\n#A05 • Fim"),
        text("#A02 Começando com os pães"),  # header text differs from the TOC title
        video("Fermentação"),
        text("#A03"),
        video("Preparando sobremesas"),
        text("#m09 Churrasco"),  # Node names the folder "M09"; the header name survives
        video("Carnes e legumes"),
        doc("lista.pdf", "Temperos caseiros"),
    )
    assert paths(msgs, TOC_CONTEXTUAL.analyze(msgs, info())) == [
        "Pães/01. Começando com os pães - Fermentação.mp4",
        "Sobremesas/01. Preparando sobremesas.mp4",
        "M09/01. Churrasco - Carnes e legumes.mp4",
        "M09/material/Churrasco - Temperos caseiros - lista.pdf",
    ]


def test_original_file_name_is_used_when_the_caption_is_generic() -> None:
    msgs = channel(
        video("Episódio 3", file_name="Praia_do_Farol.mp4"),
        video("", file_name="video.mp4"),
        doc("Agenda.pdf"),
        doc("notas.txt", "Anotações do passeio"),
        photo("Episódio 3"),
    )
    assert paths(msgs, linear.analyze(msgs, info())) == [
        "_downloads/0001. Praia do Farol.mp4",
        "_downloads/0002. video.mp4",  # the original name, even a generic one
        "_downloads/0003. Agenda.pdf",
        "_downloads/0004. Anotações do passeio - notas.txt",
        "_downloads/0005. Episódio 3.jpg",
    ]
    assert paths(msgs, linear.analyze(msgs, info()), Naming.LEGACY)[2] == "_downloads/0003.pdf"
    for generic in ("Aula 3", "Episódio 3"):  # a numbered word that names nothing on its own
        assert lesson_caption(None, generic, "Praia_do_Farol.mp4") == "Praia do Farol"
    assert lesson_caption("Praia do Farol", "Parte 2", "x.mp4") == "Praia do Farol - Parte 2"
    assert lesson_caption("🔥", None, None) is None


def test_unnamed_files_use_a_meaningful_caption() -> None:
    p = photo("Praça central")
    generic = photo("Episódio 3")
    assert build_path(p, Context(("A",), caption="Praça central"), Layout.STRUCTURED, OUT).name == (
        "Praça central.jpg"
    )
    assert build_path(generic, Context(("A",), caption="Episódio 3"), Layout.STRUCTURED, OUT).name == (
        f"{generic.id}.jpg"
    )
    msgs = channel(p, doc("Guia.pdf", "Roteiro geral"))
    assert paths(msgs, mirror.analyze(msgs, info())) == [
        "_mirror/Praça central.jpg",
        "_mirror/Guia.pdf",
    ]


def test_caption_prefix_is_trimmed_before_the_name() -> None:
    caption = "Mirante histórico da Vila explicado em detalhes " * 5
    name = build_path(doc("lista-01.pdf"), Context(("A",), caption=caption), Layout.STRUCTURED, OUT).name
    assert name.startswith("Mirante histórico da Vila") and name.endswith(" - lista-01.pdf")
    assert len(name) <= MAX_COMPONENT


def test_legacy_naming_ignores_strategy_captions() -> None:
    v = video("Intro do canal")
    ctx = Context(("A",), caption="Something else entirely", seq=1)
    assert build_path(v, ctx, Layout.STRUCTURED, OUT, Naming.LEGACY).name == "01. Intro do canal.mp4"
    assert build_path(v, ctx, Layout.STRUCTURED, OUT).name == "01. Something else entirely.mp4"
