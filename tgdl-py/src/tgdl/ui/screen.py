"""Pages of the interactive session.

Each step of the session is a page: the terminal is cleared (its scroll-back too), a header
says where the user is, and what the previous step has to report (a result, a warning, an
error) is shown right below. Nothing of the previous page stays on the screen, and what a
step printed is never lost: it comes back as a note at the top of the next page.

Without a terminal (tests, redirected output) there are no pages: everything is printed in
sequence and notes are printed at once.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from rich.text import Text

from tgdl.safetext import one_line

if TYPE_CHECKING:
    from rich.console import Console, RenderableType

#: Erase the visible screen, then the scroll-back, then go to the top-left corner.
CLEAR = "\x1b[2J\x1b[3J\x1b[H"
SEPARATOR = "  ›  "
APP_NAME = "tgdl"


def _is_a_tty(stream: object) -> bool:
    try:
        return bool(stream.isatty())  # type: ignore[attr-defined]
    except (AttributeError, ValueError):
        return False


class Screen:
    """Where pages are drawn. `enabled` may be a callable, read every time it matters."""

    def __init__(self, console: Console, *, enabled: bool | Callable[[], bool] = True) -> None:
        self.console = console
        self._enabled = enabled
        self.trail: tuple[str, ...] = ()
        self._notes: list[RenderableType] = []
        self._announced: tuple[str, ...] | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._enabled() if callable(self._enabled) else self._enabled)

    # ─── pages ────────────────────────────────────────────────

    def clear(self) -> None:
        console = self.console
        stream = console.file
        if console.legacy_windows:
            # The old Windows console knows no escape codes; its own command clears it,
            # scroll-back included.
            stream.flush()
            if _is_a_tty(stream):
                os.system("cls")
            return
        stream.write(CLEAR)
        stream.flush()

    def header(self, trail: tuple[str, ...]) -> Text:
        text = Text(f" {APP_NAME}", style="bold cyan")
        for n, crumb in enumerate(trail):
            text.append(SEPARATOR, style="grey50")
            text.append(one_line(crumb), style="bold" if n == len(trail) - 1 else "")
        return text

    def page(self, *trail: str, body: RenderableType | None = None) -> None:
        """Start a new page: header with `trail`, `body`, then the notes waiting to be shown."""
        self.trail = tuple(t for t in trail if t)
        console = self.console
        if not self.enabled:
            # No pages here: announce a new place once, then let the output flow.
            if self.trail and self.trail != self._announced:
                console.rule(Text(SEPARATOR.strip().join(f" {t} " for t in self.trail).strip(), style="bold"))
            self._announced = self.trail
            if body is not None:
                console.print(body)
            return
        self.clear()
        console.print(self.header(self.trail), no_wrap=True, overflow="ellipsis")
        console.rule(style="grey35")
        notes, self._notes = self._notes, []
        if body is not None:
            console.print(body)
            console.print()
        for note in notes:
            console.print(note)
        if notes:
            console.print()

    # ─── notes ────────────────────────────────────────────────

    def note(self, *renderables: RenderableType) -> None:
        """Something to tell the user: shown on the next page (at once without pages).
        Strings may use rich markup."""
        if not self.enabled:
            for renderable in renderables:
                self.console.print(renderable)
            return
        self._notes.extend(renderables)

    @property
    def pending_notes(self) -> int:
        return len(self._notes)

    def flush(self) -> None:
        """Print the waiting notes now (before leaving the pages for good)."""
        notes, self._notes = self._notes, []
        for note in notes:
            self.console.print(note)

    @contextlib.contextmanager
    def capture(self) -> Iterator[None]:
        """Whatever is printed inside becomes a note instead of being wiped by the next page."""
        if not self.enabled:
            yield
            return
        with self.console.capture() as captured:
            yield
        text = captured.get().rstrip()
        if text:
            self._notes.append(Text.from_ansi(text))


__all__ = ["APP_NAME", "CLEAR", "Screen"]
