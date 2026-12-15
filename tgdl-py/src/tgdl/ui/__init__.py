"""Terminal user interface: prompts, tree view, progress display and interactive flows.

Only `tgdl.ui`, `tgdl.app` and `tgdl.cli` write to the terminal. This package module keeps
a couple of tiny formatting helpers with no heavy imports so every UI module can share them.
"""

from __future__ import annotations

_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")


def fmt_size(num_bytes: float) -> str:
    """Human-readable size with binary multiples: 1536 -> '1.5 KB'."""
    size = float(max(0, num_bytes))
    for unit in _UNITS:
        if size < 1024 or unit == _UNITS[-1]:
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} PB"  # pragma: no cover - loop always returns


def fmt_duration(seconds: float) -> str:
    """Compact duration: 75 -> '1m 15s', 3725 -> '1h 02m', 4.2 -> '4.2s'."""
    seconds = max(0.0, float(seconds))
    if seconds < 10:
        return f"{seconds:.1f}s"
    total = round(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def plural(count: int, singular: str, plural_form: str | None = None) -> str:
    """'1 file', '3 files'."""
    word = singular if count == 1 else (plural_form or f"{singular}s")
    return f"{count} {word}"


__all__ = ["fmt_duration", "fmt_size", "plural"]
