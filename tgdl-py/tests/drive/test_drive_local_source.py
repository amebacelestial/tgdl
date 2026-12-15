"""Drive mode for files that are already on this computer: they are uploaded from the disk,
with the same upload and the same manifest record, and nothing is asked from Telegram."""

from __future__ import annotations

import hashlib
import os
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
from drive_fakes import AppApi, FakeDrive, StreamApi
from test_drive_app import (
    DriveApp,
    channel,
    content,
    expected_tree,
    make_channel,
    queued,
    run_download,
    uploaded,
)

from factories import CHAT_ID, video
from tgdl.app import PATCHED_TDLIB_HELP, AppError, HistoryMode
from tgdl.downloader import manager as manager_module
from tgdl.downloader import remote as remote_module
from tgdl.downloader import stream as stream_module
from tgdl.downloader.manager import DownloadJob
from tgdl.downloader.remote import (
    NO_STREAMING,
    LocalSource,
    RemoteDownloadManager,
    RemoteTarget,
    local_sources,
    read_local_file,
)
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Context, Entry, EntryStatus
from tgdl.remote.gdrive import CHUNK_UNIT
from tgdl.store.layout import META_DIR_NAME, meta_dir
from tgdl.store.manifest import Manifest
from tgdl.ui.flows import ChannelFlow

CHAT = -100123
MIB = 1 << 20


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


@pytest.fixture(autouse=True)
def no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(manager_module, "_sleep", fake_sleep)
    monkeypatch.setattr(stream_module, "_sleep", fake_sleep)


def data_of(message_id: int, size: int) -> bytes:
    return bytes((i * (message_id + 5) + i // 173) % 256 for i in range(size))


def write(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def snapshot(folder: Path) -> dict[str, tuple[bytes, int]]:
    """Content and modification time of every media file below `folder`."""
    return {
        path.relative_to(folder).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(folder.rglob("*"))
        if path.is_file() and META_DIR_NAME not in path.relative_to(folder).parts
    }


# ─── the upload manager ───────────────────────────────────────


def manager_for(
    drive: FakeDrive, tmp_path: Path, telegram: dict[int, bytes], **options: Any
) -> tuple[StreamApi, RemoteDownloadManager, Path, str]:
    api = StreamApi(telegram, CHAT)
    store = drive.client(tmp_path, chunk_size=2 * CHUNK_UNIT)
    folder = drive.add("Channel", drive.add("tgdl"))
    base = tmp_path / "export" / str(CHAT)
    manager = RemoteDownloadManager(api, RemoteTarget(store, folder, base, "Channel"), **options)
    return api, manager, base, folder


def job(base: Path, message_id: int, relative: str, size: int) -> DownloadJob:
    return DownloadJob(message_id, CHAT, message_id, base.joinpath(*relative.split("/")), size)


async def test_a_local_file_is_uploaded_from_the_disk_without_telegram(
    drive: FakeDrive, tmp_path: Path
) -> None:
    data = data_of(1, 2 * MIB + 77)  # several upload chunks and several read parts
    base = tmp_path / "export" / str(CHAT)
    local = write(base / "Part 1" / "01. Intro [HD].mp4", data)
    before = snapshot(base)
    sources = {1: LocalSource(local, len(data), "video/mp4", 1_700_000_000)}
    # Telegram would serve other bytes: if it were asked, the drive would hold the wrong file.
    api, manager, base, folder = manager_for(drive, tmp_path, {1: b"\0" * len(data)}, local=sources)
    report = await manager.run([job(base, 1, "Part 1/01. Intro [HD].mp4", len(data))])

    assert report.done == [1] and report.failed == {} and report.bytes == len(data)
    assert drive.tree(folder) == {"Part 1": None, "Part 1/01. Intro [HD].mp4": data}
    assert api.reads == [] and api.lookups == []  # no Telegram traffic at all
    assert manager.from_disk == {1}
    stored = drive.find("Part 1/01. Intro [HD].mp4", folder)
    assert (stored["mimeType"], stored["modifiedTime"]) == ("video/mp4", "2023-11-14T22:13:20Z")
    remote = manager.uploaded[1]
    assert (remote.size, remote.md5) == (len(data), hashlib.md5(data).hexdigest())
    assert len(drive.sessions) == 1  # the same resumable upload a streamed file gets
    assert snapshot(base) == before  # the local file is only read


async def test_local_and_streamed_files_in_the_same_run(drive: FakeDrive, tmp_path: Path) -> None:
    telegram = {1: data_of(1, MIB + 5), 2: data_of(2, 400_000), 3: data_of(3, 300_000)}
    base = tmp_path / "export" / str(CHAT)
    local = write(base / "A" / "one.mp4", telegram[1])
    sources = {1: LocalSource(local, len(telegram[1]))}
    api, manager, base, folder = manager_for(drive, tmp_path, telegram, local=sources)
    jobs = [
        job(base, 1, "A/one.mp4", len(telegram[1])),
        job(base, 2, "A/two.mp4", len(telegram[2])),
        job(base, 3, "B/three.mp4", len(telegram[3])),
    ]
    report = await manager.run(jobs)

    assert sorted(report.done) == [1, 2, 3]
    assert drive.tree(folder) == {
        "A": None,
        "A/one.mp4": telegram[1],
        "A/two.mp4": telegram[2],
        "B": None,
        "B/three.mp4": telegram[3],
    }
    assert sorted({message_id for message_id, _ in api.reads}) == [2, 3]
    assert sorted(api.lookups) == [2, 3]
    assert manager.from_disk == {1}


@pytest.mark.parametrize("change", ["shorter", "longer", "deleted", "folder"])
async def test_a_local_file_that_is_no_longer_complete_is_streamed_instead(
    drive: FakeDrive, tmp_path: Path, change: str
) -> None:
    data = data_of(1, 500_000)
    base = tmp_path / "export" / str(CHAT)
    local = write(base / "A" / "one.mp4", data)
    sources = {1: LocalSource(local, len(data))}  # found complete when the run was prepared
    if change == "shorter":
        local.write_bytes(data[:1000])
    elif change == "longer":
        local.write_bytes(data + b"more")
    else:
        local.unlink()
        if change == "folder":
            local.mkdir()
    left = snapshot(base)
    api, manager, base, folder = manager_for(drive, tmp_path, {1: data}, local=sources)
    report = await manager.run([job(base, 1, "A/one.mp4", len(data))])

    assert report.done == [1]
    assert drive.tree(folder) == {"A": None, "A/one.mp4": data}  # Telegram's bytes
    assert api.lookups == [1] and api.reads == [(1, 0)]
    assert manager.from_disk == set()
    assert snapshot(base) == left  # whatever is on the disk stays as it is


async def test_a_local_file_that_cannot_be_read_falls_back_to_telegram(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = data_of(1, 700_000)
    base = tmp_path / "export" / str(CHAT)
    local = write(base / "A" / "one.mp4", data)

    async def broken(path: Path, size: int) -> AsyncGenerator[bytes]:
        yield data[:1000]
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(remote_module, "read_local_file", broken)
    api, manager, base, folder = manager_for(
        drive, tmp_path, {1: data}, local={1: LocalSource(local, len(data))}
    )
    report = await manager.run([job(base, 1, "A/one.mp4", len(data))])

    assert report.done == [1] and drive.tree(folder) == {"A": None, "A/one.mp4": data}
    assert api.lookups == [1] and manager.from_disk == set()
    assert local.read_bytes() == data


async def test_without_streaming_only_local_files_can_be_sent(drive: FakeDrive, tmp_path: Path) -> None:
    telegram = {1: data_of(1, 300_000), 2: data_of(2, 300_000)}
    base = tmp_path / "export" / str(CHAT)
    local = write(base / "A" / "one.mp4", telegram[1])
    api, manager, base, folder = manager_for(
        drive, tmp_path, telegram, local={1: LocalSource(local, len(telegram[1]))}, streaming=False
    )
    report = await manager.run(
        [job(base, 1, "A/one.mp4", len(telegram[1])), job(base, 2, "A/two.mp4", len(telegram[2]))]
    )

    assert report.done == [1] and list(report.failed) == [2]
    assert report.failed[2] == f"two.mp4: {NO_STREAMING}"
    assert drive.tree(folder) == {"A": None, "A/one.mp4": telegram[1]}
    assert api.reads == [] and api.lookups == []


async def test_read_local_file_yields_the_bytes_in_parts_and_notices_a_short_file(tmp_path: Path) -> None:
    data = data_of(7, 2 * MIB + 123)
    path = write(tmp_path / "file.bin", data)
    parts = [part async for part in read_local_file(path, len(data))]
    assert b"".join(parts) == data and [len(part) for part in parts] == [MIB, MIB, 123]
    with pytest.raises(OSError, match="ended after"):
        [part async for part in read_local_file(path, len(data) + 1)]
    assert path.read_bytes() == data


def test_local_sources_only_counts_complete_regular_files(tmp_path: Path) -> None:
    out_dir = tmp_path / "export" / str(CHAT_ID)
    manifest = Manifest(meta_dir(out_dir))
    messages = [video(f"File {i}", size=1000 + i) for i in range(6)]
    entries = [
        Entry(m, Context(), out_dir / "New" / f"{i}.mp4", EntryStatus.DONE) for i, m in enumerate(messages)
    ]
    for entry in entries[:3]:  # downloaded by tgdl, at the entry's own path
        manifest.record(entry, out_dir, "by_date")
    write(entries[0].path, b"a" * 1000)  # complete
    write(entries[1].path, b"b" * 500)  # wrong size
    entries[2].path.mkdir(parents=True)  # a folder with the file's name
    # Downloaded earlier under another layout: the manifest knows where.
    old = Entry(messages[3], Context(), out_dir / "Old layout" / "three.mp4", EntryStatus.DONE)
    write(old.path, b"d" * 1003)
    manifest.record(old, out_dir, "by_date")
    # A record of an upload says where the file is on the drive, not on this computer.
    uploaded_to = Entry(messages[4], Context(), out_dir / "Elsewhere" / "four.mp4", EntryStatus.DONE)
    write(uploaded_to.path, b"e" * 1004)
    record = manifest.record(uploaded_to, out_dir, "by_date")
    record.remote_id = "f-123"
    # entries[5]: nothing on the disk.
    unknown_size = Entry(video("No size", size=0), Context(), out_dir / "New" / "empty.mp4")
    write(unknown_size.path, b"")
    manifest.record(unknown_size, out_dir, "by_date")

    found = local_sources([*entries, unknown_size], manifest, out_dir)
    assert sorted(found) == sorted([messages[0].id, messages[3].id])
    first, moved = found[messages[0].id], found[messages[3].id]
    assert (first.path, first.size, first.mime_type) == (entries[0].path, 1000, "video/mp4")
    assert first.modified == messages[0].date
    assert (moved.path, moved.size) == (old.path, 1003)
    # Only for the message the record is about: at the new place of message 3 lies another file.
    write(entries[3].path, b"x" * 1003)
    assert local_sources(entries[3:4], manifest, out_dir) == {messages[3].id: moved}


def test_a_local_file_counts_only_when_tgdl_downloaded_it_for_that_message(tmp_path: Path) -> None:
    out_dir = tmp_path / "export" / str(CHAT_ID)
    manifest = Manifest(meta_dir(out_dir))
    messages = [video(f"File {i}", size=2000) for i in range(5)]
    entries = [
        Entry(m, Context(), out_dir / "A" / f"{i}.mp4", EntryStatus.DONE) for i, m in enumerate(messages)
    ]
    for entry in entries:
        write(entry.path, bytes(2000))  # each one complete as far as the size says
    # 0: no record at all (the user put it there, or another tool did).
    # 1: a record of message 1, but the message's file has another unique id now.
    manifest.record(entries[1], out_dir, "by_date").unique_id = "replaced on Telegram since"
    # 2: a record of an unfinished download.
    partial = manifest.record(entries[2], out_dir, "by_date")
    partial.status = EntryStatus.PARTIAL
    # 3: recorded at a path that a record of another message names too (the older layout put
    # message 4's file there): which of the two it is cannot be told.
    manifest.record(entries[3], out_dir, "by_date")
    manifest.record(Entry(messages[4], Context(), out_dir / "a" / "3.MP4", EntryStatus.DONE), out_dir)
    # 4: its record names that same path, not its own.

    assert local_sources(entries, manifest, out_dir) == {}

    # A record without a unique id (an older manifest) still counts by message and size.
    clean = Manifest(meta_dir(out_dir))
    clean.record(entries[0], out_dir, "by_date").unique_id = ""
    assert sorted(local_sources(entries, clean, out_dir)) == [messages[0].id]


def test_local_sources_never_take_the_short_name_of_another_file(tmp_path: Path) -> None:
    """On a volume with 8.3 names, ``RELATR~1.PDF`` opens ``Relatório completo.pdf``: when
    both had the same size, that other file was uploaded under this one's name."""
    out_dir = tmp_path / "export" / str(CHAT_ID)
    folder = out_dir / "Documents"
    write(folder / "Short name probe.txt", b"")
    short_names = (folder / "SHORTN~1.TXT").exists()
    (folder / "Short name probe.txt").unlink()
    if not short_names:
        pytest.skip("this volume gives files no 8.3 short names")
    messages = [video("Full name", size=100), video("Short name", size=100)]
    entries = [
        Entry(messages[0], Context(), folder / "Relatório completo.pdf", EntryStatus.DONE),
        Entry(messages[1], Context(), folder / "RELATR~1.PDF", EntryStatus.DONE),
    ]
    write(entries[0].path, b"a" * 100)
    manifest = Manifest(meta_dir(out_dir))
    for entry in entries:  # both recorded as downloaded: only the short name tells them apart
        manifest.record(entry, out_dir)
    found = local_sources(entries, manifest, out_dir)
    assert sorted(found) == [messages[0].id]


# ─── through the App and the channel flow ─────────────────────


async def downloaded_locally(tmp_path: Path, drive: FakeDrive, count: int = 5):
    """A channel downloaded to this computer in an earlier session (not a drive channel)."""
    messages, files = make_channel(count)
    api = AppApi(messages, files)
    flow, outcome = await run_download(DriveApp(tmp_path, api, drive))
    assert flow.data.drive is False and outcome is not None and len(outcome.done) == count + 1
    assert drive.tree() == {}
    return messages, files, api, flow


async def test_a_channel_on_this_computer_is_copied_to_the_drive(drive: FakeDrive, tmp_path: Path) -> None:
    _, files, api, local = await downloaded_locally(tmp_path, drive)
    out_dir = local.data.out_dir
    before = snapshot(out_dir)
    reads, lookups = len(api.reads), len(api.lookups)

    app = DriveApp(tmp_path, api, drive)
    app.drive = True  # --drive, the menu's destination question, or "destination": "drive"
    flow, outcome = await run_download(app)

    assert outcome is not None and not outcome.failed and len(outcome.done) == 6
    assert uploaded(drive, flow) == expected_tree(flow, files)  # byte for byte what is on the disk
    assert uploaded(drive, flow) == {path: data for path, (data, _) in before.items()}
    assert (len(api.reads), len(api.lookups)) == (reads, lookups)  # Telegram was not asked for anything
    assert snapshot(out_dir) == before  # the local files are neither moved, changed nor deleted
    assert (
        "Source: 6 files (~1.6 MB) uploaded from this computer (the local files are kept); "
        "nothing is read from Telegram" in app.output
    )
    assert "streamed from Telegram; nothing is saved" not in app.output
    # The same manifest records a streamed upload leaves.
    manifest = Manifest.load(out_dir / META_DIR_NAME)
    assert manifest.remote["folder"] == "tgdl/Series" and len(manifest.remote_records) == 6
    for record in manifest.records:
        data = before[record.path][0]
        assert record.status is EntryStatus.DONE and record.size == len(data)
        assert record.md5 == hashlib.md5(data).hexdigest()
        assert drive.find(record.path, manifest.remote["folder_id"])["id"] == record.remote_id

    # From now on it is a drive channel, whatever the session asks for; nothing is sent twice.
    later = DriveApp(tmp_path, api, drive)
    flow, outcome = await run_download(later)
    assert flow.data.drive is True and outcome is None and "already downloaded" in later.output
    assert len(drive.sessions) == 6 and snapshot(out_dir) == before


async def test_only_the_complete_local_files_come_from_the_disk(drive: FakeDrive, tmp_path: Path) -> None:
    messages, files, api, local = await downloaded_locally(tmp_path, drive)
    out_dir = local.data.out_dir
    paths = {path.name: path for path in out_dir.rglob("*") if path.is_file()}
    paths["01. Episode 1.mp4"].unlink()  # no longer on this computer
    paths["02. Episode 2.mp4"].write_bytes(b"cut short")  # there, with the wrong size
    same_size = bytes(len(files[messages[5].id]))
    paths["Summary.pdf"].write_bytes(same_size)  # complete as far as the size says: sent as it is
    before = snapshot(out_dir)
    reads, lookups = len(api.reads), len(api.lookups)

    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    flow, outcome = await run_download(app)

    assert outcome is not None and not outcome.failed and len(outcome.done) == 6
    expected = expected_tree(flow, files)
    expected["Season B/material/Summary.pdf"] = same_size
    assert uploaded(drive, flow) == expected
    streamed = [messages[0].id, messages[1].id]
    assert sorted({message_id for message_id, _ in api.reads[reads:]}) == streamed
    assert sorted(api.lookups[lookups:]) == streamed
    assert (
        "Source: 4 files (~1.0 MB) uploaded from this computer (the local files are kept); "
        "2 files (~592.8 KB) streamed from Telegram" in app.output
    )
    assert snapshot(out_dir) == before  # the short file is still there, untouched


async def test_a_file_tgdl_did_not_download_is_streamed(drive: FakeDrive, tmp_path: Path) -> None:
    # The files are in the channel's folder with the right sizes, but no download of tgdl put
    # them there (copied by the user, say): one of them holds other bytes of that size.
    _, files, api, local = await downloaded_locally(tmp_path, drive, count=2)
    out_dir = local.data.out_dir
    (out_dir / META_DIR_NAME / "manifest.json").unlink()
    impostor = next(out_dir.rglob("01. Episode 1.mp4"))
    impostor.write_bytes(bytes(impostor.stat().st_size))
    before = snapshot(out_dir)
    reads = len(api.reads)

    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    flow, outcome = await run_download(app)

    assert outcome is not None and not outcome.failed and len(outcome.done) == 3
    assert uploaded(drive, flow) == expected_tree(flow, files)  # Telegram's bytes, not the impostor
    assert len(api.reads) > reads
    assert "uploaded from this computer" not in app.output
    assert "(streamed from Telegram; nothing is saved on this computer)" in app.output
    assert snapshot(out_dir) == before


async def test_another_messages_file_at_the_new_place_is_not_taken_for_this_one(
    drive: FakeDrive, tmp_path: Path
) -> None:
    # Two files of one size downloaded to this computer, then given each other's names in the
    # tree: at the new place of each one lies the other one's file.
    messages = [video(f"Episode {n}\nSeason A", size=300_000) for n in (1, 2)]
    files = {m.id: content(m.id, 300_000) for m in messages}
    api = AppApi(messages, files)
    first, _ = await run_download(DriveApp(tmp_path, api, drive))
    assert first.index is not None
    out_dir = first.data.out_dir
    where = {e.msg.id: e.path.relative_to(out_dir).as_posix() for e in first.index.entries}
    one, two = messages[0].id, messages[1].id
    assert where[one].rsplit("/", 1)[0] == where[two].rsplit("/", 1)[0]  # one folder
    before = snapshot(out_dir)
    reads = len(api.reads)

    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    swap = [
        {"op": "rename", "id": one, "name": where[two].rsplit("/", 1)[1]},
        {"op": "rename", "id": two, "name": where[one].rsplit("/", 1)[1]},
    ]
    app.save_arrangement(await channel(app), first.index.strategy.strategy, swap)
    flow, outcome = await run_download(app)

    assert outcome is not None and not outcome.failed and len(outcome.done) == 2
    assert uploaded(drive, flow) == {where[two]: files[one], where[one]: files[two]}
    assert len(api.reads) == reads  # each one from its own copy, where its download put it
    assert snapshot(out_dir) == before


async def test_a_file_replaced_on_telegram_is_not_taken_from_the_old_copy(
    drive: FakeDrive, tmp_path: Path
) -> None:
    import dataclasses

    messages, _, api, local = await downloaded_locally(tmp_path, drive, count=2)
    # The channel replaced the first episode with another file of the same size.
    old = messages[0]
    new_media = dataclasses.replace(old.media, unique_id="U-replaced", file_id=777)
    api.messages[0] = dataclasses.replace(old, media=new_media)
    api.files[old.id] = bytes(reversed(api.files[old.id]))
    reads = len(api.reads)

    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    chat = await api.get_chat(CHAT_ID)
    flow = ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True, history_mode=HistoryMode.FULL)
    outcome = await flow.run()

    assert outcome is not None and not outcome.failed and len(outcome.done) == 3
    assert uploaded(drive, flow) == expected_tree(flow, api.files)  # the new file
    assert {message_id for message_id, _ in api.reads[reads:]} == {old.id}
    assert next(local.data.out_dir.rglob("01. Episode 1.mp4")).read_bytes() != api.files[old.id]


async def test_a_channel_half_way_to_the_drive_sends_the_rest_from_this_computer(
    drive: FakeDrive, tmp_path: Path
) -> None:
    from tgdl.selection import Selection

    messages, files, api, local = await downloaded_locally(tmp_path, drive)
    out_dir = local.data.out_dir
    before = snapshot(out_dir)
    reads, lookups = len(api.reads), len(api.lookups)
    chat = await api.get_chat(CHAT_ID)

    # A first run sends part of the channel: those records now say where the files are on
    # the drive; the others still say where tgdl downloaded them on this computer.
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    part = Selection.of_messages(m.id for m in messages[:3])
    outcome = await ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True, only=part).run()
    assert outcome is not None and len(outcome.done) == 3
    manifest = Manifest.load(out_dir / META_DIR_NAME)
    assert sorted(r.msg_id for r in manifest.remote_records) == sorted(m.id for m in messages[:3])
    assert all(not r.remote_id and r.status is EntryStatus.DONE for r in manifest.records[3:])

    later = DriveApp(tmp_path, api, drive)  # a drive channel now, whatever the session asks
    flow, outcome = await run_download(later)
    assert outcome is not None and not outcome.failed and len(outcome.done) == 3
    assert "Source: 3 files (~754.4 KB) uploaded from this computer" in " ".join(later.output.split())
    assert uploaded(drive, flow) == expected_tree(flow, files)
    assert (len(api.reads), len(api.lookups)) == (reads, lookups)
    assert snapshot(out_dir) == before


async def test_the_stock_library_can_send_what_is_on_this_computer(drive: FakeDrive, tmp_path: Path) -> None:
    _, files, api, _ = await downloaded_locally(tmp_path, drive, count=2)
    api.remote_read = False  # a TDLib build that cannot read files in parts
    reads = len(api.reads)
    # A new message, not on this computer: it needs the patched library.
    new = video("Episode 9\nSeason B", size=222_222)
    api.messages.append(new)
    api.files[new.id] = content(new.id, 222_222)

    # Mixed: the local files are sent, the other one fails and says why.
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    flow, outcome = await run_download(app)
    assert outcome is not None and sorted(e.msg.id for e in outcome.done) == sorted(files)
    assert list(outcome.failed) == [new.id] and NO_STREAMING in outcome.failed[new.id]
    assert len(api.reads) == reads
    assert uploaded(drive, flow) == {
        p: c for p, c in expected_tree(flow, api.files).items() if c in files.values()
    }

    # Nothing local in this run: the usual help, before anything is tried. A file of the right
    # size put by hand at its place does not change that: tgdl did not download it.
    again = DriveApp(tmp_path, api, drive)
    data = await channel(again)
    assert flow.index is not None
    index = again.build_index(data, flow.index.strategy, MediaFilter.all(), flow.candidates)
    write(next(e.path for e in index.entries if e.msg.id == new.id), api.files[new.id])
    with pytest.raises(AppError) as info:
        await run_download(again)
    assert str(info.value) == PATCHED_TDLIB_HELP
    assert len(api.reads) == reads


async def test_with_the_stock_library_the_pages_say_which_files_cannot_be_sent(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgdl.ui.prompts import BACK

    _, _, api, local = await downloaded_locally(tmp_path, drive, count=2)
    os.remove(next(local.data.out_dir.rglob("01. Episode 1.mp4")))  # not on this computer any more
    api.remote_read = False  # a TDLib build that cannot read files in parts

    # --yes: the plan printed before the run.
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    _, outcome = await run_download(app)
    assert outcome is not None and len(outcome.done) == 2 and len(outcome.failed) == 1
    text = " ".join(app.output.split())
    assert "streamed from Telegram" not in text
    assert (
        "Source: 2 files (~420.4 KB) uploaded from this computer (the local files are kept); "
        "1 file (~293.0 KB) cannot be sent: the TDLib library in use cannot read files from Telegram "
        "without saving them (drive mode needs the build with readFileRemotePart)" in text
    )

    # The download page says the same before the user answers.
    page = DriveApp(tmp_path, api, drive)
    answers = [("select", HistoryMode.CACHE), ("select", "all"), ("confirm", False), ("select", BACK)]
    queued(monkeypatch, answers)
    await ChannelFlow(page, await api.get_chat(CHAT_ID), media_filter=MediaFilter.all()).run()
    text = " ".join(page.output.split())
    assert "streamed from Telegram" not in text
    assert "Source 1 file (~293.0 KB) cannot be sent: the TDLib library in use cannot read files" in text


async def test_with_the_stock_library_the_space_needed_is_what_can_be_sent(
    drive: FakeDrive, tmp_path: Path
) -> None:
    _, _, api, local = await downloaded_locally(tmp_path, drive, count=2)
    os.remove(next(local.data.out_dir.rglob("01. Episode 1.mp4")))  # 293.0 KB that cannot be sent
    api.remote_read = False  # a TDLib build that cannot read files in parts
    drive.quota_limit, drive.quota_usage = 1_500_000, 1_000_000  # 488.3 KB free: enough for the rest
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    _, outcome = await run_download(app)  # an automatic run is not refused for room it never uses

    assert outcome is not None and len(outcome.done) == 2 and len(outcome.failed) == 1
    assert "Free space: 488.3 KB on Google Drive" in app.output
    assert "Not enough free space" not in app.output


async def test_local_mode_is_not_affected(drive: FakeDrive, tmp_path: Path) -> None:
    _, _, api, local = await downloaded_locally(tmp_path, drive, count=1)
    app = DriveApp(tmp_path, api, drive)
    data = await channel(app)
    assert data.drive is False
    index = app.build_index(data, local.index.strategy, MediaFilter.all(), local.candidates)
    assert all(e.status is EntryStatus.DONE for e in index.entries)
    assert app.local_sources(data, index.entries) == {}  # a drive-mode notion only


async def test_the_download_page_says_where_the_files_come_from(
    drive: FakeDrive, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgdl.ui.prompts import BACK

    _, files, api, local = await downloaded_locally(tmp_path, drive, count=2)
    os.remove(next(local.data.out_dir.rglob("01. Episode 1.mp4")))
    app = DriveApp(tmp_path, api, drive)
    app.drive = True
    app.set_drive_folder(await channel(app), "Backups/[2024] Channel")
    asked = queued(
        monkeypatch,
        [
            ("select", HistoryMode.CACHE),  # a history was saved by the local session
            ("select", "all"),
            ("confirm", False),  # the page is read, the upload is not started
            ("select", "all"),
            ("confirm", True),
            ("select", BACK),
        ],
    )
    flow = ChannelFlow(app, await api.get_chat(CHAT_ID), media_filter=MediaFilter.all())
    outcome = await flow.run()

    assert outcome is not None and len(outcome.done) == 3
    lines = [" ".join(line.split()) for line in app.output.splitlines()]
    assert "Destination Google Drive › Backups/[2024] Channel" in lines  # brackets printed as they are
    assert (
        "Source 2 files (~420.4 KB) uploaded from this computer (the local files are kept); "
        "1 file (~293.0 KB) streamed from Telegram" in lines
    )
    assert [kind for kind, _ in asked].count("confirm") == 2
    assert uploaded(drive, flow) == expected_tree(flow, files)

    # A channel with nothing on this computer keeps the text it always had.
    fresh_messages, fresh_files = make_channel(1)
    fresh_api = AppApi(fresh_messages, fresh_files)
    fresh = DriveApp(tmp_path / "fresh", fresh_api, drive)
    fresh.drive = True
    fresh.set_drive_folder(await channel(fresh), "Backups/Fresh")
    answers = [("select", HistoryMode.CACHE), ("select", "all"), ("confirm", True), ("select", BACK)]
    queued(monkeypatch, answers)
    await ChannelFlow(fresh, await fresh_api.get_chat(CHAT_ID), media_filter=MediaFilter.all()).run()
    text = " ".join(fresh.output.split())
    assert "Google Drive › Backups/Fresh (streamed from Telegram; nothing is saved on this computer)" in text
    assert "uploaded from this computer" not in text
