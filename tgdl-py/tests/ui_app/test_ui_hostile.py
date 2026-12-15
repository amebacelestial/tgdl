"""Names that come from Telegram never drive the terminal.

A title, a caption, a file name or an error text may hold escape sequences (clear the
screen, rename the window, switch to the alternate screen), other control characters, the
bidirectional override that makes ``exe.pdf`` read as ``fdp.exe``, line breaks and tabs.
rich passes most of them on untouched and prompt_toolkit draws a line break inside a label
as a new line, so the console the program prints to takes them out (`tgdl.safetext`), and
the prompts and the tree picker draw every name on one line.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import ColorDepth, DummyOutput
from prompt_toolkit.output.vt100 import Vt100_Output
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich.tree import Tree
from ui_fakes import FakeApi, FakeApp, ScriptedPrompts, chats, choice_value, make_settings, tree_pick

import tgdl.log
from factories import doc, text, video
from tgdl import cli
from tgdl.app import AmbiguousChatError, AppError, DownloadOutcome, HistoryMode
from tgdl.downloader.manager import DownloadEvent, DownloadEventKind, DownloadJob
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Context, Entry, Message
from tgdl.safetext import has_lone_surrogate, one_line, printable
from tgdl.store.catalog import SearchHit
from tgdl.ui import prompts
from tgdl.ui.flows import ChannelFlow, batch_flow, failures_table, search_table
from tgdl.ui.progress import DownloadProgress
from tgdl.ui.prompts import BACK
from tgdl.ui.screen import CLEAR, Screen
from tgdl.ui.treepick import TreeModel, TreePicker, render_plain
from tgdl.ui.treepick.model import ARRANGE
from tgdl.ui.treepick.picker import _chrome
from tgdl.ui.treepick.render import POINTER, _width, render_row

#: The bidirectional embeddings, overrides and isolates.
BIDI = "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"
#: Rename the window, the alternate screen, a C1 control sequence, a full reset, NUL, DEL,
#: NEL, blinking text, an override, an isolate, a backspace: with letters in between.
NASTY = "A\x1b]0;PWNED\x07B\x1b[?1049hC\x9b31mD\x1bcE\x00F\x7fG\x85H\x1b[5mI\u202eJ\u2066K\bL"
#: The same without what is not text, and as it is drawn where a name is one line (NEL ends a line).
CLEAN = "A]0;PWNEDB[?1049hC31mDcEFGH[5mIJKL"
ONE_LINE = "A]0;PWNEDB[?1049hC31mDcEFG H[5mIJKL"
TITLE = f"Series {NASTY}"
OTHER = "Other \x1b[2J\x1b[H\u202egnp.exe"
CHATS = chats(TITLE, OTHER)
#: What a file name still holds after the indexer made it a legal one.
VIDEO = "teaser \x7f\x9b31m\u202e4pm.exe"
VIDEO_SHOWN = "teaser 31m4pm.exe"
OUT = Path("/virtual/out")


def unsafe(shown: str) -> set[str]:
    """The control characters and bidirectional overrides in `shown` (line feeds aside)."""
    return {ch for ch in shown if ch != "\n" and (unicodedata.category(ch) == "Cc" or ch in BIDI)}


#: What the live display itself sends: hide and show the cursor, go back over its lines,
#: return to the first column of a new line.
_CURSOR = re.compile(r"\x1b\[\?25[lh]")
_LIVE = re.compile(r"\r\x1b\[2K|\x1b\[1A\x1b\[2K|(?<=\n)\r")


def leaked(console: Console) -> set[str]:
    """What reached the terminal of `console` and is neither text nor the program's own codes."""
    raw = console.file.getvalue()  # type: ignore[attr-defined]
    return unsafe(_LIVE.sub("", _CURSOR.sub("", raw.replace(CLEAR, ""))))


def terminal() -> Console:
    """A console like the one the program prints to, on a terminal that takes escape codes."""
    return type(tgdl.log.console)(
        file=io.StringIO(), width=120, height=40, force_terminal=True, color_system=None, legacy_windows=False
    )


def history() -> list[Message]:
    return [
        text(f"Season one {NASTY}"),
        video(f"Intro {NASTY}", file_name="intro.mp4", size=120),
        video("More\ttabs\nand lines", file_name="more.mp4", size=80),
        doc(VIDEO, f"Poster {NASTY}", size=50),
    ]


@pytest.fixture
def app(tmp_path: Path) -> FakeApp:
    histories = {c.id: history() for c in CHATS}
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS, histories), console=terminal())
    assert app.screen.enabled
    return app


# ─── the helpers ──────────────────────────────────────────────


def test_printable_takes_out_what_is_not_text() -> None:
    assert printable(NASTY) == CLEAN
    assert printable("a\tb\nc") == "a\tb\nc"  # tabs and line feeds are text
    assert printable("a\r\nb\x0bc\x0cd\u2028e\u2029f") == "a\nbcdef"
    assert printable("x\ud83dy") == "x\ufffdy"  # half a pair cannot be written at all
    for ch in BIDI:
        assert printable(f"a{ch}b") == "ab"


def test_printable_keeps_what_text_needs() -> None:
    kept = [
        "Capítulo 1 — Introdução",
        "旅行 第一章",
        "👨‍👩‍👧‍👦 ⚠️ 🇧🇷 👍🏽",  # joiners, a variation selector, a flag, a skin tone
        "e\u0301",  # a combining mark
        "שלום \u200fעולם\u200e!",  # the marks right-to-left text is written with
        "a\u00a0b\u00adc\u200bd",
    ]
    for value in kept:
        assert printable(value) is value and one_line(value) is value


def test_half_a_surrogate_pair_is_found_anywhere_in_json_data() -> None:
    assert not has_lone_surrogate({"a": ["👨‍👩‍👧‍👦", 1, None, {"b": "\U0001f600"}]})  # whole pairs are text
    for damaged in ("\ud83d", "x\udc00", ["ok", {"k": "\ud800"}], {"\udfff": 1}, [[[["\udbff"]]]]):
        assert has_lone_surrogate(damaged)


def test_one_line_joins_lines_and_tabs() -> None:
    assert one_line("a\nb\r\nc\td\x0be\x85f\u2028g\u2029h") == "a b c d e f g h"
    assert one_line("a\n\n\t\nb") == "a b"
    assert one_line(NASTY) == ONE_LINE


# ─── what rich prints ─────────────────────────────────────────


def test_the_console_takes_control_characters_out() -> None:
    console = terminal()
    table = Table("name", title=Text(NASTY))
    table.add_row(Text(NASTY))
    table.add_row(escape(NASTY))
    tree = Tree(Text(NASTY))
    tree.add(Text(NASTY))
    console.print(Text(NASTY))
    console.print(f"[bold]{escape(NASTY)}[/bold]")
    console.print(table, tree, Panel(Text(NASTY), title=escape(NASTY)))
    console.rule(Text(NASTY))
    console.log(Text(NASTY))
    console.print(NASTY, markup=False, highlight=False)
    raw = console.file.getvalue()  # type: ignore[attr-defined]
    assert leaked(console) == set()
    assert raw.count(CLEAN) >= 6  # the text itself is all there (some of it wrapped in a cell)


def test_the_console_keeps_its_own_codes() -> None:
    """Styles, links and cursor moves are made by rich, not found in the text: they stay."""
    console = type(tgdl.log.console)(
        file=io.StringIO(),
        width=60,
        force_terminal=True,
        color_system="truecolor",
        legacy_windows=False,
        no_color=False,  # whatever NO_COLOR the machine running the tests has
    )
    console.print(Text("red", style="red"), Text("link", style="link https://example.org"))
    with console.status("working"):
        pass
    raw = console.file.getvalue()  # type: ignore[attr-defined]
    assert "\x1b[31mred\x1b[0m" in raw
    assert "\x1b]8;" in raw and "https://example.org" in raw
    assert "\x1b[?25l" in raw and "\x1b[?25h" in raw


def test_the_console_leaves_ordinary_output_alone() -> None:
    """Nothing changes for text without control characters: same bytes as a plain console."""

    def render(console: Console) -> str:
        table = Table("File", "Size", title="Capítulo 1 — 旅行")
        table.add_row("01. Introdução 👨‍👩‍👧‍👦.mp4", "1.2 GB")
        table.add_row("שלום \u200fעולם.pdf", "3 KB")
        console.print(table)
        console.print("[bold]done[/bold]\ttab\nline", Text("e\u0301 ⚠️ 🇧🇷"))
        console.rule("end")
        return console.file.getvalue()  # type: ignore[attr-defined]

    options: dict[str, Any] = {
        "width": 70,
        "force_terminal": True,
        "color_system": "256",
        "legacy_windows": False,
    }
    ours = type(tgdl.log.console)(file=io.StringIO(), **options)
    plain = Console(file=io.StringIO(), **options)
    assert render(ours) == render(plain)


# ─── the log ──────────────────────────────────────────────────


@pytest.fixture
def logging_restored() -> Iterator[None]:
    root = logging.getLogger()
    level = root.level
    yield
    tgdl.log.teardown_logging()
    root.setLevel(level)


def test_log_records_cannot_drive_the_terminal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, logging_restored: None
) -> None:
    console = terminal()
    monkeypatch.setattr(tgdl.log, "console", console)
    log_file = tmp_path / "session.log"
    tgdl.log.setup_logging(log_file)
    logging.getLogger("tgdl.test").warning("Ignoring unreadable %s", f"C:\\dl\\{NASTY}\\manifest.json")
    try:
        raise OSError(f"cannot open {NASTY}")
    except OSError:
        logging.getLogger("tgdl.test").exception("failed")
    tgdl.log.teardown_logging()
    assert leaked(console) == set()
    assert CLEAN in console.file.getvalue()  # type: ignore[attr-defined]
    written = log_file.read_text(encoding="utf-8")
    assert unsafe(written) == set()  # the file is read with `type` and `cat` too
    assert f"Ignoring unreadable C:\\dl\\{CLEAN}\\manifest.json" in written
    assert f"OSError: cannot open {CLEAN}" in written and "Traceback" in written


# ─── pieces ───────────────────────────────────────────────────


def test_errors_and_tables_cannot_drive_the_terminal(app: FakeApp) -> None:
    console = app.console
    app.print_error(RuntimeError(f"cannot write {NASTY}"))
    app.print_error(AppError(f"No room for {NASTY}"))
    app.print_error(AmbiguousChatError("series", CHATS))
    console.print(failures_table(DownloadOutcome(failed={7: f"cannot open {NASTY}"})))
    hit = SearchHit(
        chat_id=-1, chat_title=TITLE, msg_id=3, path=f"Videos/{VIDEO}", snippet=NASTY, status="done"
    )
    console.print(search_table([hit], NASTY))
    assert leaked(console) == set()
    raw = console.file.getvalue()  # type: ignore[attr-defined]
    assert f"Unexpected error: RuntimeError: cannot write {CLEAN}" in raw
    assert f"Error: No room for {CLEAN}" in raw and f"Series {CLEAN}" in raw


def test_progress_cannot_drive_the_terminal() -> None:
    console = terminal()
    names = [VIDEO, "b \x85\u2066.mp4", "c.pdf"]
    jobs = [
        DownloadJob(key=n, chat_id=-100, message_id=n, dest=Path("out") / name, expected_size=1000)
        for n, name in enumerate(names, 1)
    ]
    kinds = DownloadEventKind
    with DownloadProgress(jobs, console=console) as progress:
        progress(DownloadEvent(kinds.STARTED, 1, total=1000))
        progress(DownloadEvent(kinds.PROGRESS, 2, downloaded=10, total=1000))
        progress(DownloadEvent(kinds.RETRY, 3, error=f"timeout {NASTY}", attempt=2))
        console.print(progress._progress.get_renderable())
        progress(DownloadEvent(kinds.FAILED, 2, error=f"disk full at {NASTY}"))
    assert leaked(console) == set()
    assert VIDEO_SHOWN in console.file.getvalue()  # type: ignore[attr-defined]


def test_selection_space_and_drive_move_texts_cannot_drive_the_terminal() -> None:
    """What the selection options, the free-space check and the moves on the drive print:
    names, paths, typed patterns and the drive's error texts, with markup and controls."""
    from tgdl.ops.reorganize_remote import RemoteMove, RemoteMoveReport
    from tgdl.ops.space import SpaceNeed, SpaceReport
    from tgdl.selection import Selection
    from tgdl.ui.flows.render import drive_moves_result, selection_text, space_text, space_warning

    console = terminal()
    folder = f"[bold]Old[/] {NASTY}"
    report = RemoteMoveReport(
        moved=[RemoteMove(1, "f1", f"{folder}/a.mp4", "New/a.mp4")],
        missing=[RemoteMove(2, "f2", f"{folder}/{VIDEO}", "New/b.mp4")],
        failed=[(RemoteMove(3, "f3", f"{folder}/c.mp4", "New/c.mp4"), f"Drive said [quota] {NASTY}")],
        empty_folders=[f"{folder}/sub"],
        error=f"Drive said [quota] {NASTY}",
    )
    for renderable in drive_moves_result(report):
        console.print(renderable)
    needs = (
        SpaceNeed(f"C:\\[x] {NASTY}", 100, 10),
        SpaceNeed(f"Drive [y] {NASTY}", 100, 10, remote=True),
        SpaceNeed(f"D:\\{NASTY}", 100, None, problem=f"[Errno 5] {NASTY}"),
    )
    space = SpaceReport(needs=needs, unknown_sizes=1)
    console.print(space_text(space))
    console.print(Text(space_warning(space)))
    only = Selection(names=(f"[red]*{NASTY}*.pdf",))
    console.print(selection_text(only, 1, 2, 0), selection_text(only, 0, 2, 1))
    raw = console.file.getvalue()  # type: ignore[attr-defined]
    assert leaked(console) == set()
    assert f"✖ [bold]Old[/] {CLEAN}/c.mp4: Drive said [quota] {CLEAN}" in raw
    assert f"  [bold]Old[/] {CLEAN}/sub" in raw  # a folder the moves left empty
    assert f"? [bold]Old[/] {CLEAN}/{VIDEO_SHOWN}" in raw
    assert f"in C:\\[x] {CLEAN}" in raw and f"on Drive [y] {CLEAN}" in raw
    assert f'Selection: name "[red]*{CLEAN}*.pdf"' in raw


# ─── whole flows ──────────────────────────────────────────────


async def test_channel_pages_cannot_drive_the_terminal(app: FakeApp, monkeypatch: pytest.MonkeyPatch) -> None:
    chat = CHATS[0]
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_media_filter", MediaFilter.all()),
            ("select", choice_value("Show the whole tree")),
            ("select", "all"),
            ("confirm", True),  # download 3 files?
            ("select", "verify"),
            ("select", "strategy"),
            ("select", 1),
            ("select", "reorganize"),
            ("confirm", True),  # move the files?
            ("select", "export"),
            ("checkbox", ["md", "csv", "json"]),
            ("select", BACK),
        ],
    )
    outcome = await ChannelFlow(app, chat).run()
    assert not script.answers
    assert outcome is not None and len(outcome.done) == 3
    raw = app.console.file.getvalue()  # type: ignore[attr-defined]
    assert leaked(app.console) == set()
    assert f"›  Series {ONE_LINE}\n" in raw  # the page header
    assert f"📁 Series {CLEAN}" in raw  # the tree
    assert f"{VIDEO_SHOWN}  50 B" in raw  # a file in it: the name without its controls and override


async def test_batch_and_chat_list_cannot_drive_the_terminal(app: FakeApp) -> None:
    results = await batch_flow(app, CHATS, auto=True, media_filter=MediaFilter.all())
    assert [r for _, r in results] == ["3 downloaded"] * 2
    assert await cli.cmd_chats(app, cli.build_parser().parse_args(["chats"])) == 0
    raw = app.console.file.getvalue()  # type: ignore[attr-defined]
    assert leaked(app.console) == set()
    assert "Series A]0;PWNEDB[?1049hC31mDcEFG" in raw and "Other [2J[Hgnp.exe" in raw  # in the tables
    await app.close()


def test_page_header_stays_on_one_line() -> None:
    console = terminal()
    Screen(console).page("Download", "Series\nwith\r\nline breaks\tand a tab")
    shown = console.file.getvalue().split(CLEAR)[1]  # type: ignore[attr-defined]
    header, rule, *_rest = shown.split("\n")
    assert header.rstrip() == " tgdl  ›  Download  ›  Series with line breaks and a tab"
    assert set(rule) == {"─"}


# ─── what prompt_toolkit draws ────────────────────────────────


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


def vt100(columns: int = 100, rows: int = 24) -> tuple[_Terminal, Vt100_Output]:
    stream = _Terminal()
    output = Vt100_Output(
        stream,  # type: ignore[arg-type]
        lambda: Size(rows=rows, columns=columns),
        term="xterm",
        default_color_depth=ColorDepth.DEPTH_1_BIT,
        enable_cpr=False,
    )
    return stream, output


_CODES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")


def drawn(stream: _Terminal) -> str:
    """What prompt_toolkit wrote, without its own escape codes."""
    return _CODES.sub("", "".join(stream.written))


async def asked(question: Callable[[], Awaitable[Any]], keys: str) -> tuple[Any, str]:
    """Ask a real prompt on a captured terminal, typing `keys`: the answer and what was drawn."""
    stream, output = vt100()
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
        pipe.send_text(keys)
        answer = await asyncio.wait_for(question(), 10)
    return answer, drawn(stream)


LABEL = "Cena 01\nsecond line\tand a tab \x1b[5m\u202e4pm.exe"
LABEL_SHOWN = "Cena 01 second line and a tab [5m4pm.exe"


async def test_select_draws_each_choice_on_one_line() -> None:
    choices = [prompts.Choice(LABEL, value=1), LABEL + " plain", prompts.Choice("Back", value=BACK)]
    answer, shown = await asked(lambda: prompts.select(f"Pick {LABEL}", choices), "\r")
    assert answer == 1
    assert f"Pick {LABEL_SHOWN}" in shown and f"{LABEL_SHOWN} plain" in shown
    assert unsafe(shown) == set() and "^[" not in shown and "^I" not in shown
    assert choices[0].title == LABEL  # the caller's choices are left as they were


async def test_select_answers_with_the_text_it_was_given() -> None:
    """A plain string is its own value: what comes back is the string as it was."""
    answer, _shown = await asked(lambda: prompts.select("Pick", [LABEL, "other"]), "\r")
    assert answer == LABEL
    answer, _shown = await asked(lambda: prompts.select("Pick", ["other", LABEL], default=LABEL), "\r")
    assert answer == LABEL


async def test_checkbox_draws_each_choice_on_one_line() -> None:
    choices = [prompts.Choice(LABEL, value="a"), prompts.Choice("plain", value="b", checked=True)]
    answer, shown = await asked(lambda: prompts.checkbox(f"Which {LABEL}", choices), " \r")
    assert answer == ["a", "b"]
    assert f"Which {LABEL_SHOWN}" in shown and LABEL_SHOWN in shown.replace(f"Which {LABEL_SHOWN}", "")
    assert unsafe(shown) == set() and "^[" not in shown and "^I" not in shown


async def test_questions_are_drawn_on_one_line() -> None:
    answer, shown = await asked(lambda: prompts.confirm(f"Delete {LABEL}?"), "y")
    assert answer is True and f"Delete {LABEL_SHOWN}?" in shown and unsafe(shown) == set()
    answer, shown = await asked(lambda: prompts.text(f"Name for {LABEL}:"), "x\r")
    assert answer == "x" and f"Name for {LABEL_SHOWN}:" in shown and "^[" not in shown
    _none, shown = await asked(lambda: prompts.pause(f"Seen {LABEL}"), "\r")
    assert f"Seen {LABEL_SHOWN}" in shown and unsafe(shown) == set()


async def test_a_suggested_answer_is_one_printable_line() -> None:
    """What is offered for editing is what the user sees: accepted as it is, it holds no
    override and no line break."""
    answer, shown = await asked(lambda: prompts.text("Folder:", default=LABEL), "\r")
    assert answer == LABEL_SHOWN and LABEL_SHOWN in shown
    assert unsafe(shown) <= {"\b"}  # prompt_toolkit moves the cursor back with it


# ─── the tree picker ──────────────────────────────────────────


def entry(path: str, *, size: int = 1024) -> Entry:
    name = Path(path).name
    return Entry(msg=doc(name, size=size), ctx=Context(), path=OUT / path)


def hostile_model() -> TreeModel:
    folder = "Fol\x7f\x9b31m\u202eder"
    return TreeModel(
        [entry(f"{folder}/{VIDEO}"), entry(f"{folder}/sub\u2066/notes \x85.pdf")],
        OUT,
        title=f"Series\n{NASTY}\ttab",
    )


def test_picker_rows_are_one_printable_line_each() -> None:
    model = hostile_model()
    model.expand_all()
    for cursor in range(len(model.rows)):
        model.go_to(cursor)
        for row in model.rows:
            parts = render_row(model, row, 80, cursor=row is model.rows[cursor])
            line = "".join(part for _style, part in parts)
            assert unsafe(line) == set() and "\n" not in line and "\t" not in line, line
            assert _width(line) == 80
    lines = render_plain(model, 80)
    assert f"📁 Series {ONE_LINE} tab" in lines[0]
    assert "📁 Fol31mder" in lines[1]
    assert VIDEO_SHOWN in "\n".join(lines)


def test_picker_header_and_status_are_printable_lines() -> None:
    model = hostile_model()
    model.expand_all()
    model.go_to(len(model.rows) - 1)
    with create_pipe_input() as pipe:
        picker = TreePicker(model, crumbs=["Download", f"Series\n{NASTY}"], input=pipe, output=DummyOutput())
        header = "".join(part for _style, part in picker._header_text())
        status = "".join(part for _style, part in picker._message_text())
        model.message = f"“{VIDEO}\n” is already there"
        message = "".join(part for _style, part in picker._message_text())
    assert header.count("\n") == 1 and unsafe(header) == set()
    assert f"›  Series {ONE_LINE}\n" in header
    assert "\n" not in status and unsafe(status) == set() and "in Fol31mder" in status
    assert "\n" not in message and unsafe(message) == set()


async def test_the_terminal_gets_printable_picker_rows() -> None:
    """What is really sent: no caret notation for controls, no override, one line a row."""
    stream, output = vt100(columns=90, rows=20)
    model = hostile_model()
    model.expand_all()

    async def until(seen: str) -> None:
        for _ in range(500):
            if seen in drawn(stream):
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"never drawn: {seen!r}")

    with create_pipe_input() as pipe:
        picker = TreePicker(model, crumbs=["Download", TITLE], input=pipe, output=output)

        async def typing() -> None:
            await until(VIDEO_SHOWN)
            pipe.send_text("\x1b")

        await asyncio.wait_for(asyncio.gather(picker.run(), typing()), 20)
    shown = drawn(stream)
    assert unsafe(shown) <= {"\b"}  # prompt_toolkit moves the cursor back with it
    assert "^[" not in shown and "^I" not in shown and "<9b>" not in shown
    assert f"📁 Series {ONE_LINE} tab" in shown and "📁 Fol31mder" in shown


# ─── wide names, deep trees, small terminals ──────────────────

WIDE_NAMES = [
    "講座 第一章 はじめに " * 6,
    "👨‍👩‍👧‍👦 família ⚠️ 🇧🇷 👍🏽 " * 6,
    "e\u0301te\u0301 a\u0308 " * 20,
    "שלום עולם \u200f(2024) " * 8,
    "x" * 1500,
    "a\u200bb\u200dc",
    "…",
]


def deep_model(depth: int, name: str = "file.pdf") -> TreeModel:
    model = TreeModel([entry("/".join(["d"] * depth + [name])), entry("top.pdf", size=5 * 1024**3)], OUT)
    model.expand_all()
    return model


@pytest.mark.parametrize("width", [20, 30, 40, 80, 200])
def test_picker_rows_are_exactly_as_wide_as_the_terminal(width: int) -> None:
    models = [deep_model(depth) for depth in (0, 3, 30, 200)]
    models += [TreeModel([entry(f"{name}/{name}.pdf")], OUT, title=name) for name in WIDE_NAMES]
    for model in models:
        model.expand_all()
        for mode in ("select", "arrange"):
            if mode == "arrange":
                model.mode = ARRANGE
                model._refresh()
            for n, row in enumerate(model.rows):
                for cursor in (False, True):
                    line = "".join(part for _style, part in render_row(model, row, width, cursor=cursor))
                    assert _width(line) == width, (width, n, mode, line)


def test_a_deep_tree_is_built_and_searched_without_walking_it_once_per_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every key typed in the search box looked again at all the files below each folder,
    and every layout compared the path of each file once per folder above it: in a tree 100
    folders deep with 2 000 files a search key took half a minute. Now each file is looked
    at once, whatever the depth."""
    import tgdl.store.arrangement as arrangement

    files = 300
    entries = [entry("/".join(["Season", *["d"] * 100, f"recipe {n}.pdf"])) for n in range(files)]
    folds, matches = 0, 0
    real_fold, real_matches = arrangement._fold, TreeModel._matches

    def fold_counted(parts: Any) -> tuple[str, ...]:
        nonlocal folds
        folds += 1
        return real_fold(parts)

    def matches_counted(model: TreeModel, item: Any, needle: str) -> bool:
        nonlocal matches
        matches += 1
        return real_matches(model, item, needle)

    monkeypatch.setattr(arrangement, "_fold", fold_counted)
    monkeypatch.setattr(TreeModel, "_matches", matches_counted)
    model = TreeModel(entries, OUT)
    assert folds <= 2 * files
    model.set_filter(f"recipe {files - 1}")  # the last file, at the bottom
    assert matches <= files
    shown = [row for row in model.rows if row.kind == "file"]
    assert [row.name for row in shown] == [f"recipe {files - 1}.pdf"]
    assert len(model.rows) == 1 + 101 + 1  # the root, the folders down to it, the file
    model.set_filter("season")  # a folder's name: everything below it is shown
    assert len([row for row in model.rows if row.kind == "file"]) == files


def test_a_deep_row_still_shows_its_name() -> None:
    """Indentation stops growing where it would leave no room for the name."""
    for width in (40, 80):
        lines = render_plain(deep_model(200, "a1.pdf"), width)
        assert all(_width(line) <= width for line in lines)
        assert "[ ] a1.pdf " in lines[-2] and lines[-2].endswith("1.0 KB")  # 200 folders down
        assert lines[-1].startswith("      [ ] top.pdf")  # a file at the top is where it always was
    shallow = render_plain(deep_model(3), 80)
    assert shallow[4].startswith("            [ ] file.pdf")  # ordinary depths: two cells a level


def test_a_narrow_row_gives_its_room_to_the_name() -> None:
    """When the name and the figures beside it do not both fit, the name stays."""
    model = TreeModel([entry(f"Season 1 - Introduction to everything/{n}.pdf") for n in range(12)], OUT)
    model.choose_all()
    narrow = render_plain(model, 34)[1]
    assert narrow == "    ▾ [x] 📁 Season 1 - Introdu…"
    wide = render_plain(model, 80)[1]
    assert "📁 Season 1 - Introduction to everything" in wide and wide.endswith("12/12 chosen · 12.0 KB")


class _Sized(DummyOutput):
    """A terminal of a given size that can be resized."""

    def __init__(self, columns: int, rows: int) -> None:
        self.size = Size(rows=rows, columns=columns)

    def get_size(self) -> Size:
        return self.size


def screen_of(picker: TreePicker) -> list[str]:
    """The lines the picker has on the screen now."""
    screen = picker.app.renderer._last_screen
    assert screen is not None
    size = picker.app.output.get_size()
    rows = []
    for y in range(size.rows):
        row = screen.data_buffer[y]
        rows.append("".join(row[x].char for x in range(size.columns)).rstrip())
    return rows


async def drawn_at(picker: TreePicker, pipe: Any, keys: str = "") -> list[str]:
    """Type `keys`, let the picker redraw, and give back its screen."""
    pipe.send_text(keys)
    await settle()
    picker.app.invalidate()
    await settle()
    return screen_of(picker)


async def settle(seconds: float = 0.2) -> None:
    """Let the picker run for `seconds` of real time. Counting short sleeps is not enough: on
    Windows, Python 3.12's event loop reads a clock that ticks every 15.6 ms, so a 10 ms sleep
    ends at once whenever the loop is woken by something else (the typed keys)."""
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("columns", "rows", "tree_rows"),
    [(80, 24, 17), (60, 14, 6), (40, 10, 6), (30, 8, 4), (20, 5, 3), (20, 4, 3), (10, 3, 3), (5, 1, 1)],
)
async def test_the_tree_keeps_its_lines_in_a_small_terminal(columns: int, rows: int, tree_rows: int) -> None:
    """The lines around the tree give way before the tree does, and the line under the
    cursor is always on the screen."""
    model = TreeModel([entry(f"Season {n}/recipe {n}.pdf") for n in range(1, 30)], OUT, title="Series")
    with create_pipe_input() as pipe:
        picker = TreePicker(model, crumbs=["Download", "Series"], input=pipe, output=_Sized(columns, rows))
        running = asyncio.ensure_future(picker.run())
        screen = await drawn_at(picker, pipe, "\x1b[B\x1b[B\x1b[B")  # down to the second folder
        assert "too small" not in " ".join(screen).lower()
        assert picker._tree_window.render_info is not None
        assert picker._tree_window.render_info.window_height == tree_rows
        pointed = [line for line in screen if line.startswith(POINTER)]
        assert len(pointed) == 1 and len(screen) == rows
        if columns >= 20:
            assert "Season 2"[: columns - 16] in pointed[0]
        assert ("? help" in screen[-1]) == (rows >= 7)  # the key that lists the keys, while a line is left
        pipe.send_text("\x1b")
        assert (await asyncio.wait_for(running, 10)).confirmed is False


def test_an_ordinary_terminal_shows_everything_around_the_tree() -> None:
    everything = (True, True, True)
    for rows in (14, 24, 50, 200):
        for hints in (1, 2, 3):
            assert _chrome(rows, hints) == (*everything, hints, True)
    assert _chrome(12, 1) == (*everything, 1, True)
    assert _chrome(13, 3) == (*everything, 3, False)  # the rules go first
    assert _chrome(10, 3) == (*everything, 1, False)  # then the hints but one line
    assert _chrome(6, 3) == (*everything, 0, False)
    assert _chrome(5, 3) == (True, True, False, 0, False)
    assert _chrome(4, 3) == (True, False, False, 0, False)
    assert _chrome(3, 3) == _chrome(1, 3) == (False, False, False, 0, False)  # the tree alone


async def test_the_picker_survives_being_resized() -> None:
    model = TreeModel([entry(f"Season {n}/recipe {n}.pdf") for n in range(1, 30)], OUT, title="Series")
    output = _Sized(80, 24)
    with create_pipe_input() as pipe:
        picker = TreePicker(model, crumbs=["Download", "Series"], input=pipe, output=output)
        running = asyncio.ensure_future(picker.run())
        await drawn_at(picker, pipe, "\x1b[B" * 11)  # down to the sixth folder
        for columns, rows in [(30, 8), (20, 5), (10, 3), (1, 1), (20, 5), (200, 60), (40, 10)]:
            output.size = Size(rows=rows, columns=columns)
            picker.app._on_resize()
            screen = await drawn_at(picker, pipe)
            assert "too small" not in " ".join(screen).lower(), (columns, rows)
            pointed = [line for line in screen if line.startswith(POINTER)]
            assert len(pointed) == 1, (columns, rows, screen)
            if columns >= 20:
                assert "Season 6"[: columns - 16] in pointed[0]
        screen = await drawn_at(picker, pipe, "/reci")  # the search box is there in any size
        assert any(line.startswith(" Search: reci") for line in screen)
        output.size = Size(rows=3, columns=30)
        picker.app._on_resize()
        screen = await drawn_at(picker, pipe)
        assert any(line.startswith(" Search: reci") for line in screen) and len(screen) == 3
        pipe.send_text("\r\x1b\x1b")
        assert (await asyncio.wait_for(running, 10)).confirmed is False


# ─── files that would land on tgdl's own ──────────────────────


async def test_exports_never_overwrite_a_downloaded_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Documents called like the exports, moved to the top of the channel folder in the
    tree picker: the exports are written beside them, not over them."""
    from tgdl.store.arrangement import Arrangement

    chat = chats("Series")[0]
    docs = [doc("index.json", size=50), doc("INDEX.md", size=60), doc("index.csv", size=70)]
    app = FakeApp(make_settings(tmp_path), FakeApi([chat], {chat.id: [*docs, video("teaser", size=10)]}))
    out_dir = app.settings.export_dir / str(chat.id)
    arrangement = Arrangement.load(out_dir / ".tgdl")
    arrangement.set("by_type", [{"op": "move", "ids": [d.id for d in docs], "to": []}])
    arrangement.save()
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_media_filter", MediaFilter.all()),
            ("select", "all"),
            ("confirm", True),  # download 4 files?
            ("select", "export"),
            ("checkbox", ["md", "csv", "json"]),
            ("select", "verify"),
            ("select", BACK),
        ],
    )
    outcome = await ChannelFlow(app, chat).run()
    assert not script.answers and outcome is not None and len(outcome.done) == 4
    sizes = {p.name: p.stat().st_size for p in out_dir.iterdir() if p.is_file()}
    assert sizes["index (2).json"] == 50 and sizes["INDEX (2).md"] == 60 and sizes["index (2).csv"] == 70
    assert {"index.json", "INDEX.md", "index.csv"} <= set(sizes)  # the exports themselves
    assert "4 ok" in app.console.export_text()  # verified after the exports: nothing was replaced


# ─── stored files holding what is not text ────────────────────

#: Half a surrogate pair. JSON can carry one ("\ud83d", typed by hand or written by another
#: tool) and Python reads it, but nothing can write it again: not a UTF-8 file, not a path.
HALF_PAIR = "\ud83d"


def _damage(meta: Path, name: str, strategy: str) -> None:
    """Put half a surrogate pair into the stored file `name`, as a JSON escape."""
    path = meta / name
    payload = json.loads(path.read_text(encoding="utf-8"))
    if name == "arrangement.json":
        ops = payload["strategies"][strategy]
        ops.append({"op": "rename_dir", "path": ["Files"], "name": f"Clips {HALF_PAIR}"})
        payload["strategies"][f"other {HALF_PAIR}"] = ops
    elif name == "messages.json":
        payload["messages"][1]["text"] += HALF_PAIR  # a caption
    else:
        payload["note"] = f"from another version {HALF_PAIR}"  # a field tgdl keeps as it is
        payload["records"][0]["path"] += HALF_PAIR
    path.write_text(json.dumps(payload), encoding="utf-8")  # ensure_ascii: "\ud83d"


@pytest.mark.parametrize("name", ["messages.json", "manifest.json", "arrangement.json"])
async def test_a_stored_file_with_half_a_surrogate_pair_is_damaged_not_fatal(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What holds it is left out (the history is fetched again; a record, a field or an
    operation is skipped): the channel still opens and downloads only what is new, and
    what tgdl writes afterwards is readable."""
    from tgdl.store.arrangement import Arrangement

    chat = chats("Series")[0]
    history = [text("Season one"), video("Intro", file_name="i.mp4", size=120), doc("s.pdf", "S", size=50)]
    app = FakeApp(make_settings(tmp_path), FakeApi([chat], {chat.id: history}))
    meta = app.settings.export_dir / str(chat.id) / ".tgdl"
    strategy = "linear"  # what this history is organized with
    arrangement = Arrangement.load(meta)
    arrangement.set(strategy, [{"op": "rename_dir", "path": ["_downloads"], "name": "Files"}])
    arrangement.save()
    ScriptedPrompts(
        monkeypatch,
        [("choose_media_filter", MediaFilter.all()), ("select", "all"), ("confirm", True), ("select", BACK)],
    )
    outcome = await ChannelFlow(app, chat).run()
    assert outcome is not None and len(outcome.done) == 2
    assert json.loads((meta / "manifest.json").read_text(encoding="utf-8"))["strategy"] == strategy
    _damage(meta, name, strategy)
    history.append(video("Second", file_name="second.mp4", size=77))
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_media_filter", MediaFilter.all()),
            ("select", HistoryMode.INCREMENTAL),
            ("select", "all"),
            ("confirm", True),  # download 1 file?
            ("select", BACK),
        ],
    )
    outcome = await ChannelFlow(app, chat).run()
    assert not script.answers
    assert outcome is not None and [e.path.name for e in outcome.done] == ["0003. Second.mp4"]
    assert outcome.done[0].path.parent.name == "Files"  # the well-formed operation still counts
    for stored in meta.glob("*.json"):
        json.loads(stored.read_text(encoding="utf-8"))  # all of it written again as text
    manifest = json.loads((meta / "manifest.json").read_text(encoding="utf-8"))
    assert len(manifest["records"]) == 3 and manifest["strategy"] == strategy
    assert "note" not in manifest
    await app.close()


# ─── a name Windows gave another file ─────────────────────────


def makes_short_names(folder: Path) -> bool:
    """Whether Windows gives the files of `folder` 8.3 short names (the system drive does by
    default), so that ``SHORTN~1.TXT`` opens ``Short name probe.txt``."""
    folder.mkdir(parents=True, exist_ok=True)
    probe = folder / "Short name probe.txt"
    probe.write_bytes(b"")
    try:
        return (folder / "SHORTN~1.TXT").exists()
    finally:
        probe.unlink()


async def test_the_short_name_of_another_file_is_not_that_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A document called ``RELATR~1.PDF`` next to ``Relatório completo.pdf`` opened that file:
    it was shown as partly downloaded, and verifying deleted ``Relatório completo.pdf`` to
    download ``RELATR~1.PDF`` again over it."""
    if not makes_short_names(tmp_path):
        pytest.skip("this volume gives files no 8.3 short names")
    chat = chats("Series")[0]
    history = [doc("Relatório completo.pdf", size=100), doc("RELATR~1.PDF", size=50)]
    app = FakeApp(make_settings(tmp_path), FakeApi([chat], {chat.id: history}))
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_media_filter", MediaFilter.all()),
            ("select", "pick"),
            ("tree", tree_pick("Relatório completo.pdf")),
            ("confirm", True),  # download 1 file?
            ("select", "verify"),
            ("select", BACK),
        ],
    )
    await ChannelFlow(app, chat, strategy_id="mirror").run()  # original names, one folder
    assert not script.answers
    folder = app.settings.export_dir / str(chat.id) / "_mirror"
    assert [(p.name, p.stat().st_size) for p in folder.iterdir()] == [("Relatório completo.pdf", 100)]
    shown = app.console.export_text()
    assert "1 ok   ◐ 0 partial   1 not on disk" in shown
