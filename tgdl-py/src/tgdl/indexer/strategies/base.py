"""Strategy interface and the common scoring rubric.

Every strategy module in this package exposes a module-level `STRATEGIES` list
(or a single `STRATEGY`) of objects implementing `Strategy`. They are discovered
automatically by `tgdl.indexer.strategies.all_strategies()`, so adding a strategy
never requires editing a shared registry file.

All strategies MUST build their result through `make_result()` so scores stay
comparable across strategies.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Protocol, runtime_checkable

from tgdl.models import ChannelInfo, Context, Layout, Message, StrategyResult, TocNode


@runtime_checkable
class Strategy(Protocol):
    id: str  # stable snake_case id, e.g. "toc_hierarchical"
    label: str  # short human-readable name shown in the UI
    description: str  # one sentence explaining what it detects
    prior: float  # 0..1 — how trustworthy this signal is when it fully applies

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        """Classify media messages into folders.

        `messages` are oldest-first and include text-only messages. Return None when
        the strategy does not apply at all (cheap early exit). Must be pure: no I/O,
        no logging side effects beyond `logging.getLogger(__name__).debug`.
        """
        ...


def media_messages(messages: Iterable[Message], excluded: Iterable[int] = ()) -> list[Message]:
    """Media messages that a strategy is expected to classify."""
    skip = set(excluded)
    return [m for m in messages if m.media is not None and m.id not in skip]


def evaluate(contexts: Mapping[int, Context], total_media: int, prior: float) -> tuple[float, dict[str, Any]]:
    """Common rubric: score = prior x coverage x shape.

    - coverage: share of media placed in a non-empty folder.
    - shape: penalises degenerate structures — a single folder (0.35) or almost one
      file per folder (avg < 1.5 files/folder, 0.5).
    """
    classified = [c for c in contexts.values() if c.folders]
    sections = len({c.folders for c in classified})
    coverage = len(classified) / total_media if total_media else 0.0
    avg = len(classified) / sections if sections else 0.0

    if sections == 0:
        shape = 0.0
    elif sections == 1:
        shape = 0.35
    elif avg < 1.5:
        shape = 0.5
    else:
        shape = 1.0

    score = round(max(0.0, min(1.0, prior * coverage * shape)), 4)
    stats = {
        "media": total_media,
        "classified": len(classified),
        "coverage": round(coverage, 4),
        "sections": sections,
        "avg_per_section": round(avg, 2),
    }
    return score, stats


def make_result(
    strategy: Strategy,
    messages: Sequence[Message],
    contexts: dict[int, Context],
    *,
    excluded_ids: Iterable[int] = (),
    layout: Layout = Layout.STRUCTURED,
    notes: Iterable[str] = (),
    extra_stats: Mapping[str, Any] | None = None,
    fixed_score: float | None = None,
    toc: TocNode | None = None,
) -> StrategyResult:
    """Build a StrategyResult with the shared rubric.

    Media that the strategy could not place should still get a Context (with empty
    `folders`) so the file is not dropped; the pipeline routes those to `_extras`.
    `fixed_score` is only for fallbacks (linear/mirror) whose score is constant.
    `toc` is the derived table of contents, when the strategy builds one.
    """
    excluded = frozenset(excluded_ids)
    total = len(media_messages(messages, excluded))
    score, stats = evaluate(contexts, total, strategy.prior)
    if fixed_score is not None:
        score = fixed_score
    if extra_stats:
        stats.update(extra_stats)
    return StrategyResult(
        strategy=strategy.id,
        label=strategy.label,
        layout=layout,
        contexts=contexts,
        score=score,
        excluded_ids=excluded,
        stats=stats,
        notes=list(notes),
        toc=toc,
    )
