"""Live download progress: one overall row (files + bytes, speed, ETA) and one row per active file.

Usage:
    with DownloadProgress(jobs) as progress:
        report = await manager.run(jobs, on_event=progress)
    progress.print_summary()
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from types import TracebackType
from typing import TYPE_CHECKING, Self

from rich.console import Console
from rich.markup import escape
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TaskID,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.text import Text

from tgdl.ui import fmt_duration, fmt_size

if TYPE_CHECKING:
    from tgdl.downloader.manager import DownloadEvent, DownloadJob

log = logging.getLogger(__name__)

_LABEL_WIDTH = 48


def _short(name: str, width: int = _LABEL_WIDTH) -> str:
    return name if len(name) <= width else name[: width - 1] + "…"


def _kind(event: DownloadEvent) -> str:
    # DownloadEventKind is a StrEnum; compare by value so this module does not need to import it.
    return str(event.kind.value if hasattr(event.kind, "value") else event.kind).lower()


def _num(value: object) -> int:
    """Byte counts from events as non-negative ints (bad values count as 0)."""
    try:
        return max(0, int(value))  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


@dataclass
class _Active:
    task: TaskID
    label: str
    downloaded: int = 0
    total: int = 0


@dataclass
class ProgressStats:
    total_files: int
    done: int = 0
    failed: int = 0
    cancelled: int = 0  # stopped by DownloadManager.cancel() (not counted as failed)
    bytes_done: int = 0
    elapsed: float = 0.0
    errors: dict[int, str] = field(default_factory=dict)

    @property
    def avg_speed(self) -> float:
        return self.bytes_done / self.elapsed if self.elapsed > 0 else 0.0


class DownloadProgress:
    """Context manager wrapping rich Progress; call it (or `handle`) with each DownloadEvent."""

    def __init__(self, jobs: Sequence[DownloadJob], *, console: Console | None = None) -> None:
        if console is None:
            from tgdl.log import console as shared_console

            console = shared_console
        self.console = console
        self._labels = {job.key: job.dest.name for job in jobs}
        self._expected = {job.key: job.expected_size for job in jobs}
        self._total_bytes = sum(self._expected.values())
        self.stats = ProgressStats(total_files=len(jobs))
        self._active: dict[int, _Active] = {}
        self._finished: set[int] = set()
        self._start = 0.0
        self._progress = Progress(
            TextColumn("{task.description}"),
            BarColumn(bar_width=24),
            TextColumn("{task.percentage:>3.0f}%"),
            DownloadColumn(binary_units=True),
            TransferSpeedColumn(),
            TimeRemainingColumn(),
            console=console,
            refresh_per_second=8,
            transient=False,
        )
        self._overall = self._progress.add_task(
            self._overall_description(), total=self._total_bytes or None, start=False
        )

    # ─── context manager ──────────────────────────────────────

    def __enter__(self) -> Self:
        self._start = time.monotonic()
        self._progress.start()
        self._progress.start_task(self._overall)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stats.elapsed = time.monotonic() - self._start if self._start else 0.0
        for active in list(self._active.values()):
            self._progress.remove_task(active.task)
        self._active.clear()
        self._refresh_overall()
        self._progress.stop()

    # ─── events ───────────────────────────────────────────────

    def __call__(self, event: DownloadEvent) -> None:
        self.handle(event)

    def handle(self, event: DownloadEvent) -> None:
        try:
            if event.key in self._finished:
                return  # DONE / FAILED are final for a job
            kind = _kind(event)
            if kind == "started":
                self._on_started(event)
            elif kind == "progress":
                self._on_progress(event)
            elif kind == "done":
                self._on_done(event)
            elif kind == "failed":
                self._on_failed(event)
            elif kind == "retry":
                self._on_retry(event)
            self._refresh_overall()
        except Exception:  # the display must never break a download
            log.exception("progress display failed on %r", event)

    def _label(self, key: int) -> str:
        return self._labels.get(key, f"#{key}")

    def _ensure_active(self, key: int, total: int = 0) -> _Active:
        active = self._active.get(key)
        if active is None:
            total = total or self._expected.get(key, 0)
            task = self._progress.add_task(f"  ↓ {escape(_short(self._label(key)))}", total=total or None)
            active = _Active(task=task, label=self._label(key), total=total)
            self._active[key] = active
        return active

    def _set_total(self, key: int, active: _Active, total: int) -> None:
        if total and total != active.total:
            if not self._expected.get(key):
                # size unknown up front: grow the overall total as sizes become known
                self._total_bytes += total - active.total
            active.total = total
            self._progress.update(active.task, total=total)

    def _on_started(self, event: DownloadEvent) -> None:
        active = self._ensure_active(event.key, _num(event.total))
        active.downloaded = _num(event.downloaded)
        self._set_total(event.key, active, _num(event.total))
        self._progress.update(
            active.task, completed=_num(event.downloaded), description=f"  ↓ {escape(_short(active.label))}"
        )

    def _on_progress(self, event: DownloadEvent) -> None:
        active = self._ensure_active(event.key, _num(event.total))
        self._set_total(event.key, active, _num(event.total))
        active.downloaded = _num(event.downloaded)
        self._progress.update(active.task, completed=_num(event.downloaded))

    def _finish(self, key: int) -> _Active | None:
        active = self._active.pop(key, None)
        if active is not None:
            self._progress.remove_task(active.task)
        return active

    def _on_done(self, event: DownloadEvent) -> None:
        active = self._finish(event.key)
        size = (
            _num(event.total)
            or _num(event.downloaded)
            or (active.total if active else 0)
            or self._expected.get(event.key, 0)
        )
        if not self._expected.get(event.key) and not (active and active.total):
            self._total_bytes += size
        self._finished.add(event.key)
        self.stats.done += 1
        self.stats.bytes_done += size

    def _on_failed(self, event: DownloadEvent) -> None:
        active = self._finish(event.key)
        # a failed file will not be downloaded: drop it from the overall byte total
        self._total_bytes -= self._expected.get(event.key) or (active.total if active else 0)
        self._finished.add(event.key)
        if event.error == "cancelled":
            self.stats.cancelled += 1
            return
        self.stats.failed += 1
        error = event.error or "unknown error"
        self.stats.errors[event.key] = error
        self._progress.console.print(
            Text.assemble(("  ✖ ", "red"), (self._label(event.key), "bold"), (f": {error}", "red"))
        )

    def _on_retry(self, event: DownloadEvent) -> None:
        active = self._ensure_active(event.key)
        active.downloaded = 0
        reason = f": {escape(_short(event.error, 40))}" if event.error else ""
        label = escape(_short(active.label, _LABEL_WIDTH - 12))
        self._progress.update(
            active.task,
            completed=0,
            description=f"  ↻ {label} (attempt {event.attempt}{reason})",
        )

    # ─── overall row ──────────────────────────────────────────

    def _overall_description(self) -> str:
        s = self.stats
        text = f"[bold]Overall[/bold] {s.done}/{s.total_files} files"
        if s.failed:
            text += f" [red]({s.failed} failed)[/red]"
        if self._active:
            text += f" · {len(self._active)} active"
        return text

    def _refresh_overall(self) -> None:
        in_flight = sum(a.downloaded for a in self._active.values())
        completed = self.stats.bytes_done + in_flight
        total = max(self._total_bytes, completed) or None
        self._progress.update(
            self._overall, completed=completed, total=total, description=self._overall_description()
        )

    # ─── summary ──────────────────────────────────────────────

    def summary(self, *, cancelled: bool = False) -> Text:
        s = self.stats
        elapsed = s.elapsed or (time.monotonic() - self._start if self._start else 0.0)
        avg = s.bytes_done / elapsed if elapsed > 0 else 0.0
        text = Text("  ")
        text.append("✔ ", style="green")
        text.append(f"{s.done}/{s.total_files} downloaded")
        if s.failed:
            text.append(" · ")
            text.append(f"✖ {s.failed} failed", style="red")
        not_started = s.total_files - s.done - s.failed
        if not_started > 0 and (cancelled or s.cancelled):
            text.append(f" · {not_started} not downloaded", style="yellow")
        text.append(f" · {fmt_size(s.bytes_done)} in {fmt_duration(elapsed)}")
        text.append(f" · avg {fmt_size(avg)}/s", style="grey62")
        if cancelled:
            text.append("  (cancelled)", style="yellow")
        return text

    def print_summary(self, *, cancelled: bool = False) -> None:
        self.console.print(self.summary(cancelled=cancelled))


__all__ = ["DownloadProgress", "ProgressStats"]
