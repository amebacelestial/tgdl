"""Strategy `by_date`: `YYYY/YYYY-MM` folders from the message date (UTC)."""

from __future__ import annotations

from collections.abc import Sequence

from tgdl.indexer.strategies._meta_util import build_contexts, utc_datetime
from tgdl.indexer.strategies.base import make_result, media_messages
from tgdl.models import ChannelInfo, Message, StrategyResult


def month_folders(timestamp: int) -> tuple[str, ...]:
    """`("2024", "2024-03")` for a unix timestamp; empty when the date is unknown."""
    if timestamp <= 0:
        return ()
    dt = utc_datetime(timestamp)
    return (f"{dt:%Y}", f"{dt:%Y-%m}")


class ByDate:
    id = "by_date"
    label = "By date"
    description = "Year and month folders (YYYY/YYYY-MM, UTC) from the post date."
    prior = 0.20

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        media = media_messages(messages)
        folders = {m.id: month_folders(m.date) for m in media}
        months = sorted({f for f in folders.values() if f})
        if len(months) < 2:
            return None
        contexts = build_contexts(media, lambda m: folders[m.id])
        notes = [f"{len(months)} months with media, from {months[0][1]} to {months[-1][1]} (UTC)"]
        if undated := sum(1 for f in folders.values() if not f):
            notes.append(f"{undated} media without a date left unplaced")
        return make_result(self, messages, contexts, notes=notes, extra_stats={"months": len(months)})


STRATEGY = ByDate()
