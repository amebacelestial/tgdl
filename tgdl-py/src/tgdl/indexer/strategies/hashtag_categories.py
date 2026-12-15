"""Strategy `hashtag_categories`: word hashtags (`#recipes`, `#travel_notes`) as category folders.

A media message takes its category from the hashtags in its own caption or, failing that,
from the last text-only message that had hashtags (channels often post "#recipes" and then
the files). When a message has several tags the most specific one wins: the tag used by
the fewest messages across the channel, ignoring tags used only once when a shared one
exists (a one-off tag is a label, not a category). Ties go to the first tag.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence

from tgdl.indexer.strategies._meta_util import HASHTAG_RE, build_contexts
from tgdl.indexer.strategies.base import make_result, media_messages
from tgdl.models import ChannelInfo, Message, StrategyResult

_MIN_TAGGED_SHARE = 0.3
_MIN_CATEGORIES = 2


def _is_word_tag(body: str) -> bool:
    # Letters and underscores only. File tags such as #Doc001 always contain digits, so
    # they never qualify; they belong to the TOC strategies.
    if len(body) < 2 or not any(ch.isalpha() for ch in body):
        return False
    return all(ch.isalpha() or ch == "_" for ch in body)


def word_tags(text: str | None) -> list[str]:
    """Word hashtags in `text`, in order, without '#', original case, duplicates removed."""
    found: dict[str, str] = {}
    for match in HASHTAG_RE.finditer(text or ""):
        body = match.group(1)
        if _is_word_tag(body):
            found.setdefault(body.casefold(), body)
    return list(found.values())


def prettify_tag(tag: str) -> str:
    """`travel_notes` -> `travel notes`."""
    return " ".join(tag.replace("_", " ").split())


def most_specific(tags: Sequence[str], counts: Mapping[str, int]) -> str:
    """The rarest tag (by casefolded key), preferring tags shared by 2+ messages; ties -> first."""
    shared = [t for t in tags if counts[t.casefold()] >= 2]
    return min(shared or tags, key=lambda t: counts[t.casefold()])


class HashtagCategories:
    id = "hashtag_categories"
    label = "Hashtag categories"
    description = (
        "Word hashtags (#recipes, #travel_notes) in captions or earlier posts become category folders."
    )
    prior = 0.50

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        tags = {m.id: t for m in messages if "#" in m.text and (t := word_tags(m.text))}
        if not tags:
            return None
        media = media_messages(messages)
        if not media:
            return None
        counts = Counter(t.casefold() for msg_tags in tags.values() for t in msg_tags)
        display: dict[str, str] = {}  # casefolded tag -> folder name (first spelling seen)

        category: dict[int, str] = {}
        direct = inherited = 0
        current: str | None = None  # category set by the last text-only message with tags
        for msg in messages:
            picked: str | None = None
            if own := tags.get(msg.id):
                tag = most_specific(own, counts)
                picked = tag.casefold()
                display.setdefault(picked, prettify_tag(tag))
            if msg.media is None:
                current = picked or current
                continue
            if picked is not None:
                category[msg.id] = picked
                direct += 1
            elif current is not None:
                category[msg.id] = current
                inherited += 1

        used = set(category.values())
        if len(category) / len(media) < _MIN_TAGGED_SHARE or len(used) < _MIN_CATEGORIES:
            return None
        contexts = build_contexts(media, lambda m: (display[category[m.id]],) if m.id in category else ())
        notes = [
            f"{len(used)} categories from word hashtags",
            f"{direct} media tagged in their caption, {inherited} by a preceding text post",
        ]
        if untagged := len(media) - len(category):
            notes.append(f"{untagged} media without a category left unplaced")
        return make_result(self, messages, contexts, notes=notes, extra_stats={"categories": len(used)})


STRATEGY = HashtagCategories()
