from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tgdl.downloader import manager as manager_module
from tgdl.downloader.manager import (
    DownloadEvent,
    DownloadEventKind,
    DownloadJob,
    DownloadManager,
    flood_wait_seconds,
)
from tgdl.models import Media, MediaKind, Message
from tgdl.tdlib.client import TdError

CHAT = -100123

Kind = DownloadEventKind


class FakeApi:
    """Duck-typed TdApi: messages carry a fresh file id per get_message call; downloads write
    into a fake TDLib files dir according to a per-message script of outcomes.

    Script items: "ok", an Exception instance to raise, "hang" (never finishes), "short"
    (writes fewer bytes than announced).
    """

    def __init__(
        self, tdlib_dir: Path, scripts: dict[int, list[Any]] | None = None, size: int = 1000
    ) -> None:
        self.tdlib_dir = tdlib_dir
        self.tdlib_dir.mkdir(parents=True, exist_ok=True)
        self.scripts = scripts or {}
        self.size = size
        self.missing: set[int] = set()
        self.no_media: set[int] = set()
        self.get_calls: list[int] = []
        self.download_calls: list[int] = []
        self.cancelled: list[int] = []
        self.priorities: list[int] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.started = asyncio.Event()
        self._file_owner: dict[int, int] = {}
        self._next_file = 1000
        self.before_finish: Callable[[int], None] | None = None

    def content(self, message_id: int) -> bytes:
        return bytes([message_id % 251]) * self.size

    async def get_message(self, chat_id: int, message_id: int) -> Message | None:
        assert chat_id == CHAT
        self.get_calls.append(message_id)
        if message_id in self.missing:
            return None
        self._next_file += 1
        self._file_owner[self._next_file] = message_id
        media = None
        if message_id not in self.no_media:
            media = Media(MediaKind.VIDEO, self._next_file, f"U{message_id}", self.size, "mp4")
        return Message(id=message_id, chat_id=chat_id, date=0, media=media)

    async def download_file(
        self, file_id: int, *, priority: int = 16, on_progress: Callable[[int, int], None] | None = None
    ) -> Path:
        message_id = self._file_owner[file_id]
        self.download_calls.append(message_id)
        self.priorities.append(priority)
        script = self.scripts.get(message_id, [])
        outcome = script.pop(0) if script else "ok"
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        self.started.set()
        try:
            await asyncio.sleep(0.01)
            if isinstance(outcome, BaseException):
                raise outcome
            if outcome == "hang":
                await asyncio.Event().wait()
            data = self.content(message_id)
            if outcome == "short":
                data = data[: self.size // 2]
            if on_progress:
                on_progress(len(data) // 2, self.size)
                on_progress(len(data), self.size)
            path = self.tdlib_dir / f"file_{file_id}.tmp"
            path.write_bytes(data)
            if self.before_finish:
                self.before_finish(message_id)
            return path
        finally:
            self.in_flight -= 1

    async def cancel_download(self, file_id: int) -> None:
        self.cancelled.append(file_id)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    recorded: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(manager_module, "_sleep", fake_sleep)
    return recorded


def job(out: Path, n: int, name: str | None = None) -> DownloadJob:
    return DownloadJob(
        key=n, chat_id=CHAT, message_id=n, dest=out / "channel" / (name or f"{n:02d}. episode.mp4")
    )


def kinds(events: list[DownloadEvent], key: int) -> list[Kind]:
    return [e.kind for e in events if e.key == key]


def leftovers(root: Path) -> list[str]:
    return sorted(p.name for p in root.rglob("*.part"))


async def test_success(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(tmp_path / "tdlib")
    out = tmp_path / "out"
    jobs = [job(out, n) for n in (1, 2, 3)]
    events: list[DownloadEvent] = []

    report = await DownloadManager(api, concurrency=2).run(jobs, events.append)  # type: ignore[arg-type]

    assert sorted(report.done) == [1, 2, 3]
    assert report.failed == {}
    assert report.bytes == 3000
    assert report.elapsed > 0
    for j in jobs:
        assert j.dest.read_bytes() == api.content(j.message_id)
        assert kinds(events, j.key)[0] is Kind.STARTED
        assert kinds(events, j.key)[-1] is Kind.DONE
        assert Kind.PROGRESS in kinds(events, j.key)
    done = [e for e in events if e.kind is Kind.DONE]
    assert all(e.downloaded == e.total == 1000 for e in done)
    assert leftovers(tmp_path) == []
    assert list((tmp_path / "tdlib").iterdir()) == []  # moved, not copied
    assert sleeps == []
    assert set(api.priorities) == {manager_module.PRIORITY}


async def test_retry_then_success_refreshes_message(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(tmp_path / "tdlib", {7: [TdError(500, "network down")]})
    events: list[DownloadEvent] = []
    report = await DownloadManager(api, retries=3).run([job(tmp_path / "out", 7)], events.append)  # type: ignore[arg-type]
    assert report.done == [7]
    assert api.get_calls == [7, 7]  # file id refreshed for every attempt
    retry = [e for e in events if e.kind is Kind.RETRY]
    assert len(retry) == 1 and retry[0].attempt == 2 and "network down" in (retry[0].error or "")
    assert sleeps == [manager_module.BACKOFF_BASE]
    assert kinds(events, 7) == [Kind.STARTED, Kind.RETRY, Kind.PROGRESS, Kind.PROGRESS, Kind.DONE]


async def test_failure_after_retries(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(tmp_path / "tdlib", {4: [OSError("disk on fire")] * 10})
    events: list[DownloadEvent] = []
    j = job(tmp_path / "out", 4)
    report = await DownloadManager(api, retries=2).run([j], events.append)  # type: ignore[arg-type]
    assert report.done == []
    assert report.failed == {4: "disk on fire"}
    assert len(api.download_calls) == 3
    assert sleeps == [2.0, 4.0]  # exponential backoff
    assert kinds(events, 4)[-1] is Kind.FAILED
    assert not j.dest.exists() and leftovers(tmp_path) == []


async def test_missing_message_fails_without_retry(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(tmp_path / "tdlib")
    api.missing.add(5)
    api.no_media.add(6)
    report = await DownloadManager(api, retries=3).run(  # type: ignore[arg-type]
        [job(tmp_path / "out", 5), job(tmp_path / "out", 6)]
    )
    assert set(report.failed) == {5, 6}
    assert "not found" in report.failed[5] and "no media" in report.failed[6]
    assert api.download_calls == [] and sleeps == []


async def test_flood_wait_does_not_consume_retries(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(
        tmp_path / "tdlib",
        {
            1: [TdError(429, "Too Many Requests: retry after 7")],
            2: [TdError(420, "FLOOD_WAIT_3")],
        },
    )
    events: list[DownloadEvent] = []
    report = await DownloadManager(api, retries=0, concurrency=1).run(  # type: ignore[arg-type]
        [job(tmp_path / "out", 1), job(tmp_path / "out", 2)], events.append
    )
    assert sorted(report.done) == [1, 2]
    assert 7 in sleeps and 3 in sleeps
    flood_events = [e for e in events if e.kind is Kind.RETRY]
    assert [e.attempt for e in flood_events] == [1, 1]


def test_flood_wait_seconds() -> None:
    assert flood_wait_seconds(TdError(429, "Too Many Requests: retry after 12")) == 12
    assert flood_wait_seconds(TdError(420, "FLOOD_WAIT_30")) == 30
    assert flood_wait_seconds(RuntimeError("Too Many Requests: retry after 5")) == 5
    assert flood_wait_seconds(TdError(429, "Too Many Requests")) == 0  # unknown length → backoff
    assert flood_wait_seconds(TdError(400, "FILE_REFERENCE_EXPIRED")) is None


async def test_cancel_stops_in_flight_downloads(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(tmp_path / "tdlib", {n: ["hang"] for n in range(1, 6)})
    events: list[DownloadEvent] = []
    manager = DownloadManager(api, concurrency=2)  # type: ignore[arg-type]
    jobs = [job(tmp_path / "out", n) for n in range(1, 6)]
    run = asyncio.ensure_future(manager.run(jobs, events.append))
    await api.started.wait()
    await asyncio.sleep(0.05)
    manager.cancel()
    report = await asyncio.wait_for(run, 5)

    assert report.done == [] and report.failed == {}
    assert len(api.cancelled) == 2  # the two in-flight TDLib downloads
    cancelled = [e for e in events if e.kind is Kind.FAILED]
    assert {e.error for e in cancelled} == {"cancelled"}
    assert len(cancelled) == 2  # jobs that never started get no event
    started = [e.key for e in events if e.kind is Kind.STARTED]
    assert len(started) == 2
    assert not any(j.dest.exists() for j in jobs) and leftovers(tmp_path) == []


async def test_outer_cancellation_propagates_and_cleans_up(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(tmp_path / "tdlib", {1: ["hang"]})
    manager = DownloadManager(api)  # type: ignore[arg-type]
    run = asyncio.ensure_future(manager.run([job(tmp_path / "out", 1)]))
    await api.started.wait()
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert len(api.cancelled) == 1


async def test_cancel_from_another_thread(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(tmp_path / "tdlib", {1: ["hang"]})
    manager = DownloadManager(api)  # type: ignore[arg-type]
    run = asyncio.ensure_future(manager.run([job(tmp_path / "out", 1)]))
    await api.started.wait()
    await asyncio.to_thread(manager.cancel)
    report = await asyncio.wait_for(run, 5)
    assert report.done == [] and api.cancelled


async def test_concurrency_is_bounded(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(tmp_path / "tdlib")
    report = await DownloadManager(api, concurrency=3).run(  # type: ignore[arg-type]
        [job(tmp_path / "out", n) for n in range(1, 13)]
    )
    assert len(report.done) == 12
    assert api.max_in_flight == 3


async def test_part_file_then_atomic_replace(
    tmp_path: Path, sleeps: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    api = FakeApi(tmp_path / "tdlib")
    j = job(tmp_path / "out", 3)
    replaced: list[tuple[str, str, int]] = []
    real_replace = os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        src_path, dst_path = Path(src), Path(dst)
        assert not dst_path.exists()  # dest never exists before the final, complete file
        replaced.append((src_path.name, dst_path.name, src_path.stat().st_size))
        real_replace(src, dst)

    monkeypatch.setattr(manager_module.os, "replace", spy_replace)
    api.before_finish = lambda _: None
    report = await DownloadManager(api).run([j])  # type: ignore[arg-type]
    assert report.done == [3]
    assert replaced == [("03. episode.mp4.part", "03. episode.mp4", 1000)]


async def test_size_mismatch_never_leaves_partial_dest(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(tmp_path / "tdlib", {8: ["short", "short"]})
    j = job(tmp_path / "out", 8)
    report = await DownloadManager(api, retries=1).run([j])  # type: ignore[arg-type]
    assert 8 in report.failed and "size mismatch" in report.failed[8]
    assert not j.dest.exists()
    assert leftovers(tmp_path) == []


async def test_existing_complete_dest_survives_failed_redownload(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(tmp_path / "tdlib", {9: ["short"]})
    j = job(tmp_path / "out", 9)
    j.dest.parent.mkdir(parents=True)
    j.dest.write_bytes(b"old complete file")
    report = await DownloadManager(api, retries=0).run([j])  # type: ignore[arg-type]
    assert 9 in report.failed
    assert j.dest.read_bytes() == b"old complete file"
    assert leftovers(tmp_path) == []


async def test_event_handler_errors_are_contained(tmp_path: Path, sleeps: list[float]) -> None:
    api = FakeApi(tmp_path / "tdlib")

    def broken(event: DownloadEvent) -> None:
        raise RuntimeError("ui bug")

    report = await DownloadManager(api).run([job(tmp_path / "out", 1)], broken)  # type: ignore[arg-type]
    assert report.done == [1]


def makes_short_names(folder: Path) -> bool:
    """Whether Windows gives the files of `folder` 8.3 short names (the system drive does by
    default), so that ``SHORTN~1.TXT`` opens ``Short name probe.txt``."""
    folder.mkdir(parents=True, exist_ok=True)
    probe = folder / "Short name probe.txt"
    probe.write_bytes(b"")
    try:
        return (folder / "SHORTN~1.TXT").exists()
    finally:
        probe.unlink()


async def test_the_short_name_of_another_file_is_never_written(tmp_path: Path, sleeps: list[float]) -> None:
    """``RELATR~1.PDF`` is ``Relatório completo.pdf`` on a volume with 8.3 names: moving a
    download there replaced that file. It fails at once instead, without retries."""
    out = tmp_path / "out"
    if not makes_short_names(out / "channel"):
        pytest.skip("this volume gives files no 8.3 short names")
    api = FakeApi(tmp_path / "tdlib")
    jobs = [job(out, 1, "Relatório completo.pdf"), job(out, 2, "RELATR~1.PDF")]
    report = await DownloadManager(api, concurrency=1, retries=3).run(jobs)  # type: ignore[arg-type]
    assert report.done == [1]
    assert "short name" in report.failed[2] and "Relatório completo.pdf" in report.failed[2]
    assert [p.name for p in (out / "channel").iterdir()] == ["Relatório completo.pdf"]
    assert jobs[0].dest.read_bytes() == api.content(1)
    assert sleeps == [] and leftovers(tmp_path) == []
