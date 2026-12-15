"""Strategy `albums`: each media album becomes a folder named by its caption."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from tgdl.indexer.strategies._meta_util import build_contexts, caption_of, utc_datetime
from tgdl.indexer.strategies.base import make_result, media_messages
from tgdl.models import ChannelInfo, Message, StrategyResult

_MIN_ALBUM_SIZE = 2
_MIN_ALBUMS = 2
_MIN_COVERAGE = 0.4


def album_name(members: Sequence[Message]) -> str:
    """First caption line of any member (it may sit on a later item), else `Album YYYY-MM-DD`."""
    for msg in members:
        if caption := caption_of(msg.text):
            return caption
    return f"Album {utc_datetime(members[0].date):%Y-%m-%d}"


def _unique_names(albums: Sequence[Sequence[Message]]) -> list[str]:
    """Album folder names; repeated names get " (2)", " (3)"... so albums never merge."""
    seen: Counter[str] = Counter()
    names: list[str] = []
    for members in albums:
        base = album_name(members)
        seen[base] += 1
        names.append(base if seen[base] == 1 else f"{base} ({seen[base]})")
    return names


class Albums:
    id = "albums"
    label = "Albums"
    description = "Each media album (grouped post) becomes a folder named by its caption."
    prior = 0.45

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        media = media_messages(messages)
        if not media:
            return None
        groups: dict[int, list[Message]] = {}
        for msg in media:
            if msg.album_id:
                groups.setdefault(msg.album_id, []).append(msg)
        albums = [members for members in groups.values() if len(members) >= _MIN_ALBUM_SIZE]
        covered = sum(len(members) for members in albums)
        if len(albums) < _MIN_ALBUMS or covered / len(media) < _MIN_COVERAGE:
            return None

        folder: dict[int, tuple[str, ...]] = {}
        for members, name in zip(albums, _unique_names(albums), strict=True):
            for msg in members:
                folder[msg.id] = (name,)
        contexts = build_contexts(media, lambda m: folder.get(m.id, ()))
        notes = [f"{len(albums)} albums cover {covered} of {len(media)} media"]
        if covered < len(media):
            notes.append(f"{len(media) - covered} media outside albums left unplaced")
        return make_result(self, messages, contexts, notes=notes, extra_stats={"albums": len(albums)})


STRATEGY = Albums()
