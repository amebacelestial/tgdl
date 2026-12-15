"""Import an existing TDLib database (e.g. the Node version's ``export/_td_db``)."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

log = logging.getLogger(__name__)

#: Files that identify a TDLib database directory.
BINLOG_NAMES = ("td.binlog", "td_test.binlog")


def _is_skipped(name: str) -> bool:
    # worker_* folders are per-process copies made by the Node download pool.
    return name.startswith("worker_")


def import_session(src: Path, dst: Path, overwrite: bool = False) -> list[str]:
    """Copy a TDLib database directory from ``src`` into ``dst``.

    ``worker_*`` folders are skipped. Returns the copied files as paths relative to ``dst``
    (POSIX separators, sorted).

    Raises:
        FileNotFoundError: ``src`` is not a directory.
        ValueError: ``src`` does not look like a TDLib database, or ``src``/``dst`` overlap.
        FileExistsError: ``dst`` is not empty and ``overwrite`` is False.
    """
    src = Path(src).expanduser().resolve()
    dst = Path(dst).expanduser().resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"Session directory not found: {src}")
    if not any((src / name).is_file() for name in BINLOG_NAMES):
        raise ValueError(f"{src} does not look like a TDLib database (no td.binlog found)")
    if src == dst or src in dst.parents or dst in src.parents:
        raise ValueError(f"Source and destination overlap: {src} -> {dst}")
    if dst.exists() and not dst.is_dir():
        raise FileExistsError(f"Destination is not a directory: {dst}")

    if dst.is_dir() and any(dst.iterdir()):
        if not overwrite:
            raise FileExistsError(f"Destination is not empty: {dst} (use overwrite to replace it)")
        log.info("Clearing existing session at %s", dst)
        for child in dst.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
    dst.mkdir(parents=True, exist_ok=True)

    copied: list[str] = []
    for entry in sorted(src.iterdir()):
        if _is_skipped(entry.name):
            log.debug("Skipping %s", entry.name)
            continue
        target = dst / entry.name
        if entry.is_dir():
            shutil.copytree(entry, target)
            copied.extend(p.relative_to(dst).as_posix() for p in target.rglob("*") if p.is_file())
        elif entry.is_file():
            shutil.copy2(entry, target)
            copied.append(entry.name)
    copied.sort()
    log.info("Imported %d session files from %s into %s", len(copied), src, dst)
    return copied
