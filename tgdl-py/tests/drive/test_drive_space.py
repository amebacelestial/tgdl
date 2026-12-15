"""The free-space check of a drive channel: the room is the account's quota, asked from the
fake Google Drive server, and only when the files go to the drive."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from drive_fakes import AppApi, FakeDrive
from rich.console import Console

from factories import CHAT_ID, video
from tgdl.app import App, NotEnoughSpaceError
from tgdl.config import Settings
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Message
from tgdl.remote.gdrive import CHUNK_UNIT
from tgdl.store.layout import META_DIR_NAME
from tgdl.store.manifest import Manifest
from tgdl.ui import prompts
from tgdl.ui.flows import ChannelFlow
from tgdl.ui.prompts import BACK

ABOUT = "/drive/v3/about"
SIZES = (300_000, 200_000)  # 500 000 bytes in all: 488.3 KB


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


def make_channel() -> tuple[list[Message], dict[int, bytes]]:
    messages = [video(f"File {n}\nSection A", size=size) for n, size in enumerate(SIZES, 1)]
    return messages, {m.id: bytes([n]) * m.media.size for n, m in enumerate(messages, 1) if m.media}


class DriveApp(App):
    """A real App with a fake Telegram API and the fake Google Drive as its store."""

    def __init__(self, root: Path, api: AppApi, drive: FakeDrive) -> None:
        console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None, record=True)
        settings = Settings(12345, "0" * 32, root=root, data_dir=root / "data", export_dir=root / "export")
        super().__init__(settings, console=console)
        self.fake_api = api
        self.fake_drive = drive
        self.interactive = False
        self.stores = 0

    async def api(self) -> Any:
        return self.fake_api

    def _new_store(self, settings: Settings) -> Any:
        self.stores += 1
        return self.fake_drive.client(settings.data_dir / f"login{self.stores}", chunk_size=CHUNK_UNIT)

    @property
    def output(self) -> str:
        return " ".join(self.console.export_text(clear=False).split())


def make_app(tmp_path: Path, drive: FakeDrive, *, to_drive: bool = True) -> DriveApp:
    messages, files = make_channel()
    app = DriveApp(tmp_path, AppApi(messages, files), drive)
    app.drive = to_drive
    return app


async def run_auto(app: DriveApp) -> Any:
    chat = await app.fake_api.get_chat(CHAT_ID)
    return await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True).run()


def uploads(drive: FakeDrive) -> int:
    return sum(1 for content in drive.tree().values() if content is not None)


async def test_auto_shows_the_free_space_of_the_account(drive: FakeDrive, tmp_path: Path) -> None:
    app = make_app(tmp_path, drive)  # 15 GB, 1 GB used
    outcome = await run_auto(app)
    assert outcome is not None and len(outcome.done) == 2 and uploads(drive) == 2
    assert "Free space: 14.0 GB on Google Drive" in app.output
    assert drive.count("GET", ABOUT) == 1


async def test_auto_does_not_start_when_the_account_lacks_room(drive: FakeDrive, tmp_path: Path) -> None:
    drive.quota_limit, drive.quota_usage = 1_000_000, 900_000
    app = make_app(tmp_path, drive)
    with pytest.raises(NotEnoughSpaceError) as refused:
        await run_auto(app)
    assert str(refused.value).startswith(
        "Not enough free space on Google Drive: 488.3 KB needed, 97.7 KB free, 390.6 KB missing. "
        "Nothing was downloaded."
    )
    assert drive.sessions == {} and drive.tree() == {}  # no upload, not even the folder
    manifest = Manifest.load(app.settings.export_dir / str(CHAT_ID) / META_DIR_NAME)
    assert manifest.remote_records == [] and not manifest.remote.get("folder_id")


async def test_an_account_without_a_limit_is_never_too_small(drive: FakeDrive, tmp_path: Path) -> None:
    drive.quota_limit = 0  # what Drive answers for unlimited storage
    app = make_app(tmp_path, drive)
    outcome = await run_auto(app)
    assert outcome is not None and uploads(drive) == 2
    assert "Free space: no limit reported by Google Drive" in app.output


async def test_a_quota_that_cannot_be_read_does_not_block(drive: FakeDrive, tmp_path: Path) -> None:
    drive.fail_next("GET", ABOUT, "404")
    app = make_app(tmp_path, drive)
    outcome = await run_auto(app)
    assert outcome is not None and len(outcome.done) == 2 and uploads(drive) == 2
    assert "Free space: could not be checked (Google Drive could not read the account" in app.output


async def test_a_local_download_never_asks_the_drive(drive: FakeDrive, tmp_path: Path) -> None:
    app = make_app(tmp_path, drive, to_drive=False)
    outcome = await run_auto(app)
    assert outcome is not None and len(outcome.done) == 2
    assert app.stores == 0 and drive.requests == []
    assert "Free space: " in app.output and "Google Drive" not in app.output


async def test_without_the_check_the_quota_is_not_asked(drive: FakeDrive, tmp_path: Path) -> None:
    drive.quota_limit, drive.quota_usage = 1_000_000, 900_000  # would be refused
    app = make_app(tmp_path, drive)
    app.space_check = False
    outcome = await run_auto(app)
    assert outcome is not None and uploads(drive) == 2
    assert drive.count("GET", ABOUT) == 0 and "Free space" not in app.output


async def test_the_summary_page_of_a_drive_channel(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    answers: list[Any] = ["all", False, "all", False, BACK]
    defaults: list[bool] = []

    async def select(message: str, *args: Any, **kwargs: Any) -> Any:
        return answers.pop(0)

    async def confirm(message: str, *, default: bool = True) -> bool:
        defaults.append(default)
        # The account fills up meanwhile: the next visit of the summary finds it nearly full.
        drive.quota_limit, drive.quota_usage = 1_000_000, 900_000
        return bool(answers.pop(0))

    async def text(message: str, *, default: str = "", **kwargs: Any) -> str:
        return default  # the suggested folder on the drive

    monkeypatch.setattr(prompts, "select", select)
    monkeypatch.setattr(prompts, "confirm", confirm)
    monkeypatch.setattr(prompts, "text", text)

    app = make_app(tmp_path, drive)  # 15 GB, 1 GB used
    app.interactive = True
    chat = await app.fake_api.get_chat(CHAT_ID)
    assert await ChannelFlow(app, chat, media_filter=MediaFilter.all()).run() is None
    assert answers == [] and defaults == [True, False]
    out = app.output
    assert "Free space 14.0 GB on Google Drive" in out
    assert "Free space 97.7 KB on Google Drive" in out
    assert "Not enough free space on Google Drive: 488.3 KB needed, 97.7 KB free, 390.6 KB missing." in out
    assert uploads(drive) == 0
