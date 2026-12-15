"""CLI argument parsing and offline commands (no network, no Telegram)."""

from __future__ import annotations

import argparse
import io
from pathlib import Path

import pytest
from rich.console import Console
from ui_fakes import install_fake_pipeline

from factories import doc, info, text, video
from tgdl import cli
from tgdl.__main__ import main as module_main
from tgdl.models import dump_channel


def parse(*argv: str) -> argparse.Namespace:
    return cli.build_parser().parse_args(list(argv))


# ─── parsing ──────────────────────────────────────────────────


def test_default_command_is_menu() -> None:
    args = parse()
    assert args.command is None
    assert parse("menu").command == "menu"
    assert parse("menu", "--no-tag-search").no_tag_search is True
    assert parse("menu", "--verify-all-tags").verify_all_tags is True
    with pytest.raises(SystemExit):
        parse("menu", "--no-tag-search", "--verify-all-tags")


def test_global_options() -> None:
    args = parse("-v", "--root", "somewhere", "strategies")
    assert args.verbose is True
    assert args.root == Path("somewhere")
    assert args.command == "strategies"


def test_login_chats_strategies() -> None:
    assert parse("login").command == "login"
    args = parse("chats", "--filter", "jazz")
    assert (args.command, args.filter) == ("chats", "jazz")
    assert parse("strategies").command == "strategies"


def test_dump() -> None:
    args = parse("dump", "My Channel", "-o", "out.json")
    assert (args.chat, args.output, args.full) == ("My Channel", Path("out.json"), False)
    assert parse("dump", "-100123", "--output", "x.json", "--full").full is True
    with pytest.raises(SystemExit):
        parse("dump", "chat")  # -o is required


def test_analyze() -> None:
    args = parse("analyze", "dump.json", "--strategy", "toc_links", "--tree", "--types", "video", "pdf,epub")
    assert args.source == "dump.json"
    assert args.strategy == "toc_links"
    assert args.tree is True
    assert args.types == ["video", "pdf,epub"]
    assert args.max_files == 15
    assert args.no_tag_search is False


def test_download() -> None:
    args = parse("download", "-1001234", "--strategy", "by_date", "--types", "video", "-y", "--no-tag-search")
    assert (args.chat, args.strategy, args.types, args.yes, args.no_tag_search) == (
        "-1001234",
        "by_date",
        ["video"],
        True,
        True,
    )
    assert parse("download", "x").yes is False
    assert parse("download", "x", "--full-refresh").full_refresh is True


def test_export_formats() -> None:
    assert parse("export", "x").format == ["md"]
    assert parse("export", "x", "--format", "md,json,csv,sqlite").format == ["md", "json", "csv", "sqlite"]
    assert parse("export", "x", "--format", "all").format == ["md", "json", "csv", "sqlite", "html"]
    assert parse("export", "x", "--format", "HTML").format == ["html"]
    assert parse("export", "x", "--refresh").refresh is True
    with pytest.raises(SystemExit):
        parse("export", "x", "--format", "pdf")


def test_search_verify_import() -> None:
    args = parse("search", "summer recipes", "--chat", "-100123", "--limit", "5")
    assert (args.query, args.chat, args.limit) == ("summer recipes", "-100123", 5)
    args = parse("verify", "Podcast", "--fix")
    assert (args.command, args.chat, args.fix) == ("verify", "Podcast", True)
    args = parse("import-session", "../export/_td_db", "--overwrite")
    assert (args.path, args.overwrite) == (Path("../export/_td_db"), True)
    assert parse("import-session", "db").overwrite is False


def test_unknown_command_exits() -> None:
    with pytest.raises(SystemExit):
        parse("explode")


def test_parse_types() -> None:
    assert cli.parse_types(None) is None
    assert cli.parse_types(["video,pdf", ".EPUB", "ext:srt", "all"]) == (
        ["video", "pdf", "all"],
        ["epub", "srt"],
    )
    with pytest.raises(argparse.ArgumentTypeError):
        cli.parse_types(["bad/type"])


def test_media_filter_from_args() -> None:
    from tgdl.indexer.filters import MediaFilter

    assert cli.media_filter_from_args(None) is None
    assert cli.media_filter_from_args(None, default_all=True) == MediaFilter.all()
    assert cli.media_filter_from_args(["all"]) == MediaFilter.all()
    mf = cli.media_filter_from_args(["video", "epub"])
    assert mf == MediaFilter.from_choices(["video"], ["epub"])


# ─── offline commands ─────────────────────────────────────────


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> Console:
    console = Console(file=io.StringIO(), width=160, force_terminal=False, color_system=None, record=True)
    import tgdl.log

    monkeypatch.setattr(tgdl.log, "console", console)
    return console


@pytest.fixture
def dump_file(tmp_path: Path) -> Path:
    messages = [
        text("Episode guide #A #B"),
        video("Intro first episode", file_name="intro.mp4", size=1000),
        video("Intro second episode", file_name="second.mp4", size=2000),
        doc("show-notes.pdf", "Bonus show notes", size=500),
    ]
    path = tmp_path / "dump.json"
    dump_channel(path, info(title="Dump Channel"), messages)
    return path


def test_analyze_dump_offline(monkeypatch: pytest.MonkeyPatch, captured: Console, dump_file: Path) -> None:
    pipeline = install_fake_pipeline(monkeypatch)
    code = cli.main(["analyze", str(dump_file), "--tree"])
    out = captured.export_text()
    assert code == 0, out
    assert pipeline.analyze_calls, "the (fake) pipeline was used"
    assert "Dump Channel" in out
    assert "Indexing strategies" in out
    assert "By Caption" in out and "Flat" in out
    assert "intro.mp4" in out and "show-notes.pdf" in out
    assert "3 pending" in out  # nothing exists in the virtual output folder
    assert "Table of contents" in out  # the derived TOC of the chosen strategy


def test_analyze_with_strategy_shows_details(
    monkeypatch: pytest.MonkeyPatch, captured: Console, dump_file: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    code = cli.main(["analyze", str(dump_file), "--strategy", "flat"])
    out = captured.export_text()
    assert code == 0, out
    assert "edges_reply" in out  # arbitrary stats keys are listed in the details view
    assert "All files" not in out  # no tree without --tree


def test_analyze_unknown_strategy(
    monkeypatch: pytest.MonkeyPatch, captured: Console, dump_file: Path
) -> None:
    install_fake_pipeline(monkeypatch)
    code = cli.main(["analyze", str(dump_file), "--strategy", "nope"])
    out = captured.export_text()
    assert code == 1
    assert "does not apply" in out and "by_caption" in out


def test_strategies_command(monkeypatch: pytest.MonkeyPatch, captured: Console) -> None:
    import tgdl.indexer.strategies as strategies

    class S:
        id = "fake_one"
        label = "Fake one"
        description = "A fake strategy for the test."
        prior = 0.42

    monkeypatch.setattr(strategies, "all_strategies", lambda: (S(),))
    assert module_main(["strategies"]) == 0
    out = captured.export_text()
    assert "fake_one" in out and "0.42" in out and "A fake strategy" in out


def test_search_without_catalogs(monkeypatch: pytest.MonkeyPatch, captured: Console, tmp_path: Path) -> None:
    monkeypatch.setenv("TGDL_ROOT", str(tmp_path))
    code = cli.main(["--root", str(tmp_path), "search", "anything"])
    assert code == 1
    assert "No results" in captured.export_text()


@pytest.mark.parametrize("data", ["a file", "a file in logs' place"])
def test_a_command_runs_when_its_session_log_cannot_be_written(
    captured: Console, tmp_path: Path, data: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """Creating data/logs raised out of `main` (FileExistsError, a traceback) for every
    command that writes a session log, when the data folder could not hold it."""
    if data == "a file":
        (tmp_path / "data").write_text("not a folder", "utf-8")
    else:
        (tmp_path / "data").mkdir()
        (tmp_path / "data" / "logs").write_text("not a folder", "utf-8")
    assert cli.main(["--root", str(tmp_path), "sync", "--list"]) == 0
    out = captured.export_text()
    assert "No downloaded channel yet" in out  # the command ran
    assert "No session log" in out and str(tmp_path / "data" / "logs") in "".join(out.split("\n"))
    assert out.count("No session log") == 1
