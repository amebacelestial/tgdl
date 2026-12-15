"""Strategy `forum_topics`: forum supergroups, one folder per topic.

Inside each topic the best text/TOC strategy (headings, caption numbering, TOC...) is run
on that topic's messages alone; when it finds real structure its folders are nested under
the topic name ("Recipes/Part 2/..."). Metadata strategies and the linear/mirror fallbacks
are never nested, and an inner strategy that raises is simply ignored.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace

from tgdl.indexer.strategies._meta_util import FALLBACK_STRATEGY_IDS, METADATA_STRATEGY_IDS, caption_of
from tgdl.indexer.strategies.base import Strategy, make_result, media_messages
from tgdl.models import ChannelInfo, Context, Layout, Message, StrategyResult

log = logging.getLogger(__name__)

#: Folder for messages outside any topic: Telegram's default topic of a forum.
GENERAL = "General"
#: Topic id of the General topic in Telegram forums (used when `info.topics` lacks its name).
_GENERAL_TOPIC_ID = 1

#: An inner strategy is only nested when it finds real structure inside the topic.
_MIN_TOPIC_MEDIA = 3
_MIN_INNER_SECTIONS = 2
_MIN_INNER_SCORE = 0.25


def topic_folder(topic_id: int | None, topics: Mapping[int, str]) -> str:
    """Folder name of a topic: its name, "General" for no topic, else "Topic <id>"."""
    if topic_id is None:
        return GENERAL
    name = (topics.get(topic_id) or "").strip()
    if name:
        return name
    return GENERAL if topic_id == _GENERAL_TOPIC_ID else f"Topic {topic_id}"


def _inner_candidates() -> list[Strategy]:
    """Registered text/TOC strategies that may run inside a topic."""
    # Imported lazily: this module is itself loaded by the discovery in that package.
    from tgdl.indexer.strategies import all_strategies

    try:
        registered = all_strategies()
    except Exception:  # a broken sibling module must not break forum indexing
        log.debug("strategy discovery failed; topics stay flat", exc_info=True)
        return []
    skip = METADATA_STRATEGY_IDS | FALLBACK_STRATEGY_IDS
    return [s for s in registered if s.id not in skip]


def _is_structure(result: object) -> bool:
    if not isinstance(result, StrategyResult) or result.layout is not Layout.STRUCTURED:
        return False
    sections = {ctx.folders for ctx in result.contexts.values() if ctx.folders}
    return len(sections) >= _MIN_INNER_SECTIONS and result.score >= _MIN_INNER_SCORE


def best_inner(
    topic_messages: Sequence[Message], info: ChannelInfo, candidates: Sequence[Strategy]
) -> StrategyResult | None:
    """Highest-scoring candidate result for one topic, or None when none finds structure."""
    if len(media_messages(topic_messages)) < _MIN_TOPIC_MEDIA:
        return None
    best: StrategyResult | None = None
    for strategy in candidates:
        try:
            result = strategy.analyze(topic_messages, info)
        except Exception:
            log.debug("inner strategy %s failed inside a topic", strategy.id, exc_info=True)
            continue
        if result is not None and _is_structure(result) and (best is None or result.score > best.score):
            best = result
    return best


def _nest(topic: str, msg: Message, inner: StrategyResult | None) -> Context:
    ctx = inner.contexts.get(msg.id) if inner else None
    if ctx is None:
        return Context(folders=(topic,), caption=caption_of(msg.text))
    return Context(
        folders=(topic, *ctx.folders),
        caption=ctx.caption or caption_of(msg.text),
        seq_hint=ctx.seq_hint,
    )


class ForumTopics:
    id = "forum_topics"
    label = "Forum topics"
    description = "Forum supergroups: one folder per topic, with any text structure nested inside it."
    prior = 0.92

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        if not (info.is_forum or any(m.topic_id is not None for m in messages)):
            return None
        groups: dict[str, list[Message]] = {}  # topic folder -> its messages (text + media), in order
        for msg in messages:
            groups.setdefault(topic_folder(msg.topic_id, info.topics), []).append(msg)
        with_media = [name for name, msgs in groups.items() if any(m.media is not None for m in msgs)]
        if len(with_media) < 2:
            return None

        candidates = _inner_candidates()
        inner_info = replace(info, is_forum=False, topics={})  # a topic is analyzed as a plain channel
        contexts: dict[int, Context] = {}
        excluded: set[int] = set()
        used: Counter[str] = Counter()
        for name in with_media:
            inner = best_inner(groups[name], inner_info, candidates)
            if inner is not None:
                used[inner.strategy] += 1
                excluded |= inner.excluded_ids
            for msg in groups[name]:
                if msg.media is not None and msg.id not in excluded:
                    contexts[msg.id] = _nest(name, msg, inner)

        notes = [f"{len(with_media)} topics with media"]
        unnamed = {
            m.topic_id
            for m in messages
            if m.topic_id not in (None, _GENERAL_TOPIC_ID) and not (info.topics.get(m.topic_id) or "").strip()
        }
        if unnamed:
            notes.append(f"{len(unnamed)} topics without a known name, shown as 'Topic <id>'")
        if outside := sum(1 for m in messages if m.media is not None and m.topic_id is None):
            notes.append(f"{outside} media outside any topic placed in '{GENERAL}'")
        if used:
            summary = ", ".join(f"{sid} ({n})" for sid, n in used.most_common())
            notes.append(f"Nested structure in {used.total()} of {len(with_media)} topics: {summary}")
        else:
            notes.append("No inner structure found; one flat folder per topic")
        stats = {"topics": len(with_media), "nested_topics": used.total(), "inner_strategies": dict(used)}
        return make_result(self, messages, contexts, excluded_ids=excluded, notes=notes, extra_stats=stats)


STRATEGY = ForumTopics()
