"""Strategy `caption_numbering`: section and file numbers stated in each media caption.

Understood forms (first caption line; the file name when the caption is empty):
"Season 2 - Episode 3 - Title", "Part 02 | Ep 07: X", "Episode 3 of Season 2", "M02A03", "M2 A3",
"M02E05", "S01E02", "[02.03] X", "02.03 - X", "2.3 X", "1x02", "Episode 05 - X", "05 - X";
the keywords also in Portuguese and Spanish ("Temporada 2 - Episódio 3").

- Section numbers -> one folder per section ("Season 02", keyword in the caption's language,
  plus the title of a matching heading message when there is one).
- File numbers only -> no folder per file: numbering restarts ("Episode 1..5, Episode 1..4")
  split the channel into parts; a single run becomes one folder named after the channel.
- The file number is the seq_hint; the rest of the caption is the file caption.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace

from tgdl.indexer.strategies._textparse import (
    Numbering,
    dedupe_seq_hints,
    file_stem,
    final_caption,
    first_line,
    group_lesson_runs,
    guess_language,
    heading_titles,
    is_junk_file_name,
    lesson_run_names,
    media_caption,
    module_names,
    numbered_title,
    parse_numbering,
)
from tgdl.indexer.strategies.base import make_result, media_messages
from tgdl.models import VIDEO_KINDS, ChannelInfo, Context, Message, StrategyResult

log = logging.getLogger(__name__)

MIN_PARSED = 3
MIN_RATIO = 0.6


class CaptionNumberingStrategy:
    id = "caption_numbering"
    label = "Caption numbering"
    description = (
        'Section and file numbers stated in each caption ("Season 2 - Episode 3", "M02A03", '
        '"S01E02", "[02.03]", "Episode 05").'
    )
    prior = 0.80

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        media = media_messages(messages)
        if len(media) < MIN_PARSED:
            return None
        parsed: dict[int, Numbering] = {}
        stems: dict[int, str] = {}
        for m in media:
            line = first_line(m.text)
            n: Numbering | None = None
            if line:
                n = parse_numbering(line)
            elif m.media is not None and m.media.file_name and not is_junk_file_name(m.media.file_name):
                stems[m.id] = file_stem(m.media.file_name)
                n = parse_numbering(stems[m.id])
            if n is not None:
                parsed[m.id] = n
        if len(parsed) < MIN_PARSED:
            return None
        videos = [m for m in media if m.media is not None and m.media.kind in VIDEO_KINDS]
        ratio = len(parsed) / len(media)
        if len(videos) >= MIN_PARSED:
            ratio = max(ratio, sum(m.id in parsed for m in videos) / len(videos))
        if ratio < MIN_RATIO:
            return None

        lang = guess_language(messages)
        with_module = [n for n in parsed.values() if n.module is not None]
        module_mode = len(with_module) >= 0.5 * len(parsed)
        if module_mode and not any(n.lesson is not None for n in with_module):
            per_module = Counter(n.module_key for n in with_module)
            if len(with_module) / len(per_module) < 1.5:
                # "Chapter 1", "Chapter 2"... one file each: those numbers number the files.
                parsed = {
                    mid: replace(n, lesson=n.module if n.lesson is None else n.lesson, module=None)
                    for mid, n in parsed.items()
                }
                module_mode = False

        excluded: set[int] = set()
        notes = [f"{len(parsed)}/{len(media)} media carry numbering"]
        if stems and (from_file := sum(mid in parsed for mid in stems)):
            notes[0] += f" ({from_file} from file names)"
        folder_of: dict[int, tuple[str, ...]] = {}
        if module_mode:
            titles = heading_titles(messages)
            caption_titles: dict[tuple[str, int], Counter[str]] = {}
            keys: list[tuple[tuple[str, int], str | None]] = []
            for n in parsed.values():
                if (key := n.module_key) is not None:
                    keys.append((key, n.module_lang))
                    if n.module_title:
                        caption_titles.setdefault(key, Counter())[n.module_title] += 1
            title_map: dict[tuple[str, int], str] = {}
            for key, _ in keys:
                if key in title_map:
                    continue
                if t := titles.get(key):
                    title_map[key] = t
                    if (hid := titles.ids.get(key)) is not None:
                        excluded.add(hid)
                elif key in caption_titles:
                    title_map[key] = caption_titles[key].most_common(1)[0][0]
            names = module_names(keys, lang, title_map)
            current: tuple[str, int] | None = None
            for m in media:
                n = parsed.get(m.id)
                if n is not None and n.module_key is not None:
                    current = n.module_key
                folder_of[m.id] = (names[current],) if current is not None else ()
            notes.append(f"{len(names)} numbered sections")
        else:
            groups = group_lesson_runs([parsed[m.id].lesson if m.id in parsed else None for m in media])
            run_names = lesson_run_names(messages, media, groups, lang, info.title)
            for m, g in zip(media, groups, strict=True):
                folder_of[m.id] = (run_names[g],) if g is not None else ()
            if len(run_names) > 1:
                notes.append(f"File numbering restarts {len(run_names) - 1} times: {len(run_names)} parts")
            else:
                notes.append("File numbers only: one folder, stated numbers kept as sequence")

        contexts: dict[int, Context] = {}
        for m in media:
            n = parsed.get(m.id)
            if n is None:
                own, seq = media_caption(m)
            else:
                own, seq = numbered_title(n, first_line(m.text) or stems.get(m.id, "")), n.lesson
            caption = final_caption(m, own)
            contexts[m.id] = Context(folders=folder_of.get(m.id, ()), caption=caption, seq_hint=seq)
        dedupe_seq_hints(contexts, {m.id: m for m in messages})

        kinds = Counter(n.kind for n in parsed.values())
        return make_result(
            self,
            messages,
            contexts,
            excluded_ids=excluded,
            notes=notes,
            extra_stats={"parsed": len(parsed), "kinds": dict(kinds), "module_mode": module_mode},
        )


STRATEGY = CaptionNumberingStrategy()
