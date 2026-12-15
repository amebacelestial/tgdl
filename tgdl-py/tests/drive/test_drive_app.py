"""Drive mode through the real `App` and `ChannelFlow`: fake Telegram on one side, the fake
Google Drive server on the other."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from drive_fakes import AppApi, FakeDrive
from rich.console import Console

from factories import CHAT_ID, doc, video
from tgdl.app import PATCHED_TDLIB_HELP, App, AppError, HistoryMode
from tgdl.config import Settings
from tgdl.indexer.filters import MediaFilter
from tgdl.models import EntryStatus, Message
from tgdl.remote.gdrive import CHUNK_UNIT
from tgdl.store.layout import META_DIR_NAME
from tgdl.store.manifest import Manifest
from tgdl.ui.flows import ChannelFlow


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


def content(seed: int, size: int) -> bytes:
    return bytes((i * (seed % 97 + 3) + i // 211) % 256 for i in range(size))


def make_channel(count: int = 5) -> tuple[list[Message], dict[int, bytes]]:
    """Videos in two seasons (section lines in the captions) plus one PDF."""
    messages: list[Message] = []
    for i in range(count):
        season = "Season A" if i < 3 else "Season B"
        messages.append(video(f"Episode {i + 1}\n{season}", size=300_000 + 7_001 * i))
    messages.append(doc("Summary.pdf", "Summary\nSeason B", size=123_456))
    return messages, {m.id: content(m.id, m.media.size) for m in messages if m.media}


class DriveApp(App):
    """A real App with a fake Telegram API and the fake Google Drive as its store."""

    def __init__(self, root: Path, api: AppApi, drive: FakeDrive, **settings: Any) -> None:
        console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None, record=True)
        super().__init__(
            Settings(
                12345, "0" * 32, root=root, data_dir=root / "data", export_dir=root / "export", **settings
            ),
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


async def run_download(app: DriveApp):
    chat = await app.fake_api.get_chat(CHAT_ID)
    flow = ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True)
    outcome = await flow.run()
    return flow, outcome


def uploaded(drive: FakeDrive, flow: ChannelFlow) -> dict[str, bytes | None]:
    """Files (not folders) below the channel's folder on the fake drive."""
    manifest = Manifest.load(flow.data.out_dir / META_DIR_NAME)
    return {p: c for p, c in drive.tree(manifest.remote["folder_id"]).items() if c is not None}


def expected_tree(flow: ChannelFlow, files: dict[int, bytes]) -> dict[str, bytes]:
    out_dir = flow.data.out_dir
    return {e.path.relative_to(out_dir).as_posix(): files[e.msg.id] for e in flow.index.entries}


def local_files(out_dir: Path) -> list[str]:
    return sorted(p.relative_to(out_dir).as_posix() for p in out_dir.rglob("*") if p.is_file())


async def test_download_streams_the_channel_to_the_drive(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = make_channel()
    app = DriveApp(tmp_path, AppApi(messages, files), drive)
    app.drive = True
    flow, outcome = await run_download(app)

    assert outcome is not None and not outcome.failed and len(outcome.done) == 6
    assert uploaded(drive, flow) == expected_tree(flow, files)
    assert len({p.rsplit("/", 1)[0] for p in uploaded(drive, flow)}) >= 2  # the folder structure is kept
    assert "tgdl/Series" in sorted(drive.tree())
    # Locally there is only tgdl's metadata: no media, no .part files.
    assert all(p.startswith(META_DIR_NAME + "/") for p in local_files(flow.data.out_dir))
    assert not (tmp_path / "data" / "tdlib").exists()

    manifest = Manifest.load(flow.data.out_dir / META_DIR_NAME)
    assert manifest.remote["provider"] == "gdrive"
    assert manifest.remote["folder"] == "tgdl/Series"
    assert len(manifest.remote_records) == 6
    assert all(r.status is EntryStatus.DONE and len(r.md5) == 32 for r in manifest.records)
    assert "Destination: Google Drive › tgdl/Series" in app.output


async def test_second_run_sends_nothing_and_new_messages_only_are_sent(
    drive: FakeDrive, tmp_path: Path
) -> None:
    messages, files = make_channel()
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    await run_download(app)
    reads = len(api.reads)
    sessions = len(drive.sessions)

    # A new session without --drive: the channel is remembered as a drive channel.
    again = DriveApp(tmp_path, api, drive)
    flow, outcome = await run_download(again)
    assert flow.data.drive is True
    assert outcome is None
    assert "already downloaded" in again.output
    assert (len(api.reads), len(drive.sessions)) == (reads, sessions)

    new = video("Episode 9\nSeason B", size=222_222)
    api.messages.append(new)
    api.files[new.id] = content(new.id, 222_222)
    third = DriveApp(tmp_path, api, drive)
    flow, outcome = await run_download(third)
    assert outcome is not None and [e.msg.id for e in outcome.done] == [new.id]
    assert len(drive.sessions) == sessions + 1
    assert uploaded(drive, flow) == expected_tree(flow, api.files)


async def test_interrupted_run_keeps_what_was_uploaded(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = make_channel()
    api = AppApi(messages, files)
    broken = messages[4].id
    from tgdl.tdlib.client import TdError

    api.errors[(broken, 0)] = [TdError(400, "FILE_REFERENCE_EXPIRED")] * 10
    app = DriveApp(tmp_path, api, drive, retries=0)
    app.drive = True
    flow, outcome = await run_download(app)
    assert outcome is not None and list(outcome.failed) == [broken]
    assert len(Manifest.load(flow.data.out_dir / META_DIR_NAME).remote_records) == 5

    api.errors.clear()
    flow, outcome = await run_download(DriveApp(tmp_path, api, drive))
    assert outcome is not None and [e.msg.id for e in outcome.done] == [broken]
    assert uploaded(drive, flow) == expected_tree(flow, files)


async def test_verify_finds_missing_and_different_files(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = make_channel()
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    flow, _ = await run_download(app)
    data, index = flow.data, flow.index

    report = await app.verify_entries(data, index.entries)
    assert (len(report.ok), report.partial, report.missing) == (6, [], [])

    manifest = Manifest.load(data.out_dir / META_DIR_NAME)
    gone, changed = manifest.get(messages[0].id), manifest.get(messages[1].id)
    drive.items[gone.remote_id]["trashed"] = True  # deleted by hand on the drive
    drive.items[changed.remote_id]["content"] = b"something else"  # replaced by hand

    checker = DriveApp(tmp_path, api, drive)
    data = await checker.load_channel(await api.get_chat(CHAT_ID))
    index = checker.build_index(data, flow.index.strategy, MediaFilter.all(), flow.candidates)
    report = await checker.verify_entries(data, index.entries)
    assert [e.msg.id for e in report.missing] == [messages[0].id]
    assert [e.msg.id for e in report.partial] == [messages[1].id]
    assert report.actual_sizes[messages[1].id] == len(b"something else")
    assert len(report.ok) == 4

    reset = await checker.reset_partial(data, report.partial)
    assert [e.msg.id for e in reset] == [messages[1].id]
    assert drive.items[changed.remote_id]["trashed"] is True
    pending = [e for e in index.entries if e.status is EntryStatus.PENDING]
    assert sorted(e.msg.id for e in pending) == sorted([messages[0].id, messages[1].id])
    outcome = await checker.download(CHAT_ID, pending)
    assert not outcome.failed and len(outcome.done) == 2
    assert uploaded(drive, flow) == expected_tree(flow, files)


async def test_deleted_channel_folder_is_sent_again(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = make_channel()
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    flow, _ = await run_download(app)
    old_folder = Manifest.load(flow.data.out_dir / META_DIR_NAME).remote["folder_id"]
    drive.items[old_folder]["trashed"] = True

    again = DriveApp(tmp_path, api, drive)
    flow, outcome = await run_download(again)
    assert "no longer exists on Google Drive" in again.output
    assert outcome is not None and len(outcome.done) == 6
    assert Manifest.load(flow.data.out_dir / META_DIR_NAME).remote["folder_id"] != old_folder
    assert uploaded(drive, flow) == expected_tree(flow, files)


async def test_files_under_another_layout_are_not_sent_again(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = make_channel()
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    flow, _ = await run_download(app)
    before = uploaded(drive, flow)
    used = flow.index.strategy.strategy
    other = next(c for c in flow.candidates if c.strategy != used)

    again = DriveApp(tmp_path, api, drive)
    data = await again.load_channel(await api.get_chat(CHAT_ID))
    index = again.build_index(data, other, MediaFilter.all(), flow.candidates)
    assert all(e.status is EntryStatus.DONE for e in index.entries)
    assert "stored under another layout" in again.output
    again.record(data, index)
    manifest = Manifest.load(data.out_dir / META_DIR_NAME)
    assert manifest.strategy == used  # the records still describe where the files really are
    assert sorted(r.path for r in manifest.records) == sorted(before)


async def test_two_channels_with_the_same_title_get_separate_folders(
    drive: FakeDrive, tmp_path: Path
) -> None:
    messages, files = make_channel(2)
    app = DriveApp(tmp_path, AppApi(messages, files), drive)
    app.drive = True
    await run_download(app)

    import dataclasses

    other_chat = CHAT_ID - 1
    twins = [dataclasses.replace(m, chat_id=other_chat) for m in messages]
    twin_api = AppApi(twins, files)
    twin_app = DriveApp(tmp_path, twin_api, drive)
    twin_app.drive = True
    chat = await twin_api.get_chat(other_chat)
    await ChannelFlow(twin_app, chat, media_filter=MediaFilter.all(), auto=True).run()
    assert sorted(drive.children(drive.children()["tgdl"]["id"])) == ["Series", f"Series [{other_chat}]"]


DAILY_LIMIT_STOP = (
    "The uploads were stopped: Google Drive could not start an upload: the Google Cloud project of the "
    "drive login reached the daily request limit set for it (its Queries per day quota in the Google "
    "Cloud console: raise it there, or try again tomorrow) (a Google limit: Daily Limit Exceeded). "
    "2 of 6 files were sent; the other 4 were not."
)


async def test_a_limit_of_google_stops_the_uploads_with_one_message(drive: FakeDrive, tmp_path: Path) -> None:
    from tgdl.app import EXIT_ERROR
    from tgdl.ui.flows.download import DownloadOptions, download_sources

    messages, files = make_channel()
    app = DriveApp(tmp_path, AppApi(messages, files), drive, concurrency=1)
    app.drive = True
    drive.fail_next("POST", "/upload/drive/v3/files", "none", times=2)
    drive.fail_next("POST", "/upload/drive/v3/files", "403:dailyLimitExceeded")
    options = DownloadOptions(media_filter=MediaFilter.all(), yes=True)
    assert await download_sources(app, [str(CHAT_ID)], options) == EXIT_ERROR

    text = " ".join(app.output.split())
    assert text.count(DAILY_LIMIT_STOP) == 1
    # Besides that line, only the one file that met the limit says it (as it fails, and in the
    # table of failures): the four others were not tried.
    assert text.count("Daily Limit Exceeded") == 3 and text.count("✖ ") == 2
    assert drive.count("POST", "/upload/drive/v3/files") == 3
    manifest = Manifest.load(tmp_path / "export" / str(CHAT_ID) / META_DIR_NAME)
    assert len(manifest.remote_records) == 2


async def test_after_a_limit_of_google_the_page_offers_no_retry(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgdl.ui.prompts import BACK

    messages, files = make_channel()
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive, concurrency=1)
    app.drive = True
    app.set_drive_folder(await channel(app), "Shows/Mine")
    drive.fail_next("POST", "/upload/drive/v3/files", "none", times=2)
    drive.fail_next("POST", "/upload/drive/v3/files", "403:dailyLimitExceeded")
    # A retry would meet the same limit: after the run there is only the channel page.
    answers = [("select", HistoryMode.CACHE), ("select", "all"), ("confirm", True), ("select", BACK)]
    asked = queued(monkeypatch, answers)
    outcome = await ChannelFlow(app, await api.get_chat(CHAT_ID), media_filter=MediaFilter.all()).run()

    assert outcome is not None and outcome.stopped and len(outcome.done) == 2
    assert [kind for kind, _ in asked] == ["select", "select", "confirm", "select"]
    lines = [" ".join(line.split()) for line in app.output.splitlines()]
    note = next(i for i, line in enumerate(lines) if line.startswith("✔ 2 files sent to the drive"))
    assert lines[note].endswith("✖ 1 failed · 3 not started")
    assert lines[note + 1].startswith(DAILY_LIMIT_STOP[:60])


async def test_stock_tdlib_is_refused_with_instructions(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = make_channel(1)
    api = AppApi(messages, files)
    api.remote_read = False
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    with pytest.raises(AppError) as info:
        await run_download(app)
    assert str(info.value) == PATCHED_TDLIB_HELP
    assert drive.tree() == {}


async def test_missing_setup_and_missing_login_explain_what_to_do(tmp_path: Path) -> None:
    app = App(
        Settings(1, "x" * 32, root=tmp_path, data_dir=tmp_path / "data", export_dir=tmp_path / "export")
    )
    assert not app.drive_logged_in
    with pytest.raises(AppError, match="OAuth client ID"):
        await app.remote_store()
    client = app.settings.drive_client_path
    client.parent.mkdir(parents=True)
    client.write_text(json.dumps({"installed": {"client_id": "abc"}}), encoding="utf-8")
    with pytest.raises(AppError, match="tgdl drive login"):
        await app.remote_store()
    assert app.drive_logout() is False


async def test_local_mode_is_untouched_by_default(tmp_path: Path) -> None:
    app = App(
        Settings(1, "x" * 32, root=tmp_path, data_dir=tmp_path / "data", export_dir=tmp_path / "export")
    )
    assert app.drive_requested is False
    app.settings.destination = "drive"
    assert app.drive_requested is True
    app.drive = False  # --local wins over the setting
    assert app.drive_requested is False


# ─── menu and command line ────────────────────────────────────


def scripted(monkeypatch: pytest.MonkeyPatch, **answers: Any) -> list[tuple[str, str]]:
    """Answer `prompts.select` / `prompts.confirm` with fixed values; returns the questions asked."""
    from tgdl.ui import prompts

    asked: list[tuple[str, str]] = []

    def make(kind: str):
        async def fake(message: str, *args: Any, **kwargs: Any) -> Any:
            asked.append((kind, message))
            if kind not in answers:
                raise AssertionError(f"unexpected {kind} prompt: {message!r}")
            return answers[kind]

        return fake

    async def pause(*args: Any, **kwargs: Any) -> None:
        asked.append(("pause", ""))

    for kind in ("select", "confirm"):
        monkeypatch.setattr(prompts, kind, make(kind))
    monkeypatch.setattr(prompts, "pause", pause)  # pages that only wait for a key
    return asked


def logged_in_app(tmp_path: Path, drive: FakeDrive) -> DriveApp:
    """A DriveApp whose settings folder holds a client file and a saved login."""
    messages, files = make_channel(1)
    app = DriveApp(tmp_path, AppApi(messages, files), drive)
    folder = app.settings.drive_dir
    folder.mkdir(parents=True)
    app.settings.drive_client_path.write_text(
        json.dumps({"installed": {"client_id": "abc"}}), encoding="utf-8"
    )
    app.settings.drive_token_path.write_text("{}", encoding="utf-8")
    return app


async def test_menu_asks_for_the_destination_only_when_logged_in(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgdl.ui.flows import choose_destination

    messages, files = make_channel(1)
    plain = DriveApp(tmp_path / "plain", AppApi(messages, files), drive)
    asked = scripted(monkeypatch)
    await choose_destination(plain)  # no login saved: no question, local as before
    assert asked == [] and plain.drive is None and plain.drive_requested is False

    app = logged_in_app(tmp_path / "logged", drive)
    asked = scripted(monkeypatch, select="drive")
    await choose_destination(app)
    assert [kind for kind, _ in asked] == ["select"] and app.drive is True
    await choose_destination(app)  # decided once per session
    assert len(asked) == 1

    decided = logged_in_app(tmp_path / "decided", drive)
    decided.drive = False  # --local on the command line
    asked = scripted(monkeypatch)
    await choose_destination(decided)
    assert asked == [] and decided.drive is False


async def test_drive_menu_shows_setup_help_account_and_logout(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgdl.ui.flows import drive_flow

    messages, files = make_channel(1)
    fresh = DriveApp(tmp_path / "fresh", AppApi(messages, files), drive)
    asked = scripted(monkeypatch)
    await drive_flow(fresh)
    assert "OAuth client ID" in fresh.output and "client_secret.json" in fresh.output.replace("\n", "")
    assert asked == [("pause", "")]  # the instructions stay on the page until a key is pressed

    app = logged_in_app(tmp_path / "logged", drive)
    scripted(monkeypatch, select="logout")
    await drive_flow(app)
    assert "✔ Google Drive: Test User <user@example.com>" in app.output
    assert "free of" in app.output and "tgdl/<channel title>" in app.output
    assert "Drive login removed" in app.output
    assert not app.settings.drive_token_path.exists() and not app.drive_logged_in


async def test_drive_status_command(drive: FakeDrive, tmp_path: Path) -> None:
    from tgdl.cli import build_parser, cmd_drive

    args = build_parser().parse_args(["drive", "status"])
    messages, files = make_channel(1)
    fresh = DriveApp(tmp_path / "fresh", AppApi(messages, files), drive)
    assert await cmd_drive(fresh, args) == 1
    assert "Google Drive is not set up yet" in fresh.output

    app = logged_in_app(tmp_path / "logged", drive)
    assert await cmd_drive(app, args) == 0
    assert "✔ Google Drive: Test User <user@example.com>" in app.output
    assert "default destination: local" in app.output
    assert await cmd_drive(app, build_parser().parse_args(["drive", "logout"])) == 0
    assert await cmd_drive(app, args) == 1
    assert "Not logged in to Google Drive" in app.output


# ─── the channel's folder on the drive ────────────────────────


def queued(monkeypatch: pytest.MonkeyPatch, answers: list[tuple[str, Any]]) -> list[tuple[str, str]]:
    """Answer the prompts in order (`(kind, answer)`; an exception is raised); returns what
    was asked, with the default a text prompt offered."""
    from tgdl.ui import prompts

    asked: list[tuple[str, str]] = []
    left = list(answers)

    def make(kind: str):
        async def fake(message: str, *args: Any, **kwargs: Any) -> Any:
            asked.append((kind, f"{message} [{kwargs['default']}]" if kind == "text" else message))
            if not left or left[0][0] != kind:
                raise AssertionError(f"unexpected {kind} prompt: {message!r}; left: {left}")
            answer = left.pop(0)[1]
            if isinstance(answer, BaseException):
                raise answer
            return answer

        return fake

    async def pause(*args: Any, **kwargs: Any) -> None:
        asked.append(("pause", ""))

    for kind in ("select", "confirm", "text"):
        monkeypatch.setattr(prompts, kind, make(kind))
    monkeypatch.setattr(prompts, "pause", pause)
    return asked


async def channel(app: DriveApp):
    return await app.load_channel(await app.fake_api.get_chat(CHAT_ID))


def remote_of(app: DriveApp) -> dict[str, Any]:
    return Manifest.load(app.settings.export_dir / str(CHAT_ID) / META_DIR_NAME).remote


async def test_a_chosen_folder_is_where_the_channel_goes(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = make_channel()
    app = DriveApp(tmp_path, AppApi(messages, files), drive)
    app.drive = True
    data = await channel(app)
    assert app.drive_folder(data) == "tgdl/Series" and not app.drive_folder_chosen(data)

    assert app.set_drive_folder(data, " Shows / Design/My series ") == "Shows/Design/My series"
    assert app.drive_folder(data) == "Shows/Design/My series"
    assert app.drive_folder_chosen(data) and not app.drive_folder_created(data)
    assert app.destination_label(data) == "Google Drive › Shows/Design/My series"
    assert drive.tree() == {}  # nothing is created before the first file is sent

    flow, outcome = await run_download(app)
    assert outcome is not None and len(outcome.done) == 6
    assert uploaded(drive, flow) == expected_tree(flow, files)
    assert sorted(drive.children()) == ["Shows"]  # and no generic "tgdl" folder
    assert "Shows/Design/My series" in drive.tree()
    remote = remote_of(app)
    assert remote["folder"] == remote["wanted"] == "Shows/Design/My series" and remote["folder_id"]
    assert app.drive_folder_created(flow.data)
    assert "Destination: Google Drive › Shows/Design/My series" in app.output


async def test_a_folder_name_with_brackets_is_shown_as_it_is(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = make_channel(1)
    app = DriveApp(tmp_path, AppApi(messages, files), drive)
    app.drive = True
    app.set_drive_folder(await channel(app), "[videos]/[legendado] Viagem")
    _, outcome = await run_download(app)
    assert outcome is not None and "[videos]/[legendado] Viagem" in drive.tree()
    # "[legendado]" is not rich markup: the name is printed whole.
    assert "Destination: Google Drive › [videos]/[legendado] Viagem" in app.output


async def test_the_folder_cannot_be_changed_once_files_were_sent(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = make_channel(1)
    app = DriveApp(tmp_path, AppApi(messages, files), drive)
    app.drive = True
    flow, _ = await run_download(app)
    assert app.set_drive_folder(flow.data, "TGDL/series") == "tgdl/Series"  # the same folder: fine
    with pytest.raises(AppError, match="already on the drive, in tgdl/Series"):
        app.set_drive_folder(flow.data, "Somewhere/Else")
    assert remote_of(app)["folder"] == "tgdl/Series"
    with pytest.raises(AppError, match="not a folder path"):
        app.set_drive_folder(flow.data, "a//b")


async def test_a_chosen_folder_is_created_again_after_it_was_deleted(
    drive: FakeDrive, tmp_path: Path
) -> None:
    messages, files = make_channel(2)
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    app.set_drive_folder(await channel(app), "Shows/Mine")
    await run_download(app)
    first = remote_of(app)["folder_id"]
    drive.items[first]["trashed"] = True

    again = DriveApp(tmp_path, api, drive)
    again.drive = True
    flow, outcome = await run_download(again)
    assert outcome is not None and len(outcome.done) == 3
    remote = remote_of(again)
    assert remote["folder"] == "Shows/Mine" and remote["folder_id"] != first
    assert uploaded(drive, flow) == expected_tree(flow, files)
    assert "tgdl" not in drive.children()


async def test_the_folder_of_another_channel_is_refused(drive: FakeDrive, tmp_path: Path) -> None:
    import dataclasses

    messages, files = make_channel(1)
    app = DriveApp(tmp_path, AppApi(messages, files), drive)
    app.drive = True
    app.set_drive_folder(await channel(app), "Shows/Shared")  # chosen, not even created yet

    other_chat = CHAT_ID - 1
    twin_api = AppApi([dataclasses.replace(m, chat_id=other_chat) for m in messages], files)
    twin = DriveApp(tmp_path, twin_api, drive)
    twin.drive = True
    data = await twin.load_channel(await twin_api.get_chat(other_chat))
    assert twin.drive_folders_in_use(skip=other_chat) == [("Shows/Shared", str(CHAT_ID))]
    with pytest.raises(AppError, match="already the drive folder of another channel"):
        twin.set_drive_folder(data, "shows/shared")
    assert twin.set_drive_folder(data, "Shows/Other") == "Shows/Other"


async def test_choosing_a_folder_does_not_make_the_channel_a_drive_channel(
    drive: FakeDrive, tmp_path: Path
) -> None:
    messages, files = make_channel(1)
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    app.set_drive_folder(await channel(app), "Shows/Later")

    local = DriveApp(tmp_path, api, drive)  # a later session that does not ask for the drive
    data = await channel(local)
    assert data.drive is False and local.destination_label(data) == str(data.out_dir)


async def test_drive_folder_option_of_the_command_line(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files = make_channel(1)
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive)
    app.drive, app.drive_folder_choice = True, "Shows/From CLI"
    flow, outcome = await run_download(app)
    assert outcome is not None and len(outcome.done) == 2
    assert remote_of(app)["folder"] == "Shows/From CLI"
    assert uploaded(drive, flow) == expected_tree(flow, files)

    same = DriveApp(tmp_path, api, drive)
    same.drive, same.drive_folder_choice = True, "Shows/From CLI"
    await run_download(same)  # the same folder again: nothing to complain about

    moved = DriveApp(tmp_path, api, drive)
    moved.drive, moved.drive_folder_choice = True, "Shows/Elsewhere"
    with pytest.raises(AppError, match="already on the drive, in Shows/From CLI"):
        await run_download(moved)


async def test_the_folder_is_asked_before_the_first_file_is_sent(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgdl.ui.prompts import BACK, PromptBack

    messages, files = make_channel(1)
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    chat = await api.get_chat(CHAT_ID)
    asked = queued(
        monkeypatch,
        [
            ("select", "all"),
            ("text", PromptBack()),  # Esc at the folder question: back to the channel, nothing sent
            ("select", "all"),
            ("text", "a//b"),  # refused by the app (the real prompt validates before that)
            ("text", "Shows/Asked"),
            ("confirm", True),
            ("select", "drive_folder"),  # afterwards the entry only says where the files are
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, chat, media_filter=MediaFilter.all())
    outcome = await flow.run()
    assert outcome is not None and len(outcome.done) == 2
    texts = [message for kind, message in asked if kind == "text"]
    assert texts == [
        "Folder on Google Drive for this channel: [tgdl/Series]",
        "Folder on Google Drive for this channel: [tgdl/Series]",
        "Folder on Google Drive for this channel: [a//b]",
    ]
    assert "is not a folder path" in app.output
    assert remote_of(app)["folder"] == "Shows/Asked"
    assert uploaded(drive, flow) == expected_tree(flow, files)
    assert "The files of this channel are in Google Drive › Shows/Asked" in app.output
    assert "move or rename that folder on the Google Drive website" in app.output.replace("\n", " ")
    assert asked[-2] == ("pause", "")

    # A second visit asks nothing about the folder: it is settled.
    later = DriveApp(tmp_path, api, drive)
    asked = queued(monkeypatch, [("select", BACK)])
    await ChannelFlow(later, chat, media_filter=MediaFilter.all()).run()
    assert [kind for kind, _ in asked] == ["select"]


async def test_the_channel_page_changes_the_folder_before_anything_is_sent(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgdl.ui.prompts import BACK

    messages, files = make_channel(1)
    api = AppApi(messages, files)
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    chat = await api.get_chat(CHAT_ID)
    asked = queued(
        monkeypatch,
        [
            ("select", "drive_folder"),
            ("text", "Shows/First"),
            ("select", "drive_folder"),
            ("text", "Shows/Second"),  # still nothing sent: it can change again
            ("select", "all"),  # and the download does not ask: the folder was chosen
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, chat, media_filter=MediaFilter.all())
    await flow.run()
    assert [m for k, m in asked if k == "text"] == [
        "Folder on Google Drive for this channel: [tgdl/Series]",
        "Folder on Google Drive for this channel: [Shows/First]",
    ]
    assert remote_of(app)["folder"] == "Shows/Second"
    assert sorted(drive.children()) == ["Shows"]
    assert sorted(drive.children(drive.children()["Shows"]["id"])) == ["Second"]
    assert uploaded(drive, flow) == expected_tree(flow, files)


async def test_drive_menu_changes_the_default_folder(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgdl.ui.flows import drive_flow
    from tgdl.ui.prompts import BACK

    app = logged_in_app(tmp_path, drive)
    (tmp_path / "config.json").write_text(json.dumps({"tdjson_path": "x.dll"}), encoding="utf-8")
    asked = queued(monkeypatch, [("select", "folder"), ("text", "Shows / Telegram"), ("select", BACK)])
    await drive_flow(app)
    assert ("text", "Default folder on Google Drive: [tgdl]") in asked
    assert app.settings.drive_folder == "Shows/Telegram"
    # Only that key is written: credentials that live elsewhere are not copied into the file.
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8")) == {
        "tdjson_path": "x.dll",
        "drive_folder": "Shows/Telegram",
    }
    assert "Shows/Telegram/<channel title>" in app.output  # the account page shows the new folder

    app.drive = True
    await run_download(app)  # a new channel now lands in the new default folder
    assert remote_of(app)["folder"] == "Shows/Telegram/Series"


# ─── a link to a post ─────────────────────────────────────────


def test_the_fake_api_mirrors_the_link_requests_of_tdapi() -> None:
    import inspect

    from tgdl.tdlib.api import TdApi

    for name in ("search_public_chat", "link_type", "message_link_info", "check_invite_link"):
        real, fake = getattr(TdApi, name), getattr(AppApi, name)
        assert inspect.iscoroutinefunction(fake), name
        assert list(inspect.signature(fake).parameters) == list(inspect.signature(real).parameters), name


async def test_a_post_link_sends_that_post_only(drive: FakeDrive, tmp_path: Path) -> None:
    from tgdl.app import EXIT_OK
    from tgdl.ui.flows.download import DownloadOptions, download_sources

    messages, files = make_channel()
    app = DriveApp(tmp_path, AppApi(messages, files), drive)
    app.drive = True
    post = messages[1]
    link = f"https://t.me/c/{-CHAT_ID - 10**12}/{post.id >> 20}"
    options = DownloadOptions(media_filter=MediaFilter.all(), yes=True)
    assert await download_sources(app, [link], options) == EXIT_OK

    manifest = Manifest.load(tmp_path / "export" / str(CHAT_ID) / META_DIR_NAME)
    sent = {p: c for p, c in drive.tree(manifest.remote["folder_id"]).items() if c is not None}
    where = next(r.path for r in manifest.records if r.msg_id == post.id)
    assert sent == {where: files[post.id]}
    # The whole channel was indexed: the second episode keeps its place and its number.
    assert where == "Season A/02. Episode 2.mp4"
