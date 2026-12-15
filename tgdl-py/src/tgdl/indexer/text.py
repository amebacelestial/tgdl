"""Text helpers shared by every indexing strategy.

The cleaning functions are faithful ports of the Node version (utils/common.js,
indexer/toc.js, indexer/context-map.js) so that path generation stays identical.
Do not change their behaviour without updating the parity goldens.

Notes on regex portability (JS -> Python):
- `[0-9]` is used instead of `\\d` because Python's `\\d` matches any Unicode digit.
- `re.IGNORECASE` is avoided on `[A-Za-z]` classes: in Python it also matches the
  Kelvin sign and the long s, which JS does not.
"""

from __future__ import annotations

import re
import unicodedata

# ─── Tags ─────────────────────────────────────────────────────

#: A "file tag": letters immediately followed by digits, e.g. #Doc001, #A12, #F003.
FILE_TAG_RE = re.compile(r"#([A-Za-z]+[0-9]+)")
#: Any hashtag made only of letters/digits/underscore (used for category tags).
WORD_TAG_RE = re.compile(r"#(\w+)")

_TAG_STRIP_RE = re.compile(r"#[A-Za-z0-9]+")
_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WS_RE = re.compile(r"\s+")
_NUM_PREFIX_RE = re.compile(r"^[0-9]+\.\s*")
_TRAILING_PAREN_RE = re.compile(r"\s*\(.*?\)\s*$")

# Emoji/bullet sets copied verbatim from the Node regexes. The JS classes contain
# U+FE0F (variation selector) because of the "⬇️"/"⚠️"/"🖌️"/"🖊️" literals.
_EMOJI_SHORT = "●•⬇️🧠📚📖🎯✅❌⚠"
_EMOJI_LONG = _EMOJI_SHORT + "🔥💡📌🎨✨💪🏆🎬📹🖌🖊"
_EMOJI_SHORT_RE = re.compile(f"[{re.escape(_EMOJI_SHORT)}]")
_EMOJI_LONG_RE = re.compile(f"[{re.escape(_EMOJI_LONG)}]")


def count_file_tags(text: str | None) -> int:
    """Number of file tags (#Doc001 style) in `text` (Node: countHashTags)."""
    return len(FILE_TAG_RE.findall(text or ""))


def extract_file_tags(text: str | None) -> list[str]:
    """All file tags in order, upper-cased, without '#' (Node: extractAllTags)."""
    return [t.upper() for t in FILE_TAG_RE.findall(text or "")]


def first_file_tag(text: str | None) -> str | None:
    """First file tag, upper-cased, without '#' (Node: extractTagFromMessage)."""
    m = FILE_TAG_RE.search(text or "")
    return m.group(1).upper() if m else None


# ─── Cleaning ─────────────────────────────────────────────────


def sanitize(s: str | None) -> str:
    """Make a string safe as a single path component (Node: utils/common.js sanitize)."""
    s = _TAG_STRIP_RE.sub("", s or "")
    s = _ILLEGAL_RE.sub("", s)
    s = _EMOJI_LONG_RE.sub("", s)
    return _WS_RE.sub(" ", s).strip()


def clean_title(s: str | None) -> str:
    """Clean a TOC/section title (Node: indexer/toc.js cleanTitle)."""
    s = _TRAILING_PAREN_RE.sub("", s or "", count=1)
    s = _TAG_STRIP_RE.sub("", s)
    s = _ILLEGAL_RE.sub("", s)
    s = _EMOJI_SHORT_RE.sub("", s)
    return _WS_RE.sub(" ", s).strip()


def strip_num_prefix(s: str | None) -> str:
    """Drop a leading "12. " numbering (Node: stripNumPrefix)."""
    return _NUM_PREFIX_RE.sub("", s or "", count=1).strip()


def extract_caption(text: str | None) -> str | None:
    """First line of a caption without tags/emoji; None if too short (Node: extractCaption)."""
    if not text:
        return None
    first = text.split("\n", 1)[0]
    s = _TAG_STRIP_RE.sub("", first)
    s = _EMOJI_SHORT_RE.sub("", s)
    s = _ILLEGAL_RE.sub("", s)
    s = _WS_RE.sub(" ", s).strip()
    # Node compared JS string length (UTF-16 code units): a lone emoji counts as 2 and survives.
    return s if len(s.encode("utf-16-le")) // 2 > 1 else None


def non_empty_lines(text: str | None) -> list[str]:
    """Stripped, non-empty lines of `text`."""
    return [ln.strip() for ln in (text or "").split("\n") if ln.strip()]


# ─── Names from the channel ───────────────────────────────────
#
# Rule for the whole project: a name the channel provides (TOC text next to a tag,
# block-header line, caption, original file name) must never be dropped — it has to end up
# in the folder or the file name. Strategies build `Context.caption` with `compose_title`.

#: Words that name nothing on their own (accent-folded, lowercase).
GENERIC_TITLE_WORDS: frozenset[str] = frozenset(
    {
        "aula",
        "aulas",
        "lesson",
        "lessons",
        "class",
        "clase",
        "clases",
        "video",
        "videos",
        "parte",
        "part",
        "pdf",
        "material",
        "materiais",
        "materials",
        "arquivo",
        "arquivos",
        "file",
        "files",
        "slide",
        "slides",
        "modulo",
        "module",
        "capitulo",
        "chapter",
        "episodio",
        "episode",
        "doc",
        "documento",
        "document",
        "download",
        "link",
        "audio",
        "unidade",
        "unit",
        "semana",
        "week",
        "bloco",
        "block",
        "tema",
        "topic",
        "the",
        "and",
    }
)

_WORD_RE = re.compile(r"[^\W\d_]{3,}")


def fold(s: str | None) -> str:
    """Accent-folded, case-folded, whitespace-collapsed form used for comparisons."""
    decomposed = unicodedata.normalize("NFKD", s or "")
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return _WS_RE.sub(" ", stripped.casefold()).strip()


def is_meaningful_title(s: str | None) -> bool:
    """True when `s` names something (has a 3+ letter word that is not a generic word).

    "Desert Crossing" → True; "Episode 03", "Part 2", "#F001", "📹 Video" → False.
    """
    return any(w not in GENERIC_TITLE_WORDS for w in _WORD_RE.findall(fold(_TAG_STRIP_RE.sub("", s or ""))))


def compose_title(lesson: str | None, caption: str | None) -> str | None:
    """Combine a name the strategy knows (`lesson`) with a file's own caption without losing either.

    - only one present → that one;
    - one contains the other (accent/case-insensitive) → the longer one;
    - otherwise → "lesson - caption" (e.g. "Desert Crossing - Part 2").
    Pass `lesson=None` when that name is already the leaf folder name.
    Inputs should already be cleaned (`clean_title` / `extract_caption`).
    """
    lesson = (lesson or "").strip() or None
    caption = (caption or "").strip() or None
    if not lesson or not caption:
        return lesson or caption
    fl, fc = fold(lesson), fold(caption)
    if fl == fc:
        return lesson
    if fl in fc:
        return caption
    if fc in fl:
        return lesson
    return f"{lesson} - {caption}"
