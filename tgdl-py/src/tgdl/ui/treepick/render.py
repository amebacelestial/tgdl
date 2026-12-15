"""Drawing the tree picker: one line of the tree, the help texts and the style."""

from __future__ import annotations

from tgdl.models import EntryStatus
from tgdl.safetext import one_line
from tgdl.ui import fmt_size, plural
from tgdl.ui.treepick.model import ARRANGE, SELECT, Row, TreeModel

#: What is said beside a file that is neither waiting nor downloaded.
_STATUS_NOTE = {
    EntryStatus.PARTIAL: ("partial", "class:partial"),
    EntryStatus.FAILED: ("failed", "class:failed"),
}
_BOX = {"all": ("[x]", "class:box.all"), "some": ("[-]", "class:box.some"), "none": ("[ ]", "class:box.none")}
POINTER = "»"  # the same pointer the menus use
#: The cells a line keeps for its marks and its name: the indentation stops growing there,
#: so a file many folders down is still on the screen.
_ROW_ROOM = 24
#: A name that does not fit in fewer cells than this takes the room of the figures beside it.
_NAME_MIN = 12

HELP_SELECT = (
    "Choosing what to download",
    [
        ("↑ ↓  PgUp PgDn  Home End", "move"),
        ("→ ←", "open / close a folder (← on a file: go to its folder)"),
        ("Space", "choose or drop the file — on a folder: everything below it"),
        ("a   n   i", "choose all · none · invert (with a search: only what is shown)"),
        ("/", "search by name (Esc clears the search)"),
        ("e   c", "open all folders · close all folders"),
        ("u   y", "undo · redo"),
        ("Tab", "switch to arranging folders"),
        ("Enter", "download what is chosen"),
        ("Esc", "go back (what you chose is kept)"),
    ],
)
HELP_ARRANGE = (
    "Arranging folders",
    [
        ("Space", "mark a file or a folder"),
        ("g", "new group (folder) where the cursor is; marked lines go into it"),
        ("m", "move the marked lines into the folder under the cursor"),
        ("r", "rename the file or folder under the cursor"),
        ("R", "back to the folders the strategy made"),
        ("u   y", "undo · redo"),
        ("/   e   c   → ←", "search · open all · close all · open / close"),
        ("Tab   Enter", "done arranging (changes are kept as you make them)"),
        ("Esc", "go back"),
    ],
)


def _width(text: str) -> int:
    from prompt_toolkit.utils import get_cwidth

    return get_cwidth(text)


def _fit(text: str, width: int) -> str:
    """`text` cut to `width` terminal cells, with an ellipsis when it does not fit."""
    if width <= 0:
        return ""
    if _width(text) <= width:
        return text
    out, used = [], 0
    for ch in text:
        w = _width(ch)
        if used + w > width - 1:
            break
        out.append(ch)
        used += w
    return "".join(out) + "…"


def _clip(parts: list[tuple[str, str]], width: int) -> list[tuple[str, str]]:
    """`parts` cut at `width` cells: a terminal narrower than the marks of a line."""
    out: list[tuple[str, str]] = []
    used = 0
    for style, text in parts:
        kept = ""
        for ch in text:
            if used + _width(ch) > width:
                break
            kept += ch
            used += _width(ch)
        out.append((style, kept))
        if kept != text:
            break
    out.append(("", " " * (width - used)))
    return out


def render_row(model: TreeModel, row: Row, width: int, *, cursor: bool) -> list[tuple[str, str]]:
    """One line as prompt_toolkit fragments, exactly `width` cells wide.

    The line under the cursor starts with the pointer and is one bar in a single style: where
    you are has to be obvious with any terminal colors, so it does not rely on a shade.
    """
    indent = " " * min(2 * row.depth, max(0, width - _ROW_ROOM))
    if row.kind == "file":
        twisty = "  "
    elif row.kind == "root":
        twisty = "▾ "
    else:
        twisty = "▾ " if row.open else "▸ "

    if model.mode == ARRANGE:
        box, box_style = ("(●)", "class:mark") if row.marked else ("( )", "class:box.none")
    elif row.state == "done":
        box, box_style = " ✔ ", "class:done"
    elif not model.can_choose:
        box, box_style = "   ", ""
    else:
        box, box_style = _BOX[row.state]

    right_style = "class:info"
    if row.item is None:
        icon = "📁 "
        name_style = "class:dir"
        done = row.files - row.pending
        if row.files == 0:
            right = "empty"
        elif row.pending == 0:
            right = f"{plural(row.files, 'file')} · downloaded"
        elif model.can_choose and model.mode == SELECT:
            right = f"{row.chosen}/{row.pending} chosen"
            if row.size:
                right += f" · {fmt_size(row.size)}"
            if done:
                right += f" · {done} downloaded"
        else:
            right = plural(row.files, "file")
    else:
        icon = "📦 " if row.item.archive_key else ""
        name_style = "class:file.done" if row.state == "done" else "class:file"
        if row.state == "done":
            right = "downloaded"
        else:
            right = fmt_size(row.size) if row.size else ""
            note, style = _STATUS_NOTE.get(row.item.status, ("", ""))
            if note:
                right = f"{right} · {note}" if right else note
                right_style = style

    left = f"{POINTER if cursor else ' '} {indent}{twisty}"
    used = _width(left) + _width(box) + 1 + _width(icon)
    name = one_line(row.name)
    room = width - used - _width(right) - 3
    if room < _NAME_MIN and _width(name) > room:
        right = ""  # no room for both: the name says more than the figures beside it
        room = max(1, width - used - 2)
    name = _fit(name, room)
    pad = max(1, width - used - _width(name) - _width(right) - 1)
    parts = [
        ("", left),
        (box_style, box),
        ("", " "),
        ("", icon),
        (name_style, name),
        ("", " " * pad),
        (right_style, right),
        ("", " "),
    ]
    if used + _width(name) + pad + _width(right) + 1 > width:
        parts = _clip(parts, width)
    if cursor:
        return [("class:cursor", "".join(text for _style, text in parts))]
    return parts


def render_plain(model: TreeModel, width: int = 100, height: int | None = None) -> list[str]:
    """The tree as plain text lines (tests, and a look at the picker without a terminal)."""
    rows = model.rows if height is None else model.rows[:height]
    lines = []
    for n, row in enumerate(rows):
        parts = render_row(model, row, width, cursor=n == model.cursor)
        lines.append("".join(text for _style, text in parts).rstrip())
    return lines


STYLE = {
    "title": "bold #5fafff",
    "crumb": "#808080",
    "mode.select": "bold #5fd7af",
    "mode.arrange": "bold #ffaf5f",
    "status": "",
    "rule": "#444444",
    "cursor": "reverse",  # the terminal's own colors swapped: visible on any scheme
    "dir": "bold",
    "file": "",
    "file.done": "#6c6c6c",
    "info": "#808080",
    "done": "#5f875f",
    "pending": "#5fafff",
    "partial": "#d7af5f",
    "failed": "#d75f5f",
    "box.all": "bold #5fd7af",
    "box.some": "bold #d7af5f",
    "box.none": "#808080",
    "mark": "bold #ffaf5f",
    "key": "bold #5fafff",
    "hint": "#808080",
    "message": "#d7af5f",
    "prompt": "bold",
}
