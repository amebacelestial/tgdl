"""The free-space check before a download: the summary page, automatic mode and
`--no-space-check`, on disks made by the tests (the machine's real free space is never read)."""

from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from rich.console import Console
from ui_fakes import (
    FakeApi,
    FakeApp,
    FakeClient,
    FakeManager,
    ScriptedPrompts,
    chats,
    console_text,
    install_fake_pipeline,
    make_settings,
)

from factories import doc, text, video
from tgdl import cli
from tgdl.app import EXIT_ERROR, App, NotEnoughSpaceError
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Entry, Message
from tgdl.ops import space
from tgdl.ops.space import Volume
from tgdl.selection import Selection
from tgdl.store.layout import meta_dir
from tgdl.store.manifest import Manifest
from tgdl.ui import prompts
from tgdl.ui.flows import ChannelFlow, batch_flow
from tgdl.ui.prompts import BACK

CHATS = chats("Channel A", "Channel B")
#: The real function: the suite replaces `space.disk_volume` for every test (conftest).
real_disk_volume = space.disk_volume


class Usage(NamedTuple):
    """What `shutil.disk_usage` returns."""

    total: int
    used: int
    free: int


def history() -> list[Message]:
    """Three files, 250 bytes in all (the fake manager writes exactly their size)."""
    return [
        text("index"),
        video("Intro first", file_name="intro.mp4", size=120),
        video("Intro second", file_name="second.mp4", size=80),
        doc("slides.pdf", "Slides one", size=50),
    ]


class Disk:
    """The test's own disk: a path is on the volume named by one of its parts, or on the
    `default` one. Remembers every folder it was asked about."""

    def __init__(self, default: int | None = None, **free: int) -> None:
        self.default, self.free = default, free
        self.asked: list[Path] = []

    def __call__(self, path: Path) -> Volume:
        self.asked.append(path)
        for name, room in self.free.items():
            if name in path.parts:
                return Volume(key=name, free=room)
        if self.default is None:
            raise PermissionError(13, "Access is denied", str(path))
        return Volume(key="default", free=self.default)


def use(monkeypatch: pytest.MonkeyPatch, disk: Disk) -> Disk:
    monkeypatch.setattr(space, "disk_volume", disk)
    return disk


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    install_fake_pipeline(monkeypatch)
    return FakeApp(make_settings(tmp_path), FakeApi(CHATS, {c.id: history() for c in CHATS}))


def scripted(
    monkeypatch: pytest.MonkeyPatch, answers: list[tuple[str, Any]]
) -> tuple[ScriptedPrompts, list[bool]]:
    """Scripted prompts, plus the default answer every confirmation offered."""
    script = ScriptedPrompts(monkeypatch, answers)
    defaults: list[bool] = []
    answer = prompts.confirm

    async def confirm(message: str, *, default: bool = True) -> bool:
        defaults.append(default)
        return bool(await answer(message, default=default))

    monkeypatch.setattr(prompts, "confirm", confirm)
    return script, defaults


def out_dir_of(app: App, chat: int = 0) -> Path:
    return app.settings.export_dir / str(CHATS[chat].id)


def squeezed(value: object) -> str:
    """`value` without white space: long paths are wrapped by the console."""
    return "".join(str(value).split())


def interactive(app: App, **kw: Any) -> ChannelFlow:
    return ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), **kw)


def auto(app: App, **kw: Any) -> ChannelFlow:
    return ChannelFlow(app, CHATS[0], media_filter=MediaFilter.all(), auto=True, **kw)


# ─── the summary page ─────────────────────────────────────────


async def test_the_summary_shows_the_free_space(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    disk = use(monkeypatch, Disk(default=5 * 1024**3))
    script, defaults = scripted(monkeypatch, [("select", "all"), ("confirm", True), ("select", BACK)])
    outcome = await interactive(app).run()
    assert not script.answers and outcome is not None and len(outcome.done) == 3
    out = console_text(app.console)
    assert re.search(r"Free space\s+5\.0 GB\s*\n", out)
    assert "Not enough" not in out and defaults == [True]
    # Where the bytes are written: the channel folder, and TDLib's files folder (stock library).
    assert disk.asked == [out_dir_of(app), app.settings.tdlib_files_dir]


async def test_not_enough_room_warns_and_defaults_to_no(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    use(monkeypatch, Disk(default=100))
    script, defaults = scripted(
        monkeypatch,
        [
            ("select", "all"),
            ("confirm", False),
            ("select", "all"),
            ("confirm", True),  # the user may still go ahead
            ("select", BACK),
        ],
    )
    outcome = await interactive(app).run()
    assert not script.answers
    assert defaults == [False, False]
    assert outcome is not None and len(outcome.done) == 3 and len(app.fake_manager.runs) == 1
    out = console_text(app.console)
    assert re.search(r"Free space\s+100 B", out)
    warning = f"Not enough free space in {out_dir_of(app)}: 250 B needed, 100 B free, 150 B missing."
    assert squeezed(warning) in squeezed(out)


async def test_the_check_is_about_what_is_going_to_be_downloaded(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    use(monkeypatch, Disk(default=100))
    script, defaults = scripted(monkeypatch, [("select", "chosen"), ("confirm", True), ("select", BACK)])
    outcome = await interactive(app, only=Selection(names=("*.pdf",))).run()  # 50 bytes of the 250
    assert not script.answers and defaults == [True]
    assert outcome is not None and len(outcome.done) == 1
    assert "Not enough" not in console_text(app.console)


async def test_two_volumes_are_both_checked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_fake_pipeline(monkeypatch)
    app = FakeApp(make_settings(tmp_path, concurrency=1), FakeApi(CHATS, {CHATS[0].id: history()}))
    use(monkeypatch, Disk(export=10 * 1024, data=100))  # TDLib's files folder is on a small volume
    script, defaults = scripted(monkeypatch, [("select", "all"), ("confirm", False), ("select", BACK)])
    assert await interactive(app).run() is None
    assert not script.answers and defaults == [False]
    out = squeezed(console_text(app.console))
    files = app.settings.tdlib_files_dir
    # One file at a time: the largest one (120 bytes) has to fit next to TDLib.
    assert squeezed(f"10.0 KB at the destination · 100 B in {files}") in out
    assert squeezed("(TDLib keeps up to 120 B there while downloading)") in out
    assert (
        squeezed(
            f"Not enough free space in {files}, where TDLib keeps the files while they are "
            "downloaded: 120 B needed, 100 B free, 20 B missing."
        )
        in out
    )
    assert squeezed(f"Not enough free space in {out_dir_of(app)}") not in out


async def test_files_of_unknown_size_are_mentioned(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_fake_pipeline(monkeypatch)
    messages = [*history(), video("Intro third", file_name="third.mp4", size=0)]
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS, {CHATS[0].id: messages}))
    use(monkeypatch, Disk(default=1024))
    script, defaults = scripted(monkeypatch, [("select", "all"), ("confirm", False), ("select", BACK)])
    await interactive(app).run()
    assert not script.answers and defaults == [True]  # 250 known bytes fit
    assert "1.0 KB · 1 file of unknown size not counted" in console_text(app.console)

    use(monkeypatch, Disk(default=10))
    with pytest.raises(NotEnoughSpaceError, match=r"240 B missing\. 1 file of unknown size is not counted\."):
        await auto(app).run()


async def test_a_disk_that_cannot_be_read_does_not_block(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    use(monkeypatch, Disk())  # every question fails
    script, defaults = scripted(monkeypatch, [("select", "all"), ("confirm", True), ("select", BACK)])
    outcome = await interactive(app).run()
    assert not script.answers and defaults == [True]
    assert outcome is not None and len(outcome.done) == 3
    assert re.search(r"Free space\s+could not be checked \(Access is denied\)", console_text(app.console))


async def test_a_volume_that_reports_no_size_does_not_block(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    """A volume whose total size is 0 (a share without free-space information) was read as
    0 B free and the download refused."""
    monkeypatch.setattr(space, "disk_volume", real_disk_volume)
    monkeypatch.setattr(space.shutil, "disk_usage", lambda path: Usage(total=0, used=0, free=0))
    script, defaults = scripted(monkeypatch, [("select", "all"), ("confirm", True), ("select", BACK)])
    outcome = await interactive(app).run()
    assert not script.answers and defaults == [True]
    assert outcome is not None and len(outcome.done) == 3
    out = console_text(app.console)
    assert "could not be checked (the volume does not report its size)" in out and "Not enough" not in out
    again = FakeApp(make_settings(out_dir_of(app).parent.parent / "other"), app.fake_api)
    assert (await auto(again).run()) is not None


async def test_without_the_check_nothing_is_measured(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    disk = use(monkeypatch, Disk(default=1))
    app.space_check = False
    script, defaults = scripted(monkeypatch, [("select", "all"), ("confirm", True), ("select", BACK)])
    outcome = await interactive(app).run()
    assert not script.answers and defaults == [True]
    assert outcome is not None and len(outcome.done) == 3
    assert disk.asked == [] and "Free space" not in console_text(app.console)


# ─── automatic mode ───────────────────────────────────────────


async def test_auto_downloads_when_there_is_room(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    use(monkeypatch, Disk(default=250))  # exactly what is needed
    outcome = await auto(app).run()
    assert outcome is not None and len(outcome.done) == 3
    assert "Free space: 250 B" in console_text(app.console)


async def test_auto_does_not_start_without_room(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    use(monkeypatch, Disk(default=249))
    flow = auto(app)
    with pytest.raises(NotEnoughSpaceError) as refused:
        await flow.run()
    message = str(refused.value)
    assert message.startswith(
        f"Not enough free space in {out_dir_of(app)}: 250 B needed, 249 B free, 1 B missing. "
        "Nothing was downloaded."
    )
    assert "--no-space-check" in message
    assert app.fake_manager.runs == []
    assert not any(p.is_file() for p in out_dir_of(app).rglob("*.mp4"))
    assert len(Manifest.load(meta_dir(out_dir_of(app)))) == 0  # nothing recorded either
    assert flow.index is not None and len(flow.index.entries) == 3  # the channel was indexed as ever


async def test_auto_refusal_is_a_plain_error_with_exit_code_1(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    use(monkeypatch, Disk(default=100))
    code = await app.run(lambda a: auto(a).run())
    assert code == EXIT_ERROR
    out = squeezed(console_text(app.console))
    assert squeezed("Error: Not enough free space in") in out
    assert squeezed("250 B needed, 100 B free, 150 B missing. Nothing was downloaded.") in out
    assert "Unexpectederror" not in out


async def test_auto_goes_on_when_the_disk_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    use(monkeypatch, Disk())
    outcome = await auto(app).run()
    assert outcome is not None and len(outcome.done) == 3
    assert "Free space: could not be checked (Access is denied)" in console_text(app.console)


async def test_auto_checks_tdlib_volume_when_the_destination_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    use(monkeypatch, Disk(data=100))  # the channel folder does not answer; TDLib's disk is small
    with pytest.raises(NotEnoughSpaceError) as refused:
        await auto(app).run()
    files = app.settings.tdlib_files_dir
    assert str(refused.value).startswith(
        f"Not enough free space in {files}, where TDLib keeps the files while they are downloaded: "
        "250 B needed, 100 B free, 150 B missing. Nothing was downloaded."
    )
    assert app.fake_manager.runs == []
    line = f"Free space: could not be checked in {out_dir_of(app)} (Access is denied) · 100 B in {files}"
    assert squeezed(line) in squeezed(console_text(app.console))


async def test_auto_without_the_check(monkeypatch: pytest.MonkeyPatch, app: FakeApp) -> None:
    disk = use(monkeypatch, Disk(default=1))
    app.space_check = False
    outcome = await auto(app).run()
    assert outcome is not None and len(outcome.done) == 3
    assert disk.asked == [] and "Free space" not in console_text(app.console)


async def test_batch_reports_the_channels_that_do_not_fit(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    use(monkeypatch, Disk(default=100))
    results = await batch_flow(app, CHATS, auto=True, media_filter=MediaFilter.all())
    assert [chat for chat, _ in results] == CHATS  # the batch goes on to the next channel
    assert all(result.startswith("error: Not enough free space in") for _, result in results)
    # The batch of the menu takes no options: the advice says which command has them, and
    # which setting turns the check off for the menu too.
    assert all("`tgdl download`" in result for _, result in results)
    assert all('"space_check": false in config.json' in result for _, result in results)
    assert app.fake_manager.runs == []
    assert "Batch summary" in console_text(app.console)


async def test_the_setting_turns_the_check_off_in_every_flow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    api = FakeApi(CHATS, {c.id: history() for c in CHATS})
    app = FakeApp(make_settings(tmp_path, space_check=False), api)
    disk = use(monkeypatch, Disk(default=1))
    assert app.space_check is False
    results = await batch_flow(app, CHATS, auto=True, media_filter=MediaFilter.all())  # the menu's batch
    assert [result for _, result in results] == ["3 downloaded", "3 downloaded"]
    assert disk.asked == [] and "Free space" not in console_text(app.console)
    app.space_check = True  # one run can still turn it on (and `--no-space-check` off)
    assert app.space_check is True


async def test_the_check_follows_the_setting_until_a_run_says_otherwise(tmp_path: Path) -> None:
    app = FakeApp(make_settings(tmp_path), FakeApi(CHATS, {}))
    assert app.space_check is True  # the default
    app.space_check = False
    assert app.space_check is False and app.settings.space_check is True


def test_cli_honours_the_setting(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / "config.json").write_text('{"space_check": false}', encoding="utf-8")
    disk = Disk(default=100)
    code, out, manager = run_cli(monkeypatch, tmp_path, disk)
    assert code == 0, out
    assert len(manager.runs) == 1 and disk.asked == [] and "Free space" not in out


def run_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, disk: Disk, *argv: str
) -> tuple[int, str, FakeManager]:
    """`tgdl download "Channel A" --yes ...` end to end, with fakes below the App."""
    console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None, record=True)
    import tgdl.log

    install_fake_pipeline(monkeypatch)
    use(monkeypatch, disk)
    monkeypatch.setattr(tgdl.log, "console", console)
    monkeypatch.setenv("TGDL_API_ID", "1")
    monkeypatch.setenv("TGDL_API_HASH", "0123456789abcdef0123456789abcdef")
    api = FakeApi(CHATS, {c.id: history() for c in CHATS})
    manager = FakeManager()
    monkeypatch.setattr(App, "_new_client", lambda self, settings: FakeClient())
    monkeypatch.setattr(App, "_new_api", lambda self, client: api)
    monkeypatch.setattr(App, "_new_manager", lambda self, api: manager)
    code = cli.main(["--root", str(tmp_path), "download", "Channel A", "--yes", *argv])
    return code, console.export_text(), manager


def test_cli_exits_non_zero_without_room(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, manager = run_cli(monkeypatch, tmp_path, Disk(default=100))
    assert code == 1, out
    assert manager.runs == []
    assert "250 B needed, 100 B free, 150 B missing." in " ".join(out.split())


def test_cli_no_space_check_downloads_anyway(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    disk = Disk(default=100)
    code, out, manager = run_cli(monkeypatch, tmp_path, disk, "--no-space-check")
    assert code == 0, out
    assert len(manager.runs) == 1 and len(manager.runs[0]) == 3
    assert disk.asked == [] and "Free space" not in out


def test_cli_with_room(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    code, out, manager = run_cli(monkeypatch, tmp_path, Disk(default=1024**3))
    assert code == 0, out
    assert len(manager.runs) == 1 and "Free space: 1.0 GB" in out


# ─── where the bytes land (App.space_report) ──────────────────


async def indexed(app: App) -> tuple[Any, list[Entry]]:
    data = await app.load_channel(CHATS[0])
    candidates = app.analyze(data)
    return data, app.build_index(data, candidates[0], MediaFilter.all(), candidates).entries


class PartsApi(FakeApi):
    """A TDLib build that serves file parts: local downloads are written in place."""

    async def supports_remote_read(self) -> bool:
        return True


class UnaskedApi(FakeApi):
    async def supports_remote_read(self) -> bool:
        raise AssertionError("parallel_parts is 0: the library is not asked")


async def test_tdlib_downloader_needs_its_files_folder_too(
    monkeypatch: pytest.MonkeyPatch, app: FakeApp
) -> None:
    use(monkeypatch, Disk(export=1000, data=500))
    data, entries = await indexed(app)
    report = await app.space_report(data, entries)
    destination, staging = report.needs
    assert (destination.where, destination.needed, destination.free) == (str(data.out_dir), 250, 1000)
    assert (staging.where, staging.needed, staging.free, staging.temporary) == (
        str(app.settings.tdlib_files_dir),
        250,  # four downloads at a time: all three files may be in flight
        500,
        True,
    )
    assert report.enough


async def test_the_parts_reader_writes_in_place_and_continues(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    app = FakeApp(make_settings(tmp_path), PartsApi(CHATS, {CHATS[0].id: history()}))
    disk = use(monkeypatch, Disk(export=1000, data=1))  # TDLib's volume is full: it does not matter
    data, entries = await indexed(app)
    part = data.out_dir / "Intro" / "intro.mp4.part"
    part.parent.mkdir(parents=True)
    part.write_bytes(b"x" * 100)  # 100 of the 120 bytes are already there
    report = await app.space_report(data, entries)
    assert [(n.where, n.needed, n.free) for n in report.needs] == [(str(data.out_dir), 150, 1000)]
    assert disk.asked == [data.out_dir]


async def test_parallel_parts_zero_means_tdlib_downloader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    api = UnaskedApi(CHATS, {CHATS[0].id: history()})
    app = FakeApp(make_settings(tmp_path, parallel_parts=0, concurrency=2), api)
    use(monkeypatch, Disk(export=1000, data=1000))
    data, entries = await indexed(app)
    report = await app.space_report(data, entries)
    assert [n.needed for n in report.needs] == [250, 200]  # the two largest files in flight


# ─── names with square brackets ───────────────────────────────


async def test_paths_are_printed_as_they_are(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    install_fake_pipeline(monkeypatch)
    root = tmp_path / "[backup] dl [red]"
    app = FakeApp(make_settings(root), FakeApi(CHATS, {CHATS[0].id: history()}))
    use(monkeypatch, Disk(export=10 * 1024, data=100))
    script, _ = scripted(monkeypatch, [("select", "all"), ("confirm", False), ("select", BACK)])
    await interactive(app).run()
    assert not script.answers
    files = app.settings.tdlib_files_dir
    assert "[backup] dl [red]" in str(files)
    shortage = f"Not enough free space in {files}, where TDLib keeps the files while they are downloaded"
    page = squeezed(console_text(app.console))  # exporting empties the record
    assert squeezed(f"100 B in {files}") in page  # the summary line
    assert squeezed(shortage) in page  # the warning

    assert await app.run(lambda a: auto(a).run()) == EXIT_ERROR
    out = squeezed(console_text(app.console))
    assert squeezed(f"Free space: 10.0 KB at the destination · 100 B in {files}") in out
    assert squeezed(f"Error: {shortage}") in out
