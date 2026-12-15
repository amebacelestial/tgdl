"""*Update downloaded channels* in the main menu, with scripted prompts: one page with what is
new per channel, then download it all, untick channels, or go back."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from sync_helpers import (
    CHATS,
    A,
    B,
    C,
    clip,
    download,
    make_app,
    meta,
    on_disk,
    output,
    post,
    says,
    state,
)
from ui_fakes import (
    FakeApi,
    FakeApp,
    ScriptedPrompts,
    chats,
    choice_value,
    console_text,
    install_fake_pipeline,
    make_console,
    make_settings,
)

from factories import text, video
from tgdl import sync
from tgdl.models import Message
from tgdl.ui.flows import main_menu, sync_flow
from tgdl.ui.flows.sync_menu import overview
from tgdl.ui.prompts import BACK, PromptBack


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    return make_app(monkeypatch, tmp_path)


async def news_in_a_and_c(app: FakeApp) -> tuple[int, int]:
    """All three channels downloaded; then a new video in A and in C, a text in B."""
    for chat in CHATS:
        await download(app, chat)
    (in_a,) = post(app, clip("A-new.mp4", 1000))
    (in_c,) = post(app, clip("C-new.mp4", 2000), chat=C)
    post(app, text("Intro just words"), chat=B)
    return in_a, in_c


def choices_of(script: ScriptedPrompts, kind: str = "select") -> list[str]:
    """The titles of the choices of the last prompt of `kind`."""
    _, _, choices = next(call for call in reversed(script.calls) if call[0] == kind)
    return [str(getattr(c, "title", c)) for c in choices]


async def test_the_page_shows_what_is_new_and_downloads_it(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    in_a, in_c = await news_in_a_and_c(app)
    runs = len(app.fake_manager.runs)
    script = ScriptedPrompts(monkeypatch, [("select", "download")])
    reports = await sync_flow(app)

    assert not script.answers
    assert choices_of(script) == [
        "Download 2 files (~2.9 KB) from 2 channels",
        "Choose the channels to update",
        "↩  Back",
    ]
    out = output(app)
    assert "New in your channels" in out
    assert "1 channel with nothing new: Channel B" in out
    assert app.fake_manager.runs[runs:] == [[in_a], [in_c]]
    assert "A-new.mp4" in on_disk(app, A) and "C-new.mp4" in on_disk(app, C)
    assert [r.status for r in reports] == ["updated", "up to date", "updated"]
    assert all(state(app, chat).mark == max(m.id for m in app.fake_api.histories[chat.id]) for chat in CHATS)
    assert "Update summary" in out


async def test_unticking_a_channel(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    in_a, _ = await news_in_a_and_c(app)
    mark_c = state(app, C).mark
    runs = len(app.fake_manager.runs)
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "choose"),
            ("checkbox", lambda message, choices: [choices[0].value]),  # only Channel A
            ("select", "download"),
        ],
    )
    await sync_flow(app)
    assert not script.answers
    _, _, boxes = next(call for call in script.calls if call[0] == "checkbox")
    assert [(c.title, c.checked) for c in boxes] == [
        ("Channel A — 1 new file (~1000 B)", True),
        ("Channel C — 1 new file (~2.0 KB)", True),
    ]
    assert choices_of(script)[0] == "Download 1 file (~1000 B) from 1 channel"
    assert app.fake_manager.runs[runs:] == [[in_a]]
    assert "C-new.mp4" not in on_disk(app, C)
    assert state(app, C).mark == mark_c  # untouched: the next update offers C-new.mp4 again
    page = output(app)  # the page after the choice: C is unticked
    assert re.search(r"│\s*✔\s*│\s*Channel A", page) and re.search(r"│\s*–\s*│\s*Channel C", page)


async def test_going_back_downloads_nothing(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    await news_in_a_and_c(app)
    marks = {chat.id: state(app, chat).mark for chat in (A, C)}
    runs = len(app.fake_manager.runs)
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "choose"),
            ("checkbox", PromptBack),  # Esc in the list keeps the choice as it was
            ("select", BACK),
        ],
    )
    await sync_flow(app)
    assert not script.answers
    assert choices_of(script)[0] == "Download 2 files (~2.9 KB) from 2 channels"
    assert app.fake_manager.runs[runs:] == []
    assert {chat.id: state(app, chat).mark for chat in (A, C)} == marks


async def test_nothing_new_is_one_page(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    for chat in CHATS:
        await download(app, chat)
    script = ScriptedPrompts(monkeypatch, [])
    reports = await sync_flow(app)
    assert script.pauses == 1 and not script.calls
    assert says(app, "Everything is up to date: no channel has a new file to download.")
    assert says(app, "3 channels with nothing new: Channel A, Channel B, Channel C")
    assert [r.status for r in reports] == ["up to date"] * 3


async def test_no_channel_or_every_channel_paused(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    script = ScriptedPrompts(monkeypatch, [])
    assert await sync_flow(app) == []
    assert says(app, "No downloaded channel to update yet: download from a channel first.")
    await download(app, A)
    sync.set_paused(meta(app, A), True)
    assert await sync_flow(app) == []
    assert says(app, "Every downloaded channel is paused (Channel A): `tgdl sync --resume CHAT`.")
    assert not script.calls and app.fake_api.fetch_calls[-1][1] is None  # no new fetch


async def test_paused_and_broken_channels(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    in_a, _ = await news_in_a_and_c(app)
    sync.set_paused(meta(app, B), True)
    fetch = app.fake_api.fetch_history

    async def broken(chat_id: int, **kw: Any) -> list[Message]:
        if chat_id == C.id:
            raise RuntimeError("history [gone]")
        return await fetch(chat_id, **kw)

    monkeypatch.setattr(app.fake_api, "fetch_history", broken)
    runs = len(app.fake_manager.runs)
    ScriptedPrompts(monkeypatch, [("select", "download")])
    await sync_flow(app)
    assert app.fake_manager.runs[runs:] == [[in_a]]
    assert says(app, "Could not be checked: Channel C — RuntimeError: history [gone]")
    assert says(app, "1 paused channel left out: Channel B")


async def test_the_main_menu_has_the_entry(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    await news_in_a_and_c(app)
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", choice_value("Update downloaded channels")),
            ("select", "download"),
            ("select", "exit"),
        ],
    )
    assert await main_menu(app) == 0
    assert not script.answers
    assert "A-new.mp4" in on_disk(app, A)


BRACKETS = "[bold]Rock[/] [red]live[/red] [1080p]"


async def test_names_with_brackets_on_the_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_fake_pipeline(monkeypatch)
    loud, quiet = chats(BRACKETS, "[b]quiet[/b]")
    histories = {
        loud.id: [video("[HD] one", file_name="[HD] one.mp4", size=10)],
        quiet.id: [video("Intro q", file_name="q.mp4", size=10)],
    }
    app = FakeApp(make_settings(tmp_path), FakeApi([loud, quiet], histories))
    await download(app, loud)
    await download(app, quiet)
    sync.state_path(meta(app, loud)).unlink()  # first update of an older channel: marked with *
    histories[loud.id].append(video("[HD] two", file_name="[HD] two [b].mp4", size=10))
    script = ScriptedPrompts(
        monkeypatch, [("select", "choose"), ("checkbox", lambda m, c: []), ("select", BACK)]
    )
    await sync_flow(app)
    assert not script.answers
    _, _, boxes = next(call for call in script.calls if call[0] == "checkbox")
    assert [c.title for c in boxes] == [f"{BRACKETS} — 1 new file (~10 B)"]
    assert choices_of(script) == ["Choose the channels to update", "↩  Back"]  # nothing ticked
    out = output(app)
    assert f"{BRACKETS} *" in out and "1 channel with nothing new: [b]quiet[/b]" in out
    assert "first update of a channel downloaded before updates existed" in out

    # The page itself, wide enough to read every cell.
    wide = make_console(300)
    flows = []
    from tgdl.ui.flows.sync import SyncFlow

    for found in sync.sync_channels(app.settings.export_dir):
        flow = SyncFlow(app, found)
        await flow.check()
        flows.append(flow)
    new = [f for f in flows if f.wanted]
    wide.print(overview(new, set(), [f.report for f in flows if not f.wanted], [], [BRACKETS]))
    page = console_text(wide)
    assert BRACKETS in page and "1 paused channel left out: [bold]Rock[/] [red]live[/red] [1080p]" in page
