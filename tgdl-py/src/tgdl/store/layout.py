"""Where things live on disk, plus small filesystem helpers shared by the store.

``<export_dir>/<chat_id>/``          channel folder (downloaded files, INDEX.md, index.json/csv)
``<export_dir>/<chat_id>/.tgdl/``    metadata: messages.json (cache), manifest.json, catalog.sqlite
"""

from __future__ import annotations

import logging
import os
import stat
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from tgdl.models import EntryStatus

if TYPE_CHECKING:
    from tgdl.config import Settings

log = logging.getLogger(__name__)

META_DIR_NAME = ".tgdl"

_FILE_ATTRIBUTE_HIDDEN = 0x2
_REPLACE_ATTEMPTS = 5


def channel_dir(settings: Settings, chat_id: int) -> Path:
    """``export_dir/<chat_id>`` (same naming as the Node version); created if missing."""
    d = settings.export_dir / str(chat_id)
    d.mkdir(parents=True, exist_ok=True)
    return d


def meta_dir(channel_dir: Path) -> Path:
    """``channel_dir/.tgdl``; created if missing (hidden on Windows, best effort)."""
    d = channel_dir / META_DIR_NAME
    if not d.is_dir():
        d.mkdir(parents=True, exist_ok=True)
        _hide(d)
    return d


def _hide(path: Path) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.kernel32.SetFileAttributesW(str(path), _FILE_ATTRIBUTE_HIDDEN)
    except Exception:  # pragma: no cover - purely cosmetic
        log.debug("Could not hide %s", path, exc_info=True)


def _replace_with_retry(src: Path, dst: Path) -> None:
    """``os.replace`` with a few retries: on Windows antivirus/indexers briefly lock files."""
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


#: Pauses before a file Windows refused is opened again: opening a file in the moment another
#: process replaces it (`atomic_write_bytes`) fails with PermissionError.
_REFUSED_PAUSES = (0.005, 0.02, 0.05)


def open_settled(path: Path) -> BinaryIO:
    """`open(path, "rb")`, tried again for a moment when it is refused: another tgdl may be
    replacing the file (a download rewrites a channel's manifest after every file). A file
    that stays refused raises `PermissionError` as before."""
    for pause in _REFUSED_PAUSES:
        try:
            return open(path, "rb")
        except PermissionError:
            time.sleep(pause)
    return open(path, "rb")


def read_text_settled(path: Path) -> str:
    """The UTF-8 text of `path`, read through `open_settled`."""
    with open_settled(path) as fh:
        return fh.read().decode("utf-8")


def short_name_of(path: Path) -> str | None:
    """The name of the other file that `path` opens through the 8.3 short name Windows gave
    it, or None. On a volume that keeps such names (the system drive does by default),
    ``ANNUAL~1.PDF`` opens ``Annual report.pdf``: writing that path would replace the
    other file and deleting it would delete it. Only a name with a ``~`` can be one."""
    if "~" not in path.name or not os.path.lexists(path):
        return None
    try:
        names = os.listdir(path.parent)
    except OSError:
        return None
    wanted = path.name.casefold()
    if any(name.casefold() == wanted for name in names):
        return None  # a file of that very name
    return Path(os.path.realpath(path)).name


def disk_status(path: Path, expected_size: int) -> EntryStatus:
    """Status of a destination file judged from the disk alone.

    Missing (or not a regular file) → PENDING. Present → DONE when the size matches, or when
    the expected size is unknown (0) and the file is not empty; otherwise PARTIAL. A path
    that only opens another file through its short name (`short_name_of`) is missing.
    """
    if short_name_of(path) is not None:
        return EntryStatus.PENDING
    try:
        st = path.stat()
    except OSError:
        return EntryStatus.PENDING
    if not stat.S_ISREG(st.st_mode):
        return EntryStatus.PENDING
    if expected_size > 0:
        return EntryStatus.DONE if st.st_size == expected_size else EntryStatus.PARTIAL
    return EntryStatus.DONE if st.st_size > 0 else EntryStatus.PARTIAL


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write `data` to `path` atomically (temp file in the same folder + ``os.replace``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        _replace_with_retry(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    """Text version of :func:`atomic_write_bytes` (no newline translation)."""
    atomic_write_bytes(path, text.encode(encoding))
