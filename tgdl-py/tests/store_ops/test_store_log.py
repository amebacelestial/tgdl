from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path

import pytest
from rich.logging import RichHandler

from tgdl.config import Settings
from tgdl.log import console, prune_session_logs, session_log_path, setup_logging, teardown_logging


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    level = root.level
    yield
    teardown_logging()
    root.setLevel(level)


def ours(kind: type[logging.Handler]) -> list[logging.Handler]:
    return [h for h in logging.getLogger().handlers if type(h) is kind]


def test_setup_is_idempotent(tmp_path: Path) -> None:
    log_file = tmp_path / "logs" / "a.log"
    setup_logging(log_file)
    setup_logging(log_file)
    setup_logging(tmp_path / "logs" / "b.log", verbose=True)
    assert len(ours(RichHandler)) == 1
    assert len(ours(logging.FileHandler)) == 1
    rich_handler = ours(RichHandler)[0]
    assert isinstance(rich_handler, RichHandler) and rich_handler.console is console
    assert rich_handler.level == logging.DEBUG
    setup_logging()
    assert len(ours(logging.FileHandler)) == 0
    assert ours(RichHandler)[0].level == logging.WARNING


def test_file_gets_debug_with_timestamps(tmp_path: Path) -> None:
    log_file = tmp_path / "nested" / "session.log"
    setup_logging(log_file)
    logging.getLogger("tgdl.test").debug("hello %s", "acústicos")
    teardown_logging()
    text = log_file.read_text(encoding="utf-8")
    assert re.search(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d DEBUG +tgdl\.test: hello acústicos$", text, re.M)


def test_session_log_path(tmp_path: Path) -> None:
    s = Settings(api_id=1, api_hash="h", root=tmp_path, data_dir=tmp_path / "data", export_dir=tmp_path)
    p = session_log_path(s, now=datetime(2026, 12, 12, 19, 5, 7), pid=4242)
    assert p == tmp_path / "data" / "logs" / "session_20261212-190507_4242.log"
    assert session_log_path(s).name.startswith("session_")


def test_two_processes_started_in_the_same_second_write_two_logs(tmp_path: Path) -> None:
    """A scheduled `tgdl sync` and the menu, started in the same second, shared one file."""
    s = Settings(api_id=1, api_hash="h", root=tmp_path, data_dir=tmp_path / "data", export_dir=tmp_path)
    moment = datetime(2026, 12, 12, 19, 5, 7)
    first, second = session_log_path(s, now=moment, pid=4242), session_log_path(s, now=moment, pid=4243)
    assert first != second
    later = session_log_path(s, now=datetime(2026, 12, 12, 19, 5, 8), pid=10)
    assert sorted([later.name, second.name, first.name]) == [first.name, second.name, later.name]  # by time


def test_old_session_logs_are_pruned(tmp_path: Path) -> None:
    """With a scheduled sync a session log was written on every run, forever."""
    logs = tmp_path / "logs"
    logs.mkdir()
    names = [f"session_202612{day:02d}-030000_{100 + day}.log" for day in range(1, 8)]
    names += ["session_20261101-030000.log"]  # an older version's name: tgdl's own too
    for name in names:
        (logs / name).write_text("x", encoding="utf-8")
    others = ["sync.log", "session_notes.txt", "session_2026.log", "my-session_20261201-030000_1.log"]
    for name in others:
        (logs / name).write_text("mine", encoding="utf-8")
    current = logs / "session_20261201-030000_101.log"  # the oldest, but it is this run's

    removed = prune_session_logs(logs, 3, current)
    kept = sorted(p.name for p in logs.iterdir())
    assert sorted(p.name for p in removed) == sorted(
        ["session_20261101-030000.log", *names[1:4]]  # 02..04: older than the newest three
    )
    assert kept == sorted([*others, current.name, *names[4:7]])
    assert prune_session_logs(logs, 0, current) == []  # 0 keeps everything
    assert prune_session_logs(tmp_path / "missing", 3) == []


def test_a_session_prunes_the_old_logs_when_it_starts(tmp_path: Path) -> None:
    from tgdl.app import App

    settings = Settings(1, "h", root=tmp_path, data_dir=tmp_path / "data", export_dir=tmp_path, log_keep=2)
    settings.logs_dir.mkdir(parents=True)
    for day in range(1, 5):
        (settings.logs_dir / f"session_2020120{day}-030000_{day}.log").write_text("x", encoding="utf-8")
    app = App(settings)
    app.start_logging()
    assert app.log_path is not None and app.log_path.is_file()
    names = sorted(p.name for p in settings.logs_dir.iterdir())
    assert names == sorted([app.log_path.name, "session_20201204-030000_4.log"])
