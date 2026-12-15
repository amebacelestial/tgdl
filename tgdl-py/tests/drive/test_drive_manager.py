from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

import pytest
from drive_fakes import REASON_MESSAGES, FakeDrive, StreamApi

from tgdl.downloader import manager as manager_module
from tgdl.downloader import stream as stream_module
from tgdl.downloader.manager import DownloadEvent, DownloadEventKind, DownloadJob
from tgdl.downloader.remote import RemoteDownloadManager, RemoteTarget
from tgdl.remote.gdrive import CHUNK_UNIT
from tgdl.tdlib.client import TdError

CHAT = -100123
Kind = DownloadEventKind
MIB = 1 << 20


@pytest.fixture
def drive():
    with FakeDrive() as fake:
        yield fake


@pytest.fixture(autouse=True)
def no_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)

    monkeypatch.setattr(manager_module, "_sleep", fake_sleep)
    monkeypatch.setattr(stream_module, "_sleep", fake_sleep)
    return recorded


def content(message_id: int, size: int) -> bytes:
    return bytes((i * (message_id + 3) + i // 199) % 256 for i in range(size))


async def setup(drive: FakeDrive, tmp_path: Path, files: dict[int, bytes], **options: int):
    """(api, manager, base dir, channel folder id) with a channel folder on the fake drive."""
    api = StreamApi(files, CHAT)
    store = drive.client(tmp_path, chunk_size=2 * CHUNK_UNIT)
    # The channel folder exists before this run, so its content is read from the drive.
    folder = drive.add("Series", drive.add("tgdl"))
    base = tmp_path / "export" / str(CHAT)
    manager = RemoteDownloadManager(api, RemoteTarget(store, folder, base, "Series"), **options)
    return api, manager, base, folder


def job(base: Path, message_id: int, relative: str, size: int) -> DownloadJob:
    return DownloadJob(message_id, CHAT, message_id, base.joinpath(*relative.split("/")), size)


async def test_files_go_to_the_drive_and_nothing_to_disk(drive: FakeDrive, tmp_path: Path) -> None:
    files = {1: content(1, 2 * MIB + 77), 2: content(2, 300_000), 3: content(3, MIB)}
    api, manager, base, folder = await setup(drive, tmp_path, files)
    api.dates[1] = 1_700_000_000
    jobs = [
        job(base, 1, "Season 1/01. Intro.mp4", len(files[1])),
        job(base, 2, "Season 1/material/Notes.pdf", len(files[2])),
        job(base, 3, "Season 2/01. Pilot.mp4", len(files[3])),
    ]
    events: list[DownloadEvent] = []
    report = await manager.run(jobs, on_event=events.append)

    assert sorted(report.done) == [1, 2, 3]
    assert report.failed == {}
    assert report.bytes == sum(len(d) for d in files.values())
    assert drive.tree(folder) == {
        "Season 1": None,
        "Season 1/01. Intro.mp4": files[1],
        "Season 1/material": None,
        "Season 1/material/Notes.pdf": files[2],
        "Season 2": None,
        "Season 2/01. Pilot.mp4": files[3],
    }
    assert drive.children(drive.children(folder)["Season 1"]["id"])["01. Intro.mp4"]["modifiedTime"] == (
        "2023-11-14T22:13:20Z"
    )
    for key, data in files.items():
        remote = report.remote[key]
        assert (remote.size, remote.md5) == (len(data), hashlib.md5(data).hexdigest())
    assert not base.exists()  # no media, no folders, no .part files on the local disk
    kinds = [(e.kind, e.key) for e in events if e.kind is not Kind.PROGRESS]
    assert sorted(kinds) == sorted([(Kind.STARTED, k) for k in files] + [(Kind.DONE, k) for k in files])
    progress = [e.downloaded for e in events if e.kind is Kind.PROGRESS and e.key == 1]
    assert progress[-1] == len(files[1])
    assert progress == sorted(progress)


async def test_a_file_already_on_the_drive_is_not_sent_again(drive: FakeDrive, tmp_path: Path) -> None:
    data = content(1, MIB + 5)
    api, manager, base, folder = await setup(drive, tmp_path, {1: data})
    season = drive.add("Season 1", folder)
    existing = drive.add("01. Intro.mp4", season, content=data)
    report = await manager.run([job(base, 1, "Season 1/01. Intro.mp4", len(data))])
    assert report.done == [1]
    assert report.remote[1].id == existing
    assert api.reads == []
    assert drive.sessions == {}


async def test_a_replaced_file_is_uploaded_and_the_old_one_trashed(drive: FakeDrive, tmp_path: Path) -> None:
    data = content(1, 400_000)
    _api, manager, base, folder = await setup(drive, tmp_path, {1: data})
    old = drive.add("01. Intro.mp4", folder, content=b"older version")
    report = await manager.run([job(base, 1, "01. Intro.mp4", len(data))])
    assert report.done == [1]
    assert drive.items[old]["trashed"] is True
    assert drive.children(folder)["01. Intro.mp4"]["content"] == data


@pytest.mark.parametrize("same_size", [True, False])
async def test_the_file_of_another_message_with_the_same_name_is_kept(
    drive: FakeDrive, tmp_path: Path, same_size: bool
) -> None:
    data = content(1, 400_000)
    _api, manager, base, folder = await setup(drive, tmp_path, {1: data})
    # Message 7's file, left at this name under another layout; message 1 now goes there.
    other = drive.add("01. Intro.mp4", folder, content=content(7, len(data)) if same_size else b"other")
    manager.recorded = {other: 7}
    report = await manager.run([job(base, 1, "01. Intro.mp4", len(data))])

    assert report.done == [1] and report.remote[1].id != other
    assert not drive.is_trashed(other) and drive.items[other]["content"] != data
    assert drive.items[report.remote[1].id]["content"] == data and len(drive.sessions) == 1


async def test_failed_read_restarts_the_file_without_leftovers(drive: FakeDrive, tmp_path: Path) -> None:
    data = content(1, 3 * MIB)
    api, manager, base, folder = await setup(drive, tmp_path, {1: data}, retries=2)
    api.errors[(1, 2 * MIB)] = [TdError(400, "FILE_REFERENCE_EXPIRED")]
    events: list[DownloadEvent] = []
    report = await manager.run([job(base, 1, "a.mp4", len(data))], on_event=events.append)
    assert report.done == [1]
    assert [e.attempt for e in events if e.kind is Kind.RETRY] == [2]
    assert list(drive.children(folder)) == ["a.mp4"]
    assert drive.children(folder)["a.mp4"]["content"] == data
    assert len(drive.sessions) == 2  # the abandoned session never became a file


async def test_flood_wait_does_not_consume_retries(
    drive: FakeDrive, tmp_path: Path, no_waits: list[float]
) -> None:
    data = content(1, MIB + 1)
    api, manager, base, _folder = await setup(drive, tmp_path, {1: data}, retries=0)
    api.errors[(1, 0)] = [TdError(429, "Too Many Requests: retry after 9")]
    report = await manager.run([job(base, 1, "a.mp4", len(data))])
    assert report.done == [1]
    assert 9 in no_waits


async def test_deleted_message_and_exhausted_retries_fail(drive: FakeDrive, tmp_path: Path) -> None:
    files = {1: content(1, MIB), 2: content(2, MIB)}
    api, manager, base, folder = await setup(drive, tmp_path, files, retries=1)
    api.missing.add(1)
    api.errors[(2, 0)] = [TdError(400, "nope")] * 5
    report = await manager.run([job(base, 1, "a.mp4", MIB), job(base, 2, "b.mp4", MIB)])
    assert report.done == []
    assert "not found" in report.failed[1]
    assert "nope" in report.failed[2]
    assert drive.children(folder) == {}


async def test_full_storage_ends_the_run_without_more_requests(drive: FakeDrive, tmp_path: Path) -> None:
    files = {k: content(k, 200_000) for k in range(1, 7)}
    api, manager, base, _folder = await setup(drive, tmp_path, files, concurrency=1, retries=3)
    drive.fail_next("POST", "/upload/drive/v3/files", "quota")
    events: list[DownloadEvent] = []
    report = await manager.run([job(base, k, f"{k}.mp4", len(d)) for k, d in files.items()], events.append)
    assert report.done == []
    assert list(report.failed) == [1] and "quota" in report.failed[1]
    assert manager.stopped == report.failed[1]  # the reason, once: the others were not tried
    assert {e.key for e in events} == {1}
    assert drive.count("POST", "/upload/drive/v3/files") == 1  # the others did not even try
    assert len(api.reads) <= 1


@pytest.mark.parametrize("reason", ["dailyLimitExceeded", "activeItemCreationLimitExceeded"])
async def test_a_limit_of_google_ends_the_run_at_once(drive: FakeDrive, tmp_path: Path, reason: str) -> None:
    files = {k: content(k, 200_000) for k in range(1, 5)}
    api, manager, base, folder = await setup(drive, tmp_path, files, concurrency=1, retries=3)
    drive.fail_next("POST", "/upload/drive/v3/files", "none")
    drive.fail_next("POST", "/upload/drive/v3/files", f"403:{reason}")
    report = await manager.run([job(base, k, f"{k}.mp4", len(d)) for k, d in files.items()])

    assert report.done == [1] and list(report.failed) == [2]
    assert REASON_MESSAGES[reason] in report.failed[2] and manager.stopped == report.failed[2]
    assert drive.count("POST", "/upload/drive/v3/files") == 2  # neither retried nor tried for 3 and 4
    assert api.lookups == [1, 2]
    assert list(drive.children(folder)) == ["1.mp4"]


@pytest.mark.parametrize("reason", ["insufficientFilePermissions", "appNotAuthorizedToFile"])
async def test_a_file_the_drive_refuses_fails_alone(
    drive: FakeDrive, tmp_path: Path, no_waits: list[float], reason: str
) -> None:
    files = {k: content(k, 200_000) for k in range(1, 4)}
    _api, manager, base, folder = await setup(drive, tmp_path, files, concurrency=1, retries=3)
    drive.fail_next("POST", "/upload/drive/v3/files", f"403:{reason}")
    report = await manager.run([job(base, k, f"{k}.mp4", len(d)) for k, d in files.items()])

    assert sorted(report.done) == [2, 3] and list(report.failed) == [1]
    assert report.failed[1] == f"Google Drive could not start an upload: {REASON_MESSAGES[reason]}"
    assert manager.stopped == ""
    assert drive.count("POST", "/upload/drive/v3/files") == 3  # the refused file was not asked again
    assert no_waits == []  # nor waited for
    assert sorted(drive.children(folder)) == ["2.mp4", "3.mp4"]


async def test_cancel_stops_uploads_and_leaves_no_partial_file(drive: FakeDrive, tmp_path: Path) -> None:
    files = {1: content(1, 4 * MIB), 2: content(2, 4 * MIB)}
    api, manager, base, folder = await setup(drive, tmp_path, files, concurrency=1)
    api.gate = asyncio.Event()  # reads hang until released
    events: list[DownloadEvent] = []
    task = asyncio.create_task(
        manager.run([job(base, 1, "a.mp4", 4 * MIB), job(base, 2, "b.mp4", 4 * MIB)], on_event=events.append)
    )
    while not api.reads:
        await asyncio.sleep(0.01)
    manager.cancel()
    report = await task
    assert report.done == []
    assert report.failed == {}  # cancelled jobs are "not done", not failed
    assert [(e.kind, e.key, e.error) for e in events if e.kind is Kind.FAILED] == [
        (Kind.FAILED, 1, "cancelled")
    ]
    assert drive.children(folder) == {}
    assert api.in_flight == 0


async def test_parallel_jobs_share_folders(drive: FakeDrive, tmp_path: Path) -> None:
    files = {k: content(k, 150_000 + k) for k in range(1, 13)}
    _api, manager, base, folder = await setup(drive, tmp_path, files, concurrency=6)
    jobs = [job(base, k, f"Season {k % 3}/Episode/{k:02d}.mp4", len(d)) for k, d in files.items()]
    report = await manager.run(jobs)
    assert sorted(report.done) == list(files)
    tree = drive.tree(folder)
    assert sorted(p for p, c in tree.items() if c is None) == [
        "Season 0",
        "Season 0/Episode",
        "Season 1",
        "Season 1/Episode",
        "Season 2",
        "Season 2/Episode",
    ]
    assert all(tree[f"Season {k % 3}/Episode/{k:02d}.mp4"] == d for k, d in files.items())
