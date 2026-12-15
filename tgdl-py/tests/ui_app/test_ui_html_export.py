"""The `html` export format from the command line and from the channel page (scripted)."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest
from ui_fakes import (
    FakeApi,
    FakeApp,
    ScriptedPrompts,
    chats,
    console_text,
    install_fake_pipeline,
    make_settings,
)

from factories import doc, text, video
from tgdl import cli
from tgdl.indexer.filters import MediaFilter
from tgdl.models import EntryStatus, Message
from tgdl.store.manifest import Manifest, ManifestRecord
from tgdl.ui.flows import ChannelFlow
from tgdl.ui.prompts import BACK

CHATS = chats("Podcast A")


def history() -> list[Message]:
    return [
        text("Welcome <b>to</b> the channel"),
        video("Intro episode", file_name="intro.mp4", size=120),
        doc("notes.pdf", "Notes", size=50),
    ]


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    install_fake_pipeline(monkeypatch)
    return FakeApp(make_settings(tmp_path), FakeApi(CHATS, {CHATS[0].id: history()}))


def out_dir(app: FakeApp) -> Path:
    return app.settings.export_dir / str(CHATS[0].id)


async def test_export_command_writes_the_offline_copy(app: FakeApp) -> None:
    args = argparse.Namespace(chat="Podcast A", format=["html"], refresh=False, strategy=None, types=None)
    assert await cli.cmd_export(app, args) == 0
    entry = out_dir(app) / "CHANNEL.html"
    assert entry.is_file()
    assert (out_dir(app) / ".tgdl" / "html" / "search.html").is_file()
    assert "Welcome &lt;b&gt;to&lt;/b&gt; the channel" in "".join(
        p.read_text(encoding="utf-8") for p in (out_dir(app) / ".tgdl" / "html").glob("20*.html")
    )
    shown = console_text(app.console)
    assert "html:" in shown and "CHANNEL.html" in shown


async def test_export_command_all_formats(app: FakeApp) -> None:
    args = argparse.Namespace(
        chat="Podcast A", format=list(cli.EXPORT_FORMATS), refresh=False, strategy=None, types=None
    )
    assert await cli.cmd_export(app, args) == 0
    for name in ("INDEX.md", "index.json", "index.csv", "CHANNEL.html"):
        assert (out_dir(app) / name).is_file(), name


async def test_files_of_other_types_are_shown_where_they_were_downloaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    messages = history()
    notes = messages[2]
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS, {CHATS[0].id: messages}))
    out = out_dir(app)
    (out / "Notes").mkdir(parents=True)
    (out / "Notes" / "notes.pdf").write_bytes(b"x" * 50)  # downloaded in an earlier run
    manifest = Manifest.load(out / ".tgdl")
    record = ManifestRecord(notes.id, "Notes/notes.pdf", size=50, status=EntryStatus.DONE)
    manifest._records[notes.id] = record
    manifest.save()
    args = argparse.Namespace(
        chat="Podcast A", format=["html"], refresh=False, strategy=None, types=["video"]
    )
    assert await cli.cmd_export(app, args) == 0
    pages = "".join(p.read_text(encoding="utf-8") for p in (out / ".tgdl" / "html").glob("20*.html"))
    post = pages.split(f'id="m{notes.id}"', 1)[1].split("</article>", 1)[0]
    assert 'href="../../Notes/notes.pdf"' in post
    assert "not downloaded" not in post


def offered(expected: list[str]) -> Any:
    def answer(message: str, choices: Any) -> list[str]:
        values = [c.value for c in choices]
        assert "html" in values
        assert [c.value for c in choices if c.checked] == ["md"]  # the default is unchanged
        return expected

    return answer


async def test_the_channel_page_offers_the_offline_copy(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    script = ScriptedPrompts(
        monkeypatch, [("select", "export"), ("checkbox", offered(["html"])), ("select", BACK)]
    )
    await ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all()).run()
    assert not script.answers
    assert (out_dir(app) / "CHANNEL.html").is_file()
    assert not (out_dir(app) / "INDEX.md").exists()
    assert "html:" in console_text(app.console)


async def test_a_page_of_the_user_is_not_replaced(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    out_dir(app).mkdir(parents=True)
    (out_dir(app) / "CHANNEL.html").write_text("mine", encoding="utf-8")
    script = ScriptedPrompts(monkeypatch, [("select", "export"), ("checkbox", ["html"]), ("select", BACK)])
    await ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all()).run()
    assert not script.answers
    assert (out_dir(app) / "CHANNEL.html").read_text(encoding="utf-8") == "mine"
    shown = console_text(app.console)
    assert "The export stopped" in shown and "was not written by tgdl" in shown
