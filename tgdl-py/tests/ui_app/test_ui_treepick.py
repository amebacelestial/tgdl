"""The tree picker: choosing with cascade, folding, search, undo, arranging, and the keys."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from factories import doc, video
from tgdl.models import Context, Entry, EntryStatus
from tgdl.store.arrangement import apply_ops, placements, resolve_clashes
from tgdl.ui.treepick import (
    ARRANGE,
    POINTER,
    SELECT,
    STYLE,
    PickResult,
    TreeModel,
    TreePicker,
    clean_name,
    render_plain,
    render_row,
)

OUT = Path("/virtual/out")

UP, DOWN, RIGHT, LEFT = "\x1b[A", "\x1b[B", "\x1b[C", "\x1b[D"
ENTER, ESC, TAB, SPACE = "\r", "\x1b", "\t", " "


def entry(path: str, *, status: EntryStatus = EntryStatus.PENDING, size: int = 1024) -> Entry:
    name = Path(path).name
    msg = video(name, file_name=name, size=size) if name.endswith(".mp4") else doc(name, size=size)
    return Entry(msg=msg, ctx=Context(), path=OUT / path, status=status)


@pytest.fixture
def entries() -> list[Entry]:
    return [
        entry("Season 1/01. Intro.mp4", status=EntryStatus.DONE),
        entry("Season 1/02. Setup.mp4"),
        entry("Season 1/material/slides.pdf", status=EntryStatus.PARTIAL),
        entry("Season 2/01. Finale.mp4", size=2048),
        entry("Season 2/Album.part2.rar", size=100),
        entry("Season 2/Album.part1.rar", size=100),
        entry("readme.txt", size=10),
    ]


def names(model: TreeModel) -> list[str]:
    return [("  " * r.depth) + r.name for r in model.rows]


def at(model: TreeModel, name: str) -> TreeModel:
    """Put the cursor on the line called `name`."""
    for n, row in enumerate(model.rows):
        if row.name == name:
            model.go_to(n)
            return model
    raise AssertionError(f"no line named {name!r} in {names(model)}")


def state(model: TreeModel, name: str) -> str:
    return next(r.state for r in model.rows if r.name == name)


def chosen(model: TreeModel) -> list[str]:
    return [e.path.name for e in model.chosen_entries()]


# ─── the tree ─────────────────────────────────────────────────


def test_rows_follow_the_channel_order(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT, title="My series")
    assert names(model) == [
        "My series",
        "  Season 1",
        "    material",
        "      slides.pdf",
        "    01. Intro.mp4",
        "    02. Setup.mp4",
        "  Season 2",
        "    01. Finale.mp4",
        "    Album.rar (2 parts)",
        "  readme.txt",
    ]
    root = model.rows[0]
    assert (root.kind, root.files, root.pending) == ("root", 6, 5)  # the archive counts once


def test_nothing_is_chosen_at_first(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    assert model.chosen_entries() == []
    assert model.summary() == (0, 5, 0)
    model.choose_all()
    assert model.summary() == (5, 5, 1024 + 1024 + 2048 + 200 + 10)
    model.choose_none()
    assert state(model, "01. Intro.mp4") == "done"
    assert state(model, "Season 1") == "none"


def test_a_remembered_choice_is_restored(entries: list[Entry]) -> None:
    ids = [entries[1].msg.id, entries[0].msg.id, entries[5].msg.id]  # pending, done, one archive part
    model = TreeModel(entries, OUT, chosen=ids)
    assert chosen(model) == ["02. Setup.mp4", "Album.part1.rar"]  # the archive only in part


def test_a_partly_chosen_archive_shows_and_stays_partly_chosen(entries: list[Entry]) -> None:
    """A choice made outside the tree (`--max-size`, say) can hold some parts of a split
    archive: the archive's line says so, and only a change makes it whole."""
    model = TreeModel(entries, OUT, chosen=[entries[5].msg.id])  # Album.part1.rar
    assert chosen(model) == ["Album.part1.rar"]
    assert state(model, "Album.rar (2 parts)") == "some" and state(model, "Season 2") == "some"
    assert model.rows[0].state == "some"
    assert model.summary() == (1, 5, 100)
    assert any("[-] 📦 Album.rar (2 parts)" in line for line in render_plain(model, width=70))
    at(model, "Album.rar (2 parts)").toggle()  # Space completes it, like a partly chosen folder
    assert chosen(model) == ["Album.part2.rar", "Album.part1.rar"]
    assert state(model, "Album.rar (2 parts)") == "all" and model.summary() == (1, 5, 200)
    assert model.undo() and chosen(model) == ["Album.part1.rar"]
    assert state(model, "Album.rar (2 parts)") == "some"
    at(model, "Season 2").toggle()  # the folder is completed too
    assert chosen(model) == ["01. Finale.mp4", "Album.part2.rar", "Album.part1.rar"]
    model.undo()
    model.invert()  # a partly chosen archive counts as chosen: inverting drops it
    assert "Album.part1.rar" not in chosen(model) and state(model, "Album.rar (2 parts)") == "none"
    # Every line of a folder chosen, one of them only in part: the folder is not all chosen.
    both = TreeModel(entries, OUT, chosen=[entries[3].msg.id, entries[5].msg.id])
    assert state(both, "Season 2") == "some"
    assert any("[-] 📁 Season 2" in line and "2/2 chosen · 2.1 KB" in line for line in render_plain(both))


def test_leaving_untouched_hands_back_the_ids_it_was_given(entries: list[Entry]) -> None:
    """Nothing ticked or unticked (or every change undone): the choice is exactly the one the
    tree opened with, also what the tree cannot show (a downloaded file)."""
    setup, intro, part1, readme = (entries[i].msg.id for i in (1, 0, 5, 6))
    model = TreeModel(entries, OUT, chosen={setup, intro, part1})
    for confirmed in (False, True):
        assert model.result(confirmed).chosen_ids == {setup, intro, part1}
    at(model, "Album.rar (2 parts)").toggle()
    at(model, "02. Setup.mp4").toggle()
    assert model.result(False).chosen_ids == {entries[4].msg.id, part1}
    model.undo()
    model.undo()
    assert model.result(False).chosen_ids == {setup, intro, part1}
    result = model.result(False)
    assert [e.path.name for e in result.chosen] == ["01. Intro.mp4", "02. Setup.mp4", "Album.part1.rar"]
    at(model, "readme.txt").toggle()  # a real change: what is ticked
    assert model.result(True).chosen_ids == {setup, part1, readme}


# ─── choosing ─────────────────────────────────────────────────


def test_folder_chooses_everything_below_it(entries: list[Entry]) -> None:
    model = at(TreeModel(entries, OUT), "Season 1")
    model.toggle()
    assert chosen(model) == ["02. Setup.mp4", "slides.pdf"]  # the downloaded episode is left out
    assert state(model, "Season 1") == "all"
    assert state(model, "material") == "all"
    assert model.rows[0].state == "some"
    model.toggle()
    assert chosen(model) == []


def test_dropping_one_file_leaves_the_folder_partly_chosen(entries: list[Entry]) -> None:
    model = at(TreeModel(entries, OUT), "Season 1")
    model.toggle()
    at(model, "slides.pdf").toggle()
    assert chosen(model) == ["02. Setup.mp4"]
    assert state(model, "Season 1") == "some"
    assert state(model, "material") == "none"
    # toggling a partly chosen folder completes it; once more empties it
    at(model, "Season 1").toggle()
    assert state(model, "Season 1") == "all"
    model.toggle()
    assert state(model, "Season 1") == "none"


def test_root_toggles_the_whole_channel(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    model.go_to(0)
    model.toggle()
    assert len(chosen(model)) == 6 and model.rows[0].state == "all"
    assert model.summary()[0] == 5


def test_archive_parts_go_together(entries: list[Entry]) -> None:
    model = at(TreeModel(entries, OUT), "Album.rar (2 parts)")
    model.toggle()
    assert chosen(model) == ["Album.part2.rar", "Album.part1.rar"]


def test_downloaded_file_cannot_be_chosen(entries: list[Entry]) -> None:
    model = at(TreeModel(entries, OUT), "01. Intro.mp4")
    model.toggle()
    assert chosen(model) == [] and "Already downloaded" in model.message
    assert not model.undo()  # nothing happened, nothing to undo


def test_all_none_invert(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    model.choose_all()
    assert model.summary()[0] == 5
    at(model, "readme.txt").toggle()
    model.invert()
    assert chosen(model) == ["readme.txt"]
    model.choose_none()
    assert chosen(model) == []


def test_undo_and_redo_of_choices(entries: list[Entry]) -> None:
    model = at(TreeModel(entries, OUT), "Season 2")
    model.toggle()
    at(model, "readme.txt").toggle()
    assert len(chosen(model)) == 4
    assert model.undo() and len(chosen(model)) == 3
    assert model.undo() and chosen(model) == []
    assert not model.undo() and model.message == "Nothing to undo."
    assert model.redo() and len(chosen(model)) == 3
    assert model.redo() and len(chosen(model)) == 4
    assert not model.redo()
    model.undo()
    at(model, "02. Setup.mp4").toggle()  # a new change forgets what could be redone
    assert not model.redo()


# ─── folding and moving ───────────────────────────────────────


def test_closing_and_opening_folders(entries: list[Entry]) -> None:
    model = at(TreeModel(entries, OUT), "Season 1")
    model.close_row()
    assert "    02. Setup.mp4" not in names(model)
    assert model.current.name == "Season 1" and not model.current.open
    model.toggle()  # a closed folder still chooses what is inside
    assert chosen(model) == ["02. Setup.mp4", "slides.pdf"]
    model.open_row()
    assert "    02. Setup.mp4" in names(model)
    model.open_row()  # already open: step inside
    assert model.current.name == "material"


def test_left_on_a_file_goes_to_its_folder(entries: list[Entry]) -> None:
    model = at(TreeModel(entries, OUT), "slides.pdf")
    model.close_row()
    assert model.current.name == "material"
    model.close_row()  # closes it
    model.close_row()  # then up to its parent
    assert model.current.name == "Season 1"


def test_collapse_and_expand_all(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT, title="C")
    model.collapse_all()
    assert names(model) == ["C", "  Season 1", "  Season 2", "  readme.txt"]
    model.expand_all()
    assert len(model.rows) == 10


def test_big_trees_start_closed() -> None:
    items = [entry(f"M{i // 50:02d}/{i:04d}.pdf") for i in range(400)]
    model = TreeModel(items, OUT)
    assert len(model.rows) == 1 + 8
    at(model, "M03").toggle()
    assert len(model.chosen_entries()) == 50
    assert model.rows[4].chosen == 50 and model.rows[4].state == "all"


def test_cursor_stays_on_its_line_and_inside_the_list(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    model.move(-5)
    assert model.cursor == 0
    model.move(500)
    assert model.current.name == "readme.txt"
    at(model, "Season 2").toggle()
    assert model.current.name == "Season 2"


# ─── search ───────────────────────────────────────────────────


def test_search_shows_matches_with_their_folders(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT, title="C")
    model.set_filter("FINALE")
    assert names(model) == ["C", "  Season 2", "    01. Finale.mp4"]
    model.set_filter("season 1")  # a folder name shows everything in it
    assert names(model)[1:] == [
        "  Season 1",
        "    material",
        "      slides.pdf",
        "    01. Intro.mp4",
        "    02. Setup.mp4",
    ]
    model.set_filter("nothing like this")
    assert names(model) == ["C"]
    model.set_filter("")
    assert len(model.rows) == 10


def test_search_ignores_accents() -> None:
    model = TreeModel([entry("Capítulo 1/Introdução.pdf"), entry("Capítulo 2/Canções.pdf")], OUT)
    model.set_filter("introducao")
    assert [r.name for r in model.rows[1:]] == ["Capítulo 1", "Introdução.pdf"]


def test_choosing_acts_on_what_the_search_shows(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    model.set_filter("mp4")
    model.choose_all()
    model.set_filter("")
    assert chosen(model) == ["02. Setup.mp4", "01. Finale.mp4"]
    model.set_filter("setup")
    at(model, "Season 1").toggle()  # only the shown file of the folder
    model.set_filter("")
    assert chosen(model) == ["01. Finale.mp4"]


def test_search_opens_closed_folders(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    model.collapse_all()
    model.set_filter("slides")
    assert [r.name for r in model.rows[1:]] == ["Season 1", "material", "slides.pdf"]
    model.set_filter("")
    assert len(model.rows) == 4  # closed again


# ─── arranging ────────────────────────────────────────────────


def arranging(entries: list[Entry], **kw: object) -> TreeModel:
    model = TreeModel(entries, OUT, title="C", **kw)  # type: ignore[arg-type]
    model.mode = ARRANGE
    return model


def test_new_group_takes_the_marked_folders(entries: list[Entry]) -> None:
    model = arranging(entries)
    at(model, "Season 1").toggle()
    at(model, "Season 2").toggle()
    assert model.marked and chosen(model) == []  # marking is not choosing
    model.go_to(0)
    assert model.new_folder("Part A")
    assert names(model) == [
        "C",
        "  Part A",
        "    Season 1",
        "      material",
        "        slides.pdf",
        "      01. Intro.mp4",
        "      02. Setup.mp4",
        "    Season 2",
        "      01. Finale.mp4",
        "      Album.rar (2 parts)",
        "  readme.txt",
    ]
    assert model.current.name == "Part A" and not model.marked
    assert model.arranged
    assert model.operations() == [
        {"op": "move_dir", "path": ["Season 1"], "to": ["Part A"]},
        {"op": "move_dir", "path": ["Season 2"], "to": ["Part A"]},
    ]


def test_new_group_on_a_marked_folder_is_made_beside_it(entries: list[Entry]) -> None:
    model = arranging(entries)
    at(model, "Season 2").toggle()
    assert model.new_folder("Finale")
    assert names(model)[-5:] == [
        "  Finale",
        "    Season 2",
        "      01. Finale.mp4",
        "      Album.rar (2 parts)",
        "  readme.txt",
    ]
    assert model.layout[entries[3].msg.id][0] == ("Finale", "Season 2")


def test_new_empty_group_inside_a_folder_then_move_files_in(entries: list[Entry]) -> None:
    model = arranging(entries)
    at(model, "Season 1")
    assert model.new_folder("Videos")
    assert "    Videos" in names(model)
    at(model, "01. Intro.mp4").toggle()
    at(model, "02. Setup.mp4").toggle()
    at(model, "Videos")
    assert model.move_marked()
    assert model.layout[entries[0].msg.id] == (("Season 1", "Videos"), "01. Intro.mp4")
    assert model.layout[entries[1].msg.id] == (("Season 1", "Videos"), "02. Setup.mp4")
    assert "Moved 2 items" in model.message
    # an empty group is nothing on disk: only the move is stored
    assert [op["op"] for op in model.operations()] == ["move"]


def test_move_to_the_top_level_and_archive_parts_travel_together(entries: list[Entry]) -> None:
    model = arranging(entries)
    at(model, "Album.rar (2 parts)").toggle()
    model.go_to(0)
    assert model.move_marked()
    assert model.layout[entries[4].msg.id] == ((), "Album.part2.rar")
    assert model.layout[entries[5].msg.id] == ((), "Album.part1.rar")
    assert "  Album.rar (2 parts)" in names(model)


def test_move_refusals(entries: list[Entry]) -> None:
    model = arranging(entries)
    assert not model.move_marked() and "Mark what to move" in model.message
    at(model, "Season 1").toggle()
    at(model, "material")
    assert not model.move_marked() and "cannot go into itself" in model.message
    model.go_to(0)
    assert not model.move_marked() and "already in this folder" in model.message
    assert not model.arranged


def test_moving_a_folder_onto_a_same_named_one_is_refused() -> None:
    model = arranging([entry("A/x/1.pdf"), entry("B/x/2.pdf")])
    at(model, "B")
    model.open_row()  # B is open: step onto its folder x
    assert model.current.kind == "dir" and model.current.path == ("B", "x")
    model.toggle()
    at(model, "A")
    assert not model.move_marked() and "already a folder named" in model.message


def test_two_same_named_folders_cannot_arrive_together() -> None:
    model = arranging([entry("A/x/1.pdf"), entry("B/x/2.pdf"), entry("C/3.pdf")])
    for parent in ("A", "B"):
        at(model, parent)
        model.open_row()
        model.toggle()
    at(model, "C")
    assert not model.move_marked() and "already a folder named" in model.message


def test_a_marked_folder_carries_its_marked_files_once(entries: list[Entry]) -> None:
    model = arranging(entries)
    at(model, "Season 2").toggle()
    at(model, "01. Finale.mp4").toggle()
    at(model, "Season 1")
    assert model.move_marked()
    assert model.operations() == [{"op": "move_dir", "path": ["Season 2"], "to": ["Season 1"]}]
    assert model.layout[entries[3].msg.id] == (("Season 1", "Season 2"), "01. Finale.mp4")


def test_rename_folder_and_file(entries: list[Entry]) -> None:
    model = arranging(entries)
    at(model, "Season 1")
    assert model.rename_default() == "Season 1"
    assert model.rename("  Pilot: part/one?  ")
    assert model.current.name == "Pilot part one"
    assert model.layout[entries[2].msg.id][0] == ("Pilot part one", "material")

    at(model, "02. Setup.mp4")
    assert model.rename_default() == "02. Setup"  # the extension is not offered for editing
    assert model.rename("02. Environment")
    assert model.layout[entries[1].msg.id][1] == "02. Environment.mp4"
    assert model.current.name == "02. Environment.mp4"


def test_rename_refusals(entries: list[Entry]) -> None:
    model = arranging(entries)
    model.go_to(0)
    assert model.rename_default() is None and not model.rename("x")
    at(model, "Album.rar (2 parts)")
    assert model.rename_default() is None and "split archive" in model.message
    at(model, "Season 1")
    assert not model.rename("   ") and "cannot be empty" in model.message
    assert not model.rename("season 2") and "already a folder named" in model.message
    assert not model.rename("Season 1")  # unchanged
    assert not model.arranged


def test_renaming_only_the_case_of_a_folder_is_allowed(entries: list[Entry]) -> None:
    model = arranging(entries)
    at(model, "Season 1")
    assert model.rename("SEASON 1")
    assert model.current.name == "SEASON 1"


def test_new_group_refusals(entries: list[Entry]) -> None:
    model = arranging(entries)
    model.go_to(0)
    assert not model.new_folder("  ") and "needs a name" in model.message
    assert not model.new_folder("season 1") and "already a folder" in model.message


def test_files_moved_onto_a_same_name_get_a_number() -> None:
    items = [entry("A/notes.pdf"), entry("B/notes.pdf")]
    model = arranging(items)
    model.go_to(len(model.rows) - 1)  # B/notes.pdf
    model.toggle()
    at(model, "A")
    assert model.move_marked()
    assert model.layout[items[1].msg.id] == (("A",), "notes (2).pdf")


def test_undo_and_redo_of_arranging(entries: list[Entry]) -> None:
    model = arranging(entries)
    before = names(model)
    at(model, "Season 1").toggle()
    model.go_to(0)
    model.new_folder("Part A")
    at(model, "Part A")
    model.rename("Part One")
    renamed = names(model)
    assert model.undo() and "  Part A" in names(model)
    assert model.undo() and names(model) == before and not model.arranged
    assert model.redo() and model.redo() and names(model) == renamed


def test_choice_survives_arranging(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    at(model, "Season 2").toggle()
    model.mode = ARRANGE
    at(model, "Season 2")
    model.rename("Finale")
    model.mode = SELECT
    assert state(model, "Finale") == "all" and len(chosen(model)) == 3


def test_operations_replay_to_the_same_layout(entries: list[Entry]) -> None:
    model = arranging(entries)
    at(model, "Season 1").toggle()
    at(model, "readme.txt").toggle()
    model.go_to(0)
    model.new_folder("Part A")
    at(model, "Season 1")
    model.rename("Pilot")
    at(model, "02. Setup.mp4")
    model.rename("02. Env")
    replayed = resolve_clashes(apply_ops(placements(entries, OUT), model.operations()))
    assert replayed == model.layout


def test_stored_arrangement_is_continued_and_can_be_reset(entries: list[Entry]) -> None:
    base = placements(entries, OUT)
    stored = [{"op": "rename_dir", "path": ["Season 1"], "name": "Pilot"}]
    # the entries arrive already arranged, as App.build_index leaves them
    for e in entries:
        folder, name = apply_ops(base, stored)[e.msg.id]
        e.path = OUT.joinpath(*folder, name)
    model = arranging(entries, base=base, stored=stored)
    assert "  Pilot" in names(model) and not model.arranged
    at(model, "Season 2")
    model.rename("Finale")
    assert model.operations() == [*stored, {"op": "rename_dir", "path": ["Season 2"], "name": "Finale"}]
    assert model.reset_arrangement()
    assert "  Season 1" in names(model) and "  Season 2" in names(model)
    assert model.operations() == [] and model.arranged
    assert not model.reset_arrangement()
    assert model.undo() and "  Pilot" in names(model) and "  Finale" in names(model)


def test_result(entries: list[Entry]) -> None:
    model = at(TreeModel(entries, OUT), "readme.txt")
    model.toggle()
    result = model.result(True)
    assert isinstance(result, PickResult) and result.confirmed
    assert [e.path.name for e in result.chosen] == ["readme.txt"]
    assert result.chosen_ids == {entries[6].msg.id}
    assert result.ops == [] and not result.arranged


def test_clean_name() -> None:
    assert clean_name('  a<b>c:d"e/f\\g|h?i*j  ') == "a b c d e f g h i j"
    assert clean_name("name. ") == "name"
    assert clean_name(" \t ") == ""


# ─── drawing ──────────────────────────────────────────────────


def test_rendered_lines(entries: list[Entry]) -> None:
    model = at(TreeModel(entries, OUT, title="C"), "Season 2")
    model.toggle()
    at(model, "Season 1")
    model.close_row()
    lines = render_plain(model, width=70)
    assert all(len(line) <= 72 for line in lines)
    text = "\n".join(lines)
    assert "▾ [-] 📁 C" in lines[0] and "2/5 chosen" in lines[0]
    assert "»   ▸ [ ] 📁 Season 1" in text and "0/2 chosen" in text
    assert [line[0] for line in lines].count("»") == 1  # one pointer: the cursor line
    assert "▾ [x] 📁 Season 2" in text and "2/2 chosen · 2.2 KB" in text
    assert "[x] 📦 Album.rar (2 parts)" in text
    assert "[ ] readme.txt" in text
    assert "1 downloaded" in lines[0]  # what cannot be chosen any more is counted apart


def test_rendered_lines_show_downloaded_and_marks(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT, title="C")
    text = "\n".join(render_plain(model, width=70))
    intro = next(line for line in text.splitlines() if "01. Intro.mp4" in line)
    assert " ✔  01. Intro.mp4" in intro and intro.endswith("downloaded")
    slides = next(line for line in text.splitlines() if "slides.pdf" in line)
    assert "[ ] slides.pdf" in slides and slides.endswith("1.0 KB · partial")
    model.mode = ARRANGE
    at(model, "Season 2").toggle()
    text = "\n".join(render_plain(model, width=70))
    assert "(●) 📁 Season 2" in text and "( ) 📁 Season 1" in text
    assert "chosen" not in text  # arranging shows file counts instead


def test_long_names_are_cut_to_the_width() -> None:
    model = TreeModel([entry("Folder/" + "very long name " * 12 + ".pdf")], OUT)
    lines = render_plain(model, width=60)
    assert all(len(line) <= 62 for line in lines)
    assert "…" in lines[2]


# ─── the keys ─────────────────────────────────────────────────


async def drive(model: TreeModel, keys: str) -> PickResult:
    """Run the real picker, typing `keys`."""
    with create_pipe_input() as pipe:
        picker = TreePicker(model, crumbs=["Download", "C"], input=pipe, output=DummyOutput())
        pipe.send_text(keys)
        return await asyncio.wait_for(picker.run(), 10)


async def test_keys_choose_a_folder_and_confirm(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    result = await drive(model, DOWN + SPACE + ENTER)
    assert result.confirmed
    assert [e.path.name for e in result.chosen] == ["02. Setup.mp4", "slides.pdf"]


async def test_enter_with_nothing_chosen_stays(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    result = await drive(model, ENTER + "a" + ENTER)
    assert result.confirmed and len(result.chosen) == 6


async def test_escape_goes_back_and_keeps_the_choice(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    result = await drive(model, "a" + ESC)
    assert not result.confirmed and len(result.chosen_ids) == 6


async def test_keys_all_none_invert_undo_redo(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    result = await drive(model, "a" + "n" + "u" + "i" + "u" + "u" + "y" + ENTER)
    # all, none, undo (all), invert (none), undo (all), undo (nothing), redo (all)
    assert len(result.chosen) == 6


async def test_keys_fold_and_move(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    # close Season 1, go down to Season 2, choose it
    result = await drive(model, DOWN + LEFT + DOWN + SPACE + ENTER)
    assert [e.path.name for e in result.chosen] == [
        "01. Finale.mp4",
        "Album.part2.rar",
        "Album.part1.rar",
    ]


async def test_keys_search_then_choose_what_is_shown(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    result = await drive(model, "/" + "mp4" + ENTER + "a" + ESC + ENTER)
    # Esc clears the search first; Enter then confirms
    assert [e.path.name for e in result.chosen] == ["02. Setup.mp4", "01. Finale.mp4"]


async def test_escape_in_the_search_box_restores_the_previous_search(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    result = await drive(model, "/" + "zzz" + ESC + "a" + ENTER)
    assert len(result.chosen) == 6


async def test_keys_arrange_new_group_and_rename(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT, title="C")
    keys = (
        TAB  # arrange
        + DOWN
        + SPACE  # mark Season 1
        + "\x1b[H"  # Home: the channel folder
        + "g"
        + "Part A"
        + ENTER  # new group with the marked folder
        + "r"
        + "\x01\x0b"
        + "Part One"
        + ENTER  # rename it (Ctrl+A, Ctrl+K clear the text)
        + TAB  # back to choosing
        + SPACE
        + ENTER  # choose the group
    )
    result = await drive(model, keys)
    assert result.confirmed and result.arranged
    assert result.ops == [
        {"op": "move_dir", "path": ["Season 1"], "to": ["Part A"]},
        {"op": "rename_dir", "path": ["Part A"], "name": "Part One"},
    ]
    assert [e.path.name for e in result.chosen] == ["02. Setup.mp4", "slides.pdf"]


async def test_arrange_only_picker(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT, can_choose=False)
    assert model.mode == ARRANGE
    result = await drive(model, DOWN + "r" + "\x01\x0b" + "Pilot" + ENTER + ENTER)
    assert result.confirmed and result.chosen == []
    assert result.ops == [{"op": "rename_dir", "path": ["Season 1"], "name": "Pilot"}]


async def test_help_closes_with_any_key(entries: list[Entry]) -> None:
    model = TreeModel(entries, OUT)
    result = await drive(model, "?" + "a" + "a" + ENTER)  # the first "a" only closes the help
    assert len(result.chosen) == 6


async def test_help_shows_the_keys_of_the_current_mode(entries: list[Entry]) -> None:
    with create_pipe_input() as pipe:
        model = TreeModel(entries, OUT)
        picker = TreePicker(model, input=pipe, output=DummyOutput())
        text = "".join(part for _style, part in picker._help_text())
        assert "Choosing what to download" in text and "new group" not in text
        assert "Tab switches to arranging folders" in text
        model.mode = ARRANGE
        text = "".join(part for _style, part in picker._help_text())
        assert "Arranging folders" in text and "new group" in text


async def test_key_hints_wrap_in_whole_hints(entries: list[Entry]) -> None:
    from prompt_toolkit.data_structures import Size

    class Narrow(DummyOutput):
        def get_size(self) -> Size:
            return Size(rows=24, columns=60)

    with create_pipe_input() as pipe:
        picker = TreePicker(TreeModel(entries, OUT), input=pipe, output=Narrow())
        lines = "".join(part for _style, part in picker._footer_text()).split("\n")
        assert len(lines) == picker._footer_lines() == 3  # they do not fit one line here
        assert all(len(line) <= 60 for line in lines)
        assert "Enter download" in " ".join(lines) and "? help" in " ".join(lines)


def test_cursor_line_is_a_pointer_and_one_bar(entries: list[Entry]) -> None:
    """Where the cursor is must not depend on a shade of colour: the line starts with the
    pointer and is drawn whole in the cursor style."""
    model = TreeModel(entries, OUT, title="C")
    here = render_row(model, model.rows[0], 60, cursor=True)
    assert [style for style, _text in here] == ["class:cursor"]
    assert here[0][1].startswith(POINTER + " ") and len(here[0][1]) >= 59
    other = render_row(model, model.rows[1], 60, cursor=False)
    assert other[0][1].startswith("  ") and all("cursor" not in style for style, _text in other)
    assert "".join(text for _style, text in other).startswith("  ")
    # Same text either way, apart from the pointer: the bar does not shift the line.
    plain = "".join(text for _style, text in render_row(model, model.rows[0], 60, cursor=False))
    assert here[0][1][1:] == plain[1:]
    assert "reverse" in STYLE["cursor"]  # the terminal's own colours swapped: any scheme


class _Terminal:
    """A stand-in for the terminal's output stream that keeps what was written."""

    encoding = "utf-8"

    def __init__(self) -> None:
        self.written: list[str] = []

    def write(self, data: str) -> int:
        self.written.append(data)
        return len(data)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        raise OSError("not a real stream")


@pytest.mark.parametrize("depth", ["DEPTH_1_BIT", "DEPTH_4_BIT", "DEPTH_24_BIT"])
async def test_the_terminal_gets_a_reversed_cursor_line(entries: list[Entry], depth: str) -> None:
    """What is really sent to the terminal: the cursor line is in reverse video (SGR 7) with
    the pointer, whatever the number of colours, and it follows the cursor."""
    import re

    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output import ColorDepth
    from prompt_toolkit.output.vt100 import Vt100_Output

    stream = _Terminal()
    output = Vt100_Output(
        stream,  # type: ignore[arg-type]
        lambda: Size(rows=20, columns=70),
        term="xterm",
        default_color_depth=getattr(ColorDepth, depth),
        enable_cpr=False,
    )

    def pointed() -> list[str]:
        """The pieces sent in reverse video that start with the pointer."""
        runs = re.findall(r"\x1b\[0;[0-9;]*?7m([^\x1b]*)", "".join(stream.written))
        return [run for run in runs if run.startswith(POINTER)]

    async def until(seen: str) -> None:
        for _ in range(500):
            if any(seen in run for run in pointed()):
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"the cursor line never showed {seen!r}: {pointed()}")

    with create_pipe_input() as pipe:
        picker = TreePicker(TreeModel(entries, OUT, title="C"), input=pipe, output=output)

        async def typing() -> None:
            await until("📁 C ")  # first drawn on the channel line
            pipe.send_text(DOWN)
            await until("Season 1")  # and it follows the cursor
            pipe.send_text(ESC)

        await asyncio.wait_for(asyncio.gather(picker.run(), typing()), 20)
    sent = "".join(stream.written)
    assert all(not run.startswith(POINTER) for run in re.findall(r"\x1b\[0m([^\x1b]*)", sent))


async def test_status_line_says_where_the_cursor_is(entries: list[Entry]) -> None:
    with create_pipe_input() as pipe:
        model = TreeModel(entries, OUT, title="C")
        picker = TreePicker(model, input=pipe, output=DummyOutput())
        text = "".join(part for _style, part in picker._message_text())
        assert text == f" line 1 of {len(model.rows)}"  # the channel itself: nothing above
        at(model, "02. Setup.mp4")
        text = "".join(part for _style, part in picker._message_text())
        assert text.startswith(f" line {model.cursor + 1} of {len(model.rows)}")
        assert text.endswith("in Season 1")
