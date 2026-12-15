"""A config.json the user can read but tgdl could not: its problem is a configuration problem."""

from __future__ import annotations

from pathlib import Path

import pytest


def test_a_config_json_that_is_not_utf8_is_a_configuration_problem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Notepad's "Unicode" is UTF-16: such a config.json was an unexpected error with a
    traceback hint instead of a configuration problem the user can act on."""
    import io

    from rich.console import Console

    import tgdl.log
    from tgdl import cli

    console = Console(file=io.StringIO(), width=200, force_terminal=False, color_system=None, record=True)
    monkeypatch.setattr(tgdl.log, "console", console)
    (tmp_path / "config.json").write_text('{"export_dir": "export"}', encoding="utf-16")
    assert cli.main(["--root", str(tmp_path), "search", "anything"]) == 1
    out = console.export_text()
    assert "Unexpected error" not in out
    assert "Configuration problem" in out and "is not UTF-8 text" in out
