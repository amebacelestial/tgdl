"""Builders for the tag-index tests: messages with Telegram-like ``hashtag`` entities."""

from __future__ import annotations

import re
from collections.abc import Iterable

from factories import doc, text, video
from tgdl.models import ChannelInfo, Message, StrategyResult, TextEntity, TocNode

_TAG_RE = re.compile(r"(?<![\w#])#\w+")


def utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def hashtag_entities(body: str) -> tuple[TextEntity, ...]:
    """The ``hashtag`` entities Telegram would attach to `body` (offsets in UTF-16 code units)."""
    return tuple(
        TextEntity(offset=utf16_len(body[: m.start()]), length=utf16_len(m.group(0)), type="hashtag")
        for m in _TAG_RE.finditer(body)
        if any(ch.isalpha() for ch in m.group(0))
    )


def ttext(body: str, **kw) -> Message:
    return text(body, entities=hashtag_entities(body), **kw)


def tvideo(caption: str = "", **kw) -> Message:
    kw.setdefault("entities", hashtag_entities(caption))
    return video(caption, **kw)


def tdoc(file_name: str, caption: str = "", **kw) -> Message:
    kw.setdefault("entities", hashtag_entities(caption))
    return doc(file_name, caption, **kw)


def folders_of(result: StrategyResult, msgs: Iterable[Message]) -> dict[str, tuple[str, ...]]:
    """Caption (or file name) -> folders, for media messages."""
    out: dict[str, tuple[str, ...]] = {}
    for m in msgs:
        if m.media is not None and m.id in result.contexts:
            out[m.text or m.media.file_name or str(m.id)] = result.contexts[m.id].folders
    return out


def tree_lines(node: TocNode, depth: int = 0) -> list[str]:
    """Indented "title [n media]" lines of a TOC tree (root excluded)."""
    lines: list[str] = []
    for child in node.children:
        suffix = f" [{len(child.media_ids)}]" if child.media_ids else ""
        lines.append("  " * depth + child.title + suffix)
        lines.extend(tree_lines(child, depth + 1))
    return lines


# ─── The "real" series channel (also dumped to tests/fixtures/tag_series.json) ───

TOC_PART_1 = (
    "⚠️ Atenção ⚠️\n\nUtilize as # para navegar entre os conteúdos.\n\n"
    "Sumário:\nArquivos\n#Doc001\n\n"
    "= 01 Cidades históricas e vilarejos litorâneos\n#F001 #F002\n"
    "== Roteiros\n#F003 #F004"
)
TOC_PART_2 = "= 02 Estações de montanha\n#F005 #F006\n== Excursões\n#F007 #F008 #F009"


def series_channel() -> tuple[ChannelInfo, list[Message]]:
    """Hierarchical TOC split over two messages, captions carrying tags, one stale caption.

    The video "Estação do vale" was edited on Telegram to add ``#F005``; the local copy still
    has the old caption, so only the server index knows it belongs to #F005.
    """
    from factories import info

    msgs = [
        ttext("Bem-vindos à série de viagens! 🧭"),
        ttext(TOC_PART_1, is_pinned=True),
        ttext("⬇️⬇️"),
        ttext(TOC_PART_2),
        tdoc("Guia completo.pdf", "#Doc001"),
        tvideo("🎬 Aula 01 - Praia do Farol #F001"),
        tdoc("Resumo - Cidades históricas.pdf", "#F002 Resumo em PDF"),
        tvideo("#F003\nRua das Flores"),
        tvideo("Ponte Velha #F004"),
        tvideo("Episódio 05 - Estação do vale"),  # stale caption: the server knows it carries #F005
        tvideo("Estação de inverno #F006"),
        tdoc("lista-01.pdf", "#F007"),
        tvideo("Passeios da lista 1 #F007"),
        tvideo("Encerramento"),
    ]
    by_tag: dict[str, list[int]] = {}
    for m in msgs:
        for e in m.entities:
            tag = m.text.encode("utf-16-le")[2 * e.offset : 2 * (e.offset + e.length)].decode("utf-16-le")
            by_tag.setdefault(tag[1:].lower(), []).append(m.id)
    by_tag["f005"].append(msgs[9].id)
    tag_index = {tag: tuple(sorted(ids)) for tag, ids in by_tag.items()}
    return info(
        title="Viagens — Série Completa", pinned_ids=frozenset({msgs[1].id}), tag_index=tag_index
    ), msgs
