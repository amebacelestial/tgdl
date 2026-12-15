"""The full-screen tree picker: prompt_toolkit layout and keys over a `TreeModel`."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from tgdl.models import Entry
from tgdl.safetext import one_line
from tgdl.store.arrangement import Op, Placement
from tgdl.ui import fmt_size, plural
from tgdl.ui.treepick.model import ARRANGE, SELECT, PickResult, TreeModel
from tgdl.ui.treepick.render import HELP_ARRANGE, HELP_SELECT, STYLE, _fit, _width, render_row

#: The lines the tree has before anything else is shown around it, and the lines it has
#: before the screen spends any on more key hints and on the rules.
_TREE_MIN = 3
_TREE_ROOMY = 6


class _Chrome(NamedTuple):
    """The lines shown around the tree."""

    status: bool  # the status line
    mode: bool  # what the picker is doing and how much is chosen
    crumbs: bool  # where in the program the picker is
    hints: int  # lines of key hints
    rules: bool  # the two rules around the tree


def _chrome(rows: int, hints: int) -> _Chrome:
    """What a terminal `rows` high shows besides the tree, most needed first (`hints` lines
    of key hints are wanted). A terminal of 14 lines or more shows everything; a smaller one
    gives its lines to the tree, down to the tree alone."""
    spare = rows - _TREE_MIN
    first = min(hints, 1) if spare >= 4 else 0
    roomy = rows - _TREE_ROOMY - 3 - first
    more = max(0, min(hints - first, roomy)) if first else 0
    return _Chrome(spare >= 1, spare >= 2, spare >= 3, first + more, roomy - more >= 2)


class TreePicker:
    """The full-screen picker. `run()` returns a `PickResult` (None when the terminal cannot
    run it)."""

    def __init__(
        self,
        model: TreeModel,
        *,
        crumbs: Sequence[str] = (),
        input: Any = None,
        output: Any = None,
    ) -> None:
        self.model = model
        self.crumbs = list(crumbs)
        self.top = 0
        self.help = False
        self._asking: str | None = None  # "search" | "new" | "rename" | None
        self._search_before = ""
        self._build(input, output)

    # ─── layout ───────────────────────────────────────────────

    def _build(self, input: Any, output: Any) -> None:
        from prompt_toolkit.application import Application
        from prompt_toolkit.buffer import Buffer
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.layout import ConditionalContainer, Dimension, HSplit, Layout, VSplit, Window
        from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
        from prompt_toolkit.styles import Style

        asking = Condition(lambda: self._asking is not None)
        # A small terminal gives its lines to the tree: see `_chrome`.
        header = Condition(lambda: self._shown().mode)
        rules = Condition(lambda: self._shown().rules)
        status = Condition(lambda: self._shown().status)
        hints = Condition(lambda: self._shown().hints > 0)
        self._buffer = Buffer(multiline=False, on_text_changed=self._typed)
        self._tree_window = Window(FormattedTextControl(self._tree_text, focusable=True, show_cursor=False))
        self._input_window = Window(BufferControl(self._buffer), height=1)
        body = HSplit(
            [
                ConditionalContainer(
                    Window(
                        FormattedTextControl(self._header_text),
                        height=lambda: Dimension.exact(2 if self._shown().crumbs else 1),
                    ),
                    filter=header,
                ),
                ConditionalContainer(Window(char="─", height=1, style="class:rule"), filter=rules),
                self._tree_window,
                ConditionalContainer(Window(char="─", height=1, style="class:rule"), filter=rules),
                ConditionalContainer(
                    VSplit(
                        [
                            Window(FormattedTextControl(self._ask_label), dont_extend_width=True),
                            self._input_window,
                        ]
                    ),
                    filter=asking,
                ),
                ConditionalContainer(
                    Window(FormattedTextControl(self._message_text), height=1), filter=~asking & status
                ),
                ConditionalContainer(
                    Window(
                        FormattedTextControl(self._footer_text),
                        height=lambda: Dimension.exact(self._footer_lines()),
                    ),
                    filter=hints,
                ),
            ]
        )
        self.app: Any = Application(
            layout=Layout(body, focused_element=self._tree_window),
            key_bindings=self._bindings(asking),
            style=Style.from_dict(STYLE),
            full_screen=True,
            mouse_support=False,
            input=input,
            output=output,
        )
        self.app.ttimeoutlen = 0.05
        self.app.timeoutlen = 0.3

    def _rows_visible(self) -> int:
        info = self._tree_window.render_info
        if info is not None:
            return max(1, info.window_height)
        try:
            return max(1, self.app.output.get_size().rows - 6)
        except Exception:
            return 20

    def _columns(self) -> int:
        try:
            return max(1, self.app.output.get_size().columns)
        except Exception:
            return 100

    def _shown(self) -> _Chrome:
        """The lines around the tree that this terminal has room for."""
        try:
            rows = self.app.output.get_size().rows
        except Exception:
            rows = 24
        return _chrome(rows, len(self._footer_layout()))

    # ─── text ─────────────────────────────────────────────────

    def _header_text(self) -> Any:
        model = self.model
        parts: list[tuple[str, str]] = []
        if self._shown().crumbs:
            parts.append(("class:title", " tgdl"))
            for crumb in self.crumbs:
                parts += [("class:crumb", "  ›  "), ("", one_line(crumb))]
            parts.append(("", "\n"))
        if model.mode == SELECT:
            chosen, pending, size = model.summary()
            parts.append(("class:mode.select", " CHOOSE "))
            text = f" {chosen} of {plural(pending, 'file')} chosen"
            if size:
                text += f" · {fmt_size(size)}"
            if not pending:
                text = " everything here is already downloaded"
            parts.append(("class:status", text))
        else:
            parts.append(("class:mode.arrange", " ARRANGE "))
            marked = len(model.marked)
            hint = " mark lines with Space, then g (new group) or m (move here)"
            text = f" {plural(marked, 'line')} marked" if marked else hint
            parts.append(("class:status", text))
            if model.arranged:
                parts.append(("class:hint", " · changed"))
        if model.filter:
            parts.append(("class:message", f"   search: “{model.filter}” (Esc clears)"))
        return parts

    def _tree_text(self) -> Any:
        if self.help:
            return self._help_text()
        model = self.model
        height, width = self._rows_visible(), self._columns()
        margin = min(2, max(0, (height - 1) // 2))
        if model.cursor < self.top + margin:
            self.top = max(0, model.cursor - margin)
        elif model.cursor > self.top + height - 1 - margin:
            self.top = model.cursor - height + 1 + margin
        self.top = max(0, min(self.top, max(0, len(model.rows) - height)))
        out: list[tuple[str, str]] = []
        for n in range(self.top, min(len(model.rows), self.top + height)):
            if out:
                out.append(("", "\n"))
            out += render_row(model, model.rows[n], width, cursor=n == model.cursor)
        if len(model.rows) == 1 and model.filter:
            out.append(("class:hint", "\n\n   Nothing matches the search."))
        return out

    def _help_text(self) -> Any:
        """The keys of the mode the user is in (both lists do not fit a small terminal)."""
        import textwrap

        choosing = self.model.mode == SELECT
        title, keys = HELP_SELECT if choosing else HELP_ARRANGE
        height, width = self._rows_visible(), self._columns()
        column = max(len(key) for key, _what in keys) + 2
        room = max(20, width - column - 3)
        roomy = height >= len(keys) + 6  # blank lines only where they fit
        out: list[tuple[str, str]] = [("class:title", f"\n  {title}\n\n" if roomy else f"  {title}\n")]
        for key, what in keys:
            first, *rest = textwrap.wrap(what, room) or [""]
            out += [("class:key", f"  {key:<{column}}"), ("", f"{first}\n")]
            out += [("", f"  {'':<{column}}{line}\n") for line in rest]
        if roomy:
            out.append(("", "\n"))
        closing = "Press any key to close this help."
        if self.model.can_choose:
            other = "arranging folders" if choosing else "choosing files"
            closing = f"Tab switches to {other} (? there shows its keys). Any key closes this help."
        out += [("class:hint", f"  {line}\n") for line in textwrap.wrap(closing, max(20, width - 3))]
        return out

    def _ask_label(self) -> Any:
        labels = {"search": " Search: ", "new": " New group name: ", "rename": " New name: "}
        return [("class:prompt", labels.get(self._asking or "", " "))]

    def _message_text(self) -> Any:
        model = self.model
        if model.message:
            return [("class:message", f" {one_line(model.message)}")]
        total = len(model.rows)
        text = f" line {model.cursor + 1} of {total}"
        if model.rows:
            # Where the cursor is, for when its folders are scrolled out of sight.
            row = model.rows[model.cursor]
            above = row.path if row.kind == "file" else row.path[:-1]
            if above:
                text += "  ·  in " + " › ".join(above)
        return [("class:hint", _fit(one_line(text), max(20, self._columns() - 1)))]

    def _footer_keys(self) -> list[tuple[str, str]]:
        if self._asking:
            return [("Enter", "ok"), ("Esc", "cancel")]
        if self.model.mode == SELECT:
            return [
                ("Space", "choose"),
                ("←→", "fold"),
                ("a/n/i", "all/none/invert"),
                ("/", "search"),
                ("u/y", "undo/redo"),
                ("Tab", "arrange"),
                ("Enter", "download"),
                ("Esc", "back"),
                ("?", "help"),
            ]
        return [
            ("Space", "mark"),
            ("g", "new group"),
            ("m", "move here"),
            ("r", "rename"),
            ("R", "reset"),
            ("u/y", "undo/redo"),
            ("Tab", "choose files" if self.model.can_choose else "done"),
            ("Esc", "back"),
            ("?", "help"),
        ]

    def _footer_layout(self, limit: int = 3) -> list[list[tuple[str, str]]]:
        """The key hints packed in lines that fit the width: whole hints, never cut ones.
        When `limit` lines do not hold them all, the key that lists them all comes first."""
        keys = self._footer_keys()
        lines = self._packed(keys)
        if len(lines) > limit and keys[-1][0] == "?":
            lines = self._packed([keys[-1], *keys[:-1]])
        return lines[:limit]

    def _packed(self, keys: Sequence[tuple[str, str]]) -> list[list[tuple[str, str]]]:
        room = self._columns() - 2
        lines: list[list[tuple[str, str]]] = []
        line: list[tuple[str, str]] = []
        used = 0
        for key, what in keys:
            cells = _width(key) + 1 + _width(what) + 3
            if line and used + cells > room:
                lines.append(line)
                line, used = [], 0
            line.append((key, what))
            used += cells
        if line:
            lines.append(line)
        return lines

    def _footer_lines(self) -> int:
        return max(1, self._shown().hints)

    def _footer_text(self) -> Any:
        out: list[tuple[str, str]] = []
        for n, line in enumerate(self._footer_layout(self._footer_lines())):
            out.append(("", "\n " if n else " "))
            for key, what in line:
                out += [("class:key", key), ("class:hint", f" {what}   ")]
        return out

    # ─── keys ─────────────────────────────────────────────────

    def _ask(self, what: str, text: str = "") -> None:
        from prompt_toolkit.document import Document

        self._asking = what
        self._search_before = self.model.filter
        self._buffer.set_document(Document(text, len(text)), bypass_readonly=True)
        self.app.layout.focus(self._input_window)

    def _stop_asking(self) -> None:
        self._asking = None
        self.app.layout.focus(self._tree_window)

    def _typed(self, _buffer: Any) -> None:
        if self._asking == "search":
            self.model.set_filter(self._buffer.text)
            self.top = 0

    def _answer(self) -> None:
        what, text = self._asking, self._buffer.text
        self._stop_asking()
        if what == "new":
            self.model.new_folder(text)
        elif what == "rename":
            self.model.rename(text)

    def _bindings(self, asking: Any) -> Any:
        from prompt_toolkit.filters import Condition
        from prompt_toolkit.key_binding import KeyBindings

        kb = KeyBindings()
        model = self.model
        tree = ~asking
        helping = Condition(lambda: self.help)
        browsing = tree & ~helping
        arranging = browsing & Condition(lambda: model.mode == ARRANGE)
        choosing = browsing & Condition(lambda: model.mode == SELECT)

        def on(*keys: str, when: Any = browsing) -> Any:
            def register(fn: Any) -> Any:
                def handler(event: Any) -> None:
                    model.message = ""
                    fn(event)

                for key in keys:
                    kb.add(key, filter=when)(handler)
                return fn

            return register

        @kb.add("<any>", filter=tree & helping)
        def _close_help(event: Any) -> None:
            self.help = False

        on("up", "k")(lambda e: model.move(-1))
        on("down", "j")(lambda e: model.move(1))
        on("pageup")(lambda e: model.move(-self._rows_visible()))
        on("pagedown")(lambda e: model.move(self._rows_visible()))
        on("home")(lambda e: model.go_to(0))
        on("end")(lambda e: model.go_to(len(model.rows) - 1))
        on("right", "l")(lambda e: model.open_row())
        on("left", "h")(lambda e: model.close_row())
        on("space")(lambda e: model.toggle())
        on("e")(lambda e: model.expand_all())
        on("c")(lambda e: model.collapse_all())
        on("u", "c-z")(lambda e: model.undo())
        on("y", "c-r")(lambda e: model.redo())
        on("/", "c-f")(lambda e: self._ask("search", model.filter))
        on("a", when=choosing)(lambda e: model.choose_all())
        on("n", when=choosing)(lambda e: model.choose_none())
        on("i", when=choosing)(lambda e: model.invert())
        on("g", when=arranging)(lambda e: self._ask("new"))
        on("m", when=arranging)(lambda e: model.move_marked())
        on("R", when=arranging)(lambda e: model.reset_arrangement())

        @on("r", "f2", when=arranging)
        def _rename(event: Any) -> None:
            default = model.rename_default()
            if default is not None:
                self._ask("rename", default)

        @on("?", "f1")
        def _help(event: Any) -> None:
            self.help = True

        @on("tab")
        def _mode(event: Any) -> None:
            if model.mode == SELECT:
                model.mode = ARRANGE
            elif model.can_choose:
                model.mode = SELECT
                model.marked.clear()
            else:
                event.app.exit(result=model.result(True))
                return
            model._refresh()

        @on("enter")
        def _enter(event: Any) -> None:
            if model.mode == ARRANGE:
                if model.can_choose:
                    model.mode = SELECT
                    model.marked.clear()
                    model._refresh()
                else:
                    event.app.exit(result=model.result(True))
                return
            if not model.chosen:
                model.message = "Nothing is chosen yet — press Space on a file or a folder."
                return
            event.app.exit(result=model.result(True))

        @on("escape")
        def _escape(event: Any) -> None:
            if model.filter:
                model.set_filter("")
                return
            event.app.exit(result=model.result(False))

        @kb.add("c-c")
        def _interrupt(event: Any) -> None:
            event.app.exit(result=model.result(False))

        @kb.add("enter", filter=asking)
        def _ok(event: Any) -> None:
            if self._asking == "search":
                self._stop_asking()
            else:
                self._answer()

        @kb.add("escape", filter=asking, eager=True)
        def _cancel(event: Any) -> None:
            if self._asking == "search":
                self.model.set_filter(self._search_before)
            self._stop_asking()

        return kb

    async def run(self) -> PickResult:
        result = await self.app.run_async()
        return result if isinstance(result, PickResult) else self.model.result(False)


async def pick_files(
    entries: Sequence[Entry],
    out_dir: Path,
    *,
    title: str = "",
    crumbs: Sequence[str] = (),
    chosen: Iterable[int] | None = None,
    base: Mapping[int, Placement] | None = None,
    stored: Sequence[Op] = (),
    can_choose: bool = True,
    arrange: bool = False,
) -> PickResult:
    """Open the picker on `entries` and return what the user chose and rearranged.

    `chosen` are the message ids to start with (None: nothing chosen). `base` and `stored`
    are the strategy's layout and the stored arrangement, so that new operations are
    replayed exactly as the next run will; without them the current paths are the base.
    """
    from tgdl.ui.prompts import run_fullscreen

    model = TreeModel(
        entries, out_dir, title=title, chosen=chosen, base=base, stored=stored, can_choose=can_choose
    )
    if arrange or not can_choose:
        model.mode = ARRANGE

    async def run() -> PickResult:
        # Built here: making the screen is where a missing terminal shows up.
        return await TreePicker(model, crumbs=crumbs).run()

    return await run_fullscreen(run)
