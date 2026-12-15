"""DownloadProgress consumes a scripted event sequence."""

from __future__ import annotations

from pathlib import Path

from ui_fakes import make_console

from tgdl.downloader.manager import DownloadEvent, DownloadEventKind, DownloadJob
from tgdl.ui.progress import DownloadProgress

K = DownloadEventKind


def jobs() -> list[DownloadJob]:
    return [
        DownloadJob(key=1, chat_id=-100, message_id=1, dest=Path("out/a.mp4"), expected_size=1000),
        DownloadJob(key=2, chat_id=-100, message_id=2, dest=Path("out/b.pdf"), expected_size=500),
        DownloadJob(
            key=3, chat_id=-100, message_id=3, dest=Path("out/c.zip"), expected_size=0
        ),  # size unknown
        DownloadJob(key=4, chat_id=-100, message_id=4, dest=Path("out/d.bin"), expected_size=300),
    ]


def test_progress_scripted_events() -> None:
    console = make_console()
    events = [
        DownloadEvent(K.STARTED, 1, total=1000),
        DownloadEvent(K.STARTED, 2, total=500),
        DownloadEvent(K.PROGRESS, 1, downloaded=400, total=1000),
        DownloadEvent(K.RETRY, 2, error="connection reset", attempt=2),
        DownloadEvent(K.PROGRESS, 2, downloaded=250, total=500),
        DownloadEvent(K.STARTED, 3),
        DownloadEvent(K.PROGRESS, 3, downloaded=10, total=0),
        DownloadEvent(K.PROGRESS, 3, downloaded=50, total=200),  # size learnt late
        DownloadEvent(K.DONE, 1, downloaded=1000, total=1000),
        DownloadEvent(K.FAILED, 2, error="FILE_REFERENCE_EXPIRED", attempt=3),
        DownloadEvent(K.DONE, 3, downloaded=200, total=200),
        DownloadEvent(K.PROGRESS, 1, downloaded=1, total=1000),  # late event for a finished job: ignored
        DownloadEvent(K.PROGRESS, 99, downloaded=5, total=10),  # unknown key: shown as #99
        DownloadEvent(K.STARTED, 4, total=300),
        DownloadEvent(K.FAILED, 4, error="cancelled"),  # cancellation is not a failure
    ]
    with DownloadProgress(jobs(), console=console) as progress:
        for event in events:
            progress(event)
    stats = progress.stats
    assert (stats.done, stats.failed, stats.cancelled) == (2, 1, 1)
    assert stats.bytes_done == 1200
    assert stats.errors == {2: "FILE_REFERENCE_EXPIRED"}
    summary = progress.summary(cancelled=True).plain
    assert "2/4 downloaded" in summary
    assert "1 failed" in summary
    assert "(cancelled)" in summary
    out = console.export_text()
    assert "b.pdf" in out and "FILE_REFERENCE_EXPIRED" in out
    assert "d.bin: cancelled" not in out  # cancellations are not printed as errors


def test_progress_handles_bad_event_without_raising() -> None:
    console = make_console()

    class Weird:
        kind = "started"
        key = 1
        downloaded = "not a number"
        total = object()
        error = None
        attempt = 1

    with DownloadProgress(jobs()[:1], console=console) as progress:
        progress(Weird())  # type: ignore[arg-type]
        progress(DownloadEvent(K.DONE, 1, downloaded=1000, total=1000))
    assert progress.stats.done == 1


def test_progress_empty_job_list() -> None:
    console = make_console()
    with DownloadProgress([], console=console) as progress:
        pass
    assert "0/0 downloaded" in progress.summary().plain
