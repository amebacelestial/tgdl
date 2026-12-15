"""The exports of a channel sent to Google Drive live in its folder on this computer (with tgdl's
own records), describe the files on the drive, and are kept up to date the same way."""

from __future__ import annotations

from pathlib import Path

import pytest
from drive_fakes import AppApi, FakeDrive
from test_drive_hooks import DriveApp, channel_files

from factories import CHAT_ID
from tgdl.indexer.filters import MediaFilter
from tgdl.store.layout import META_DIR_NAME
from tgdl.store.manifest import Manifest
from tgdl.ui.flows import ChannelFlow


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


async def test_the_exports_of_a_drive_channel_are_kept_up_to_date(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = channel_files()
    first, later = messages
    api = AppApi([first], files)
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    app.lock_session()  # what a session that talks to Telegram holds
    chat = await api.get_chat(CHAT_ID)
    flow = ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True)
    await flow.run()
    assert flow.data is not None and flow.index is not None
    folder = tmp_path / "export" / str(CHAT_ID)
    app.export(flow.data, flow.index, ["md", "html"], MediaFilter.all())
    assert "Notes.pdf" not in (folder / "INDEX.md").read_text(encoding="utf-8")
    strategy = app._drive[CHAT_ID].strategy
    api.messages.append(later)
    outcome = await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True).run()
    assert outcome is not None and len(outcome.done) == 1
    index_md = (folder / "INDEX.md").read_text(encoding="utf-8")
    assert "✅ 0002. Notes.pdf" in index_md  # uploaded: done, although nothing is on this computer
    notes = next(r for r in Manifest.load(folder / META_DIR_NAME).records if r.msg_id == later.id)
    pages = "".join(p.read_text(encoding="utf-8") for p in (folder / ".tgdl" / "html").glob("*.html"))
    assert f"https://drive.google.com/file/d/{notes.remote_id}/view" in pages
    assert app._drive[CHAT_ID].strategy == strategy  # the refresh changed nothing of the session
    app.unlock_session()
