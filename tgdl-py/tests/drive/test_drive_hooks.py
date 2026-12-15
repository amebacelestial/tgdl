"""Hooks of a channel that goes to Google Drive: a ``file`` event per file recorded on the
drive (its id and viewing link, no local path), and the ``channel`` event with the folder."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from drive_fakes import AppApi, FakeDrive
from rich.console import Console

from factories import CHAT_ID, doc, video
from hook_fakes import FakeSpawn, install_hooks
from tgdl.app import App
from tgdl.config import Settings
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Message
from tgdl.remote.gdrive import CHUNK_UNIT
from tgdl.store.layout import META_DIR_NAME
from tgdl.store.manifest import Manifest
from tgdl.ui.flows import ChannelFlow


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


class DriveApp(App):
    """A real App with a fake Telegram API and the fake Google Drive as its store."""

    def __init__(self, root: Path, api: AppApi, drive: FakeDrive) -> None:
        console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None, record=True)
        settings = Settings(12345, "0" * 32, root=root, data_dir=root / "data", export_dir=root / "export")
        super().__init__(settings, console=console)
        self.fake_api = api
        self.fake_drive = drive
        self.interactive = False

    async def api(self) -> Any:
        return self.fake_api

    def _new_store(self, settings: Settings) -> Any:
        return self.fake_drive.client(settings.data_dir / "login", chunk_size=CHUNK_UNIT)


def channel_files() -> tuple[list[Message], dict[int, bytes]]:
    messages = [video("Episode 1\nSeason A", size=70_001), doc("Notes.pdf", "Notes\nSeason A", size=12_345)]
    return messages, {m.id: bytes([m.id % 251]) * m.media.size for m in messages if m.media}


async def test_drive_channel_events(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = channel_files()
    app = DriveApp(tmp_path, AppApi(messages, files), drive)
    app.drive = True
    spawn = FakeSpawn()
    install_hooks(app, spawn)
    chat = await app.fake_api.get_chat(CHAT_ID)
    outcome = await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True).run()
    assert outcome is not None and len(outcome.done) == 2
    assert app.hook_runner is not None
    await app.hook_runner.drain()

    manifest = Manifest.load(tmp_path / "export" / str(CHAT_ID) / META_DIR_NAME)
    recorded = {r.msg_id: r.remote_id for r in manifest.records}
    assert spawn.events() == ["file", "file", "channel"]
    for document in spawn.of("file"):
        assert document["destination"] == "drive"
        file = document["file"]
        assert file["path"] is None  # nothing of it is on this computer
        drive_part = file["drive"]
        assert drive_part["provider"] == "gdrive"
        assert drive_part["file_id"] == recorded[document["message"]["id"]]
        assert drive_part["url"] == f"https://drive.google.com/file/d/{drive_part['file_id']}/view"
        assert len(drive_part["md5"]) == 32
    (channel,) = spawn.of("channel")
    assert channel["drive"]["folder"] == "tgdl/Series"
    assert channel["drive"]["folder_id"] == manifest.remote["folder_id"]
    assert channel["drive"]["url"].startswith("https://drive.google.com/drive/folders/")
    assert {r["drive_file_id"] for r in spawn.lists[0]} == set(recorded.values())
    assert all(r["path"] is None for r in spawn.lists[0])
    assert "TGDL_FILE" not in spawn.requests[0].env and spawn.requests[0].env["TGDL_DRIVE_URL"]


async def test_a_run_stopped_by_a_google_limit(drive: FakeDrive, tmp_path: Path) -> None:
    """Only the files that were sent fire a file event; the channel event says why the run
    stopped, in the words the user was given."""
    messages = [video(f"Episode {n}\nSeason A", size=5_000 + n) for n in range(4)]
    files = {m.id: bytes([m.id % 251]) * m.media.size for m in messages if m.media}
    app = DriveApp(tmp_path, AppApi(messages, files), drive)
    app.settings.concurrency = 1
    app.drive = True
    spawn = FakeSpawn()
    install_hooks(app, spawn)
    drive.fail_next("POST", "/upload/drive/v3/files", "none", times=2)
    drive.fail_next("POST", "/upload/drive/v3/files", "403:dailyLimitExceeded")
    chat = await app.fake_api.get_chat(CHAT_ID)
    outcome = await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True).run()
    assert outcome is not None and outcome.stopped and len(outcome.done) == 2
    assert app.hook_runner is not None
    await app.hook_runner.drain()

    sent = {
        r.msg_id for r in Manifest.load(tmp_path / "export" / str(CHAT_ID) / META_DIR_NAME).remote_records
    }
    assert spawn.events() == ["file", "file", "channel"]
    assert {d["message"]["id"] for d in spawn.of("file")} == sent
    (channel,) = spawn.of("channel")
    assert channel["stopped"] == outcome.stopped
    assert channel["downloaded"]["count"] == 2 and channel["failed"]["count"] == 1
    assert channel["not_started"]["count"] == 1
