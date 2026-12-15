"""The ``hooks`` key of config.json: what it accepts, and every error it names."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from tgdl.config import ConfigError, load_settings, settings_summary
from tgdl.hooks.config import DEFAULT_TIMEOUTS, HookCommand, HookConfigError, HooksConfig, parse_hooks


def write_config(root: Path, **values: Any) -> None:
    data = {"api_id": 1, "api_hash": "0123456789abcdef", **values}
    (root / "config.json").write_text(json.dumps(data), encoding="utf-8")


def test_no_hooks_by_default(tmp_path: Path) -> None:
    write_config(tmp_path)
    settings = load_settings(tmp_path)
    assert settings.hooks == HooksConfig()
    assert settings.hooks.events == ()
    assert settings_summary(settings)["hooks"] == "(none)"


def test_every_event_with_its_program_and_arguments(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        hooks={
            "file": ["python", "-I", "hooks/on file.py", "--flag", ""],
            "channel": ["hooks/notify.cmd"],
            "sync": ["./notify.sh", "a b"],
        },
    )
    hooks = load_settings(tmp_path).hooks
    assert hooks.events == ("file", "channel", "sync")
    file = hooks.command("file")
    assert file is not None
    # Arguments are kept exactly as written; a bare program name stays a name (PATH lookup).
    assert file.argv == ("python", "-I", "hooks/on file.py", "--flag", "")
    assert file.timeout == DEFAULT_TIMEOUTS["file"]
    # A path of the project is made absolute against the project root.
    channel = hooks.command("channel")
    sync = hooks.command("sync")
    assert channel is not None and sync is not None
    assert channel.argv == (str((tmp_path / "hooks" / "notify.cmd").resolve()),)
    assert sync.argv == (str((tmp_path / "notify.sh").resolve()), "a b")
    assert channel.timeout == DEFAULT_TIMEOUTS["channel"] and sync.timeout == DEFAULT_TIMEOUTS["sync"]


def test_a_backslash_makes_a_path_on_windows_only(tmp_path: Path) -> None:
    """`hooks\\notify.cmd` is a program of the project on Windows (never a name looked up in
    PATH); on Linux and macOS a backslash is an ordinary character of a name."""
    command = parse_hooks({"file": ["hooks\\notify.cmd"]}, tmp_path).command("file")
    assert command is not None
    if sys.platform == "win32":
        assert command.program == str((tmp_path / "hooks" / "notify.cmd").resolve())
    else:
        assert command.program == "hooks\\notify.cmd"


def test_absolute_program_is_kept(tmp_path: Path) -> None:
    hooks = parse_hooks({"file": [sys.executable, "x"]}, tmp_path)
    assert hooks.command("file") == HookCommand((str(Path(sys.executable)), "x"), DEFAULT_TIMEOUTS["file"])


def test_null_events_and_comment_keys_are_ignored(tmp_path: Path) -> None:
    hooks = parse_hooks({"file": None, "_comment": "anything", "sync": ["x"], "timeout": None}, tmp_path)
    assert hooks.events == ("sync",)


def test_one_timeout_for_every_event(tmp_path: Path) -> None:
    hooks = parse_hooks({"file": ["a"], "channel": ["b"], "sync": ["c"], "timeout": 42}, tmp_path)
    assert {e: hooks.command(e).timeout for e in hooks.events} == {"file": 42, "channel": 42, "sync": 42}  # type: ignore[union-attr]


def test_a_timeout_per_event(tmp_path: Path) -> None:
    hooks = parse_hooks({"file": ["a"], "sync": ["c"], "timeout": {"file": 1.5, "_note": "x"}}, tmp_path)
    assert hooks.command("file").timeout == 1.5  # type: ignore[union-attr]
    assert hooks.command("sync").timeout == DEFAULT_TIMEOUTS["sync"]  # type: ignore[union-attr]


def test_summary_shows_program_names_only(tmp_path: Path) -> None:
    secret_dir = tmp_path / "private stuff"
    write_config(
        tmp_path,
        hooks={"file": [str(secret_dir / "python.exe"), "--token=abc"], "sync": ["hooks\\notify.cmd"]},
    )
    summary = settings_summary(load_settings(tmp_path))["hooks"]
    assert summary == "file: python.exe · sync: notify.cmd"
    assert "token" not in summary and "private" not in summary


@pytest.mark.parametrize(
    ("hooks", "key", "words"),
    [
        ("python x.py", "hooks", "expected an object"),
        (["python"], "hooks", "expected an object"),
        ({"files": ["python"]}, "hooks", 'unknown key "files"'),
        ({"file": "python x.py"}, "hooks.file", "never runs a command line through a shell"),
        ({"file": []}, "hooks.file", "expected a list of strings"),
        ({"file": {"program": "x"}}, "hooks.file", "expected a list of strings"),
        ({"file": ["python", 3]}, "hooks.file", "item 2 is 3"),
        ({"file": ["python", None]}, "hooks.file", "item 2 is null"),
        ({"file": ["python", True]}, "hooks.file", "item 2 is true"),
        ({"file": ["python", {"a": [False, 1.5]}]}, "hooks.file", 'item 2 is {"a": [false, 1.5]}'),
        ({"file": ["x"], "timeout": None, "sync": False}, "hooks.sync", "got false"),
        ({"channel": ["   "]}, "hooks.channel", "the program (the first item) is empty"),
        ({"sync": ["py\x00thon"]}, "hooks.sync", "NUL"),
        ({"sync": ["python", "a\x00b"]}, "hooks.sync", "item 2 holds the character NUL"),
        ({"file": ["x"], "timeout": "60"}, "hooks.timeout", "expected a number of seconds"),
        ({"file": ["x"], "timeout": True}, "hooks.timeout", "expected a number of seconds, got true"),
        ({"file": ["x"], "timeout": 0}, "hooks.timeout", "between 1 and 86400"),
        ({"file": ["x"], "timeout": 10**6}, "hooks.timeout", "between 1 and 86400"),
        ({"file": ["x"], "timeout": float("nan")}, "hooks.timeout", "expected a number of seconds"),
        ({"file": ["x"], "timeout": {"files": 3}}, "hooks.timeout", 'unknown event "files"'),
        ({"file": ["x"], "timeout": {"file": -1}}, "hooks.timeout.file", "between 1 and 86400"),
        ({"file": ["x"], "timeout": {"sync": "1"}}, "hooks.timeout.sync", "expected a number"),
    ],
)
def test_invalid_hooks_are_refused_with_the_key_named(
    tmp_path: Path, hooks: Any, key: str, words: str
) -> None:
    with pytest.raises(HookConfigError) as caught:
        parse_hooks(hooks, tmp_path)
    assert caught.value.key == key
    assert words in str(caught.value)


def test_config_error_names_the_key_and_the_file(tmp_path: Path) -> None:
    write_config(tmp_path, hooks={"file": "notify.ps1 --all"})
    with pytest.raises(ConfigError) as caught:
        load_settings(tmp_path)
    message = str(caught.value)
    assert message.startswith("Invalid hooks.file in ")
    assert str(tmp_path / "config.json") in message
    assert '"notify.ps1 --all"' in message  # as JSON writes it, the way it is in the file


@pytest.mark.skipif(sys.platform != "win32", reason="drive-relative paths exist on Windows only")
def test_drive_relative_program_is_refused(tmp_path: Path) -> None:
    with pytest.raises(HookConfigError, match="relative to the current folder of a drive"):
        parse_hooks({"file": ["C:hook.exe"]}, tmp_path)


def test_unknown_event_name_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        HooksConfig().command("download")
