"""Destination paths for media files (pure: no filesystem access, no mkdir).

Folders follow the Node version (indexer/path-builder.js): STRUCTURED ->
``<folders...>/[material/]<name>`` (no folders -> ``_extras``; document-like media in
``material/`` unless the strategy marked them `Context.in_place`), LINEAR -> ``_downloads/``,
MIRROR -> ``_mirror/``.

File names depend on the naming policy (`Naming`):

- LEGACY reproduces Node exactly (used only by the parity tests): videos
  ``NN. <caption>.<ext>`` (``NN. Aula.<ext>`` without one), other files their original
  name (or ``<msg_id>.<ext>``), linear ``NNNN. <caption>.<ext>``, mirror the original name.
  The caption is Node's `extractCaption` of the message text.
- LESSON (default) never drops a name from the channel: videos ``NN. <ctx.caption>.<ext>`` (the
  strategy-composed caption, falling back to the text and the original file name);
  other files keep their original name, prefixed with ``"<caption> - "`` when the caption
  is meaningful and not already part of the name; unnamed files use ``<caption>.<ext>``
  when meaningful (else ``<msg_id>.<ext>``). Linear names get the same treatment behind
  their ``NNNN. `` number; mirror keeps original names. A caption that is the file's own
  name ("Part 3.mp4" on an mp4) loses that extension first, so it is never doubled.

Python uses `Media.file_name` as the "original name" for every kind (Node only had it
for documents). On top of Node, every component is made Windows-safe: reserved device
names get a trailing ``_`` (and so does the name of tgdl's own metadata folder), trailing
dots/spaces are stripped, components are capped at
`MAX_COMPONENT` UTF-16 units (a caption prefix is trimmed first, the extension never) and
the file name is shortened when the whole path would exceed `MAX_PATH`. `collision_path`
gives the deterministic ``stem [<msg_id>].ext`` name used by the pipeline for clashes.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path

from tgdl.indexer.archive import is_split_part, split_name
from tgdl.indexer.text import fold, is_meaningful_title, sanitize, strip_num_prefix
from tgdl.indexer.toc import file_title, node_caption
from tgdl.models import DOCUMENT_LIKE_KINDS, VIDEO_KINDS, Context, Layout, Media, Message

EXTRAS_DIR = "_extras"
MATERIAL_DIR = "material"
LINEAR_DIR = "_downloads"
MIRROR_DIR = "_mirror"

#: Maximum length of one path component, in UTF-16 code units (NTFS allows 255).
MAX_COMPONENT = 120
#: Maximum length of a whole absolute path, in UTF-16 code units (Windows MAX_PATH is 260).
MAX_PATH = 240
#: A file stem is never shortened below this many UTF-16 code units.
MIN_STEM = 12
#: A caption prefix trimmed below this many UTF-16 code units is dropped instead.
MIN_CAPTION = 8

#: Device names: a file or folder called so (with any extension) cannot be created. The
#: console buffers ``CONIN$`` and ``CONOUT$`` are devices exactly like ``CON``.
_RESERVED_RE = re.compile(
    r"^(CONIN\$|CONOUT\$|CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³])(?=\s*(?:\.|\Z))", re.IGNORECASE
)
#: `tgdl.store.layout.META_DIR_NAME`: the folder of the manifest, the history and the catalog.
#: Nothing of a channel may be called so, whatever a topic, an album or a file is named.
_META_NAME = ".tgdl"
_NAME_SEP_RE = re.compile(r"[-_.\s]+")


class Naming(StrEnum):
    LESSON = "lesson"  # keep every name from the channel (default)
    LEGACY = "legacy"  # reproduce the Node version exactly (parity tests only)


# ─── Windows-safe components ──────────────────────────────────


def _units(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _truncate(s: str, max_units: int) -> str:
    """Cut `s` to at most `max_units` UTF-16 code units without splitting a surrogate pair."""
    if _units(s) <= max_units:
        return s
    out: list[str] = []
    used = 0
    for ch in s:
        w = 2 if ord(ch) > 0xFFFF else 1
        if used + w > max_units:
            break
        out.append(ch)
        used += w
    return "".join(out)


def _finish(name: str) -> str:
    name = name.rstrip(" .")
    if name.casefold() == _META_NAME:
        return name + "_"
    return _RESERVED_RE.sub(r"\1_", name, count=1) if name else "_"


def safe_component(name: str, *, max_units: int = MAX_COMPONENT) -> str:
    """Make a folder name safe on Windows (reserved names, trailing dots/spaces, length)."""
    return _finish(_truncate(name.rstrip(" ."), max_units))


def _fit(stem: str, suffix: str, budget: int, *, lead: str = "", caption: str = "") -> str:
    """Assemble ``lead + [caption - ] + stem + suffix`` within `budget` units.

    `lead` and `suffix` are never cut; the caption is trimmed (or dropped) first, then the
    stem is shortened down to `MIN_STEM`.
    """
    limit = max(min(MAX_COMPONENT, budget), MIN_STEM + _units(lead) + _units(suffix))
    name = stem + suffix
    if caption:
        full = f"{lead}{caption} - {name}"
        if _units(full) <= limit:
            return _finish(full)
        room = limit - _units(lead) - _units(name) - 3
        if room >= MIN_CAPTION and (short := _truncate(caption, room).rstrip(" .-–—")):
            return _finish(f"{lead}{short} - {name}")
    room = limit - _units(lead) - _units(suffix)
    if _units(stem) > room:
        stem = _truncate(stem, max(MIN_STEM, room)).rstrip(" .")
    return _finish(lead + stem + suffix)


def safe_file_name(name: str, *, budget: int = MAX_COMPONENT) -> str:
    """Make a file name safe on Windows, keeping its extension when it must be shortened."""
    return _fit(*split_name(name.rstrip(" .")), budget)


def _budget(parent: Path | str) -> int:
    """UTF-16 units left for a file name inside `parent` under `MAX_PATH`."""
    return MAX_PATH - _units(os.path.abspath(parent)) - 1


# ─── Folders ──────────────────────────────────────────────────


def structured_folders(course: str | None, module: str | None, submodule: str | None) -> tuple[str, ...]:
    """Node path-builder folder rule: ``(course, leaf)`` with empty parts dropped.

    The leaf is ``"module - submodule"``, or whichever of the two is non-empty after
    sanitizing (Node's ``aula - aulaTitle`` / ``aula`` / ``aulaTitle``).
    """
    c = sanitize(course) if course else ""
    a = sanitize(module) if module else ""
    t = sanitize(submodule) if submodule else ""
    leaf = f"{a} - {t}" if a and t else (a or t)
    return tuple(p for p in (c, leaf) if p)


def folder_parts(folders: Iterable[str]) -> tuple[str, ...]:
    """Sanitized, Windows-safe folder components; empty ones are dropped."""
    out: list[str] = []
    for folder in folders:
        s = sanitize(folder).rstrip(" .")
        if s:
            out.append(safe_component(s))
    return tuple(out)


def directory_parts(msg: Message, ctx: Context, layout: Layout) -> tuple[str, ...]:
    """Folders (relative to the output dir) where the file goes."""
    if layout is Layout.MIRROR:
        return (MIRROR_DIR,)
    if layout is Layout.LINEAR:
        return (LINEAR_DIR,)
    parts = folder_parts(ctx.folders) or (EXTRAS_DIR,)
    if msg.media is not None and msg.media.kind in DOCUMENT_LIKE_KINDS and not ctx.in_place:
        parts = (*parts, MATERIAL_DIR)
    return parts


# ─── File names ───────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class FileName:
    """A file name in parts, so that shortening it never loses the wrong piece."""

    name: str  # core name: its stem may be shortened, its extension never
    lead: str = ""  # kept whole in front, e.g. "0007. "
    caption: str = ""  # optional "<caption> - " prefix, trimmed or dropped first

    def __str__(self) -> str:
        return self.lead + (f"{self.caption} - " if self.caption else "") + self.name


def _video_label(msg: Message, caption: str | None) -> str:
    """Node video label: caption without numbering, else the first text line."""
    label = sanitize(strip_num_prefix(caption)) if caption else ""
    return label or sanitize(strip_num_prefix(msg.text.split("\n", 1)[0]))


def _legacy_name(msg: Message, ctx: Context, layout: Layout) -> FileName:
    assert msg.media is not None
    media = msg.media
    ext = media.ext or "bin"
    default = f"{msg.id}.{ext}"
    if layout is Layout.MIRROR:
        return FileName(sanitize(media.file_name or default) or default)
    caption = node_caption(msg.text)  # Node: ctx.caption = extractCaption(msg.message)
    if layout is Layout.LINEAR:
        seq = f"{ctx.seq or 1:04d}"
        label = sanitize(caption) if caption else ""
        return FileName(f"{label}.{ext}", lead=f"{seq}. ") if label else FileName(f"{seq}.{ext}")
    if media.kind in VIDEO_KINDS:
        seq = f"{ctx.seq or 1:02d}"
        label = _video_label(msg, caption)
        return FileName(f"{label}.{ext}" if label else f"Aula.{ext}", lead=f"{seq}. ")
    return FileName(sanitize(media.file_name or default) or default)


#: Share of the shorter name that must match from the start for two names to count as the same.
SAME_NAME_PREFIX = 0.8
_ALNUM_RE = re.compile(r"[^0-9a-z]+")


def _norm(s: str) -> str:
    return _NAME_SEP_RE.sub(" ", fold(s)).strip()


def _same_name(label: str, stem: str) -> bool:
    """True when a file's own name already says what the caption says.

    Compared on letters and digits only, ignoring the file's leading number: the name may
    contain the caption ("1 Desserts, Cakes.pdf") or be a cut-off copy of it, as upload tools
    shorten long names ("2_Easy_Desserts_Cakes,_Pies,_Tar.pdf").
    """
    a = _ALNUM_RE.sub("", fold(label))
    b = _ALNUM_RE.sub("", fold(stem)).lstrip("0123456789")
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    common = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        common += 1
    return common >= SAME_NAME_PREFIX * min(len(a), len(b)) and common >= 12


def _own_extensions(media: Media) -> set[str]:
    exts = {media.ext.lower()} if media.ext else set()
    if media.file_name:
        _, suffix = split_name(media.file_name)
        exts.update(part for part in suffix.lower().split(".") if part)
    return exts


def without_own_extension(title: str | None, media: Media) -> str | None:
    """`title` without the file's own extension, when the title is really a file name.

    Upload tools often use the file name as the caption ("Part 3 - Maps.mp4"); naming the
    file after it would double the extension ("Part 3 - Maps.mp4.mp4").
    """
    if not title:
        return title
    stripped = title.rstrip(" .")
    low = stripped.lower()
    for ext in sorted(_own_extensions(media), key=len, reverse=True):
        if low.endswith("." + ext) and len(stripped) > len(ext) + 1:
            return stripped[: -len(ext) - 1].rstrip(" .") or title
    return title


def _lesson_file(msg: Message, ctx: Context) -> FileName | None:
    """Non-video name in LESSON mode: original name (+ caption prefix) or the caption."""
    assert msg.media is not None
    ext = msg.media.ext or "bin"
    label = sanitize(ctx.caption) if ctx.caption and is_meaningful_title(ctx.caption) else ""
    original = sanitize(msg.media.file_name) if msg.media.file_name else ""
    if original:
        stem, _ = split_name(original)
        prefix = "" if not label or _same_name(label, stem) else label
        return FileName(original, caption=prefix)
    return FileName(f"{label}.{ext}") if label else None


def _lesson_name(msg: Message, ctx: Context, layout: Layout) -> FileName:
    assert msg.media is not None
    media = msg.media
    ext = media.ext or "bin"
    default = f"{msg.id}.{ext}"
    is_video = media.kind in VIDEO_KINDS
    if (caption := without_own_extension(ctx.caption, media)) != ctx.caption:
        ctx = replace(ctx, caption=caption)

    # Volumes of a split archive must keep identical base names (x.7z.001, x.7z.002...) or
    # 7-Zip/WinRAR cannot reassemble them: never prefix a caption or a sequence number.
    if media.file_name and is_split_part(media.file_name) and (original := sanitize(media.file_name)):
        return FileName(original)

    if layout is Layout.MIRROR:
        if media.file_name and (original := sanitize(media.file_name)):
            return FileName(original)
        return _lesson_file(msg, ctx) or FileName(default)

    if layout is Layout.LINEAR:
        seq = f"{ctx.seq or 1:04d}"
        if is_video:
            label = sanitize(ctx.caption) if ctx.caption else ""
            label = label or sanitize(file_title(media.file_name))
            return FileName(f"{label}.{ext}", lead=f"{seq}. ") if label else FileName(f"{seq}.{ext}")
        named = _lesson_file(msg, ctx)
        if named is None:  # no original name: any caption, like Node's linear names
            label = sanitize(ctx.caption) if ctx.caption else ""
            return FileName(f"{label}.{ext}", lead=f"{seq}. ") if label else FileName(f"{seq}.{ext}")
        return FileName(named.name, lead=f"{seq}. ", caption=named.caption)

    if is_video:
        seq = f"{ctx.seq or 1:02d}"
        label = _video_label(msg, ctx.caption) or sanitize(strip_num_prefix(file_title(media.file_name)))
        label = without_own_extension(label, media) or label
        return FileName(f"{label}.{ext}" if label else f"Aula.{ext}", lead=f"{seq}. ")
    return _lesson_file(msg, ctx) or FileName(default)


def _file_name(msg: Message, ctx: Context, layout: Layout, naming: Naming) -> FileName:
    if msg.media is None:
        raise ValueError(f"message {msg.id} has no media")
    if naming is Naming.LEGACY:
        return _legacy_name(msg, ctx, layout)
    return _lesson_name(msg, ctx, layout)


def file_name(msg: Message, ctx: Context, layout: Layout, naming: Naming = Naming.LESSON) -> str:
    """File name before Windows-safety adjustments and length limits."""
    return str(_file_name(msg, ctx, layout, naming))


def build_path(
    msg: Message, ctx: Context, layout: Layout, out_dir: Path, naming: Naming = Naming.LESSON
) -> Path:
    """Destination path of a media file (absolute when `out_dir` is). Pure."""
    parent = Path(out_dir).joinpath(*directory_parts(msg, ctx, layout))
    fn = _file_name(msg, ctx, layout, naming)
    stem, suffix = split_name(fn.name.rstrip(" ."))
    return parent / _fit(stem, suffix, _budget(parent), lead=fn.lead, caption=fn.caption)


def collision_path(path: Path, msg_id: int, attempt: int = 1) -> Path:
    """Deterministic alternative name for a clashing path: ``stem [<msg_id>].ext``.

    Further attempts (only needed in pathological cases) use ``stem [<msg_id>-<n>].ext``.
    """
    stem, suffix = split_name(path.name)
    marker = f" [{msg_id}]" if attempt <= 1 else f" [{msg_id}-{attempt}]"
    return path.parent / _fit(stem, marker + suffix, _budget(path.parent))


def path_key(path: Path) -> str:
    """Comparison key for clash detection (case-insensitive, as on Windows/macOS)."""
    return str(path).replace("\\", "/").lower()


__all__ = [
    "EXTRAS_DIR",
    "LINEAR_DIR",
    "MATERIAL_DIR",
    "MAX_COMPONENT",
    "MAX_PATH",
    "MIRROR_DIR",
    "FileName",
    "Naming",
    "build_path",
    "collision_path",
    "directory_parts",
    "file_name",
    "folder_parts",
    "path_key",
    "safe_component",
    "safe_file_name",
    "split_name",
    "structured_folders",
    "without_own_extension",
]
