"""Strategy `file_names`: structure encoded in the original file names.

- numbered patterns, as in captions: "Season 1 - Episode 2.mp4", "M01A02_intro.mp4",
  "01.02 - Harbours.mp4", "S01E02.mkv";
- shared prefixes: "Coastal Walks - 01.mp4", "Coastal Walks - 02.mp4" -> folder "Coastal Walks"
  (a prefix level is added above numbered sections only when several prefixes share the channel);
- plain numbering ("01 - Intro.mp4") gives the sequence only, split into parts on restarts.

Extensions are stripped and "_" / "." act as separators. Camera, hash and auto-generated
names (IMG_1234, VID-20230101-WA0001, uuids) are ignored.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass

from tgdl.indexer.strategies._textparse import (
    KEYWORDS,
    dedupe_seq_hints,
    file_stem,
    final_caption,
    fold,
    group_lesson_runs,
    guess_language,
    heading_titles,
    is_junk_file_name,
    lesson_run_names,
    media_caption,
    module_names,
    parse_numbering,
    tidy,
    word_set,
)
from tgdl.indexer.strategies.base import make_result, media_messages
from tgdl.indexer.text import compose_title, is_meaningful_title
from tgdl.models import ChannelInfo, Context, Message, StrategyResult

log = logging.getLogger(__name__)

MIN_PARSED = 3
MIN_RATIO = 0.6

_NUMBER_RE = re.compile(r"(?<![^\W_])(?P<num>[0-9]{1,3})(?![0-9])")
_PREFIXED_DOTTED_RE = re.compile(r"(?<![^\W_])(?P<a>[0-9]{1,3})[.x-](?P<b>[0-9]{1,3})(?![0-9]|[.\-][0-9])")
#: Share of media that must carry a usable name before unnamed media inherit the previous folder.
CARRY_RATIO = 0.5
_DASH_SPLIT_RE = re.compile(r"\s+[-–—|]\s+")
#: Prefix words that never name anything on their own.
_GENERIC = frozenset(KEYWORDS) | word_set(
    "curso course curs arquivo file material materiais slides apostila pdf parte aulas lessons clases "
    "videos video gravacao recording live"
)


@dataclass(frozen=True, slots=True)
class _Item:
    module_key: tuple[str, int] | None
    module_lang: str | None
    lesson: int | None
    title: str
    prefix: str
    stem: str


def _prefix_key(prefix: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", fold(prefix)))


def _valid_prefix(prefix: str) -> bool:
    words = re.findall(r"[a-z0-9]+", fold(prefix))
    return (
        len(prefix) >= 2
        and any(ch.isalpha() for ch in prefix)
        and not all(w in _GENERIC or w.isdigit() for w in words)
    )


def _parse_name(name: str) -> _Item | None:
    stem = file_stem(name)
    n = parse_numbering(stem)
    if n is not None:
        return _Item(n.module_key, n.module_lang, n.lesson, n.title, n.prefix, stem)
    m = _PREFIXED_DOTTED_RE.search(stem)  # "Garden 01.02 - Intro"
    if m and any(ch.isalpha() for ch in stem[: m.start()]):
        key = ("module", int(m.group("a")))
        return _Item(key, None, int(m.group("b")), tidy(stem[m.end() :]), tidy(stem[: m.start()]), stem)
    m = _NUMBER_RE.search(stem)
    if m and any(ch.isalpha() for ch in stem[: m.start()]):
        return _Item(None, None, int(m.group("num")), tidy(stem[m.end() :]), tidy(stem[: m.start()]), stem)
    parts = _DASH_SPLIT_RE.split(stem)
    if len(parts) >= 2:
        return _Item(None, None, None, tidy(" - ".join(parts[1:])), tidy(parts[0]), stem)
    return None


class FileNamesStrategy:
    id = "file_names"
    label = "File names"
    description = (
        'Structure in the original file names: numbered names ("Season 1 - Episode 2.mp4") '
        'and shared prefixes ("Coastal Walks - 01.mp4").'
    )
    prior = 0.70

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        media = media_messages(messages)
        named = [m for m in media if m.media is not None and not is_junk_file_name(m.media.file_name)]
        if len(named) < MIN_PARSED:
            return None
        items: dict[int, _Item] = {}
        for m in named:
            name = m.media.file_name if m.media is not None else None
            if name and (item := _parse_name(name)) is not None:
                items[m.id] = item
        if len(items) < MIN_PARSED or len(items) / len(named) < MIN_RATIO:
            return None

        lang = guess_language(messages)
        prefix_counts = Counter(_prefix_key(e.prefix) for e in items.values() if _valid_prefix(e.prefix))
        courses: dict[str, str] = {}
        for e in items.values():
            key = _prefix_key(e.prefix)
            if prefix_counts.get(key, 0) >= 2:
                courses.setdefault(key, e.prefix)
        has_modules = any(it.module_key is not None for it in items.values())
        use_courses = len(courses) >= 2 or (len(courses) == 1 and not has_modules)
        if not has_modules and not use_courses and not any(it.lesson is not None for it in items.values()):
            return None

        notes = [f"{len(items)}/{len(named)} named files carry structure"]
        carry = len(named) / len(media) >= CARRY_RATIO  # else unnamed media stay unplaced
        folder_of: dict[int, tuple[str, ...]] = {}
        if has_modules or use_courses:
            titles = heading_titles(messages)
            keys = [(it.module_key, it.module_lang) for it in items.values() if it.module_key is not None]
            names = module_names(keys, lang, {k: t for k, _ in keys if (t := titles.get(k))})
            current: tuple[str, ...] = ()
            for m in media:
                it = items.get(m.id)
                if it is not None:
                    parts: list[str] = []
                    if use_courses and (course := courses.get(_prefix_key(it.prefix))):
                        parts.append(course)
                    if it.module_key is not None:
                        parts.append(names[it.module_key])
                    if parts:
                        current = tuple(parts)
                    folder_of[m.id] = current
                elif carry:
                    folder_of[m.id] = current
            if use_courses:
                notes.append(f"{len(courses)} shared name prefixes")
            if names:
                notes.append(f"{len(names)} numbered sections")
        else:
            groups = group_lesson_runs([items[m.id].lesson if m.id in items else None for m in media])
            run_names = lesson_run_names(messages, media, groups, lang, info.title)
            for m, g in zip(media, groups, strict=True):
                if g is not None and (carry or m.id in items):
                    folder_of[m.id] = (run_names[g],)
            if len(run_names) > 1:
                notes.append(f"Numbering restarts {len(run_names) - 1} times: {len(run_names)} parts")
            else:
                notes.append("Numbered names only: one folder, stated numbers kept as sequence")

        contexts: dict[int, Context] = {}
        for m in media:
            it = items.get(m.id)
            own, _ = media_caption(m)
            lesson: str | None = None
            if it is not None:
                in_folder = use_courses and _prefix_key(it.prefix) in courses
                prefix = it.prefix if not in_folder and is_meaningful_title(it.prefix) else None
                lesson = compose_title(prefix, it.title or None)
            contexts[m.id] = Context(
                folders=folder_of.get(m.id, ()),
                caption=final_caption(m, own, lesson),
                seq_hint=it.lesson if it else None,
            )
        dedupe_seq_hints(contexts, {m.id: m for m in messages})
        return make_result(
            self,
            messages,
            contexts,
            notes=notes,
            extra_stats={"named": len(named), "parsed": len(items), "prefixes": len(courses)},
        )


STRATEGY = FileNamesStrategy()
