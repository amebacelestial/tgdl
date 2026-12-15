"""Media-type filter: which media messages the user wants to download.

Semantics follow the Node version (`canDownload` in indexer/pipeline.js and the choices
of `downloadOptionInput` in ui/prompts.js):

- ``image``: photos; ``video``: videos and video notes; ``audio``: audio files;
- ``pdf``: files whose extension is ``pdf``;
- ``archive``: every archive extension, split volumes included (``.7z.001``,
  ``.part1.rar``, ``.r00``) via `archive.real_ext`;
- ``document``: any document (new: Node had no such choice);
- ``other``: stickers, voice notes and animations (new);
- ``all``: everything;
- extra extensions (Node "custom") match the media extension or the real extension of
  the original file name.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from tgdl.indexer.archive import ARCHIVE_EXTS, real_ext
from tgdl.models import MediaKind, Message

CATEGORIES: tuple[str, ...] = ("image", "video", "audio", "pdf", "archive", "document", "other")
ALL = "all"

_KINDS: dict[str, frozenset[MediaKind]] = {
    "image": frozenset({MediaKind.PHOTO}),
    "video": frozenset({MediaKind.VIDEO, MediaKind.VIDEO_NOTE}),
    "audio": frozenset({MediaKind.AUDIO}),
    "document": frozenset({MediaKind.DOCUMENT}),
    "other": frozenset({MediaKind.STICKER, MediaKind.VOICE, MediaKind.ANIMATION}),
}


def normalize_extension(ext: str) -> str:
    """Normalize a user-typed extension: " .MP4 " -> "mp4" (trim, drop the dot, lower-case)."""
    return ext.strip().lstrip(".").lower()


def _extensions_of(msg: Message) -> set[str]:
    assert msg.media is not None
    exts = {(msg.media.ext or "bin").lower()}
    if (real := real_ext(msg.media.file_name)) is not None:
        exts.add(real)
    return exts


@dataclass(frozen=True)
class MediaFilter:
    categories: frozenset[str]  # subset of CATEGORIES, or {"all"}
    extensions: frozenset[str] = frozenset()  # extra extensions, lowercase, no dot

    @classmethod
    def all(cls) -> MediaFilter:
        return cls(categories=frozenset({ALL}))

    @classmethod
    def from_choices(cls, categories: Iterable[str], extensions: Iterable[str] = ()) -> MediaFilter:
        """Build a filter from UI choices; "all" (any case) selects everything.

        Raises ValueError for an unknown category.
        """
        cats: set[str] = set()
        for raw in categories:
            name = raw.strip().lower()
            if name == ALL:
                return cls.all()
            if name not in CATEGORIES:
                raise ValueError(f"unknown media category: {raw!r} (expected one of {', '.join(CATEGORIES)})")
            cats.add(name)
        exts = frozenset(e for e in (normalize_extension(x) for x in extensions) if e)
        return cls(categories=frozenset(cats), extensions=exts)

    @property
    def is_all(self) -> bool:
        return ALL in self.categories

    def accepts(self, msg: Message) -> bool:
        media = msg.media
        if media is None:
            return False
        if self.is_all:
            return True
        if any(media.kind in kinds for cat, kinds in _KINDS.items() if cat in self.categories):
            return True
        exts = _extensions_of(msg)
        if "pdf" in self.categories and "pdf" in exts:
            return True
        if "archive" in self.categories and exts & ARCHIVE_EXTS:
            return True
        return bool(self.extensions and exts & self.extensions)
