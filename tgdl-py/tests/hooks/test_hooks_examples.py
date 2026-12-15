"""The example hooks of `examples/hooks/`. The Python ones run for real, through the real
runner, as the current interpreter; the PowerShell and sh ones are checked as text (these
tests start no other program)."""

from __future__ import annotations

import io
import os
import re
import stat
import sys
import warnings
import zipfile
from pathlib import Path

import pytest

from factories import CHAT_ID, doc
from tgdl.hooks.config import parse_hooks
from tgdl.hooks.events import ChannelRef, file_document
from tgdl.hooks.runner import HookRunner
from tgdl.models import Context, Entry
from tgdl.remote.base import RemoteFile

EXAMPLES = Path(__file__).resolve().parents[2] / "examples" / "hooks"
PYTHON = sys.executable


def tree(folder: Path) -> set[str]:
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*")}


async def run_file_hook(
    root: Path, script: str, path: Path, *args: str, title: str = "Channel", drive: bool = False
):
    """Run `script` for the file event of `path` through the real runner; returns its stats."""
    out_dir = root / "export" / str(CHAT_ID)
    ref = ChannelRef(chat_id=CHAT_ID, title=title, out_dir=out_dir, drive=drive)
    entry = Entry(
        msg=doc(path.name, "caption", size=path.stat().st_size if path.exists() else 5),
        ctx=Context(),
        path=path,
    )
    remote = RemoteFile(id="F1", name=path.name, size=5) if drive else None
    document = file_document(ref, entry, remote=remote, provider="gdrive" if drive else "")
    hooks = parse_hooks({"file": [PYTHON, "-I", str(EXAMPLES / script), *args]}, root)
    runner = HookRunner(hooks, root=root)
    assert runner.submit("file", document, label="test")
    await runner.drain()
    return runner.take_stats()


# ─── extract_zip.py ───────────────────────────────────────────


def channel_dir(tmp_path: Path) -> Path:
    folder = tmp_path / "export" / str(CHAT_ID) / "Section 1"
    folder.mkdir(parents=True)
    return folder


def make_zip(path: Path, members: list[tuple[str | zipfile.ZipInfo, bytes]]) -> Path:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # duplicate names are part of the test
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in members:
                archive.writestr(name, data)
    return path


async def test_an_ordinary_zip_is_extracted_next_to_itself_once(tmp_path: Path) -> None:
    folder = channel_dir(tmp_path)
    archive = make_zip(
        folder / "Album 3.zip",
        [
            ("readme.txt", b"hello"),
            ("src/", b""),
            ("src/main.py", b"print(1)\n"),
            ("deep/a/b/c.bin", b"\x00" * 10),
        ],
    )
    stats = await run_file_hook(tmp_path, "extract_zip.py", archive)
    assert stats.succeeded == 1, stats
    dest = folder / "Album 3 (unzipped)"
    assert tree(dest) == {"readme.txt", "src", "src/main.py", "deep", "deep/a", "deep/a/b", "deep/a/b/c.bin"}
    assert (dest / "src" / "main.py").read_bytes() == b"print(1)\n"
    assert archive.is_file()  # the download itself is never touched
    (dest / "readme.txt").write_bytes(b"changed by the user")
    stats = await run_file_hook(tmp_path, "extract_zip.py", archive)  # the event again
    assert stats.succeeded == 1
    assert (dest / "readme.txt").read_bytes() == b"changed by the user"  # nothing overwritten


async def test_zip_slip_and_other_hostile_members_stay_inside(tmp_path: Path) -> None:
    folder = channel_dir(tmp_path)
    link = zipfile.ZipInfo("link-to-outside")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    archive = make_zip(
        folder / "evil.zip",
        [
            ("../evil.txt", b"x"),
            ("../../../../../../evil2.txt", b"x"),
            ("/absolute.txt", b"x"),
            ("C:/drive.txt", b"x"),
            ("C:drive-relative.txt", b"x"),
            ("ok/../../escape.txt", b"x"),
            ("..\\backslash.txt", b"x"),
            ("CON.txt", b"x"),
            ("sub/aux", b"x"),
            ("stream.txt:hidden", b"x"),
            ("trailing-dot.", b"x"),
            ("unfinished.mp4.part", b"x"),
            ("bad\x01name.txt", b"x"),
            (link, b"../../../../outside"),
            ("ok/sub/good.txt", b"good"),
            ("same.txt", b"first"),
            ("same.txt", b"second"),
        ],
    )
    before = tree(tmp_path)
    stats = await run_file_hook(tmp_path, "extract_zip.py", archive)
    assert stats.succeeded == 1, stats
    dest = folder / "evil (unzipped)"
    assert tree(dest) == {"ok", "ok/sub", "ok/sub/good.txt", "same.txt"}
    assert (dest / "same.txt").read_bytes() == b"first"
    created = tree(tmp_path) - before
    assert all(p.startswith("export/") and "evil (unzipped)" in p for p in created), created
    assert not list(tmp_path.parent.glob("evil*.txt"))


async def test_console_device_names_are_skipped_not_the_whole_archive(tmp_path: Path) -> None:
    """Windows opens CONIN$ and CONOUT$ (with any extension, in any folder) as the console:
    a member named so must be skipped like CON, not make the archive fail as a whole."""
    folder = channel_dir(tmp_path)
    archive = make_zip(
        folder / "devices.zip",
        [("good.txt", b"good"), ("CONOUT$", b"x"), ("sub/conin$.txt", b"x"), ("CONOUT$ .log", b"x")],
    )
    stats = await run_file_hook(tmp_path, "extract_zip.py", archive)
    assert stats.succeeded == 1, stats
    assert tree(folder / "devices (unzipped)") == {"good.txt"}


async def test_a_zip_bomb_is_refused(tmp_path: Path) -> None:
    folder = channel_dir(tmp_path)
    archive = make_zip(folder / "bomb.zip", [("zeros.bin", b"\x00" * 30_000_000)])
    stats = await run_file_hook(tmp_path, "extract_zip.py", archive)
    assert stats.failed == 1  # exit code 1: counted, logged
    assert tree(folder) == {"bomb.zip"}  # no folder, no temporary folder left


async def test_a_broken_zip_fails_cleanly(tmp_path: Path) -> None:
    folder = channel_dir(tmp_path)
    archive = folder / "broken.zip"
    archive.write_bytes(b"PK\x03\x04 this is not a zip")
    stats = await run_file_hook(tmp_path, "extract_zip.py", archive)
    assert stats.failed == 1
    assert tree(folder) == {"broken.zip"}


async def test_other_files_and_drive_files_are_left_alone(tmp_path: Path) -> None:
    folder = channel_dir(tmp_path)
    (folder / "video.mp4").write_bytes(b"x")
    assert (await run_file_hook(tmp_path, "extract_zip.py", folder / "video.mp4")).succeeded == 1
    assert (await run_file_hook(tmp_path, "extract_zip.py", folder / "remote.zip", drive=True)).succeeded == 1
    assert tree(folder) == {"video.mp4"}


# ─── log_files.py ─────────────────────────────────────────────


async def test_log_files_writes_one_clean_line_per_file(tmp_path: Path) -> None:
    folder = channel_dir(tmp_path)
    (folder / "a.pdf").write_bytes(b"12345")
    log = tmp_path / "logs" / "files.log"
    hostile = "Evil\nchannel\t\u202eexe.pdf \x1b[31m red\x07"
    for _ in range(2):
        stats = await run_file_hook(tmp_path, "log_files.py", folder / "a.pdf", str(log), title=hostile)
        assert stats.succeeded == 1
    lines = log.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    when, title, where, size = lines[0].split("\t")
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", when)
    assert title == "Evil channel exe.pdf [31m red"
    assert where == "Section 1/a.pdf" and size == "5"
    assert not any(ord(ch) < 32 and ch != "\t" for ch in "".join(lines))  # tabs separate the fields


async def test_log_files_default_log_is_relative_to_the_project(tmp_path: Path) -> None:
    folder = channel_dir(tmp_path)
    (folder / "b.mp4").write_bytes(b"1")
    assert (await run_file_hook(tmp_path, "log_files.py", folder / "b.mp4")).succeeded == 1
    assert (tmp_path / "data" / "logs" / "downloaded-files.log").is_file()  # hooks run in the project folder


# ─── the PowerShell and sh examples, as text ──────────────────


def test_the_windows_notification_example() -> None:
    script = (EXAMPLES / "notify_windows.ps1").read_bytes()
    assert script.isascii()  # Windows PowerShell 5.1 reads a file without BOM in the ANSI code page
    assert b"\r\n" in script and b"\n" not in script.replace(b"\r\n", b"")
    text = script.decode("ascii")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "[Console]::In.ReadToEnd() | ConvertFrom-Json" in code
    assert "CreateTextNode($title)" in code and "CreateTextNode($body)" in code  # no XML built from text
    for dangerous in ("Invoke-Expression", "iex ", "LoadXml", "& $", "Start-Process", "cmd /c", "$event"):
        assert dangerous.lower() not in code.lower(), dangerous
    assert "'[\\p{Cc}\\p{Cf}]'" in code


def test_the_windows_notification_example_never_cuts_a_character_in_half() -> None:
    """A title longer than the notification's room is cut; an emoji is two UTF-16 units, and
    half of one makes the notification's XML invalid (GetXml fails with 0xC00CE508): one
    channel title would cost the whole round its notification. Checked by hand with Windows
    PowerShell 5.1; here, as text, that the cut steps back over a high surrogate."""
    text = (EXAMPLES / "notify_windows.ps1").read_text(encoding="ascii")
    (cut,) = [line for line in text.splitlines() if ".Substring(0," in line]
    assert "$cut" in cut
    assert "if ([char]::IsHighSurrogate($text[$cut - 1])) { $cut -= 1 }" in text


def test_the_posix_notification_example() -> None:
    script = (EXAMPLES / "notify.sh").read_bytes()
    assert script.startswith(b"#!/bin/sh\n")
    assert b"\r" not in script  # a CR would break sh
    assert script.isascii()
    text = script.decode("ascii")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    assert "eval" not in code and "`" not in code
    # Every expansion of a variable is quoted: $NAME / ${NAME...} only inside "...".
    for line in code.splitlines():
        unquoted = re.sub(r'"(?:[^"\\]|\\.)*"', '""', line)
        unquoted = re.sub(r"'[^']*'", "''", unquoted)
        assert "$" not in unquoted.replace("$(", ""), line
    assert "notify-send -- " in code and "on run argv" in code
    assert "&amp;" in code and "&lt;" in code


@pytest.mark.skipif(sys.platform == "win32", reason="the executable bit is a POSIX thing")
def test_the_sh_example_is_executable() -> None:
    assert os.access(EXAMPLES / "notify.sh", os.X_OK)


@pytest.mark.parametrize("name", ["log_files.py", "extract_zip.py"])
def test_python_examples_are_ascii_and_crlf(name: str) -> None:
    data = (EXAMPLES / name).read_bytes()
    assert data.isascii() and b"\n" not in data.replace(b"\r\n", b"")
    compile(io.BytesIO(data).read(), name, "exec")
