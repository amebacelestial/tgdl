"""Indexing pipeline: run the strategies, pick one, build the download entries.

Port of the Node version (indexer/pipeline.js) generalised to ranked strategies:

1. `analyze` (optional enrichment, every strategy in try/except, ranking);
2. `build_entries` (media filter, excluded ids, dedupe, sequencing, paths, collisions,
   status);
3. `index_channel` = both.

The only I/O here is reading file existence/size in `resolve_status`.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from collections.abc import Iterable, Sequence
from dataclasses import replace
from pathlib import Path

from tgdl.indexer import strategies as strategies_pkg
from tgdl.indexer.enrich import enrich
from tgdl.indexer.filters import MediaFilter
from tgdl.indexer.paths import Naming, build_path, collision_path, directory_parts, path_key
from tgdl.indexer.strategies import Strategy, all_strategies
from tgdl.indexer.strategies.fallback import linear, mirror
from tgdl.models import (
    VIDEO_KINDS,
    ChannelInfo,
    Context,
    Entry,
    EntryStatus,
    IndexResult,
    Layout,
    Message,
    StrategyResult,
)
from tgdl.store.layout import disk_status

log = logging.getLogger(__name__)

#: Strategies kept even with a zero score.
FALLBACK_IDS: frozenset[str] = frozenset({linear.id, mirror.id})
#: Node's automatic choice, in order: hierarchical TOC -> contextual tags -> linear.
LEGACY_ORDER: tuple[str, ...] = ("toc_hierarchical", "toc_tags_contextual", linear.id)


# ─── Strategy discovery ───────────────────────────────────────


def discover_strategies() -> tuple[Strategy, ...]:
    """Registered strategies; a module that fails to import is skipped and logged."""
    try:
        return all_strategies()
    except Exception:
        log.exception("strategy discovery failed; retrying module by module")
    found: dict[str, Strategy] = {}
    for mod_info in pkgutil.iter_modules(strategies_pkg.__path__):
        name = mod_info.name
        if name == "base" or name.startswith("_"):
            continue
        try:
            module = importlib.import_module(f"{strategies_pkg.__name__}.{name}")
        except Exception:
            log.exception("strategy module %s failed to import; skipped", name)
            continue
        items = list(getattr(module, "STRATEGIES", ()))
        if (single := getattr(module, "STRATEGY", None)) is not None:
            items.append(single)
        for strategy in items:
            if strategy.id in found:
                log.warning("duplicate strategy id %r in module %s; skipped", strategy.id, name)
                continue
            found[strategy.id] = strategy
    return tuple(sorted(found.values(), key=lambda s: (-s.prior, s.id)))


# ─── Analysis ─────────────────────────────────────────────────


def prepare_messages(
    messages: Sequence[Message], info: ChannelInfo, *, enrich_messages: bool = True
) -> list[Message]:
    """The message list strategies see: enriched (unless disabled or enrichment fails)."""
    if not enrich_messages:
        return list(messages)
    try:
        return enrich(messages, info)
    except Exception:
        log.exception("message enrichment failed; using the raw messages")
        return list(messages)


def analyze(
    messages: Sequence[Message],
    info: ChannelInfo,
    *,
    enrich_messages: bool = True,
    strategies: Iterable[Strategy] | None = None,
) -> list[StrategyResult]:
    """Run every strategy and rank the results, best first.

    `strategies` defaults to every registered strategy. A strategy that raises is
    skipped (and logged); results that are None or score <= 0 are dropped, except the
    fallbacks. Ranking is by (score, prior), descending; linear and mirror are always
    present.
    """
    msgs = prepare_messages(messages, info, enrich_messages=enrich_messages)
    pool = tuple(strategies) if strategies is not None else discover_strategies()
    ranked: list[tuple[StrategyResult, float]] = []
    for strategy in pool:
        sid = getattr(strategy, "id", repr(strategy))
        try:
            result = strategy.analyze(msgs, info)
        except Exception:
            log.exception("strategy %s failed; skipped", sid)
            continue
        if result is None:
            continue
        if result.score <= 0 and result.layout is Layout.STRUCTURED and result.strategy not in FALLBACK_IDS:
            log.debug("strategy %s scored 0; dropped", sid)
            continue
        ranked.append((result, float(strategy.prior)))

    present = {r.strategy for r, _ in ranked}
    for fb in (linear, mirror):
        if fb.id not in present:
            ranked.append((fb.build(msgs), fb.prior))

    ranked.sort(key=lambda pair: (pair[0].score, pair[1]), reverse=True)
    return [r for r, _ in ranked]


def legacy_auto(results: Iterable[StrategyResult | None]) -> StrategyResult:
    """Node's automatic choice among `results`: hierarchical TOC -> contextual -> linear.

    Pass the raw strategy outputs (zero scores included): Node picks contextual mode
    even when every file ends up in a single folder.
    """
    by_id = {r.strategy: r for r in results if r is not None}
    for sid in LEGACY_ORDER:
        if sid in by_id:
            return by_id[sid]
    raise ValueError("no toc_hierarchical, toc_tags_contextual or linear result given")


# ─── Entries ──────────────────────────────────────────────────


def _dedupe_key(msg: Message) -> str | None:
    assert msg.media is not None
    if msg.media.unique_id:
        return f"u:{msg.media.unique_id}"
    if msg.media.file_id:
        return f"f:{msg.media.file_id}"
    return None


def _assign_sequence(selected: list[tuple[Message, Context]], layout: Layout) -> None:
    if layout is Layout.LINEAR:
        for n, (_, ctx) in enumerate(selected, start=1):
            ctx.seq = n
        return
    if layout is not Layout.STRUCTURED:
        return
    # Videos are numbered per destination folder in message order; seq_hint wins.
    counters: dict[tuple[str, ...], int] = {}
    for msg, ctx in selected:
        if msg.media is None or msg.media.kind not in VIDEO_KINDS:
            continue
        key = tuple(p.lower() for p in directory_parts(msg, ctx, layout))
        count = counters.get(key, 0) + 1
        if ctx.seq_hint is not None:
            ctx.seq = ctx.seq_hint
            count = max(count, ctx.seq_hint)
        else:
            ctx.seq = count
        counters[key] = count


def build_entries(
    messages: Sequence[Message],
    result: StrategyResult,
    out_dir: Path,
    media_filter: MediaFilter,
    *,
    naming: Naming = Naming.LESSON,
) -> IndexResult:
    """Turn a strategy result into download entries.

    Keeps media accepted by `media_filter` and not in `result.excluded_ids`, drops
    duplicates (same `unique_id`, falling back to `file_id`; first occurrence wins),
    numbers files (LINEAR: global; STRUCTURED: videos per folder, `seq_hint` wins),
    builds paths, resolves clashes with ``stem [<msg_id>].ext`` and reads the status
    from disk. Media without a context land in ``_extras``. Contexts are copied, never
    mutated. Pass the same message list the strategy analysed. `naming` selects the
    file-name policy (`Naming.LEGACY` reproduces the Node version; parity tests only).
    """
    out = Path(out_dir)
    seen: set[str] = set()
    duplicates = 0
    selected: list[tuple[Message, Context]] = []
    for msg in messages:
        if msg.media is None or msg.id in result.excluded_ids or not media_filter.accepts(msg):
            continue
        key = _dedupe_key(msg)
        if key is not None:
            if key in seen:
                duplicates += 1
                continue
            seen.add(key)
        ctx = result.contexts.get(msg.id)
        selected.append((msg, replace(ctx) if ctx is not None else Context()))

    _assign_sequence(selected, result.layout)

    used: set[str] = set()
    collisions = 0
    entries: list[Entry] = []
    for msg, ctx in selected:
        path = build_path(msg, ctx, result.layout, out, naming)
        if path_key(path) in used:
            collisions += 1
            attempt = 1
            candidate = collision_path(path, msg.id, attempt)
            while path_key(candidate) in used:
                attempt += 1
                candidate = collision_path(path, msg.id, attempt)
            log.debug("path clash for message %d: %s -> %s", msg.id, path.name, candidate.name)
            path = candidate
        used.add(path_key(path))
        entry = Entry(msg=msg, ctx=ctx, path=path)
        entry.status = resolve_status(entry)
        entries.append(entry)

    if duplicates:
        log.info("%d duplicate media skipped", duplicates)
    if collisions:
        log.info("%d path clash(es) resolved with a message-id suffix", collisions)
    return IndexResult(
        entries=entries, strategy=result, candidates=[result], duplicates=duplicates, collisions=collisions
    )


def resolve_status(entry: Entry) -> EntryStatus:
    """On-disk status of an entry (delegates to `tgdl.store.layout.disk_status`).

    Missing -> PENDING; size matches, or expected size unknown and the file is not
    empty -> DONE; otherwise PARTIAL.
    """
    return disk_status(entry.path, entry.size)


# ─── All together ─────────────────────────────────────────────


def index_channel(
    messages: Sequence[Message],
    info: ChannelInfo,
    out_dir: Path,
    media_filter: MediaFilter,
    strategy_id: str | None = None,
    *,
    enrich_messages: bool = True,
    strategies: Iterable[Strategy] | None = None,
    naming: Naming = Naming.LESSON,
) -> IndexResult:
    """Analyze, pick `strategy_id` (default: the best candidate) and build the entries.

    Raises ValueError when `strategy_id` is unknown or does not apply to the channel.
    """
    msgs = prepare_messages(messages, info, enrich_messages=enrich_messages)
    pool = tuple(strategies) if strategies is not None else None
    candidates = analyze(msgs, info, enrich_messages=False, strategies=pool)

    if strategy_id is None:
        chosen = candidates[0]
    else:
        found = next((r for r in candidates if r.strategy == strategy_id), None)
        if found is None:
            # Not ranked (e.g. it scored 0): run it directly when the user insists.
            available = pool if pool is not None else discover_strategies()
            strategy = next((s for s in available if s.id == strategy_id), None)
            if strategy is None:
                raise ValueError(f"unknown strategy: {strategy_id}")
            try:
                found = strategy.analyze(msgs, info)
            except Exception as exc:
                raise ValueError(f"strategy {strategy_id} failed: {exc}") from exc
            if found is None:
                raise ValueError(f"strategy {strategy_id} does not apply to this channel")
        chosen = found

    result = build_entries(msgs, chosen, out_dir, media_filter, naming=naming)
    result.candidates = candidates
    return result
