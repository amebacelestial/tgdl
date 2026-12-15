"""Strategy `forward_origin`: aggregator channels, one folder per forwarded-from origin."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from tgdl.indexer.strategies._meta_util import build_contexts
from tgdl.indexer.strategies.base import make_result, media_messages
from tgdl.models import ChannelInfo, Message, StrategyResult

_MIN_FORWARDED_SHARE = 0.5
_MIN_ORIGINS = 2


class ForwardOrigin:
    id = "forward_origin"
    label = "Forwarded from"
    description = "Aggregator channels: one folder per channel or user the media was forwarded from."
    prior = 0.40

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        media = media_messages(messages)
        if not media:
            return None
        origins = {m.id: (m.forward_origin or "").strip() for m in media}
        counts = Counter(o for o in origins.values() if o)
        forwarded = sum(counts.values())
        if forwarded / len(media) < _MIN_FORWARDED_SHARE or len(counts) < _MIN_ORIGINS:
            return None
        contexts = build_contexts(media, lambda m: (origins[m.id],) if origins[m.id] else ())
        notes = [f"{len(counts)} origins; {forwarded} of {len(media)} media are forwarded"]
        if forwarded < len(media):
            notes.append(f"{len(media) - forwarded} original (not forwarded) media left unplaced")
        return make_result(self, messages, contexts, notes=notes, extra_stats={"origins": len(counts)})


STRATEGY = ForwardOrigin()
