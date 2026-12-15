"""A hook program written from the root of a drive without the drive (`\\tools\\hook.exe`).

Python 3.12 and 3.13 disagree about such a path: `os.path.isabs` calls it absolute on 3.12 and
not from 3.13 on. tgdl must read it the same way under both: a path of the project, so on the
drive of the project folder, and never on whatever drive tgdl happens to be started from.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tgdl.hooks.config import parse_hooks


@pytest.mark.skipif(sys.platform != "win32", reason="a root without a drive is a Windows path")
def test_a_program_rooted_without_a_drive_is_on_the_drive_of_the_project(tmp_path: Path) -> None:
    command = parse_hooks({"file": ["\\tools\\hook.exe", "\\tools\\arg.txt"]}, tmp_path).command("file")
    assert command is not None
    assert command.program == str(Path(tmp_path.drive + "\\tools\\hook.exe").resolve())
    assert command.argv[1:] == ("\\tools\\arg.txt",)  # arguments are kept exactly as written
