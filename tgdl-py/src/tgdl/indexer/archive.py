"""Archive helpers: real extension, split-part detection and grouping.

Faithful port of the Node version (indexer/archive.js). Regex notes (JS -> Python):
`\\d` becomes `[0-9]`, JS `$` (no multiline flag) becomes `\\Z`, and the JS `i` flag on
`[a-z]` classes is spelled out as `[A-Za-z]` to avoid Python's Unicode case folding.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Protocol

from tgdl.models import Message

#: Base extensions considered archives (Node: ARCHIVE_EXTS).
ARCHIVE_EXTS: frozenset[str] = frozenset(
    {
        "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "lzma", "zst", "lz4",
        "tgz", "tbz2", "txz", "cab", "iso", "img", "dmg", "jar", "war", "ear", "apk", "ipa",
    }
)  # fmt: skip

# JS `.` does not match line terminators.
_ANY = r"[^\n\r  ]"

_REAL_SPLIT_NUM = re.compile(r"\.([a-z0-9]+)\.([0-9]{2,4})\Z")
_REAL_PART = re.compile(r"\.part[0-9]+\.(rar|zip|7z|tar)\Z")
_REAL_R = re.compile(r"\.r[0-9]{2,3}\Z")
_REAL_Z = re.compile(r"\.z[0-9]{2,3}\Z")
_REAL_SIMPLE = re.compile(r"\.([a-z0-9]+)\Z")

_SPLIT_PART_RES = (
    re.compile(r"\.([a-z0-9]+)\.[0-9]{2,4}\Z"),
    re.compile(r"\.part[0-9]+\.[a-z0-9]+\Z"),
    _REAL_R,
    _REAL_Z,
)

_KEY_NUM = re.compile(rf"^({_ANY}+\.[a-z0-9]+)\.[0-9]{{2,4}}\Z")
_KEY_PART = re.compile(rf"^({_ANY}+?)\.[Pp][Aa][Rr][Tt][0-9]+\.([A-Za-z0-9]+)\Z")
_KEY_R = re.compile(rf"^({_ANY}+?)\.[Rr][0-9]{{2,3}}\Z")
_KEY_Z = re.compile(rf"^({_ANY}+?)\.[Zz][0-9]{{2,3}}\Z")

_SEQ_RES = (
    re.compile(r"\.([0-9]{2,4})\Z"),
    re.compile(r"\.part([0-9]+)\.[a-z]+\Z"),
    re.compile(r"\.[rz]([0-9]{2,3})\Z"),
)

# Compound suffix of a split part, matched case-insensitively on the original name
# (used to keep e.g. ".7z.001" intact when a file name is shortened or suffixed).
_SUFFIX_RES = (
    re.compile(r"\.[A-Za-z0-9]+\.[0-9]{2,4}\Z"),
    re.compile(r"\.[Pp][Aa][Rr][Tt][0-9]+\.[A-Za-z0-9]+\Z"),
    re.compile(r"\.[RrZz][0-9]{2,3}\Z"),
)


def real_ext(filename: str | None) -> str | None:
    """Extension of the archive a file belongs to, lower-case (Node: realExt).

    "x.7z.001" -> "7z", "x.part2.rar" -> "rar", "x.r00" -> "rar", "x.z01" -> "zip",
    otherwise the last extension ("a.mp4" -> "mp4"); None when there is none.
    """
    if not filename:
        return None
    name = filename.lower()
    if m := _REAL_SPLIT_NUM.search(name):
        return m.group(1)
    if m := _REAL_PART.search(name):
        return m.group(1)
    if _REAL_R.search(name):
        return "rar"
    if _REAL_Z.search(name):
        return "zip"
    m = _REAL_SIMPLE.search(name)
    return m.group(1) if m else None


def is_archive_name(filename: str | None) -> bool:
    """True when the file name is an archive or a split part of one (Node: isArchiveFile)."""
    ext = real_ext(filename)
    return ext is not None and ext in ARCHIVE_EXTS


def is_archive_message(msg: Message) -> bool:
    """True when the message's media is an archive (by original file name)."""
    return is_archive_name(msg.file_name)


def is_split_part(filename: str | None) -> bool:
    """True for split volumes: ".7z.001", ".part1.rar", ".r00", ".z01" (Node: isSplitPart)."""
    if not filename:
        return False
    name = filename.lower()
    return any(r.search(name) for r in _SPLIT_PART_RES)


def split_group_key(filename: str | None) -> str | None:
    """Key shared by every volume of a split archive, or None (Node: splitGroupKey).

    "Album.7z.003" -> "album.7z", "Album.part2.RAR" -> "Album.rar", "Album.r01" -> "Album.rar".
    """
    if not filename:
        return None
    if m := _KEY_NUM.search(filename.lower()):
        return m.group(1)
    if m := _KEY_PART.search(filename):
        return f"{m.group(1)}.{m.group(2).lower()}"
    if m := _KEY_R.search(filename):
        return f"{m.group(1)}.rar"
    if m := _KEY_Z.search(filename):
        return f"{m.group(1)}.zip"
    return None


def split_part_seq(filename: str | None) -> int:
    """Volume number of a split part (0 when unknown) (Node: splitPartSeq)."""
    if not filename:
        return 0
    name = filename.lower()
    for r in _SEQ_RES:
        if m := r.search(name):
            return int(m.group(1))
    return 0


def split_suffix(filename: str | None) -> str:
    """Compound split suffix in its original case (".7z.001", ".part1.rar", ".r00"), or ""."""
    if not filename or not is_split_part(filename):
        return ""
    for r in _SUFFIX_RES:
        if m := r.search(filename):
            return m.group(0)
    return ""


_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,10}\Z")


def split_name(name: str) -> tuple[str, str]:
    """Split a file name into (stem, suffix); the suffix keeps split-archive parts whole.

    "01. Intro.mp4" -> ("01. Intro", ".mp4"); "Album.7z.001" -> ("Album", ".7z.001");
    "README" -> ("README", ""); ".pdf" -> (".pdf", "").
    """
    suffix = split_suffix(name)
    if not suffix and (m := _EXT_RE.search(name)):
        suffix = m.group(0)
    if not suffix or len(suffix) >= len(name):
        return name, ""
    return name[: -len(suffix)], suffix


# ─── Grouping ─────────────────────────────────────────────────


class HasMessage(Protocol):
    @property
    def msg(self) -> Message: ...


@dataclass(slots=True)
class ArchiveGroup[T: HasMessage]:
    key: str  # split_group_key of its parts
    base_ext: str | None  # real_ext of the first part seen
    parts: list[T] = field(default_factory=list)  # sorted by volume number


@dataclass(slots=True)
class ArchiveGrouping[T: HasMessage]:
    singles: list[T]  # archives that are not split
    groups: dict[str, ArchiveGroup[T]]  # split archives by group key (first-seen order)
    non_archive: list[T]


def group_archive_entries[T: HasMessage](entries: Iterable[T]) -> ArchiveGrouping[T]:
    """Split entries (anything with `.msg`) into single archives, split groups and the rest.

    Port of Node groupArchiveEntries; parts are sorted (stably) by `split_part_seq`.
    """
    singles: list[T] = []
    groups: dict[str, ArchiveGroup[T]] = {}
    non_archive: list[T] = []
    for entry in entries:
        name = entry.msg.file_name or ""
        if not is_archive_name(name):
            non_archive.append(entry)
            continue
        key = split_group_key(name)
        if not key:
            singles.append(entry)
            continue
        if key not in groups:
            groups[key] = ArchiveGroup(key=key, base_ext=real_ext(name))
        groups[key].parts.append(entry)
    for group in groups.values():
        group.parts.sort(key=lambda e: split_part_seq(e.msg.file_name))
    return ArchiveGrouping(singles=singles, groups=groups, non_archive=non_archive)
