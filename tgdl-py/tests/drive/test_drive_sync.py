"""`tgdl sync` on a channel that lives on Google Drive: the new files go to the channel's
folder on the drive, in the same folder structure, whatever this session's default is."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest
from drive_fakes import AppApi, FakeDrive
from rich.console import Console

from factories import CHAT_ID, doc, video
from tgdl import sync
from tgdl.app import App
from tgdl.config import Settings
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Message
from tgdl.remote.gdrive import CHUNK_UNIT
from tgdl.store.layout import META_DIR_NAME
from tgdl.store.manifest import Manifest
from tgdl.ui.flows import ChannelFlow, SyncStatus, sync_round
from tgdl.ui.prompts import BACK, PromptBack


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


def content(seed: int, size: int) -> bytes:
    return bytes((i * (seed % 89 + 5) + i // 173) % 256 for i in range(size))


class DriveApp(App):
    """A real App with a fake Telegram API and the fake Google Drive as its store."""

    def __init__(self, root: Path, api: AppApi, drive: FakeDrive) -> None:
        console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None, record=True)
        super().__init__(
            Settings(12345, "0" * 32, root=root, data_dir=root / "data", export_dir=root / "export"),
            console=console,
        )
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
        return self.console.export_text(clear=False)


def add(api: AppApi, message: Message) -> int:
    assert message.media is not None
    api.messages.append(message)
    api.files[message.id] = content(message.id, message.media.size)
    return message.id


def drive_files(drive: FakeDrive, out_dir: Path) -> dict[str, bytes]:
    """Files (not folders) below the channel's folder on the fake drive."""
    folder = Manifest.load(out_dir / META_DIR_NAME).remote["folder_id"]
    return {path: data for path, data in drive.tree(folder).items() if data is not None}


async def test_a_drive_channel_syncs_to_the_drive(drive: FakeDrive, tmp_path: Path) -> None:
    messages = [
        video("Episode 1\nSeason A", size=200_000),
        video("Episode 2\nSeason A", size=210_000),
        doc("Summary.pdf", "Summary\nSeason B", size=50_000),
    ]
    api = AppApi(messages, {m.id: content(m.id, m.media.size) for m in messages if m.media})
    first = DriveApp(tmp_path, api, drive)
    first.drive = True  # `tgdl download --drive --yes`
    flow = ChannelFlow(first, await api.get_chat(CHAT_ID), media_filter=MediaFilter.all(), auto=True)
    await flow.run()
    out_dir = tmp_path / "export" / str(CHAT_ID)
    before = drive_files(drive, out_dir)
    assert len(before) == 3

    new = add(api, video("Episode 3\nSeason B", size=220_000))
    app = DriveApp(tmp_path, api, drive)  # a later session: local by default
    app.drive = False  # even `--local`, or "destination": "local", does not move a drive channel
    (channel,) = [c for c in sync.sync_channels(app.settings.export_dir) if c.candidate]
    assert channel.on_drive and channel.destination == "Google Drive › tgdl/Series"

    (planned,) = await sync_round(app, [channel], dry_run=True)
    assert planned.status is SyncStatus.PLANNED and "to Google Drive › tgdl/Series" in app.output
    assert drive_files(drive, out_dir) == before

    (report,) = await sync_round(app, [channel])
    assert (report.status, report.downloaded) == (SyncStatus.UPDATED, 1)
    after = drive_files(drive, out_dir)
    added = {path: data for path, data in after.items() if path not in before}
    assert list(added.values()) == [api.files[new]]
    (path,) = added
    assert path.endswith(".mp4") and "/" in path  # into the folder structure, not loose
    # Nothing but tgdl's metadata on this computer.
    local = [p.relative_to(out_dir).as_posix() for p in out_dir.rglob("*") if p.is_file()]
    assert all(p.startswith(META_DIR_NAME + "/") for p in local)
    assert sync.load_state(out_dir / META_DIR_NAME).mark == new
    assert app.drive is False  # as it was


# ─── the folder on the drive is gone ──────────────────────────


async def on_the_drive(drive: FakeDrive, tmp_path: Path) -> tuple[AppApi, Path]:
    """A channel whose files were sent to the drive by `tgdl download --drive --yes`."""
    messages = [video("Episode 1\nSeason A", size=200_000), video("Episode 2\nSeason A", size=210_000)]
    api = AppApi(messages, {m.id: content(m.id, m.media.size) for m in messages if m.media})
    first = DriveApp(tmp_path, api, drive)
    first.drive = True
    await ChannelFlow(first, await api.get_chat(CHAT_ID), media_filter=MediaFilter.all(), auto=True).run()
    return api, tmp_path / "export" / str(CHAT_ID)


def folders(drive: FakeDrive) -> list[str]:
    return sorted(i for i, item in drive.items.items() if item["mimeType"].endswith("folder"))


def local_files(out_dir: Path) -> list[str]:
    """What is in the channel folder on this computer besides tgdl's metadata."""
    return [
        p.relative_to(out_dir).as_posix()
        for p in out_dir.rglob("*")
        if p.is_file() and META_DIR_NAME not in p.parts
    ]


def metadata(out_dir: Path) -> dict[str, bytes]:
    meta = out_dir / META_DIR_NAME
    return {name: (meta / name).read_bytes() for name in ("manifest.json", "sync.json")}


async def test_a_drive_channel_whose_folder_is_gone_fails_and_nothing_changes(
    drive: FakeDrive, tmp_path: Path
) -> None:
    """The folder was forgotten when it was found gone: a round with new files made a new one,
    a round without them left the channel looking like a channel on this computer, and the
    round after that downloaded the new files to the disk."""
    api, out_dir = await on_the_drive(drive, tmp_path)
    folder = Manifest.load(out_dir / META_DIR_NAME).remote["folder_id"]
    drive.items[folder]["trashed"] = True  # the user put it in the trash
    new = add(api, video("Episode 3\nSeason B", size=220_000))
    before, made = metadata(out_dir), folders(drive)

    app = DriveApp(tmp_path, api, drive)
    for dry_run in (True, False, False):
        (channel,) = [c for c in sync.sync_channels(app.settings.export_dir) if c.candidate]
        assert channel.on_drive
        (report,) = await sync_round(app, [channel], dry_run=dry_run)
        assert report.status is SyncStatus.FAILED and report.downloaded == 0
    assert report.error == (
        "The folder of this channel on Google Drive (tgdl/Series) is gone: it was deleted, or it is "
        "in the trash. Sync sends nothing and changes nothing for this channel until it is back: "
        "restore it on Google Drive, or open the channel in the menu to choose a folder again."
    )
    assert report.brief == "the folder of this channel on Google Drive is gone (see above)"
    assert metadata(out_dir) == before and folders(drive) == made and local_files(out_dir) == []
    assert "sent again" not in app.output

    drive.items[folder]["trashed"] = False  # restored
    (channel,) = [c for c in sync.sync_channels(app.settings.export_dir) if c.candidate]
    (report,) = await sync_round(app, [channel])
    assert (report.status, report.downloaded) == (SyncStatus.UPDATED, 1)
    assert Manifest.load(out_dir / META_DIR_NAME).remote["folder_id"] == folder
    assert api.files[new] in drive_files(drive, out_dir).values() and local_files(out_dir) == []


class Answers:
    """The menu's questions answered in order (`(kind, answer)`; an exception is raised)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answers: list[tuple[str, Any]]) -> None:
        from tgdl.ui import prompts

        self.left = list(answers)
        for kind in ("select", "confirm", "confirm_or_no", "text"):
            monkeypatch.setattr(prompts, kind, self._prompt(kind))
        monkeypatch.setattr(prompts, "pause", self._pause)

    def _prompt(self, kind: str) -> Any:
        async def answer(message: str, *args: Any, **kwargs: Any) -> Any:
            assert self.left and self.left[0][0] == kind, f"unexpected {kind}: {message!r}; left {self.left}"
            value = self.left.pop(0)[1]
            if isinstance(value, BaseException):
                raise value
            return value

        return answer

    async def _pause(self, *args: Any, **kwargs: Any) -> None:
        return None


async def test_a_drive_channel_stays_on_the_drive_whatever_the_menu_left(
    monkeypatch: pytest.MonkeyPatch, drive: FakeDrive, tmp_path: Path
) -> None:
    """The menu finds the folder gone and forgets it (its files will be sent again); the user
    backs out of choosing a new folder, or chooses one and says no. Sync must not take the
    channel for a channel on this computer."""
    from tgdl.app import HistoryMode

    api, out_dir = await on_the_drive(drive, tmp_path)
    folder = Manifest.load(out_dir / META_DIR_NAME).remote["folder_id"]
    drive.items[folder]["trashed"] = True
    add(api, video("Episode 3\nSeason B", size=220_000))
    chat = await api.get_chat(CHAT_ID)

    async def menu(*answers: tuple[str, Any]) -> DriveApp:
        Answers(monkeypatch, list(answers))
        app = DriveApp(tmp_path, api, drive)
        app.interactive, app.drive = True, False  # a menu on this computer's default
        await ChannelFlow(
            app, chat, media_filter=MediaFilter.all(), history_mode=HistoryMode.INCREMENTAL
        ).run()
        return app

    async def refused() -> None:
        app = DriveApp(tmp_path, api, drive)
        (channel,) = [c for c in sync.sync_channels(app.settings.export_dir) if c.candidate]
        assert channel.on_drive
        (report,) = await sync_round(app, [channel])
        assert report.status is SyncStatus.FAILED and "open the channel in the menu" in report.error
        assert local_files(out_dir) == []

    # Esc at the question of the folder.
    shown = await menu(("select", "all"), ("text", PromptBack()), ("select", BACK))
    assert "no longer exists on Google Drive" in shown.output
    assert Manifest.load(out_dir / META_DIR_NAME).remote == {"provider": "gdrive", "lost": "tgdl/Series"}
    await refused()
    # A folder chosen, then "no" at the confirmation.
    await menu(("select", "all"), ("text", "Elsewhere/Series"), ("confirm_or_no", False), ("select", BACK))
    assert Manifest.load(out_dir / META_DIR_NAME).remote == {
        "provider": "gdrive",
        "lost": "tgdl/Series",
        "wanted": "Elsewhere/Series",
    }
    await refused()
    # Downloaded at last: the channel has its new folder, and sync goes on there.
    await menu(("select", "all"), ("confirm_or_no", True), ("select", BACK))
    remote = Manifest.load(out_dir / META_DIR_NAME).remote
    assert remote["folder"] == "Elsewhere/Series" and remote["folder_id"] != folder and "lost" not in remote
    (channel,) = [
        c for c in sync.sync_channels(DriveApp(tmp_path, api, drive).settings.export_dir) if c.candidate
    ]
    (report,) = await sync_round(DriveApp(tmp_path, api, drive), [channel])
    assert report.status is SyncStatus.UP_TO_DATE and local_files(out_dir) == []
