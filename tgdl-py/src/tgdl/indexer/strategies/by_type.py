"""Strategy `by_type`: one folder per kind of media (Videos, Photos, Documents, ...)."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence

from tgdl.indexer.strategies._meta_util import build_contexts
from tgdl.indexer.strategies.base import make_result, media_messages
from tgdl.models import ChannelInfo, Media, MediaKind, Message, StrategyResult

VIDEOS = "Videos"
PHOTOS = "Photos"
DOCUMENTS = "Documents"
AUDIO = "Audio"
ARCHIVES = "Archives"
OTHER = "Other"

_KIND_FOLDERS: dict[MediaKind, str] = {
    MediaKind.VIDEO: VIDEOS,
    MediaKind.VIDEO_NOTE: VIDEOS,
    MediaKind.PHOTO: PHOTOS,
    MediaKind.DOCUMENT: DOCUMENTS,
    MediaKind.AUDIO: AUDIO,
    MediaKind.ANIMATION: OTHER,
    MediaKind.VOICE: OTHER,
    MediaKind.STICKER: OTHER,
}

_ARCHIVE_EXTS = frozenset(
    {"zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "tbz2", "xz", "txz", "lzma", "zst", "lz4", "cab"}
)
_NUMBERED_PART_RE = re.compile(r"\.([a-z0-9]+)\.[0-9]{2,4}$")  # name.7z.001, name.zip.002
_OLD_STYLE_PART_RE = re.compile(r"\.[rz][0-9]{2,3}$")  # name.r00 (rar), name.z01 (zip)


def is_archive(media: Media) -> bool:
    """True for compressed archives, including split parts (`.7z.001`, `.part1.rar`, `.r00`)."""
    name = (media.file_name or "").strip().lower()
    if not name:
        return media.ext.lower() in _ARCHIVE_EXTS
    if (m := _NUMBERED_PART_RE.search(name)) and m.group(1) in _ARCHIVE_EXTS:
        return True
    if _OLD_STYLE_PART_RE.search(name):
        return True
    ext = name.rsplit(".", 1)[1] if "." in name else media.ext.lower()
    return ext in _ARCHIVE_EXTS  # also covers "name.part1.rar" and "name.tar.gz"


def type_folder(media: Media) -> str:
    if media.kind is MediaKind.DOCUMENT and is_archive(media):
        return ARCHIVES
    return _KIND_FOLDERS.get(media.kind, OTHER)


class ByType:
    id = "by_type"
    label = "By media type"
    description = "One folder per kind of media: Videos, Photos, Documents, Audio, Archives, Other."
    prior = 0.15

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        media = media_messages(messages)
        folders = {m.id: type_folder(m.media) for m in media if m.media is not None}
        counts = Counter(folders.values())
        if len(counts) < 2:
            return None
        contexts = build_contexts(media, lambda m: (folders[m.id],))
        summary = ", ".join(f"{name} {n}" for name, n in counts.most_common())
        return make_result(self, messages, contexts, notes=[f"Media types: {summary}"])


STRATEGY = ByType()
