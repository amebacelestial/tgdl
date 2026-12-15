"""Tree preview rendering, split-archive grouping, the outline and the derived TOC."""

from __future__ import annotations

from pathlib import Path

import pytest
from rich.console import Console
from ui_fakes import make_console

from factories import doc, video
from tgdl.models import Context, Entry, EntryStatus, TocNode
from tgdl.ui import tree as tree_mod
from tgdl.ui.tree import (
    build_folder_tree,
    render_outline,
    render_summary,
    render_toc,
    render_tree,
    split_archive_key,
    tree_stats,
)

OUT = Path("/virtual/out")


def entry(
    path: str, *, status: EntryStatus = EntryStatus.PENDING, size: int = 1024, file_name: str | None = None
) -> Entry:
    name = Path(path).name
    msg = (
        doc(file_name or name, size=size)
        if not name.endswith(".mp4")
        else video(name, file_name=name, size=size)
    )
    return Entry(msg=msg, ctx=Context(), path=OUT / path, status=status)


def render(renderable: object, width: int = 160) -> str:
    console: Console = make_console(width)
    console.print(renderable)
    return console.export_text()


@pytest.fixture
def entries() -> list[Entry]:
    items = [
        entry("Season 1/01. Intro.mp4", status=EntryStatus.DONE),
        entry("Season 1/02. Setup.mp4"),
        entry("Season 1/material/slides.pdf", status=EntryStatus.PARTIAL),
        entry("Season 2/01. Opening.mp4", size=2048),
    ]
    items += [entry(f"Big/file{i:02d}.pdf") for i in range(20)]
    items += [entry(f"Big/Album.part{i}.rar", size=100) for i in (2, 1, 3)]
    return items


def test_split_archive_key() -> None:
    assert split_archive_key("Album.part02.rar") == ("Album.rar", 2)
    assert split_archive_key("data.7z.001") == ("data.7z", 1)
    assert split_archive_key("old.r01") == ("old.rar", 1)
    assert split_archive_key("old.z02") == ("old.zip", 2)
    assert split_archive_key("movie.mkv.001") is None  # not an archive base extension
    assert split_archive_key("notes.pdf") is None


def test_folder_counts(entries: list[Entry]) -> None:
    root = build_folder_tree(entries, OUT)
    assert list(root.folders) == ["Season 1", "Season 2", "Big"]
    m1 = root.folders["Season 1"]
    assert (m1.total, m1.done) == (3, 1)
    assert m1.pending_size == 2048  # pending + partial
    big = root.folders["Big"]
    assert big.total == 23
    groups = [i for i in big.files if i.is_archive_group]
    assert len(groups) == 1
    assert groups[0].label == "📦 Album.rar (3 parts)"
    assert [e.path.name for e in groups[0].entries] == [
        "Album.part1.rar",
        "Album.part2.rar",
        "Album.part3.rar",
    ]


def test_render_tree_counts_and_collapsing(entries: list[Entry]) -> None:
    out = render(render_tree(entries, OUT, max_files_per_folder=5, title="My series"))
    assert "My series" in out
    assert "Season 1  1/3 files" in out
    assert "✔ 01. Intro.mp4" in out
    assert "↓ 02. Setup.mp4" in out
    assert "slides.pdf" in out and "(partial)" in out
    # Big: 20 PDFs + 1 archive group (3 parts) = 21 items; 5 shown, 16 items = 18 files collapsed
    assert "… 18 more files (0 done, 18 pending" in out
    assert "file19.pdf" not in out
    assert "Album.rar" not in out
    full = render(render_tree(entries, OUT, max_files_per_folder=50))
    assert "📦 Album.rar (3 parts)  0/3 done" in full
    assert "file19.pdf" in full and "more files" not in full


def test_render_tree_merges_main_volume_into_group() -> None:
    items = [entry("a/backup.rar"), entry("a/backup.r00"), entry("a/backup.r01"), entry("a/other.zip")]
    out = render(render_tree(items, OUT))
    assert "📦 backup.rar (3 parts)" in out
    assert "other.zip" in out


def test_summary_line(entries: list[Entry]) -> None:
    stats = tree_stats(entries, OUT)
    assert (stats.total, stats.done, stats.pending) == (27, 1, 26)
    assert (stats.archive_groups, stats.archive_parts) == (1, 3)
    out = render(render_summary(entries, duplicates=2, collisions=1, out_dir=OUT))
    assert "1 downloaded" in out and "26 pending" in out
    assert "1 split archive (3 parts)" in out
    assert "2 duplicates skipped" in out and "1 name collision resolved" in out


def test_render_toc() -> None:
    toc = TocNode(
        title="",
        children=[
            TocNode(
                "Season 1",
                msg_id=1048576,
                media_ids=[1, 2],
                children=[TocNode("Episode A", msg_id=2097152, media_ids=[3])],
            ),
            *[TocNode(f"Section {i}", media_ids=[i]) for i in range(5)],
        ],
    )
    out = render(render_toc(toc, max_children=3, title="TOC"))
    assert "TOC" in out
    assert "Season 1  2 files, 3 in total  msg 1048576" in out
    assert "Episode A  1 file  msg 2097152" in out
    assert "… 3 more sections (3 files)" in out


# ─── outline ──────────────────────────────────────────────────


def test_outline_lists_top_level_folders(entries: list[Entry]) -> None:
    out = render(render_outline(entries, OUT))
    lines = [line.rstrip() for line in out.splitlines() if line.strip()]
    assert len(lines) == 3
    assert "📁 Season 1" in lines[0] and "1/3 files" in lines[0] and "pending" in lines[0]
    assert "📁 Season 2" in lines[1] and "0/1 files" in lines[1] and "2.0 KB pending" in lines[1]
    assert "📁 Big" in lines[2] and "0/23 files" in lines[2]


def test_outline_sums_up_what_does_not_fit() -> None:
    items = [
        entry(f"M{i:02d}/file.pdf", status=EntryStatus.DONE if i < 3 else EntryStatus.PENDING)
        for i in range(10)
    ]
    items.append(entry("loose.pdf"))
    out = render(render_outline(items, OUT, max_rows=4))
    lines = [line.rstrip() for line in out.splitlines() if line.strip()]
    assert len(lines) == 5  # 3 folders, the rest in one line, the files outside folders
    assert "📁 M00" in lines[0] and "downloaded" in lines[0]
    assert "7 more folders" in lines[3] and "0/7 files" in lines[3]
    assert "1 file at the top level" in lines[4]


def test_outline_without_folders() -> None:
    out = render(render_outline([entry("a.pdf"), entry("b.pdf", status=EntryStatus.DONE)], OUT))
    assert "2 files (no folders)" in out and "1/2 files" in out


def test_tree_module_exports() -> None:
    assert callable(tree_mod.print_tree)
