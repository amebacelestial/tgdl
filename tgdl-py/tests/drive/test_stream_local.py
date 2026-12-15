"""Local downloads through the streaming reader (`StreamDownloadManager`): really parallel,
resumable from the `.part` file, with TDLib's own downloader as the fallback."""

from __future__ import annotations

import asyncio
import errno
from pathlib import Path
from typing import Any

import pytest
from drive_fakes import AppApi, StreamApi
from rich.console import Console

from factories import CHAT_ID, doc, video
from tgdl.app import App
from tgdl.config import Settings
from tgdl.downloader import local as local_module
from tgdl.downloader import manager as manager_module
from tgdl.downloader import stream as stream_module
from tgdl.downloader.local import PartBudget, StreamDownloadManager
from tgdl.downloader.manager import DownloadEvent, DownloadEventKind, DownloadJob, part_path
from tgdl.downloader.stream import read_file
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Media, MediaKind, Message
from tgdl.tdlib.client import TdError
from tgdl.ui.flows import ChannelFlow

CHAT = -100123
Kind = DownloadEventKind
MIB = 1 << 20


@pytest.fixture(autouse=True)
def no_waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(manager_module, "_sleep", fake_sleep)
    monkeypatch.setattr(stream_module, "_sleep", fake_sleep)
    return recorded


def content(seed: int, size: int) -> bytes:
    """Bytes that differ from part to part (period 251) and from file to file."""
    pattern = bytes((seed * 7 + j * 13) % 256 for j in range(251))
    return (pattern * (size // 251 + 1))[:size]


def job(out: Path, n: int, size: int = 0) -> DownloadJob:
    return DownloadJob(
        key=n, chat_id=CHAT, message_id=n, dest=out / "series" / f"{n:02d}. episode.mp4", expected_size=size
    )


def leftovers(root: Path) -> list[str]:
    return sorted(p.name for p in root.rglob("*.part"))


def offsets(api: StreamApi, message_id: int) -> list[int]:
    return [offset // MIB for mid, offset in api.reads if mid == message_id]


class TdlibApi(StreamApi):
    """StreamApi that also has TDLib's own downloader (the fallback path)."""

    def __init__(self, files: dict[int, bytes], tdlib_dir: Path) -> None:
        super().__init__(files)
        self.tdlib_dir = tdlib_dir
        self.tdlib_dir.mkdir(parents=True, exist_ok=True)
        self.downloads: list[int] = []
        self.sizes: dict[int, int] = {}  # announced size per message (default: the real one)

    async def get_message(self, chat_id: int, message_id: int) -> Any:
        message = await super().get_message(chat_id, message_id)
        if message_id in self.sizes:
            media = Media(
                MediaKind.VIDEO, self.file_id(message_id), f"U{message_id}", self.sizes[message_id], "mp4"
            )
            return Message(id=message_id, chat_id=chat_id, date=0, media=media)
        return message

    async def download_file(self, file_id: int, *, priority: int = 16, on_progress: Any = None) -> Path:
        message_id = file_id - 5000
        self.downloads.append(message_id)
        path = self.tdlib_dir / f"file_{file_id}.bin"
        path.write_bytes(self.files[message_id])
        return path

    async def cancel_download(self, file_id: int) -> None:
        return None


# ─── reading ──────────────────────────────────────────────────


async def test_read_file_from_an_offset() -> None:
    data = content(1, 3 * MIB + 77)
    api = StreamApi({1: data})
    got = b"".join([chunk async for chunk in read_file(api, api.file_id(1), len(data), start=2 * MIB)])  # type: ignore[arg-type]
    assert got == data[2 * MIB :]
    assert offsets(api, 1) == [2, 3]
    with pytest.raises(ValueError, match="multiple"):
        async for _ in read_file(api, api.file_id(1), len(data), start=5):  # type: ignore[arg-type]
            pass


async def test_read_file_window_can_change_while_reading() -> None:
    data = content(2, 12 * MIB)
    api = StreamApi({2: data})
    api.delay = lambda offset: 0.002
    allowed = 2
    seen: list[int] = []

    def window() -> int:
        return allowed

    got = bytearray()
    async for chunk in read_file(api, api.file_id(2), len(data), window=window):  # type: ignore[arg-type]
        got += chunk
        seen.append(api.max_in_flight)
        if len(got) == 4 * MIB:
            allowed = 6
    assert bytes(got) == data
    assert seen[2] <= 2 and api.max_in_flight == 6


def test_budget_is_split_among_the_files_being_read() -> None:
    budget = PartBudget(16)
    assert budget.share() == 16
    budget.readers = 4
    assert budget.share() == 4
    budget.readers = 5
    assert budget.share() == 3
    budget.readers = 40
    assert budget.share() == 1  # every file keeps advancing
    assert PartBudget(0).share() == 1


# ─── downloading ──────────────────────────────────────────────


async def test_files_are_written_complete_and_without_leftovers(tmp_path: Path) -> None:
    files = {1: content(1, 3 * MIB + 123), 2: content(2, MIB), 3: content(3, 700), 4: content(4, 2 * MIB + 1)}
    api = StreamApi(files)
    jobs = [job(tmp_path, n, len(data)) for n, data in files.items()]
    events: list[DownloadEvent] = []

    report = await StreamDownloadManager(api, concurrency=3).run(jobs, events.append)  # type: ignore[arg-type]

    assert sorted(report.done) == [1, 2, 3, 4] and report.failed == {}
    assert report.bytes == sum(len(d) for d in files.values())
    for j in jobs:
        assert j.dest.read_bytes() == files[j.key]
        kinds = [e.kind for e in events if e.key == j.key]
        assert kinds[0] is Kind.STARTED and kinds[-1] is Kind.DONE and Kind.PROGRESS in kinds
        done = [e for e in events if e.key == j.key and e.kind is Kind.PROGRESS][-1]
        assert done.downloaded == done.total == len(files[j.key])
    assert leftovers(tmp_path) == []


async def test_every_file_advances_at_the_same_time(tmp_path: Path) -> None:
    """The point of this manager: four downloads are four files receiving data, with the
    part requests split among them, and never more requests than the budget."""
    files = {n: content(n, 8 * MIB) for n in (1, 2, 3, 4)}
    api = StreamApi(files)
    api.gate = asyncio.Event()  # hold every read until all files have asked for theirs
    manager = StreamDownloadManager(api, concurrency=4, parallel_parts=16)  # type: ignore[arg-type]
    task = asyncio.create_task(manager.run([job(tmp_path, n, 8 * MIB) for n in files]))
    for _ in range(200):
        await asyncio.sleep(0.005)
        if len(api.reads) >= 16:
            break
    waiting = {n: len(offsets(api, n)) for n in files}
    assert all(count >= 1 for count in waiting.values()), waiting  # nobody waits for the others
    assert api.in_flight <= 16 + 3  # the first file asked for its parts before the others joined
    api.gate.set()
    report = await task
    assert sorted(report.done) == [1, 2, 3, 4]
    assert all((tmp_path / "series" / f"{n:02d}. episode.mp4").read_bytes() == files[n] for n in files)


async def test_a_lone_file_gets_the_whole_budget(tmp_path: Path) -> None:
    data = content(5, 40 * MIB)
    api = StreamApi({5: data})
    api.delay = lambda offset: 0.001
    report = await StreamDownloadManager(api, concurrency=4, parallel_parts=12).run(
        [job(tmp_path, 5, len(data))]
    )  # type: ignore[arg-type]
    assert report.done == [5]
    assert api.max_in_flight == 12


# ─── continuing an interrupted download ───────────────────────


async def test_download_continues_from_the_part_file(tmp_path: Path) -> None:
    data = content(6, 6 * MIB + 500)
    api = StreamApi({6: data})
    j = job(tmp_path, 6, len(data))
    part = part_path(j.dest)
    part.parent.mkdir(parents=True)
    part.write_bytes(data[: 4 * MIB + 9_999])  # four whole parts and a ragged tail
    events: list[DownloadEvent] = []

    report = await StreamDownloadManager(api).run([j], events.append)  # type: ignore[arg-type]

    assert report.done == [6] and j.dest.read_bytes() == data
    # Part 3 is read once more to check the file is the same; parts 0-2 are not asked again.
    assert sorted(offsets(api, 6)) == [3, 4, 5, 6]
    first = next(e for e in events if e.kind is Kind.PROGRESS)
    assert first.downloaded == 4 * MIB  # the bar starts where the download stopped
    assert leftovers(tmp_path) == []


async def test_part_file_of_another_file_is_not_continued(tmp_path: Path) -> None:
    data = content(7, 3 * MIB + 10)
    api = StreamApi({7: data})
    j = job(tmp_path, 7, len(data))
    part_path(j.dest).parent.mkdir(parents=True)
    part_path(j.dest).write_bytes(content(99, 2 * MIB))  # same name, other bytes

    report = await StreamDownloadManager(api).run([j])  # type: ignore[arg-type]

    assert report.done == [7] and j.dest.read_bytes() == data
    assert sorted(offsets(api, 7)) == [0, 1, 1, 2, 3]  # checked part 1, then started over


async def test_part_file_longer_than_the_file_is_not_continued(tmp_path: Path) -> None:
    data = content(8, MIB + 5)
    api = StreamApi({8: data})
    j = job(tmp_path, 8, len(data))
    part_path(j.dest).parent.mkdir(parents=True)
    part_path(j.dest).write_bytes(data + b"x" * (2 * MIB))

    report = await StreamDownloadManager(api).run([j])  # type: ignore[arg-type]

    assert report.done == [8] and j.dest.read_bytes() == data


async def test_complete_part_file_is_only_checked_and_published(tmp_path: Path) -> None:
    data = content(9, 2 * MIB)
    api = StreamApi({9: data})
    j = job(tmp_path, 9, len(data))
    part_path(j.dest).parent.mkdir(parents=True)
    part_path(j.dest).write_bytes(data)

    report = await StreamDownloadManager(api).run([j])  # type: ignore[arg-type]

    assert report.done == [9] and j.dest.read_bytes() == data
    assert offsets(api, 9) == [1]


async def test_retry_continues_instead_of_starting_over(tmp_path: Path) -> None:
    data = content(10, 5 * MIB)
    api = StreamApi({10: data})
    j = job(tmp_path, 10, len(data))
    api.errors[(10, 3 * MIB)] = [TdError(420, "SOMETHING_ELSE")]  # this attempt fails; the next goes on
    events: list[DownloadEvent] = []

    report = await StreamDownloadManager(api, retries=2, parallel_parts=1).run([j], events.append)  # type: ignore[arg-type]

    assert report.done == [10] and j.dest.read_bytes() == data
    assert Kind.RETRY in [e.kind for e in events]
    # First attempt: parts 0-2 written, part 3 failed. Second: check part 2, go on from 3.
    assert offsets(api, 10) == [0, 1, 2, 3, 2, 3, 4]


async def test_failed_download_keeps_what_it_has_for_the_next_run(tmp_path: Path) -> None:
    data = content(11, 4 * MIB)
    api = StreamApi({11: data})
    api.errors[(11, 2 * MIB)] = [TdError(420, "NOPE")] * 3
    j = job(tmp_path, 11, len(data))

    report = await StreamDownloadManager(api, retries=0, parallel_parts=1).run([j])  # type: ignore[arg-type]

    assert report.done == [] and "NOPE" in report.failed[11]
    assert not j.dest.exists()
    assert part_path(j.dest).read_bytes() == data[: 2 * MIB]

    api.errors.clear()
    report = await StreamDownloadManager(api, parallel_parts=1).run([j])  # type: ignore[arg-type]
    assert report.done == [11] and j.dest.read_bytes() == data and leftovers(tmp_path) == []


async def test_cancelled_download_can_be_continued(tmp_path: Path) -> None:
    data = content(12, 6 * MIB)
    api = StreamApi({12: data})
    hold = asyncio.Event()
    api.delay = lambda offset: 0.0
    j = job(tmp_path, 12, len(data))
    manager = StreamDownloadManager(api, parallel_parts=1)  # type: ignore[arg-type]
    events: list[DownloadEvent] = []

    def on_event(event: DownloadEvent) -> None:
        events.append(event)
        if event.kind is Kind.PROGRESS and event.downloaded >= 3 * MIB and not hold.is_set():
            hold.set()
            manager.cancel()

    report = await manager.run([j], on_event)

    assert report.done == [] and report.failed == {}
    assert not j.dest.exists()
    kept = part_path(j.dest).read_bytes()
    assert len(kept) >= 3 * MIB and kept == data[: len(kept)]
    assert events[-1].kind is Kind.FAILED and events[-1].error == "cancelled"

    report = await StreamDownloadManager(api).run([j])  # type: ignore[arg-type]
    assert report.done == [12] and j.dest.read_bytes() == data


# ─── what the streaming reader cannot serve ───────────────────


@pytest.mark.parametrize(
    "error",
    [
        TdError(500, "Receive unsupported CDN redirect"),
        TdError(400, "Web files can't be read by parts from the server"),
    ],
)
async def test_unreadable_file_is_downloaded_by_tdlib(tmp_path: Path, error: TdError) -> None:
    files = {13: content(13, 2 * MIB + 3), 14: content(14, MIB)}
    api = TdlibApi(files, tmp_path / "tdlib")
    api.errors[(13, 0)] = [error]
    jobs = [job(tmp_path / "out", n, len(d)) for n, d in files.items()]

    report = await StreamDownloadManager(api, retries=0).run(jobs)  # type: ignore[arg-type]

    assert sorted(report.done) == [13, 14] and report.failed == {}
    assert api.downloads == [13]  # only the file that could not be read in parts
    assert all(j.dest.read_bytes() == files[j.key] for j in jobs)
    assert leftovers(tmp_path) == []


async def test_file_of_unknown_size_is_downloaded_by_tdlib(tmp_path: Path) -> None:
    api = TdlibApi({15: content(15, 4321)}, tmp_path / "tdlib")
    api.sizes[15] = 0
    j = job(tmp_path / "out", 15, 0)

    report = await StreamDownloadManager(api).run([j])  # type: ignore[arg-type]

    assert report.done == [15] and api.downloads == [15] and api.reads == []
    assert j.dest.read_bytes() == content(15, 4321)


async def test_wrong_announced_size_fails_without_a_partial_destination(tmp_path: Path) -> None:
    api = TdlibApi({16: content(16, MIB + 10)}, tmp_path / "tdlib")
    api.sizes[16] = 3 * MIB  # Telegram serves less than announced
    j = job(tmp_path / "out", 16, 3 * MIB)

    report = await StreamDownloadManager(api, retries=1).run([j])  # type: ignore[arg-type]

    assert report.done == [] and "expected" in report.failed[16]
    assert not j.dest.exists()


async def test_full_disk_fails_at_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = content(17, 2 * MIB)
    api = StreamApi({17: data})
    real_open = local_module._open_part

    class Full:
        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def write(self, chunk: bytes) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

        def close(self) -> None:
            self.inner.close()

    monkeypatch.setattr(local_module, "_open_part", lambda part, offset: Full(real_open(part, offset)))
    events: list[DownloadEvent] = []

    report = await StreamDownloadManager(api, retries=5).run([job(tmp_path, 17, len(data))], events.append)  # type: ignore[arg-type]

    assert "no space left" in report.failed[17]
    assert Kind.RETRY not in [e.kind for e in events]


async def test_deleted_message_fails_without_retry(tmp_path: Path) -> None:
    api = StreamApi({18: content(18, 10)})
    api.missing.add(18)
    report = await StreamDownloadManager(api, retries=3).run([job(tmp_path, 18, 10)])  # type: ignore[arg-type]
    assert "not found" in report.failed[18]


# ─── through the App ──────────────────────────────────────────


class LocalApp(App):
    """A real App over a fake Telegram API; records which download manager it built."""

    def __init__(self, root: Path, api: AppApi, **settings: Any) -> None:
        import io

        console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None)
        super().__init__(
            Settings(
                12345, "0" * 32, root=root, data_dir=root / "data", export_dir=root / "export", **settings
            ),
            console=console,
        )
        self.fake_api = api
        self.interactive = False
        self.built: list[str] = []

    async def api(self) -> Any:
        return self.fake_api

    def _new_manager(self, api: Any) -> Any:
        self.built.append("tdlib")
        return super()._new_manager(api)

    def _new_stream_manager(self, api: Any) -> Any:
        self.built.append("parts")
        return super()._new_stream_manager(api)


def make_channel() -> tuple[list[Message], dict[int, bytes]]:
    messages = [
        video(f"Episode {i + 1}\nSeason {'A' if i < 2 else 'B'}", size=MIB + 5_000 * i) for i in range(4)
    ]
    messages.append(doc("Summary.pdf", "Summary\nSeason B", size=54_321))
    return messages, {m.id: content(m.id, m.media.size) for m in messages if m.media}


async def test_app_downloads_to_disk_through_the_part_reader(tmp_path: Path) -> None:
    messages, files = make_channel()
    app = LocalApp(tmp_path, AppApi(messages, files))
    chat = await app.fake_api.get_chat(CHAT_ID)
    flow = ChannelFlow(app, chat, media_filter=MediaFilter.all(), auto=True)

    outcome = await flow.run()

    assert outcome is not None and not outcome.failed and len(outcome.done) == 5
    assert app.built == ["parts"] and app.resumable_parts
    assert {e.path.read_bytes() for e in flow.index.entries} == set(files.values())
    assert leftovers(tmp_path) == []


@pytest.mark.parametrize(("patched", "parts"), [(True, 0), (False, 16)])
async def test_app_lets_tdlib_download_when_asked_or_when_parts_cannot_be_read(
    tmp_path: Path, patched: bool, parts: int
) -> None:
    messages, files = make_channel()
    api = AppApi(messages, files)
    api.remote_read = patched
    app = LocalApp(tmp_path, api, parallel_parts=parts)

    manager = await app._local_manager(api)

    assert app.built == ["tdlib"] and not app.resumable_parts
    assert not isinstance(manager, StreamDownloadManager)


async def test_the_short_name_of_another_file_is_never_written(tmp_path: Path) -> None:
    """``RELATR~1.PDF`` is ``Relatório completo.pdf`` on a volume with 8.3 names: publishing
    the read file there replaced that file. It fails at once instead, without retries."""
    folder = tmp_path / "series"
    folder.mkdir()
    probe = folder / "Short name probe.txt"
    probe.write_bytes(b"")
    short_names = (folder / "SHORTN~1.TXT").exists()
    probe.unlink()
    if not short_names:
        pytest.skip("this volume gives files no 8.3 short names")
    files = {1: content(1, MIB + 5), 2: content(2, 700)}
    api = StreamApi(files)
    jobs = [job(tmp_path, n, len(data)) for n, data in files.items()]
    jobs = [
        DownloadJob(
            key=j.key,
            chat_id=j.chat_id,
            message_id=j.message_id,
            dest=folder / name,
            expected_size=j.expected_size,
        )
        for j, name in zip(jobs, ["Relatório completo.pdf", "RELATR~1.PDF"], strict=True)
    ]
    report = await StreamDownloadManager(api, concurrency=1, retries=3).run(jobs)  # type: ignore[arg-type]
    assert report.done == [1]
    assert "short name" in report.failed[2] and "Relatório completo.pdf" in report.failed[2]
    assert sorted(p.name for p in folder.iterdir() if not p.name.endswith(".part")) == [
        "Relatório completo.pdf"
    ]
    assert jobs[0].dest.read_bytes() == files[1]
