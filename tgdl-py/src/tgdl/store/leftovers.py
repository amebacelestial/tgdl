"""Files a tgdl that was killed left behind, and removing them safely.

tgdl names a file it means to remove later with its process id (``.page.html.<pid>.tmp``,
``tgdl-hook-<pid>-<random>.jsonl``), so that a later run can tell a file left by a process
that is gone from one a running tgdl is still writing. `sweep` removes only:

- files directly in the folder it is given (tgdl's own folders only: the callers pass them),
- whose whole name matches the caller's pattern, which holds the process id,
- that are regular files (not a link, not a folder),
- whose process is not this one and is known to be gone (`process_alive` is False; "cannot
  tell" keeps the file).

A process id the system has given to another process since then keeps the file: that errs
on the side of keeping, and a later run removes it.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import sys
from pathlib import Path

log = logging.getLogger(__name__)


def process_alive(pid: int) -> bool | None:
    """Whether a process with this id is running; None when that cannot be told. Never
    signals the process (on Windows `os.kill` would end it)."""
    if pid <= 0:
        return None
    if sys.platform == "win32":
        import ctypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            error = ctypes.get_last_error()
            return True if error == 5 else False if error == 87 else None  # access denied / no such process
        try:
            code = ctypes.c_ulong()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return None
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def sweep(folder: Path, pattern: re.Pattern[str]) -> list[Path]:
    """Remove what killed processes left in `folder` (see the module docstring). `pattern`
    must match a whole file name and capture the process id as the group ``pid``. Returns
    what was removed; never raises."""
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return []
    own = os.getpid()
    removed: list[Path] = []
    for name in names:
        match = pattern.fullmatch(name)
        if match is None:
            continue
        try:
            pid = int(match.group("pid"))
        except (IndexError, ValueError):
            continue
        if pid == own or process_alive(pid) is not False:
            continue
        path = folder / name
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                continue
            path.unlink()
        except OSError as exc:
            log.debug("Could not remove %s: %s", path, exc)
            continue
        removed.append(path)
    if removed:
        log.info("Removed %d file(s) left in %s by a tgdl that was stopped", len(removed), folder)
    return removed


__all__ = ["process_alive", "sweep"]
