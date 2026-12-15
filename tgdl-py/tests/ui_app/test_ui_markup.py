"""Names that come from Telegram are printed as they are.

rich reads "[word]" inside a string as markup: printed unprotected, "[legendado] Cena 01"
loses its first word and "[/]" raises MarkupError. Channel titles, folder and file names,
paths, error texts and whatever the user typed therefore reach the console as `Text` or
escaped. The indexer removes "/" from folder and file names, so those only carry opening
"tags"; titles, errors and paths may hold anything.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from ui_fakes import (
    FakeApi,
    FakeApp,
    ScriptedPrompts,
    chats,
    choice_value,
    console_text,
    fake_strategy,
    install_fake_pipeline,
    make_console,
    make_settings,
)

from factories import doc, text, video
from tgdl import cli
from tgdl.app import EXIT_ERROR, AmbiguousChatError, AppError, DownloadOutcome
from tgdl.downloader.manager import DownloadEvent, DownloadEventKind, DownloadJob
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Context, Entry, Message
from tgdl.store.catalog import SearchHit
from tgdl.ui.flows import (
    ChannelFlow,
    batch_flow,
    failures_table,
    search_table,
    strategy_details,
    strategy_table,
)
from tgdl.ui.progress import DownloadProgress
from tgdl.ui.prompts import BACK
from tgdl.ui.tree import render_outline

TITLE = "[legendado] Série [/] de Viagem [bold]2024[/bold]"
OTHER = "[foto] Outra série [/foto]"
CHATS = chats(TITLE, OTHER)
VIDEO = "[pt-br] Cena 01 [dublado].mp4"
PDF = "[bold] receitas [red].pdf"
#: Every path of the session has brackets in it too.
ROOT = "[videos] dl"


def history() -> list[Message]:
    # The fake pipeline files a message under the first word of its caption.
    return [
        text("index"),
        video("[legendado] primeira cena", file_name=VIDEO, size=120),
        video("[legendado] segunda cena", file_name="[pt-br] Cena 02 [dublado].mp4", size=80),
        doc(PDF, "[material] receitas", size=50),
    ]


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    install_fake_pipeline(monkeypatch)
    histories = {c.id: history() for c in CHATS}
    return FakeApp(make_settings(tmp_path / ROOT), FakeApi(CHATS, histories))


def squeezed(value: object) -> str:
    """`value` without white space: a long cell is wrapped or folded by the console."""
    return "".join(str(value).split())


def shown(console_or_app: object) -> str:
    console = getattr(console_or_app, "console", console_or_app)
    return squeezed(console_text(console))  # type: ignore[arg-type]


# ─── pieces ───────────────────────────────────────────────────


def test_outline_keeps_the_folder_names(tmp_path: Path) -> None:
    entries = []
    for n, folder in enumerate(("[legendado] Temporada 1", "[cena 02] bastidores [pt-br]", "[red]"), 1):
        msg = video(f"episode {n}", file_name=f"{n}.mp4", size=10)
        entries.append(Entry(msg=msg, ctx=Context(folders=(folder,)), path=tmp_path / folder / f"{n}.mp4"))
    console = make_console()
    console.print(render_outline(entries, tmp_path))
    out = console_text(console)
    for folder in ("📁 [legendado] Temporada 1", "📁 [cena 02] bastidores [pt-br]", "📁 [red]"):
        assert folder in out


def test_progress_keeps_the_file_names() -> None:
    console = make_console()
    names = ["[legendado] Cena 01 [pt-br].mp4", "[cena] parte [red].mp4", "x [bold] y.pdf"]
    jobs = [
        DownloadJob(key=n, chat_id=-100, message_id=n, dest=Path("out") / name, expected_size=1000)
        for n, name in enumerate(names, 1)
    ]
    kinds = DownloadEventKind
    with DownloadProgress(jobs, console=console) as progress:
        progress(DownloadEvent(kinds.STARTED, 1, total=1000))
        progress(DownloadEvent(kinds.PROGRESS, 2, downloaded=10, total=1000))
        progress(DownloadEvent(kinds.RETRY, 3, error="[/] could not be read [red]", attempt=2))
        console.print(progress._progress.get_renderable())  # the rows as the live display draws them
        progress(DownloadEvent(kinds.FAILED, 2, error="disk full at C:\\dl\\[videos] [/]"))
    out = console_text(console)
    assert "↓ [legendado] Cena 01 [pt-br].mp4" in out
    assert "↓ [cena] parte [red].mp4" in out
    assert "↻ x [bold] y.pdf (attempt 2: [/] could not be read [red])" in out
    assert "[cena] parte [red].mp4: disk full at C:\\dl\\[videos] [/]" in out


def test_errors_are_printed_as_they_are(app: FakeApp) -> None:
    path = "C:\\dl\\[videos] [/x]\\[legendado] cena.mp4"
    assert app.print_error(RuntimeError(f"cannot write {path}")) == EXIT_ERROR
    assert app.print_error(AppError(f"No room for {path}")) == EXIT_ERROR
    app.print_error(AmbiguousChatError("série", CHATS))
    out = shown(app)
    assert squeezed(f"Unexpected error: RuntimeError: cannot write {path}") in out
    assert squeezed(f"Error: No room for {path}") in out
    assert squeezed(TITLE) in out and squeezed(OTHER) in out
    assert "[channel]" in out  # the kind of each matching chat


def test_tables_keep_names_and_error_texts() -> None:
    console = make_console()
    outcome = DownloadOutcome(failed={7: "[/] cannot open D:\\[videos]\\[cena 1].mp4"})
    console.print(failures_table(outcome))
    hit = SearchHit(
        chat_id=-1, chat_title=TITLE, msg_id=3, path=f"[legendado]/{VIDEO}", snippet="", status="done"
    )
    console.print(search_table([hit], "[cena] [/]"))
    text_out = console_text(console)
    out = squeezed(text_out)
    assert squeezed("[/] cannot open D:\\[videos]\\[cena 1].mp4") in out
    assert "[legendado] Série [/] de" in text_out and "Viagem [bold]2024[/bold]" in text_out  # two lines
    assert f"[legendado]/{VIDEO}" in text_out
    assert squeezed("result(s) for '[cena] [/]'") in out


def test_strategy_notes_are_printed_as_they_are() -> None:
    result = fake_strategy("by_caption", history(), lambda m: "x", 0.5)
    result.notes[:] = ["menu post “[legendado] Índice [/]” has 3 sections"]
    result.stats["anchor"] = "[cena 01]"
    console = make_console()
    console.print(strategy_details(result))
    console.print(strategy_table([result]))
    out = shown(console)
    assert out.count(squeezed("menu post “[legendado] Índice [/]” has 3 sections")) == 2
    assert "[cena01]" in out


# ─── whole flows ──────────────────────────────────────────────


async def test_channel_pages_keep_every_name(app: FakeApp, monkeypatch: pytest.MonkeyPatch) -> None:
    chat = CHATS[0]
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("choose_media_filter", MediaFilter.all()),
            ("select", choice_value("Show the whole tree")),
            ("select", choice_value("Show the table of contents")),
            ("select", "all"),
            ("confirm", True),  # download 3 files?
            ("select", "verify"),
            ("select", "strategy"),
            ("select", 1),  # the other strategy: everything in "All files"
            ("select", "reorganize"),
            ("confirm", True),  # move 3 files?
            ("select", "export"),
            ("checkbox", ["md"]),
            ("select", BACK),
        ],
    )
    outcome = await ChannelFlow(app, chat).run()
    assert not script.answers
    assert outcome is not None and len(outcome.done) == 3
    out_dir = app.settings.export_dir / str(chat.id)
    assert (out_dir / "All files" / VIDEO).is_file()
    text_out = console_text(app.console)
    out = squeezed(text_out)
    assert squeezed(TITLE) in out  # the page header
    assert "📁 [legendado]" in text_out and "📁 [material]" in text_out  # the outline
    assert VIDEO in text_out and PDF in text_out  # the whole tree
    assert squeezed(f"Destination {out_dir}") in out
    assert squeezed(Path("[legendado]") / VIDEO) in out and squeezed(Path("All files") / PDF) in out  # moves
    assert "3 ok" in text_out and "Moved 3 files" in text_out
    assert squeezed(f"md: {out_dir / 'INDEX.md'}") in out


async def test_batch_keeps_the_channel_titles(app: FakeApp) -> None:
    results = await batch_flow(app, CHATS, auto=True, media_filter=MediaFilter.all())
    assert [r for _, r in results] == ["3 downloaded"] * 2
    text_out = console_text(app.console)
    assert text_out.count(TITLE) >= 2 and text_out.count(OTHER) >= 2  # the rule above each run, the summary
    await app.close()


async def test_chat_list_keeps_the_titles(app: FakeApp) -> None:
    args = cli.build_parser().parse_args(["chats"])
    assert await cli.cmd_chats(app, args) == 0
    out = console_text(app.console)
    assert TITLE in out and OTHER in out
    await app.close()
