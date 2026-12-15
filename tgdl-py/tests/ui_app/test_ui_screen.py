"""Pages and notes: what the terminal shows, and the plain output without one."""

from __future__ import annotations

import io

from rich.console import Console
from rich.table import Table
from ui_fakes import make_console

from tgdl.ui.screen import CLEAR, Screen


def terminal() -> Console:
    return Console(file=io.StringIO(), width=80, force_terminal=True, color_system=None, legacy_windows=False)


def shown(console: Console) -> str:
    return console.file.getvalue()  # type: ignore[attr-defined]


def test_page_clears_and_shows_where_the_user_is() -> None:
    console = terminal()
    screen = Screen(console)
    console.print("old page")
    screen.page("Download", "My podcast", body="summary")
    before, after = shown(console).split(CLEAR)
    assert "old page" in before
    lines = after.splitlines()
    assert " ".join(lines[0].split()) == "tgdl › Download › My podcast"
    assert set(lines[1]) == {"─"}  # a rule below the header
    assert lines[2] == "summary"
    assert screen.trail == ("Download", "My podcast")


def test_notes_wait_for_the_next_page_and_show_once() -> None:
    console = terminal()
    screen = Screen(console)
    screen.page("One")
    screen.note("[green]done[/green]", "second note")
    assert "done" not in shown(console) and screen.pending_notes == 2
    screen.page("Two", body="body")
    page = shown(console).split(CLEAR)[-1]
    assert page.index("body") < page.index("done") < page.index("second note")
    screen.page("Three")
    assert "done" not in shown(console).split(CLEAR)[-1] and screen.pending_notes == 0


def test_notes_take_any_renderable() -> None:
    console = terminal()
    screen = Screen(console)
    table = Table("Column")
    table.add_row("cell")
    screen.note(table)
    screen.page()
    assert "Column" in shown(console) and "cell" in shown(console)


def test_capture_turns_output_into_a_note() -> None:
    console = terminal()
    screen = Screen(console)
    with screen.capture():
        console.print("[red]Error:[/red] it broke")
    assert "it broke" not in shown(console)  # nothing reached the page being replaced
    screen.page()
    assert "Error: it broke" in shown(console).split(CLEAR)[-1]
    with screen.capture():
        pass
    assert screen.pending_notes == 0  # nothing printed, nothing to tell


def test_flush_prints_waiting_notes_without_a_page() -> None:
    console = terminal()
    screen = Screen(console)
    screen.note("last words")
    screen.flush()
    assert "last words" in shown(console) and CLEAR not in shown(console)


def test_without_a_terminal_everything_is_printed_in_sequence() -> None:
    console = make_console(80)
    screen = Screen(console, enabled=lambda: console.is_terminal)
    assert not screen.enabled
    screen.note("first")
    screen.page("Download", "My podcast", body="summary")
    screen.note("second")
    screen.page("Download", "My podcast")  # the same place: not announced again
    with screen.capture():
        console.print("third")
    out = console.export_text()
    assert CLEAR not in out
    assert out.count("Download › My podcast") == 1
    assert out.index("first") < out.index("summary") < out.index("second") < out.index("third")


def test_enabled_can_change_during_the_session() -> None:
    console = terminal()
    state = {"on": False}
    screen = Screen(console, enabled=lambda: state["on"])
    screen.page("A")
    assert CLEAR not in shown(console)
    state["on"] = True
    screen.page("A")
    assert CLEAR in shown(console)
