"""The user's arrangement: operations replayed on a layout, clashes, and the stored file."""

from __future__ import annotations

import json
from pathlib import Path

from factories import doc
from tgdl.models import Context, Entry
from tgdl.store.arrangement import (
    FILE_NAME,
    Arrangement,
    apply_ops,
    apply_to_entries,
    placements,
    resolve_clashes,
    well_formed,
)

LAYOUT = {
    1: (("Season 1",), "01. Intro.mp4"),
    2: (("Season 1",), "02. Setup.mp4"),
    3: (("Season 1", "material"), "slides.pdf"),
    4: (("Season 2",), "01. Return.mp4"),
    5: ((), "readme.txt"),
}


def test_no_operations_changes_nothing() -> None:
    assert apply_ops(LAYOUT, []) == LAYOUT


def test_rename_dir_takes_everything_below() -> None:
    out = apply_ops(LAYOUT, [{"op": "rename_dir", "path": ["Season 1"], "name": "Summer"}])
    assert out[1] == (("Summer",), "01. Intro.mp4")
    assert out[3] == (("Summer", "material"), "slides.pdf")
    assert out[4] == LAYOUT[4] and out[5] == LAYOUT[5]


def test_rename_nested_dir() -> None:
    out = apply_ops(LAYOUT, [{"op": "rename_dir", "path": ["Season 1", "material"], "name": "Extras"}])
    assert out[3] == (("Season 1", "Extras"), "slides.pdf")
    assert out[1] == LAYOUT[1]


def test_folder_names_match_without_case() -> None:
    out = apply_ops(LAYOUT, [{"op": "rename_dir", "path": ["season 1"], "name": "Summer"}])
    assert out[2] == (("Summer",), "02. Setup.mp4")


def test_move_dir_into_another_and_to_the_top() -> None:
    out = apply_ops(LAYOUT, [{"op": "move_dir", "path": ["Season 2"], "to": ["Part A"]}])
    assert out[4] == (("Part A", "Season 2"), "01. Return.mp4")
    out = apply_ops(LAYOUT, [{"op": "move_dir", "path": ["Season 1", "material"], "to": []}])
    assert out[3] == (("material",), "slides.pdf")


def test_move_dir_into_itself_is_ignored() -> None:
    ops = [{"op": "move_dir", "path": ["Season 1"], "to": ["Season 1", "material"]}]
    assert apply_ops(LAYOUT, ops) == LAYOUT


def test_move_files_and_rename_file() -> None:
    out = apply_ops(
        LAYOUT,
        [
            {"op": "move", "ids": [1, 4, 999], "to": ["Favourites"]},
            {"op": "rename", "id": 1, "name": "Start here.mp4"},
            {"op": "rename", "id": 999, "name": "ghost.mp4"},
        ],
    )
    assert out[1] == (("Favourites",), "Start here.mp4")
    assert out[4] == (("Favourites",), "01. Return.mp4")
    assert 999 not in out


def test_operations_run_in_order() -> None:
    out = apply_ops(
        LAYOUT,
        [
            {"op": "new_dir", "path": ["Part A"]},
            {"op": "move_dir", "path": ["Season 1"], "to": ["Part A"]},
            {"op": "rename_dir", "path": ["Part A", "Season 1"], "name": "Summer"},
            {"op": "move", "ids": [5], "to": ["Part A", "Summer"]},
        ],
    )
    assert out[1] == (("Part A", "Summer"), "01. Intro.mp4")
    assert out[3] == (("Part A", "Summer", "material"), "slides.pdf")
    assert out[5] == (("Part A", "Summer"), "readme.txt")


def test_files_arriving_later_follow_a_renamed_folder() -> None:
    ops = [{"op": "rename_dir", "path": ["Season 2"], "name": "Winter"}]
    later = {**LAYOUT, 6: (("Season 2",), "02. More.mp4")}
    assert apply_ops(later, ops)[6] == (("Winter",), "02. More.mp4")


def test_malformed_operations_are_skipped() -> None:
    ops = [
        {"op": "rename_dir", "path": [], "name": "x"},
        {"op": "rename_dir", "path": ["Season 1"], "name": ""},
        {"op": "rename_dir", "path": "Season 1", "name": "x"},
        {"op": "move_dir", "path": ["Season 1"], "to": "x"},
        {"op": "move", "ids": "all", "to": []},
        {"op": "rename", "id": 1},
        {"op": "something else"},
        {},
    ]
    assert apply_ops(LAYOUT, ops) == LAYOUT


def test_names_that_are_not_one_folder_or_file_name_are_skipped(tmp_path: Path) -> None:
    # The file can be edited by hand: nothing in it may lead out of the channel folder.
    bad = ["..", ".", "a/b", "a\\b", "C:", "what?", "x\x00y"]
    ops: list[dict[str, object]] = []
    for name in bad:
        ops += [
            {"op": "rename_dir", "path": ["Season 1"], "name": name},
            {"op": "rename", "id": 5, "name": name},
            {"op": "move_dir", "path": ["Season 2"], "to": ["Extras", name]},
            {"op": "move", "ids": [1, 5], "to": [name, "x"]},
        ]
    assert apply_ops(LAYOUT, ops) == LAYOUT

    entries = [
        Entry(msg=doc("a.pdf", id=1), ctx=Context(), path=tmp_path / "Season 1" / "a.pdf"),
        Entry(msg=doc("b.pdf", id=2), ctx=Context(), path=tmp_path / "b.pdf"),
    ]
    escape = [
        {"op": "move", "ids": [1, 2], "to": ["..", ".."]},
        {"op": "rename", "id": 2, "name": "..\\c.pdf"},
    ]
    assert apply_to_entries(entries, tmp_path, escape) == []
    assert [e.path for e in entries] == [tmp_path / "Season 1" / "a.pdf", tmp_path / "b.pdf"]


def test_clashing_files_get_a_number() -> None:
    layout = {
        1: (("A",), "notes.pdf"),
        2: (("B",), "notes.pdf"),
        3: (("C",), "Notes.PDF"),
        4: (("A",), "archive"),
    }
    moved = apply_ops(layout, [{"op": "move", "ids": [2, 3], "to": ["A"]}])
    out = resolve_clashes(moved)
    assert out[1] == (("A",), "notes.pdf")
    assert out[2] == (("A",), "notes (2).pdf")
    assert out[3] == (("A",), "Notes (3).PDF")
    assert out[4] == (("A",), "archive")


def test_a_file_cannot_take_the_name_of_a_folder() -> None:
    layout = {1: (("A", "B"), "x.pdf"), 2: (("A",), "B")}
    assert resolve_clashes(layout)[2] == (("A",), "B (2)")


def _entry(out: Path, rel: str) -> Entry:
    return Entry(msg=doc(Path(rel).name), ctx=Context(), path=out / rel)


def test_apply_to_entries_moves_paths_and_reports_them(tmp_path: Path) -> None:
    entries = [_entry(tmp_path, "M1/a.pdf"), _entry(tmp_path, "M1/b.pdf"), _entry(tmp_path, "M2/c.pdf")]
    assert placements(entries, tmp_path)[entries[0].msg.id] == (("M1",), "a.pdf")
    moved = apply_to_entries(entries, tmp_path, [{"op": "rename_dir", "path": ["M1"], "name": "First"}])
    assert moved == entries[:2]
    assert entries[0].path == tmp_path / "First" / "a.pdf"
    assert entries[2].path == tmp_path / "M2" / "c.pdf"


def test_apply_to_entries_without_operations_touches_nothing(tmp_path: Path) -> None:
    entries = [_entry(tmp_path, "M1/a.pdf")]
    before = entries[0].path
    assert apply_to_entries(entries, tmp_path, []) == []
    assert entries[0].path is before


def test_store_round_trip(tmp_path: Path) -> None:
    arrangement = Arrangement.load(tmp_path)
    assert arrangement.ops_for("caption_sections") == []
    ops = [{"op": "rename_dir", "path": ["Módulo 1"], "name": "Básico"}]
    arrangement.set("caption_sections", ops)
    arrangement.save()
    raw = json.loads((tmp_path / FILE_NAME).read_text(encoding="utf-8"))
    assert raw == {"version": 1, "strategies": {"caption_sections": ops}}

    loaded = Arrangement.load(tmp_path)
    assert loaded.ops_for("caption_sections") == ops
    assert loaded.ops_for("tag_menu") == []  # other folders: the arrangement is not for them
    assert not list(tmp_path.glob("*.tmp"))


def test_each_strategy_keeps_its_own_arrangement(tmp_path: Path) -> None:
    arrangement = Arrangement.load(tmp_path)
    arrangement.set("a", [{"op": "new_dir", "path": ["x"]}])
    arrangement.set("b", [{"op": "new_dir", "path": ["y"]}])
    arrangement.save()
    arrangement.set("a", [])
    arrangement.save()
    loaded = Arrangement.load(tmp_path)
    assert loaded.ops_for("a") == [] and loaded.ops_for("b") == [{"op": "new_dir", "path": ["y"]}]


def test_saving_an_empty_arrangement_removes_the_file(tmp_path: Path) -> None:
    arrangement = Arrangement(tmp_path / "meta" / FILE_NAME)
    arrangement.set("s", [{"op": "new_dir", "path": ["x"]}])
    arrangement.save()  # the folder is created when needed
    assert arrangement.path.exists()
    arrangement.set("s", [])
    arrangement.save()
    assert not arrangement.path.exists()


def test_unreadable_file_is_ignored(tmp_path: Path) -> None:
    (tmp_path / FILE_NAME).write_text("{not json", encoding="utf-8")
    assert Arrangement.load(tmp_path).by_strategy == {}
    (tmp_path / FILE_NAME).write_text('{"strategies": "nope"}', encoding="utf-8")
    assert Arrangement.load(tmp_path).by_strategy == {}
    (tmp_path / FILE_NAME).write_text(
        '{"strategies": {"s": [1, {"op": "new_dir"}, {"x": 1}], "t": "x", "u": []}}', encoding="utf-8"
    )
    assert Arrangement.load(tmp_path).by_strategy == {"s": [{"op": "new_dir"}]}


# ─── a file edited by hand, damaged or written by another version ─────────


def test_operations_with_fields_of_the_wrong_type_are_skipped() -> None:
    ops: list[dict[str, object]] = [
        {"op": "move", "ids": [[1]], "to": []},
        {"op": "move", "ids": [{"a": 1}, 1], "to": ["X"]},
        {"op": "move", "ids": [1, "2", None, True, 1.5], "to": ["X"]},
        {"op": "move", "ids": [1], "to": 7},
        {"op": "rename", "id": [1], "name": "x"},
        {"op": "rename", "id": {"a": 1}, "name": "x"},
        {"op": "rename", "id": True, "name": "x"},
        {"op": "rename", "id": 1, "name": 5},
        {"op": "rename_dir", "path": 5, "name": "x"},
        {"op": "rename_dir", "path": [5], "name": "x"},
        {"op": "rename_dir", "path": ["Season 1"], "name": 5},
        {"op": "rename_dir", "path": ["Season 1"]},
        {"op": "move_dir", "path": "Season 1", "to": 7},
        {"op": "move_dir", "path": ["Season 1"], "to": "x"},
        {"op": 5},
    ]
    assert apply_ops(LAYOUT, ops) == LAYOUT
    assert not any(well_formed(op) for op in ops)


def test_names_windows_or_tgdl_cannot_hold_are_skipped() -> None:
    """A reserved device name, a name ending in a dot or a space, the metadata folder and an
    endless name would fail (or land somewhere else) when the file is written."""
    bad = [
        "CON",
        "nul.txt",
        "CONIN$",
        "COM1.mp4",
        "trailing.",
        "trailing ",
        "...",
        ".tgdl",
        ".TGDL",
        "x" * 300,
    ]
    ops: list[dict[str, object]] = []
    for name in bad:
        ops += [
            {"op": "rename_dir", "path": ["Season 1"], "name": name},
            {"op": "rename", "id": 5, "name": name},
            {"op": "move_dir", "path": ["Season 2"], "to": ["Extras", name]},
            {"op": "move", "ids": [1, 5], "to": [name]},
        ]
    assert apply_ops(LAYOUT, ops) == LAYOUT
    assert not any(well_formed(op) for op in ops)
    good: list[dict[str, object]] = [
        {"op": "rename_dir", "path": ["Season 1"], "name": "CON_"},
        {"op": "rename", "id": 5, "name": ".tgdl notes.txt"},
        {"op": "move", "ids": [4], "to": ["Console", "COM10"]},
    ]
    assert all(well_formed(op) for op in good)
    after = apply_ops(LAYOUT, good)
    assert after[1] == (("CON_",), "01. Intro.mp4") and after[5] == ((), ".tgdl notes.txt")
    assert after[4] == (("Console", "COM10"), "01. Return.mp4")


def test_the_store_hands_out_only_operations_that_can_be_replayed(tmp_path: Path) -> None:
    """What a damaged file holds is not replayed, and not handed to the tree picker either;
    an operation of a kind a newer version wrote is kept (it does nothing here)."""
    stored = [
        {"op": "new_dir", "path": ["G"]},
        {"op": "new_dir"},
        {"op": "new_dir", "path": 5},
        {"op": "rename_dir", "path": ["G"]},
        {"op": "move_dir", "path": ["G"], "to": 5},
        {"op": "move", "ids": [[1]], "to": []},
        {"op": "rename", "id": 1, "name": "ok.mp4"},
        {"op": "teleport", "x": 1},
    ]
    (tmp_path / FILE_NAME).write_text(
        json.dumps({"version": 9, "strategies": {"s": stored}}), encoding="utf-8"
    )
    arrangement = Arrangement.load(tmp_path)
    assert arrangement.ops_for("s") == [stored[0], stored[6], stored[7]]
    assert arrangement.ops_for("other") == []


def test_a_file_too_deep_to_parse_is_ignored(tmp_path: Path) -> None:
    (tmp_path / FILE_NAME).write_text("[" * 100_000, encoding="utf-8")
    assert Arrangement.load(tmp_path).by_strategy == {}
    (tmp_path / FILE_NAME).write_bytes(b"\xff\xfe\x00garbage")
    assert Arrangement.load(tmp_path).by_strategy == {}


def test_a_file_at_the_top_never_takes_the_name_of_an_export() -> None:
    """``INDEX.md``, ``index.json`` and ``index.csv`` in the channel folder are written by
    the exports: a downloaded file moved to the top level under one of these names would be
    overwritten by the next export (and the export by the next download)."""
    layout = {
        1: ((), "index.json"),
        2: ((), "INDEX.md"),
        3: ((), "Index.CSV"),
        4: (("A",), "index.json"),
        5: ((), "index.txt"),
        6: ((), "channel.HTML"),  # the offline copy's entry page
        7: (("A",), "CHANNEL.html"),
    }
    assert resolve_clashes(layout) == {
        1: ((), "index (2).json"),
        2: ((), "INDEX (2).md"),
        3: ((), "Index (2).CSV"),
        4: (("A",), "index.json"),
        5: ((), "index.txt"),
        6: ((), "channel (2).HTML"),
        7: (("A",), "CHANNEL.html"),
    }
