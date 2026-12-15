"""`tgdl verify CHAT --fix` when a partial file cannot be removed: the command says which file
and why, downloads nothing for it, and exits 1, so that a script never believes the repair
worked."""

from __future__ import annotations

import argparse
import contextlib
import os
import stat
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from sync_helpers import A, download, make_app, out_dir, says

from tgdl import cli
from tgdl.app import App


@contextlib.contextmanager
def undeletable(path: Path) -> Iterator[None]:
    """`path` cannot be deleted while the block runs: on Windows a program has it open (as a
    player would); elsewhere its folder may not be written."""
    if sys.platform == "win32":
        with path.open("rb"):  # Python opens without FILE_SHARE_DELETE: the file stays
            yield
        return
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root deletes files in a read-only folder")
    folder = path.parent
    mode = folder.stat().st_mode
    folder.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        yield
    finally:
        folder.chmod(mode)


def verify_fix() -> argparse.Namespace:
    return argparse.Namespace(chat="Channel A", fix=True, strategy=None, types=None)


async def test_verify_fix_that_cannot_remove_a_partial_file_says_so_and_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = make_app(monkeypatch, tmp_path)
    await download(app, A)
    runs = len(app.fake_manager.runs)
    victim = out_dir(app) / "Intro" / "A-one.mp4"
    victim.write_bytes(b"short")
    with undeletable(victim):
        code = await app.run(lambda a: cli.cmd_verify(a, verify_fix()))
    assert code == 1
    assert victim.read_bytes() == b"short"  # still there, and not downloaded over
    assert len(app.fake_manager.runs) == runs  # nothing was downloaded at all
    assert says(app, "1 partial file could not be removed, so it was not downloaded again:")
    assert says(app, "Intro/A-one.mp4:")


async def test_verify_fix_downloads_the_files_it_removed_and_fails_for_the_others(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = make_app(monkeypatch, tmp_path)
    await download(app, A)
    kept = out_dir(app) / "Intro" / "A-one.mp4"
    removed = out_dir(app) / "Slides" / "A-slides.pdf"
    kept.write_bytes(b"short")
    removed.write_bytes(b"short")
    with undeletable(kept):
        code = await app.run(lambda a: cli.cmd_verify(a, verify_fix()))
    assert code == 1
    assert removed.stat().st_size == 50  # removed, then downloaded again
    assert kept.read_bytes() == b"short"
    assert [len(run) for run in app.fake_manager.runs[-1:]] == [1]
    assert says(app, "Intro/A-one.mp4:")


async def test_verify_fix_that_removed_and_downloaded_everything_succeeds(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    app = make_app(monkeypatch, tmp_path)
    await download(app, A)
    (out_dir(app) / "Intro" / "A-one.mp4").write_bytes(b"short")

    async def main(a: App) -> int:
        return await cli.cmd_verify(a, verify_fix())

    assert await app.run(main) == 0
    assert (out_dir(app) / "Intro" / "A-one.mp4").stat().st_size == 120
    assert not says(app, "could not be removed")
