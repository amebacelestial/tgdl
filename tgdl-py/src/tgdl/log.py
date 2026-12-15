"""Logging setup and the shared rich console.

Library modules only use ``logging.getLogger(__name__)``; the terminal is reached through
:data:`console` (UI/app/CLI) and the handlers installed by :func:`setup_logging`.

Text never drives the terminal: the console takes control characters out of everything it
prints, and so does the log file (see `tgdl.safetext`).
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from rich.console import Console
from rich.logging import RichHandler
from rich.segment import Segment

from tgdl.safetext import printable

if TYPE_CHECKING:
    from collections.abc import Iterable

    from rich.console import ConsoleOptions, RenderableType

    from tgdl.config import Settings


class SafeConsole(Console):
    """A console whose text cannot drive the terminal.

    Whatever is printed (a name in a table, an error text, a log record, a traceback) is
    rendered here, and the control characters and bidirectional overrides found in the text
    are dropped (`tgdl.safetext.printable`). The codes rich makes itself (styles, links,
    cursor moves) are not text and stay. What is dropped takes no cell, so the layout rich
    worked out is not disturbed.
    """

    def render(self, renderable: RenderableType, options: ConsoleOptions | None = None) -> Iterable[Segment]:
        for segment in super().render(renderable, options):
            if segment.control:
                yield segment
                continue
            text = printable(segment.text)
            yield segment if text is segment.text else Segment(text, segment.style)


class _FileFormatter(logging.Formatter):
    """Records for the log file, which is read on a terminal too (`type`, `cat`)."""

    def format(self, record: logging.LogRecord) -> str:
        return printable(super().format(record))


#: The one console every UI component writes to (progress bars, prompts, log records).
console = SafeConsole()

FILE_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
FILE_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

#: Loggers of third-party code that are too chatty at DEBUG level.
_QUIET_LOGGERS = ("asyncio",)

_installed: list[logging.Handler] = []


def teardown_logging() -> None:
    """Remove (and close) the handlers installed by :func:`setup_logging`."""
    root = logging.getLogger()
    while _installed:
        handler = _installed.pop()
        root.removeHandler(handler)
        with contextlib.suppress(Exception):  # closing must never fail the caller
            handler.close()


def setup_logging(log_file: Path | None = None, verbose: bool = False) -> None:
    """Configure the root logger. Safe to call several times (handlers are replaced).

    - Console: a :class:`RichHandler` on :data:`console`, WARNING+ (DEBUG with `verbose`).
    - File (when `log_file` is given): plain text with timestamps, DEBUG+, appended, UTF-8.
    """
    teardown_logging()
    root = logging.getLogger()

    console_handler = RichHandler(
        console=console,
        level=logging.DEBUG if verbose else logging.WARNING,
        show_time=False,
        show_path=False,
        markup=False,
        rich_tracebacks=True,
    )
    root.addHandler(console_handler)
    _installed.append(console_handler)

    if log_file is not None:
        log_file = Path(log_file)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, mode="a", encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        file_handler.setFormatter(_FileFormatter(FILE_FORMAT, FILE_DATE_FORMAT))
        root.addHandler(file_handler)
        _installed.append(file_handler)

    root.setLevel(logging.DEBUG if (verbose or log_file is not None) else logging.WARNING)
    for name in _QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


#: The names of tgdl's own session logs (`session_log_path`; without `_<pid>` before 2026-12):
#: the only files `prune_session_logs` deletes.
SESSION_LOG_NAME = re.compile(r"session_(\d{8}-\d{6})(?:_(\d+))?\.log")


def session_log_path(settings: Settings, now: datetime | None = None, pid: int | None = None) -> Path:
    """``<data>/logs/session_<YYYYmmdd-HHMMSS>_<pid>.log`` (the directory is created by
    setup_logging): sorted by time by its name, and one per process, so that two runs started
    in the same second (a scheduled sync and the menu) do not share a file."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    return settings.logs_dir / f"session_{stamp}_{pid or os.getpid()}.log"


def prune_session_logs(logs_dir: Path, keep: int, current: Path | None = None) -> list[Path]:
    """Delete tgdl's own old session logs in `logs_dir`, keeping the newest `keep` (0 keeps
    every one). `current`, the log of this run, is never deleted, nor any file whose name is
    not a session log's (`sync.log` of a scheduled task, anything of the user's). Returns
    what was deleted; a file that cannot be deleted now (another run has it open) is left."""
    if keep <= 0 or not logs_dir.is_dir():
        return []
    logs: list[tuple[tuple[str, int], Path]] = []
    for path in logs_dir.iterdir():
        match = SESSION_LOG_NAME.fullmatch(path.name)
        if match and path.is_file():
            logs.append(((match.group(1), int(match.group(2) or 0)), path))
    logs.sort(reverse=True)  # newest first
    keep_current = current is not None and Path(current).name
    removed: list[Path] = []
    for _, path in logs[keep:]:
        if path.name == keep_current:
            continue
        try:
            path.unlink()
        except OSError:
            continue
        removed.append(path)
    return removed
