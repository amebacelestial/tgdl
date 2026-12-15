"""The tree picker: one full-screen tree to choose what to download and to arrange folders.

`TreeModel` (in `model`) holds everything and knows nothing about the terminal (it is what
the tests drive); `TreePicker` (in `picker`) draws it with prompt_toolkit and maps keys to
model calls, with the lines, help texts and style drawn by `render`.

Choosing: a folder's box shows whether all, some or none of the files below it are chosen,
and toggling a folder chooses or drops everything below it. Files already downloaded are
shown but cannot be chosen.

Arranging: folders can be created, renamed and moved, files moved and renamed. Every change
is one operation of `tgdl.store.arrangement`; the model replays the stored operations plus
the new ones on top of the strategy's layout, exactly like the next run will.

Every change of either kind can be undone and redone.
"""

from __future__ import annotations

from tgdl.ui.treepick.model import (
    ARRANGE,
    OPEN_ROWS,
    SELECT,
    UNDO_LIMIT,
    Item,
    PickResult,
    Row,
    TreeModel,
    clean_name,
)
from tgdl.ui.treepick.picker import TreePicker, pick_files
from tgdl.ui.treepick.render import HELP_ARRANGE, HELP_SELECT, POINTER, STYLE, render_plain, render_row

__all__ = [
    "ARRANGE",
    "HELP_ARRANGE",
    "HELP_SELECT",
    "OPEN_ROWS",
    "POINTER",
    "SELECT",
    "STYLE",
    "UNDO_LIMIT",
    "Item",
    "PickResult",
    "Row",
    "TreeModel",
    "TreePicker",
    "clean_name",
    "pick_files",
    "render_plain",
    "render_row",
]
