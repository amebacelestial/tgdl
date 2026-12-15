"""An export never writes over a downloaded file (`tgdl export`, every format)."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest
from ui_fakes import FakeApi, FakeApp, chats, install_fake_pipeline, make_settings

from factories import doc, text
from tgdl import cli
from tgdl.app.errors import AppError
from tgdl.models import EntryStatus
from tgdl.store.manifest import Manifest, ManifestRecord

CHATS = chats("Some channel")


@pytest.mark.parametrize(("fmt", "name"), [("md", "INDEX.md"), ("json", "index.json"), ("csv", "index.csv")])
async def test_a_download_where_an_export_writes_stops_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fmt: str, name: str
) -> None:
    install_fake_pipeline(monkeypatch)
    posted = doc(name, "A file the channel posted", size=12)
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS, {CHATS[0].id: [text("Hello"), posted]}))
    out = app.settings.export_dir / str(CHATS[0].id)
    out.mkdir(parents=True)
    # Downloaded to the top of the channel folder by an earlier version of tgdl, which did not
    # keep these names for the exports yet; the manifest records it there.
    (out / name).write_bytes(b"the download")
    manifest = Manifest.load(out / ".tgdl")
    manifest._records[posted.id] = ManifestRecord(posted.id, name, size=12, status=EntryStatus.DONE)
    manifest.save()
    args = argparse.Namespace(chat="Some channel", format=[fmt], refresh=False, strategy=None, types=None)
    with pytest.raises(AppError, match="downloaded file"):
        await cli.cmd_export(app, args)
    assert (out / name).read_bytes() == b"the download"
