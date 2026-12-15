"""Exports that keep themselves up to date: the exports a user made of a channel are made
again by tgdl whenever it changes what they describe (it downloads files, or moves them), with
the options they were made with; an export that does not exist is never made, and a file that
is not tgdl's export is never touched."""

from __future__ import annotations

import argparse
import json
import os
import signal
from pathlib import Path
from typing import Any

import pytest
from sync_helpers import A, clip, download, make_app, out_dir, post, says
from ui_fakes import FakeApp

from hook_fakes import FakeSpawn, install_hooks
from tgdl import cli
from tgdl.app import App
from tgdl.store import catalog

OLD = 1_000_000_000 * 10**9  # 2001, in nanoseconds


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    return make_app(monkeypatch, tmp_path)


async def export(app: App, *formats: str, strategy: str | None = None, types: list[str] | None = None) -> int:
    args = argparse.Namespace(
        chat="Channel A", format=list(formats), refresh=False, strategy=strategy, types=types
    )
    return await cli.cmd_export(app, args)


def index_md(app: App) -> str:
    return (out_dir(app) / "INDEX.md").read_text(encoding="utf-8")


def pages_text(app: App) -> str:
    folder = out_dir(app) / ".tgdl" / "html"
    return "".join(p.read_text(encoding="utf-8") for p in folder.glob("*.html"))


def records(app: App) -> dict[str, Any]:
    exports: dict[str, Any] = json.loads(
        (out_dir(app) / ".tgdl" / "exports.json").read_text(encoding="utf-8")
    )["exports"]
    return exports


def age(*paths: Path) -> None:
    for path in paths:
        os.utime(path, ns=(OLD, OLD))


async def test_exports_are_made_again_after_a_download(app: FakeApp) -> None:
    await download(app, A)
    assert await export(app, "md", "json", "csv", "html") == 0
    assert says(app, "tgdl updates INDEX.md, index.json, index.csv, CHANNEL.html by itself")
    assert set(records(app)) == {"md", "json", "csv", "html"}
    assert "A-new.mp4" not in index_md(app)
    post(app, clip("A-new.mp4", 30))
    await download(app, A)
    assert says(app, "Updating the exports of Channel A: INDEX.md, index.json, index.csv, CHANNEL.html")
    assert "A-new.mp4" in index_md(app)
    assert "A-new.mp4" in (out_dir(app) / "index.json").read_text(encoding="utf-8")
    assert "A-new.mp4" in (out_dir(app) / "index.csv").read_text(encoding="utf-8-sig")
    assert "A-new.mp4" in pages_text(app)


async def test_nothing_is_written_when_nothing_changed(app: FakeApp) -> None:
    await download(app, A)
    await export(app, "md", "html")
    age(out_dir(app) / "INDEX.md", out_dir(app) / "CHANNEL.html")
    await download(app, A)  # everything is there already
    assert (out_dir(app) / "INDEX.md").stat().st_mtime_ns == OLD
    assert (out_dir(app) / "CHANNEL.html").stat().st_mtime_ns == OLD
    assert not says(app, "Updating the exports")


async def test_an_export_that_does_not_exist_is_never_made(app: FakeApp) -> None:
    await download(app, A)
    post(app, clip("A-new.mp4"))
    await download(app, A)
    assert not (out_dir(app) / "INDEX.md").exists() and not (out_dir(app) / "CHANNEL.html").exists()
    await export(app, "md", "csv")
    (out_dir(app) / "INDEX.md").unlink()  # the user deletes one
    post(app, clip("A-newer.mp4"))
    await download(app, A)
    assert not (out_dir(app) / "INDEX.md").exists()
    assert "A-newer.mp4" in (out_dir(app) / "index.csv").read_text(encoding="utf-8-sig")
    assert set(records(app)) == {"csv"}


async def test_a_file_of_the_user_is_never_touched(app: FakeApp) -> None:
    await download(app, A)
    mine = out_dir(app) / "INDEX.md"
    mine.write_text("# my own notes\n", encoding="utf-8")  # never exported by tgdl
    post(app, clip("A-new.mp4"))
    await download(app, A)
    assert mine.read_text(encoding="utf-8") == "# my own notes\n"


async def test_an_export_the_user_edited_is_not_tgdls_any_more(app: FakeApp) -> None:
    await download(app, A)
    await export(app, "md", "csv")
    edited = index_md(app) + "\nMy notes about the channel.\n"
    (out_dir(app) / "INDEX.md").write_text(edited, encoding="utf-8")
    post(app, clip("A-new.mp4"))
    await download(app, A)
    assert index_md(app) == edited
    assert says(app, "INDEX.md was changed since tgdl wrote it, so tgdl no longer updates it")
    assert set(records(app)) == {"csv"}  # said once: it is not looked at again
    assert "A-new.mp4" in (out_dir(app) / "index.csv").read_text(encoding="utf-8-sig")


async def test_an_export_made_before_this_version_is_left_alone(app: FakeApp) -> None:
    """No record says what it was made with (an offline copy of the videos only, say): it is
    not made again with other options; exporting it once more makes it kept up to date."""
    await download(app, A)
    data, index = await cli._load_index(app, argparse.Namespace(chat="Channel A", strategy=None, types=None))
    catalog.export_all(index, data.out_dir, data.messages, data.info, formats=("md",), title=data.title)
    before = index_md(app)
    post(app, clip("A-new.mp4"))
    await download(app, A)
    assert index_md(app) == before


async def test_the_file_types_of_an_export_are_kept(app: FakeApp) -> None:
    await download(app, A)
    await export(app, "md", "html", types=["video"])
    assert "A-slides.pdf" not in index_md(app)
    post(app, clip("A-new.mp4"))
    await download(app, A)  # all types
    assert "A-new.mp4" in index_md(app) and "A-slides.pdf" not in index_md(app)
    assert records(app)["md"]["types"] == {"categories": ["video"], "extensions": []}


async def test_an_export_of_another_organization_keeps_it_and_one_of_the_channels_follows(
    app: FakeApp,
) -> None:
    await download(app, A)  # organized by caption
    await export(app, "md")
    await export(app, "csv", strategy="flat")  # another organization, on purpose
    assert records(app)["md"]["follows_channel"] and not records(app)["csv"]["follows_channel"]
    post(app, clip("A-new.mp4"))
    await download(app, A, strategy_id="flat")  # the channel's files now follow another one
    assert "Flat" in index_md(app)  # INDEX.md shows where the files are now
    csv_text = (out_dir(app) / "index.csv").read_text(encoding="utf-8-sig")
    assert "All files/A-new.mp4" in csv_text  # still the flat layout it was made with
    post(app, clip("A-newer.mp4"))
    await download(app, A, strategy_id="by_caption")
    assert "By Caption" in index_md(app)
    assert "All files/A-newer.mp4" in (out_dir(app) / "index.csv").read_text(encoding="utf-8-sig")


async def test_the_setting_turns_it_off(app: FakeApp) -> None:
    app.settings.refresh_exports = False
    await download(app, A)
    await export(app, "md")
    assert not says(app, "by itself")
    post(app, clip("A-new.mp4"))
    await download(app, A)
    assert "A-new.mp4" not in index_md(app)


async def test_an_export_that_fails_is_one_line_and_the_run_goes_on(
    app: FakeApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    await download(app, A)
    await export(app, "md", "csv")

    def disk_full(*args: Any, **kwargs: Any) -> Path:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(catalog, "export_markdown", disk_full)
    post(app, clip("A-new.mp4"))
    flow = await download(app, A)
    assert flow.outcomes and not flow.outcomes[-1].failed
    assert says(app, "Could not update INDEX.md: [Errno 28] No space left on device")
    assert "A-new.mp4" in (out_dir(app) / "index.csv").read_text(encoding="utf-8-sig")
    monkeypatch.undo()
    await download(app, A)  # the next run that records makes it again
    assert "A-new.mp4" in index_md(app)


async def test_ctrl_c_stops_the_refresh_and_nothing_else(
    app: FakeApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    spawn = FakeSpawn()
    install_hooks(app, spawn, {"channel": [os.sys.executable]})  # type: ignore[attr-defined]
    real_markdown = catalog.export_markdown

    def pressed_during_the_first(*args: Any, **kwargs: Any) -> Path:
        app.interrupts._on_signal(signal.SIGINT, None)  # Ctrl+C while INDEX.md is written
        return real_markdown(*args, **kwargs)

    async def main(a: App) -> int:
        await download(a, A)
        await export(a, "md", "html")
        monkeypatch.setattr(catalog, "export_markdown", pressed_during_the_first)
        post(app, clip("A-new.mp4"))
        await download(a, A)
        return 0

    assert await app.run(main) == 0  # the session goes on: not "Interrupted."
    assert "A-new.mp4" in index_md(app)  # the export under way was completed
    assert "A-new.mp4" not in pages_text(app)  # the next one was not started
    assert says(app, "Updating the exports was stopped (Ctrl+C): CHANNEL.html is not up to date yet")
    assert spawn.events()[-1] == "channel"  # the session's bookkeeping went on
    manifest = json.loads((out_dir(app) / ".tgdl" / "manifest.json").read_text(encoding="utf-8"))
    assert any(r["path"].endswith("A-new.mp4") for r in manifest["records"])
    monkeypatch.undo()
    await download(app, A)  # nothing new, but the copy is still behind: made now
    assert "A-new.mp4" in pages_text(app)


async def test_a_hook_sees_the_exports_of_now(app: FakeApp, monkeypatch: pytest.MonkeyPatch) -> None:
    from tgdl.hooks.runner import ChannelHooks

    spawn = FakeSpawn()
    install_hooks(app, spawn, {"channel": [os.sys.executable]})  # type: ignore[attr-defined]
    await download(app, A)
    await export(app, "md")
    seen: list[str] = []
    real_finish = ChannelHooks.finish

    def finish(self: ChannelHooks, **kwargs: Any) -> None:
        seen.append(index_md(app))
        real_finish(self, **kwargs)

    monkeypatch.setattr(ChannelHooks, "finish", finish)
    post(app, clip("A-new.mp4"))
    await download(app, A)
    assert seen and "A-new.mp4" in seen[-1]


async def test_a_tgdl_without_the_library_lock_does_not_refresh(app: FakeApp) -> None:
    from tgdl.store.lock import LOCK_FILE_NAME, drop, holding

    await download(app, A)
    await export(app, "md")
    post(app, clip("A-new.mp4"))
    data, index = await cli._load_index(app, argparse.Namespace(chat="Channel A", strategy=None, types=None))
    await download(app, A)
    lock = app.settings.data_dir / LOCK_FILE_NAME
    while holding(lock):
        drop(lock)
    app._session_lock = None
    before = index_md(app)
    (out_dir(app) / ".tgdl" / "exports.json").write_text(
        (out_dir(app) / ".tgdl" / "exports.json")
        .read_text(encoding="utf-8")
        .replace('"manifest": "', '"manifest": "x'),
        encoding="utf-8",
    )
    app.record(data, index)  # what changed is not refreshed by a process that does not hold the lock
    assert index_md(app) == before


async def test_exports_are_made_again_after_the_files_are_moved(
    app: FakeApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The channel page moves the downloaded files to another organization: INDEX.md (made
    with the channel's own) shows where they are now."""
    from ui_fakes import ScriptedPrompts

    from tgdl.app import HistoryMode
    from tgdl.indexer.filters import MediaFilter
    from tgdl.ui.flows import ChannelFlow
    from tgdl.ui.prompts import BACK

    await download(app, A)
    await export(app, "md")
    assert "All files" not in index_md(app)
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),
            ("select", "strategy"),
            ("select", 1),
            ("select", "reorganize"),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    await ChannelFlow(app, A, media_filter=MediaFilter.all()).run()
    assert not script.answers
    assert (out_dir(app) / "All files" / "A-one.mp4").is_file()
    assert "All files" in index_md(app) and "Flat" in index_md(app)
