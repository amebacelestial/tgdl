"""`tgdl status`: the library read from the disk alone, as a table, one channel in depth and
JSON; the menu's *Library status*. Nothing here connects, takes the lock or writes."""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from library_helpers import (
    HOSTILE,
    Channel,
    env_without_credentials,
    file_path,
    history,
    many_channels,
    recording_console,
    sample_library,
    snapshot,
    touch,
    write_channel,
    write_config,
)
from rich.console import Console
from ui_fakes import FakeApi, FakeApp, ScriptedPrompts, chats, install_fake_pipeline, make_settings

from tgdl import cli
from tgdl import library as lib
from tgdl.app import App
from tgdl.library import ProblemKind, SyncMode
from tgdl.safetext import has_lone_surrogate
from tgdl.store.cache import MessageCache
from tgdl.store.lock import LOCK_FILE_NAME, FileLock
from tgdl.ui.flows.status import status_flow
from tgdl.ui.prompts import BACK, PromptBack


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> Console:
    console = recording_console(100)
    import tgdl.log

    monkeypatch.setattr(tgdl.log, "console", console)
    return console


def run(root: Path, *args: str) -> int:
    return cli.main(["--root", str(root), "status", *args])


def squeezed(value: str) -> str:
    return "".join(value.split())


def says(out: str, sentence: str) -> bool:
    """Whether `out` has `sentence`, however a table wrapped it."""
    return squeezed(sentence) in squeezed(out)


def as_json(console: Console) -> dict[str, Any]:
    value = json.loads(console.export_text())
    assert isinstance(value, dict)
    return value


# ─── Reading the library ──────────────────────────────────────


def test_read_library_sorts_every_folder_into_channels_and_problems(tmp_path: Path) -> None:
    sample = sample_library(tmp_path)
    library = lib.read_library(sample.export)
    by_id = {c.chat_id: c for c in library.channels}
    assert sorted(by_id) == [-1004, -1003, -1002, -1001]

    alpha = by_id[-1001]
    assert (alpha.title, alpha.usernames, alpha.on_drive) == ("Alpha", ("alpha",), False)
    assert (alpha.downloaded, alpha.downloaded_bytes, alpha.local_files) == (2, 300, 2)
    assert alpha.partial_ids == (sample.alpha.partial[0].id,) and alpha.retry == alpha.partial_ids
    assert alpha.failed == 1  # failed and partial: one file
    assert alpha.sync is SyncMode.ACTIVE and alpha.mark == sample.alpha.downloaded[-1].id

    beta = by_id[-1002]
    assert beta.on_drive and beta.drive_folder == "tgdl/Beta" and beta.drive_folder_created
    assert (beta.downloaded, beta.drive_files, beta.drive_bytes, beta.local_files) == (3, 3, 3050, 0)
    assert beta.sync is SyncMode.PAUSED

    assert by_id[-1003].sync is SyncMode.NEVER and by_id[-1003].downloaded == 2
    delta = by_id[-1004]
    assert delta.sync is SyncMode.NOTHING and delta.downloaded == 0 and delta.has_history
    assert all(c.last_activity is not None for c in library.channels)

    kinds = {p.folder.name: p.kind for p in library.problems}
    assert kinds == {
        "-100999": ProblemKind.BROKEN_MANIFEST,
        "-100777": ProblemKind.NEWER_VERSION,
        "-100888": ProblemKind.NO_METADATA,
        "My stuff": ProblemKind.NOT_A_CHANNEL,
    }
    assert (library.files, library.bytes, library.failed) == (7, 3380, 1)


def test_reading_changes_nothing_and_never_reads_a_whole_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = sample_library(tmp_path)
    before = snapshot(tmp_path)

    def whole(self: MessageCache) -> Any:
        raise AssertionError("the overview must not parse a whole history")

    monkeypatch.setattr(MessageCache, "load", whole)
    library = lib.read_library(sample.export)
    lib.volume_usage(library)
    assert snapshot(tmp_path) == before  # the broken manifest is not set aside either
    assert not list(sample.export.rglob("manifest.corrupt-*"))


def test_no_form_of_status_changes_anything(tmp_path: Path, captured: Console) -> None:
    """Only the overview's reading was checked: `status CHAT` and `--details` could have
    written (a mutation that saved the manifest in `channel_details` went unnoticed), and a
    folder made anywhere was not looked for. Every form, on a library with damaged folders,
    and on a project whose data and export folders do not exist yet."""
    sample = sample_library(tmp_path / "full")
    (sample.folder(sample.alpha) / ".tgdl" / "arrangement.json").write_text("{broken", "utf-8")
    (tmp_path / "empty").mkdir()
    for root in (tmp_path / "full", tmp_path / "empty"):
        before = snapshot(root)
        for args in (
            [],
            ["--details"],
            ["--json"],
            ["--details", "--json"],
            *(["--sort", key] for key in lib.SORT_KEYS),
            ["Alpha"],
            ["Alpha", "--json"],
            ["Beta"],
            ["-100999"],
            ["zzz", "--json"],
        ):
            run(root, *args)
            assert snapshot(root) == before, args


def test_a_broken_history_cache_is_a_problem_line_and_the_channel_stays(tmp_path: Path) -> None:
    sample = sample_library(tmp_path)
    (sample.folder(sample.gamma) / ".tgdl" / "messages.json").write_text(
        '{"format": "tgdl-channel-dump/1", "info": {', "utf-8"
    )
    newer = sample.folder(sample.delta) / ".tgdl" / "messages.json"
    newer.write_text('{"format": "tgdl-channel-dump/7", "info": {}, "messages": []}', "utf-8")
    library = lib.read_library(sample.export)
    gamma = library.find(-1003)
    assert gamma is not None and gamma.title == "" and gamma.name == "-1003" and gamma.downloaded == 2
    kinds = {p.folder.name: p.kind for p in library.problems}
    assert kinds["-1003"] is ProblemKind.BROKEN_HISTORY
    assert kinds["-1004"] is ProblemKind.NEWER_VERSION and library.find(-1004) is None


def test_sort_orders(tmp_path: Path) -> None:
    sample = sample_library(tmp_path)
    library = lib.read_library(sample.export)

    def order(key: str) -> list[str]:
        return [c.name for c in lib.sort_channels(library.channels, key)]

    assert order("name") == ["Alpha", "Beta", "Delta", "Gamma"]
    assert order("size") == ["Beta", "Alpha", "Gamma", "Delta"]
    assert order("files") == ["Beta", "Alpha", "Gamma", "Delta"]
    with pytest.raises(ValueError):
        lib.sort_channels(library.channels, "colour")


def test_activity_is_the_latest_of_history_manifest_and_sync_state(tmp_path: Path) -> None:
    def at(day: int) -> datetime:
        return datetime(2026, 12, day, tzinfo=UTC)

    channels = [
        lib.ChannelStatus(1, tmp_path / "1", "Old", history_saved_at=at(1), manifest_updated_at=at(2)),
        lib.ChannelStatus(2, tmp_path / "2", "Synced", history_saved_at=at(1), sync_updated_at=at(9)),
        lib.ChannelStatus(3, tmp_path / "3", "Unknown"),
        lib.ChannelStatus(4, tmp_path / "4", "Fetched", history_saved_at=at(5)),
    ]
    assert [c.title for c in lib.sort_channels(channels)] == ["Synced", "Fetched", "Old", "Unknown"]
    assert channels[1].last_activity == at(9) and channels[2].last_activity is None


# ─── tgdl status ──────────────────────────────────────────────


def test_status_table(tmp_path: Path, captured: Console) -> None:
    sample_library(tmp_path)
    assert run(tmp_path) == 0
    out = captured.export_text()
    rows = {
        line.split()[0]: line
        for line in out.splitlines()
        if line.split() and line.split()[0] in ("Alpha", "Beta", "Gamma")
    }
    assert "@alpha" in rows["Alpha"] and "disk" in rows["Alpha"] and "on +1 retry" in rows["Alpha"]
    assert "300 B" in rows["Alpha"] and " 1 " in rows["Alpha"]
    assert "Drive › tgdl/Beta" in rows["Beta"] and "3.0 KB" in rows["Beta"] and "paused" in rows["Beta"]
    assert "never synced" in rows["Gamma"]
    assert "Looked at, nothing downloaded (1): Delta" in out
    assert says(
        out, "4 channels · 7 files · 3.3 KB (330 B on this computer, 3.0 KB on Google Drive) · 1 failed"
    )
    assert says(out, "This computer 330 B downloaded (4 files)") and "free" in out
    assert says(out, "Google Drive 3.0 KB (3 files of 1 channel) · free space: `tgdl drive status`")
    for folder, words in (
        ("-100999", "manifest.json cannot be read"),
        ("-100777", "written by a newer tgdl (manifest version 99"),
        ("-100888", "no .tgdl metadata"),
        ("My stuff", "not a channel folder of tgdl"),
    ):
        assert says(out, f"{folder} {words}"), folder
    assert "Traceback" not in out


@pytest.mark.parametrize("width", [80, 60])
def test_the_tables_keep_every_column_in_a_narrow_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, width: int
) -> None:
    """Redirected output is 80 columns wide (`tgdl status > status.txt`, a scheduled task's
    log): the Sync column was cut to "never s" / "on +1 r", and at 60 columns the table left
    out Destination and Sync, and the --details table its Channel column. Narrower than the
    table, its texts wrap; nothing is cut or left out."""
    import tgdl.log

    console = recording_console(width)
    monkeypatch.setattr(tgdl.log, "console", console)
    sample_library(tmp_path)
    assert run(tmp_path, "--details") == 0
    out = console.export_text()
    words = set(out.split())
    for header in ("Chan", "Dest", "Files", "Size", "Fail", "Last", "Sync", "Recorded", "Missing", ".part"):
        assert any(word.startswith(header) for word in words), header
    for word in ("Alpha", "@alpha", "Beta", "Gamma", "disk", "never", "synced", "paused", "retry"):
        assert word in words, word
    assert out.count("Alpha") == 2 and "…" not in out  # a row in each table; nothing cut short
    if width == 80:  # the table fits
        for text in ("Destination", "Last activity", "never synced", "on +1 retry", "Other size"):
            assert any(text in line for line in out.splitlines()), text


def test_status_json(tmp_path: Path, captured: Console) -> None:
    sample_library(tmp_path)
    assert run(tmp_path, "--json", "--sort", "name") == 0
    document = as_json(captured)
    assert document["schema"] == "tgdl-status/1"
    assert [c["title"] for c in document["channels"]] == ["Alpha", "Beta", "Delta", "Gamma"]
    alpha = document["channels"][0]
    assert alpha["chat_id"] == -1001 and alpha["usernames"] == ["alpha"] and alpha["destination"] == "disk"
    assert alpha["files"] == {
        "downloaded": 2,
        "bytes": 300,
        "unknown_sizes": 0,
        "on_disk": 2,
        "on_disk_bytes": 300,
        "on_drive": 0,
        "on_drive_bytes": 0,
        "partial": 1,
        "to_retry": 1,
        "given_up": 0,
        "failed": 1,
    }
    assert alpha["sync"]["state"] == "active" and alpha["sync"]["filter"] == {"types": ["video"]}
    assert (alpha["sync"]["followed"], alpha["sync"]["stopped_download_left"]) == (True, 0)
    assert alpha["last_activity"].endswith("Z") and alpha["sync"]["mark_date"].endswith("Z")
    beta = document["channels"][1]
    assert (beta["destination"], beta["drive_folder"], beta["sync"]["state"]) == (
        "drive",
        "tgdl/Beta",
        "paused",
    )
    assert {p["kind"] for p in document["problems"]} == {
        "broken_manifest",
        "newer_version",
        "no_metadata",
        "not_a_channel",
    }
    assert document["totals"] == {"channels": 4, "files": 7, "bytes": 3380, "failed": 1}
    assert document["drive"] == {"channels": 1, "files": 3, "bytes": 3050}
    (volume,) = document["volumes"]
    assert volume["bytes"] == 330 and volume["free_bytes"] == 1 << 50 and "disk" not in alpha


def test_status_json_keeps_warnings_out_of_stdout(
    tmp_path: Path, captured: Console, capsys: pytest.CaptureFixture[str]
) -> None:
    sample = sample_library(tmp_path)
    (sample.folder(sample.alpha) / ".tgdl" / "sync.json").write_text("{nope", "utf-8")  # a warning is logged
    assert run(tmp_path, "--json") == 0
    document = as_json(captured)  # stdout is the document alone
    assert "Unreadable sync state" in capsys.readouterr().err
    # The channel stays, sync leaves it alone, and the problem has its line.
    alpha = next(c for c in document["channels"] if c["chat_id"] == -1001)
    assert alpha["sync"]["state"] == "unreadable" and alpha["files"]["downloaded"] == 2
    (problem,) = [p for p in document["problems"] if p["kind"] == "broken_sync_state"]
    assert "sync leaves the channel alone" in problem["message"] and problem["folder"].endswith("-1001")


@pytest.mark.parametrize(
    ("args", "code", "words"),
    [
        (["zzz"], 2, "No downloaded channel matches 'zzz'"),
        (["a"], 2, "chats match 'a'"),
        (["-100999"], 1, "manifest.json cannot be read"),
        ([], 1, "Configuration problem"),
    ],
)
def test_status_json_that_fails_leaves_stdout_empty(
    tmp_path: Path,
    captured: Console,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    code: int,
    words: str,
) -> None:
    """`tgdl status X --json > status.json` wrote the error message into the file a script
    then reads as JSON: stdout must hold the document or nothing."""
    sample_library(tmp_path)
    if not args:
        (tmp_path / "config.json").write_text('{"concurrency": "four"}', "utf-8")
    assert run(tmp_path, *args, "--json") == code
    assert captured.export_text() == ""
    assert says(capsys.readouterr().err, words)


def test_status_details(tmp_path: Path, captured: Console) -> None:
    sample = sample_library(tmp_path)
    alpha = sample.folder(sample.alpha)
    file_path(alpha, sample.alpha.downloaded[0]).unlink()  # recorded, gone
    (alpha / "Files" / "big.mp4.part").write_bytes(b"x" * 70)
    assert run(tmp_path, "--details") == 0
    out = captured.export_text().split("Files on this computer, checked against the manifests")[1]
    row = next(line for line in out.splitlines() if line.split()[:1] == ["Alpha"])
    assert row.split()[2:5] == ["2", "1", "–"] and "1 (70 B)" in row  # 2 recorded, 1 missing, 1 .part
    captured.export_text(clear=True)
    assert run(tmp_path, "--details", "--json") == 0
    disk = next(c for c in as_json(captured)["channels"] if c["chat_id"] == -1001)["disk"]
    assert (disk["checked"], disk["ok"], disk["missing"], disk["part_files"], disk["part_bytes"]) == (
        2,
        1,
        1,
        1,
        70,
    )
    assert disk["examples"] == ["Files/alpha-1.mp4"]


def link_folder(link: Path, target: Path) -> None:
    """A link to a folder, as a user makes one: a junction on Windows (no privilege needed)."""
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


def test_details_stay_in_the_channel_folder(tmp_path: Path, captured: Console) -> None:
    """`--details` walked into a link to the channel folder itself until Windows refused the
    path ("the name of the file cannot be resolved"), counting every file again on the way,
    and into a link to a folder outside the library."""
    sample = sample_library(tmp_path)
    alpha = sample.folder(sample.alpha)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "big.bin").write_bytes(b"x" * 1000)
    assert run(tmp_path, "--details", "--json") == 0
    before = next(c for c in as_json(captured)["channels"] if c["chat_id"] == -1001)["disk"]
    captured.export_text(clear=True)
    link_folder(alpha / "Files" / "loop", alpha)
    link_folder(alpha / "elsewhere", outside)
    link_folder(alpha / "up", sample.export)
    assert run(tmp_path, "--details", "--json") == 0
    after = next(c for c in as_json(captured)["channels"] if c["chat_id"] == -1001)["disk"]
    assert after == before and after["problem"] is None
    assert (after["files_on_disk"], after["bytes_on_disk"]) == (3, 450)


def test_a_channel_folder_on_a_drive_that_is_not_connected(tmp_path: Path, captured: Console) -> None:
    """A channel folder can be a link to another drive. With that drive gone the link leads
    nowhere, and status passed over the folder without a word: the channel was not listed,
    nor was any problem."""
    sample = sample_library(tmp_path)
    elsewhere = tmp_path / "usb" / "-1005"
    write_channel(elsewhere.parent, Channel(-1005, "Far", history("Far"), files=False))
    link_folder(sample.export / "-1005", elsewhere)
    assert run(tmp_path, "--json") == 0
    assert -1005 in [c["chat_id"] for c in as_json(captured)["channels"]]  # while the drive is there
    captured.export_text(clear=True)
    shutil.rmtree(elsewhere.parent)  # the drive is unplugged
    assert run(tmp_path, "--json") == 0
    document = as_json(captured)
    (problem,) = [p for p in document["problems"] if p["folder"].endswith("-1005")]
    assert problem["kind"] == "unreadable" and "cannot be reached" in problem["message"]
    captured.export_text(clear=True)
    assert run(tmp_path) == 0
    assert says(captured.export_text(), "-1005 a link to a folder that cannot be reached")


def test_status_of_one_channel(tmp_path: Path, captured: Console) -> None:
    sample = sample_library(tmp_path)
    (sample.folder(sample.alpha) / "INDEX.md").write_text("# index", "utf-8")
    (sample.folder(sample.alpha) / "CHANNEL.html").write_text("<html></html>", "utf-8")
    assert run(tmp_path, "@alpha") == 0
    out = captured.export_text()
    assert out.startswith("Alpha @alpha")
    for sentence in (
        "Destination this computer",
        "Files 2 files downloaded, 300 B",
        "1 failed to download (the next download or `tgdl sync` tries again); 1 partial",
        "`tgdl verify -1001 --fix`",
        "By type video 2 (300 B)",
        "5 messages, 4 files; 2 downloaded, 2 not downloaded (350 B).",
        "Of the kinds this channel downloads (video): 1 not downloaded (300 B)",
        "— the next `tgdl sync` takes them (newer than the last download, or failed).",
        "`tgdl sync --dry-run` asks Telegram what is new",
        "kept up to date by `tgdl sync`; synced up to post",
        "filter: video",
        "Exports INDEX.md, CHANNEL.html",
        "2 recorded files: 2 in place.",
    ):
        assert says(out, sentence), sentence


def test_a_history_that_cannot_be_read_whole_is_not_shown_as_empty(tmp_path: Path, captured: Console) -> None:
    """Its beginning is fine (the overview names the channel), one message is damaged: the
    whole history is unreadable, and `status CHAT` said "0 messages, 0 files; 0 downloaded"
    and "2 downloaded files are no longer in the history"."""
    sample = sample_library(tmp_path)
    path = sample.folder(sample.alpha) / ".tgdl" / "messages.json"
    data = json.loads(path.read_text("utf-8"))
    data["messages"][2]["date"] = "yesterday"
    path.write_text(json.dumps(data), "utf-8")
    assert run(tmp_path, "Alpha") == 0
    out = captured.export_text(clear=True)
    assert says(out, "its history cache cannot be read as a whole") and "0 messages" not in out
    assert "no longer in the history" not in out
    assert run(tmp_path, "Alpha", "--json") == 0
    channel = as_json(captured)["channel"]
    assert channel["history"] is None and "cannot be read as a whole" in channel["history_problem"]
    assert channel["files"]["downloaded"] == 2 and channel["title"] == "Alpha"


def test_a_paused_channel_is_not_taken_by_the_next_sync(tmp_path: Path, captured: Console) -> None:
    """The history line said "the next `tgdl sync` takes them" right above the sync line that
    says the channel is paused, and `tgdl sync` (no CHAT) leaves a paused channel out."""
    from tgdl import sync

    sample = sample_library(tmp_path)
    sync.set_paused(sample.folder(sample.alpha) / ".tgdl", True)
    assert run(tmp_path, "Alpha") == 0
    out = captured.export_text()
    assert says(out, "paused: `tgdl sync` leaves it out") and not says(out, "the next `tgdl sync` takes")
    assert says(out, "`tgdl sync -1001` takes them")


def test_a_sync_state_that_cannot_be_read_in_the_details(tmp_path: Path, captured: Console) -> None:
    """The details said "Nothing was downloaded from it, so no kind of file is chosen yet" of
    a channel with two files downloaded, and "(see below)" with nothing below."""
    sample = sample_library(tmp_path)
    (sample.folder(sample.alpha) / ".tgdl" / "sync.json").write_text("{nope", "utf-8")
    assert run(tmp_path, "Alpha") == 0
    out = captured.export_text()
    assert "Nothing was downloaded" not in out and "see below" not in out
    assert says(out, "sync.json cannot be read (Expecting property name")
    assert says(out, "Correct the file, or delete it")


def test_status_of_one_channel_as_json(tmp_path: Path, captured: Console) -> None:
    sample_library(tmp_path)
    assert run(tmp_path, "Gamma", "--json") == 0
    document = as_json(captured)
    assert document["schema"] == "tgdl-status-channel/1"
    channel = document["channel"]
    assert channel["chat_id"] == -1003 and channel["sync"]["state"] == "never_synced"
    hist = channel["history"]
    assert (hist["files"], hist["downloaded"], hist["not_downloaded"], hist["not_downloaded_bytes"]) == (
        3,
        2,
        1,
        50,
    )
    # Never synced: the filter is deduced from the files downloaded (videos), so the PDF is left out.
    assert hist["filter"] == {"types": ["video"], "inferred": True} and hist["wanted"] == 0
    assert hist["by_type"] == [{"type": "video", "files": 2, "bytes": 30}]
    assert channel["disk"]["ok"] == 2 and channel["exports"] == []


def test_a_failed_file_downloaded_since_is_not_failed(tmp_path: Path, captured: Console) -> None:
    """The retry list keeps a file until the next sync round looks at it, also when a download
    of that one post (`tgdl download LINK`, `verify --fix`) got it meanwhile: status counted
    it as failed and said `tgdl sync` would try it again, which sync does not do."""
    from tgdl.models import EntryStatus
    from tgdl.store.manifest import Manifest

    sample = sample_library(tmp_path)
    meta = sample.folder(sample.alpha) / ".tgdl"
    manifest = Manifest.read(meta)
    record = manifest.get(sample.alpha.partial[0].id)
    before = lib.read_library(sample.export).find(-1001)
    assert record is not None and before is not None and before.retry == (record.msg_id,)
    record.status = EntryStatus.DONE
    manifest.save()
    file_path(sample.folder(sample.alpha), sample.alpha.partial[0]).write_bytes(b"x" * record.size)
    assert run(tmp_path, "--json") == 0
    alpha = next(c for c in as_json(captured)["channels"] if c["chat_id"] == -1001)
    assert alpha["files"]["downloaded"] == 3 and alpha["files"]["failed"] == 0
    assert alpha["files"]["to_retry"] == 0
    captured.export_text(clear=True)
    assert run(tmp_path) == 0
    row = next(line for line in captured.export_text().splitlines() if line.split()[:1] == ["Alpha"])
    assert "retry" not in row and row.split()[-1] == "on"
    captured.export_text(clear=True)
    assert run(tmp_path, "Alpha") == 0
    out = captured.export_text()
    assert "Failed" not in out and "failed to download" not in out


def test_a_file_given_up_on_and_downloaded_since_is_not_failed(tmp_path: Path, captured: Console) -> None:
    """The same for the files sync gave up on: the advice is to download them from the
    channel page, and `tgdl verify --fix` gets a partial one, without touching sync.json."""
    from tgdl import sync

    sample = sample_library(tmp_path)
    meta = sample.folder(sample.alpha) / ".tgdl"
    state = sync.load_state(meta)
    state.retry, state.given_up = (), (sample.alpha.downloaded[0].id,)
    sync.save_state(meta, state)
    assert run(tmp_path, "--json") == 0
    alpha = next(c for c in as_json(captured)["channels"] if c["chat_id"] == -1001)
    assert alpha["files"]["given_up"] == 0 and alpha["files"]["failed"] == 1  # the partial one
    captured.export_text(clear=True)
    assert run(tmp_path, "Alpha") == 0
    assert "given up" not in captured.export_text()


def test_status_of_a_drive_channel(tmp_path: Path, captured: Console) -> None:
    sample_library(tmp_path)
    assert run(tmp_path, "Beta") == 0
    out = captured.export_text()
    assert says(out, "Destination Google Drive › tgdl/Beta")
    assert says(out, "paused: `tgdl sync` leaves it out (`tgdl sync --resume -1002`)")
    assert says(out, "3 files recorded; `tgdl verify -1002` compares them with the drive (size and MD5).")
    assert says(out, "This computer nothing of it is on this computer.")


def test_status_chat_not_found_and_ambiguous(tmp_path: Path, captured: Console) -> None:
    sample_library(tmp_path)
    assert run(tmp_path, "zzz") == 2
    assert says(
        captured.export_text(),
        "No downloaded channel matches 'zzz'. `tgdl status` lists the downloaded channels.",
    )
    captured.export_text(clear=True)
    assert run(tmp_path, "a") == 2  # Alpha, Beta, Delta, Gamma
    out = captured.export_text()
    assert "chats match 'a'" in out and "Alpha" in out and "Gamma" in out
    captured.export_text(clear=True)
    assert run(tmp_path, "-100999") == 1  # a folder that is there, but not readable
    assert says(captured.export_text(), "The folder of channel -100999 manifest.json cannot be read")
    captured.export_text(clear=True)
    assert run(tmp_path, "https://t.me/alpha") == 0  # a link, resolved offline by the username


def test_status_works_while_another_tgdl_holds_the_session(
    tmp_path: Path, captured: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample_library(tmp_path)
    lock = FileLock(tmp_path / "data" / LOCK_FILE_NAME)
    assert lock.acquire({"pid": 4242, "command": "tgdl sync", "started": "2026-12-14 21:03:10"})

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("status must not take the session or connect")

    monkeypatch.setattr(App, "lock_session", refuse)
    monkeypatch.setattr(App, "api", refuse)
    try:
        assert run(tmp_path) == 0
        assert run(tmp_path, "Alpha", "--json") == 0
    finally:
        lock.release()
    assert "Alpha" in captured.export_text()


@pytest.mark.parametrize("name", ["manifest.json", "messages.json", "sync.json"])
def test_a_channel_that_another_tgdl_is_writing_is_not_broken(
    tmp_path: Path, captured: Console, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A download replaces the channel's manifest after every file (`atomic_write_bytes`), and
    Windows refuses to open a file for a moment while it is replaced. Beside a running download
    status listed the channel as broken ("manifest.json cannot be read (Permission denied)") and
    left it out of the table: 4 times in 700 reads in a measurement. Here the first opening of
    the file is refused, as in that moment."""
    import builtins
    import io

    sample = sample_library(tmp_path)
    target = sample.folder(sample.alpha) / ".tgdl" / name
    real_open = builtins.open
    refused: list[str] = []

    def opening(file: Any, *args: Any, **kwargs: Any) -> Any:
        if not refused and isinstance(file, str | os.PathLike) and Path(file) == target:
            refused.append(str(file))
            raise PermissionError(13, "Permission denied", str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", opening)
    monkeypatch.setattr(io, "open", opening)
    assert run(tmp_path, "--json") == 0
    document = as_json(captured)
    assert refused, "the file was read"
    alpha = next(c for c in document["channels"] if c["chat_id"] == -1001)
    assert (alpha["title"], alpha["files"]["downloaded"], alpha["sync"]["state"]) == ("Alpha", 2, "active")
    assert not [p for p in document["problems"] if p["folder"].endswith("-1001")]


def test_status_without_an_export_folder(tmp_path: Path, captured: Console) -> None:
    assert run(tmp_path) == 0
    assert says(captured.export_text(), "Nothing downloaded yet: the export folder")
    captured.export_text(clear=True)
    assert run(tmp_path, "--json") == 0
    document = as_json(captured)
    assert document["channels"] == [] and document["export_dir_exists"] is False


def test_status_with_a_broken_config_points_to_doctor(tmp_path: Path, captured: Console) -> None:
    (tmp_path / "config.json").write_text('{"concurrency": "four"}', "utf-8")
    assert run(tmp_path) == 1
    assert says(captured.export_text(), "`tgdl doctor` says what to fix")


#: An api_id with a typo: the configuration's error message quotes it.
MALFORMED_ID = "98ab7654"


def malformed_credentials(root: Path, monkeypatch: pytest.MonkeyPatch, where: str, **config: Any) -> None:
    env_without_credentials(monkeypatch)
    if where == "environment":
        monkeypatch.setenv("TGDL_API_ID", MALFORMED_ID)
        monkeypatch.setenv("TGDL_API_HASH", "f00dfeedcafebabe1234567890abcdef")
    if where == "config.json" or config:
        values = {"api_id": MALFORMED_ID, "api_hash": "f00dfeedcafebabe1234567890abcdef"}
        write_config(root, **(values if where == "config.json" else {}), **config)


@pytest.mark.parametrize("where", ["environment", "config.json"])
def test_status_never_reads_the_credentials(
    tmp_path: Path, captured: Console, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Status uses no credential, yet `TGDL_API_ID=98ab7654` stopped every form of it with
    "Configuration problem: Invalid api_id in the environment: ... got '98ab7654'": a
    failure, and the value shown."""
    sample_library(tmp_path)
    malformed_credentials(tmp_path, monkeypatch, where)
    outputs = every_view(tmp_path, captured, "Alpha")
    assert says(outputs[""], "Alpha @alpha") and json.loads(outputs["--json"])["totals"]["files"] == 7
    assert not [out for out in outputs.values() if MALFORMED_ID in out]


def test_status_names_the_other_setting_that_is_wrong(
    tmp_path: Path, captured: Console, monkeypatch: pytest.MonkeyPatch
) -> None:
    malformed_credentials(tmp_path, monkeypatch, "environment", concurrency="four")
    assert run(tmp_path) == 1
    out = captured.export_text()
    assert says(out, "Invalid concurrency") and MALFORMED_ID not in out


async def test_the_menu_page_never_reads_the_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The menu's session needs the credentials, so they are read for it; its *Library
    status* page does not, and opened on an error that quoted the malformed value."""
    sample_library(tmp_path)
    malformed_credentials(tmp_path, monkeypatch, "environment")
    app = App(root=tmp_path, console=recording_console(100))
    script = ScriptedPrompts(monkeypatch, [("select", BACK)])
    await status_flow(app)
    assert not script.answers
    out = app.console.export_text()
    assert "Alpha @alpha" in out and MALFORMED_ID not in out


@pytest.mark.parametrize(
    "args",
    [
        ["search", "anything"],
        ["search", "anything", "--chat", "Alpha"],
        ["sync", "--list"],
        ["sync", "--pause", "Alpha"],
        ["sync", "--resume", "Alpha"],
        ["strategies"],
        ["export", "Alpha"],
        ["verify", "Alpha"],
        ["import-session"],
        ["drive", "logout"],
    ],
)
def test_commands_that_work_from_the_disk_never_read_the_credentials(
    tmp_path: Path, captured: Console, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    """The same for the other commands that need no Telegram: search, sync's --list, --pause
    and --resume, export and verify from the history cache, import-session, drive."""

    async def no_network(self: App) -> Any:
        raise AssertionError("this command must not connect")

    monkeypatch.setattr(App, "api", no_network)
    sample_library(tmp_path)
    malformed_credentials(tmp_path, monkeypatch, "environment")
    if args == ["import-session"]:
        args = [*args, str(touch(tmp_path / "other" / "td.binlog").parent)]
    code = cli.main(["--root", str(tmp_path), *args])
    out = captured.export_text()
    assert "Error" not in out and MALFORMED_ID not in out
    assert code == (1 if args[0] in ("search", "verify") else 0)  # no hit; a partial file


@pytest.mark.parametrize("name", ["-01001", "-1_001", "-1001 "])
def test_a_folder_named_almost_like_a_channel_is_not_that_channel(
    tmp_path: Path, captured: Console, name: str
) -> None:
    """tgdl writes a channel to `<export>/<chat id>` and finds it there only: a copy named
    `-01001` was listed as a second channel -1001, and its files counted twice."""
    sample = sample_library(tmp_path)
    try:
        shutil.copytree(sample.folder(sample.alpha), sample.export / name)
    except OSError:
        pytest.skip(f"{name!r} cannot be a folder name here")
    if name not in {p.name for p in sample.export.iterdir()}:
        pytest.skip(f"{name!r} is stored under another name here")
    assert run(tmp_path, "--json") == 0
    document = as_json(captured)
    assert sorted(c["chat_id"] for c in document["channels"]) == [-1004, -1003, -1002, -1001]
    assert document["totals"]["files"] == 7
    copy = next(p for p in document["problems"] if p["folder"].endswith(name))
    assert copy["kind"] == "not_a_channel" and "not a chat id" in copy["message"]


def every_view(root: Path, captured: Console, chat: str) -> dict[str, str]:
    """The output of `tgdl status` in each of its forms, which must all succeed."""
    outputs = {}
    for args in ([], ["--json"], ["--details"], [chat], [chat, "--json"]):
        captured.export_text(clear=True)
        code = run(root, *args)
        out = outputs[" ".join(args)] = captured.export_text(clear=True)
        assert code == 0 and "Unexpected error" not in out, (args, out)
    return outputs


@pytest.mark.parametrize("mark_date", ["1e400", "99999999999999", "-5", "1e30"])
def test_a_sync_state_with_a_date_out_of_range(tmp_path: Path, captured: Console, mark_date: str) -> None:
    """`status --json`, `status CHAT` and even the table failed with "Unexpected error:
    OverflowError" or "OSError: [Errno 22]" on a mark date no calendar has."""
    sample = sample_library(tmp_path)
    path = sample.folder(sample.alpha) / ".tgdl" / "sync.json"
    path.write_text(
        path.read_text("utf-8").replace('"mark_date": ', f'"mark_date": {mark_date}, "was": '), "utf-8"
    )
    outputs = every_view(tmp_path, captured, "Alpha")
    alpha = next(c for c in json.loads(outputs["--json"])["channels"] if c["chat_id"] == -1001)
    assert alpha["sync"]["mark_date"] is None and alpha["files"]["downloaded"] == 2


@pytest.mark.parametrize(
    "saved_at",
    ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00", "0001-01-01T00:00:00", "1969-12-31"],
)
def test_a_history_saved_at_a_time_out_of_range(tmp_path: Path, captured: Console, saved_at: str) -> None:
    sample = sample_library(tmp_path)
    path = sample.folder(sample.alpha) / ".tgdl" / "messages.json"
    data = json.loads(path.read_text("utf-8"))
    data["saved_at"] = saved_at
    path.write_text(json.dumps(data), "utf-8")
    outputs = every_view(tmp_path, captured, "Alpha")
    alpha = next(c for c in json.loads(outputs["--json"])["channels"] if c["chat_id"] == -1001)
    assert alpha["history_saved_at"] is not None  # the time of the file stands in


def test_posts_dated_beyond_what_the_system_can_show(tmp_path: Path, captured: Console) -> None:
    """The history cache takes a post date up to 2**36 s (year 4147); Windows dates stop at
    the year 3000, so `status CHAT` failed on such a cache with OSError [Errno 22]."""
    sample = sample_library(tmp_path)
    path = sample.folder(sample.alpha) / ".tgdl" / "messages.json"
    data = json.loads(path.read_text("utf-8"))
    for message in data["messages"]:
        message["date"] = 2**36 - 1
    path.write_text(json.dumps(data), "utf-8")
    outputs = every_view(tmp_path, captured, "Alpha")
    history = json.loads(outputs["Alpha --json"])["channel"]["history"]
    assert history["files"] == 4 and history["last_date"] is None


def test_metadata_files_dated_far_in_the_future(tmp_path: Path, captured: Console) -> None:
    sample = sample_library(tmp_path)
    future = 253_402_300_800 + 400 * 86400  # past the year 9999 (Windows allows up to 30828)
    try:
        for name in ("manifest.json", "messages.json"):
            os.utime(sample.folder(sample.gamma) / ".tgdl" / name, (future, future))
    except (OSError, OverflowError, ValueError):
        pytest.skip("this file system takes no such time")
    every_view(tmp_path, captured, "Gamma")


def test_hostile_titles_and_paths_in_every_view(tmp_path: Path, captured: Console) -> None:
    root = tmp_path / "a[bold] [/]b"
    sample = sample_library(root, hostile=True)
    assert run(root) == 0
    out = captured.export_text()
    assert "[bold]Evil[/]" in out and "\x1b" not in out and "‮" not in out
    # The table wraps the cell at one of its spaces: the literal "[/]" stays beside its words.
    assert "Drive › tgdl/Beta" in out and ("tgdl/Beta [/]" in out or "[/] folder" in out)
    assert says(out, str(sample.export))  # the export folder's path, brackets and all
    captured.export_text(clear=True)
    assert run(root, "-1001") == 0
    out = captured.export_text()
    assert out.startswith("[bold]Evil[/]") and "\x1b" not in out and "[link=x]" in out
    captured.export_text(clear=True)
    assert run(root, "--json") == 0
    document = as_json(captured)
    titles = {c["chat_id"]: c["title"] for c in document["channels"]}
    assert titles[-1001] == HOSTILE  # data, exactly as the channel has it
    assert document["export_dir"] == str(sample.export)


#: Half a surrogate pair in a name: Windows takes it (names are UTF-16 there), and elsewhere it is
#: how Python reads a name that is not UTF-8 (the byte 0xff).
HALF_PAIR_NAME = "Stuff \udcff"


def test_the_json_holds_no_half_surrogate_pair(tmp_path: Path, captured: Console) -> None:
    """`--json` wrote a folder named so as "Stuff \\udcff", which strict JSON parsers refuse.
    Such a character becomes U+FFFD, as the hooks' documents have it (and the screen shows it)."""
    sample = sample_library(tmp_path)
    try:
        (sample.export / HALF_PAIR_NAME).mkdir()
        (sample.export / HALF_PAIR_NAME / ".tgdl").mkdir()
    except (OSError, UnicodeError):
        pytest.skip("this file system takes no such name")
    assert run(tmp_path, "--json") == 0
    document = as_json(captured)
    assert not has_lone_surrogate(document)
    folders = [p["folder"] for p in document["problems"]]
    assert str(sample.export / "Stuff \ufffd") in folders


def test_the_overview_answers_fast_on_a_large_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """300 channels: the overview reads the beginning of each history only. The bound is
    generous (a slow machine passes); a regression to reading every history fails it, and so
    does reading a whole history at all."""
    export = tmp_path / "export"
    many_channels(export, 300)
    big = history("Big", [10] * 2000)  # one history far larger than the beginning that is read
    write_channel(export, Channel(-999, "Big", big, downloaded=big[1:10], files=False))

    def whole(self: MessageCache) -> Any:
        raise AssertionError("the overview must not parse a whole history")

    monkeypatch.setattr(MessageCache, "load", whole)
    started = time.perf_counter()
    library = lib.read_library(export)
    lib.volume_usage(library)
    elapsed = time.perf_counter() - started
    assert len(library.channels) == 301 and library.find(-999) is not None
    assert elapsed < 10, f"{elapsed:.2f} s for 301 channels"


# ─── The menu ─────────────────────────────────────────────────


@pytest.fixture
def menu_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    install_fake_pipeline(monkeypatch)
    sample_library(tmp_path)
    return FakeApp(make_settings(tmp_path), FakeApi(chats("Alpha")))


async def test_menu_overview_channel_page_and_back(
    monkeypatch: pytest.MonkeyPatch, menu_app: FakeApp
) -> None:
    app = menu_app
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", -1001),  # Alpha in the list
            ("select", PromptBack),  # Esc on its page: back to the list
            ("select", BACK),
        ],
    )
    await status_flow(app)
    assert not script.answers
    choices = script.calls[0][2]
    assert choices[0].value == BACK and {c.value for c in choices[1:]} == {-1001, -1002, -1003, -1004}
    out = app.console.export_text()
    assert "Looked at, nothing downloaded" in out and "Organization" in out


async def test_menu_opens_the_channel_page_and_comes_back(
    monkeypatch: pytest.MonkeyPatch, menu_app: FakeApp
) -> None:
    app = menu_app
    opened: list[Any] = []
    from tgdl.ui.flows import channel as channel_module

    async def run_flow(self: Any) -> None:
        opened.append((self.chat.id, self.chat.title, self.trail))
        raise PromptBack  # Esc at its first question

    monkeypatch.setattr(channel_module.ChannelFlow, "run", run_flow)
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", -1003),  # Gamma
            ("select", "open"),  # its channel page (Esc there: back to Gamma's page)
            ("select", "open"),  # again
            ("select", BACK),  # back to the list
            ("select", BACK),  # out
        ],
    )
    await status_flow(app)
    assert not script.answers
    assert opened == [(-1003, "Gamma", ("Library", "Gamma"))] * 2


async def test_menu_with_nothing_downloaded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    app = FakeApp(make_settings(tmp_path), FakeApi([]))
    script = ScriptedPrompts(monkeypatch)
    await status_flow(app)
    assert script.pauses == 1 and "Nothing downloaded yet" in app.console.export_text()


async def test_main_menu_has_the_entry(monkeypatch: pytest.MonkeyPatch, menu_app: FakeApp) -> None:
    from tgdl.ui.flows import main_menu

    script = ScriptedPrompts(monkeypatch, [("select", "status"), ("select", BACK), ("select", "exit")])
    assert await main_menu(menu_app) == 0
    assert not script.answers
    assert any(c.value == "status" for c in script.calls[0][2])


def test_cli_sort_choices_match_the_library() -> None:
    assert cli.STATUS_SORTS == lib.SORT_KEYS


def test_the_documentation_names_every_value_of_the_json() -> None:
    """The schema in the documentation left out the sync state "unreadable" and the problem kind
    "broken_sync_state", which `--json` writes. It is in docs/status-and-doctor.md."""
    page = (Path(__file__).resolve().parents[3] / "docs" / "status-and-doctor.md").read_text("utf-8")
    schema = page.split("## What is downloaded: `tgdl status`")[1].split("\n## ")[0]
    for value in (*lib.SyncMode, *lib.ProblemKind):
        assert f'"{value.value}"' in schema, value


def test_logs_go_to_stderr_while_a_document_is_made(capsys: pytest.CaptureFixture[str]) -> None:
    from rich.logging import RichHandler

    from tgdl.ui.flows.status import logs_to_stderr

    console = recording_console()
    handler = RichHandler(console=console)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        with logs_to_stderr():
            logging.getLogger("tgdl.test").warning("to stderr")
        logging.getLogger("tgdl.test").warning("to the console")
    finally:
        root.removeHandler(handler)
    assert handler.console is console
    assert "to stderr" in capsys.readouterr().err
    out = console.export_text()
    assert "to the console" in out and "to stderr" not in out and isinstance(console.file, io.StringIO)
