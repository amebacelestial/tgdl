"""Split-archive volumes keep their original names in every layout (LESSON naming)."""

from __future__ import annotations

from pathlib import Path

import pytest

from factories import doc
from tgdl.indexer.paths import build_path
from tgdl.models import Context, Layout


@pytest.mark.parametrize("layout", [Layout.STRUCTURED, Layout.LINEAR, Layout.MIRROR])
@pytest.mark.parametrize("name", ["Album.7z.001", "Album.part2.rar", "Album.r00", "Album.z01"])
def test_split_parts_keep_original_name(tmp_path: Path, layout: Layout, name: str) -> None:
    msg = doc(name, "Parte 1 - Album Completo")
    ctx = Context(folders=("Volume 1",), caption="Parte 1 - Album Completo", seq=7)
    assert build_path(msg, ctx, layout, tmp_path).name == name


def test_regular_document_still_gets_lesson_prefix(tmp_path: Path) -> None:
    msg = doc("mapa01.pdf", "Vista da Serra")
    ctx = Context(folders=("Volume 1",), caption="Vista da Serra")
    assert build_path(msg, ctx, Layout.STRUCTURED, tmp_path).name == "Vista da Serra - mapa01.pdf"
