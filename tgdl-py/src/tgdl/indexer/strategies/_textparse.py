"""Private text-parsing helpers for the text-based strategies.

Used by `toc_links`, `headings`, `caption_numbering`, `file_names` and `reply_threads`.
The leading underscore keeps this module out of strategy discovery.

Everything here is pure. Matching is done on an accent-folded, lower-cased copy of the
text that has exactly the same length as the original (`fold`), so match positions can be
used to slice the original string and keep its accents/case for display.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from tgdl.indexer.text import compose_title, extract_caption, is_meaningful_title, non_empty_lines
from tgdl.models import VIDEO_KINDS, Context, Message, TocNode

# ─── Normalization ────────────────────────────────────────────


def word_set(words: str) -> frozenset[str]:
    """frozenset of the whitespace-separated words of `words`."""
    return frozenset(words.split())


def fold(s: str) -> str:
    """Lower-case and strip accents, keeping the string length (1 char -> 1 char).

    Unlike `tgdl.indexer.text.fold` (comparison form, collapses whitespace), positions in the
    result map 1:1 to the original, so regex matches can slice the original text.
    """
    out: list[str] = []
    for ch in s:
        if ch.isascii():
            out.append(ch.lower())
            continue
        base = "".join(c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c)).lower()
        if len(base) == 1:
            out.append(base)
        else:
            low = ch.lower()
            out.append(low if len(low) == 1 else ch)
    return "".join(out)


_DROP_CATEGORIES = frozenset({"So", "Sk", "Cf", "Co", "Cs", "Me"})
_DROP_CHARS = frozenset("️︎•‣◦⁃∙·")
_ILLEGAL_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WORD_TAG_RE = re.compile(r"#[^\W\d]\w*")
_WS_RE = re.compile(r"\s+")
_LEAD_KEEP = frozenset("([¿¡\"'")
_TRAIL_KEEP = frozenset(")]!?\"'+#")


def _is_decor(ch: str) -> bool:
    return ch in _DROP_CHARS or unicodedata.category(ch) in _DROP_CATEGORIES


def strip_ends(s: str) -> str:
    """Strip decoration (bullets, dashes, arrows, separators) from both ends."""
    i, j = 0, len(s)
    while i < j and not (s[i].isalnum() or s[i] in _LEAD_KEEP):
        i += 1
    while j > i and not (s[j - 1].isalnum() or s[j - 1] in _TRAIL_KEEP):
        j -= 1
    return s[i:j]


def decor_free(s: str) -> str:
    """Replace emoji/symbols with spaces, collapse whitespace and strip end decoration.

    Separators inside the text (":", "|", "-") are kept so numbering patterns still see them.
    """
    s = "".join(" " if _is_decor(ch) else ch for ch in s or "")
    return strip_ends(_WS_RE.sub(" ", s).strip())


def tidy(s: str | None) -> str:
    """Clean a title for display/naming: no word hashtags, emoji or path-illegal characters."""
    s = _WORD_TAG_RE.sub(" ", s or "")
    s = _ILLEGAL_RE.sub(" ", s)
    return decor_free(s)


def first_line(text: str | None) -> str:
    """First non-empty line that contains at least one letter or digit."""
    for line in non_empty_lines(text):
        if any(ch.isalnum() for ch in line):
            return line
    return ""


def has_url(text: str | None) -> bool:
    low = (text or "").lower()
    return "http://" in low or "https://" in low or "t.me/" in low or "www." in low


def truncate_words(s: str, limit: int = 80) -> str:
    if len(s) <= limit:
        return s
    cut = s[:limit].rsplit(" ", 1)[0]
    return strip_ends(cut or s[:limit])


# ─── Keywords and numbers ─────────────────────────────────────

PARENT = 0
CHILD = 1

#: family -> (rank, display word per language)
FAMILIES: dict[str, tuple[int, dict[str, str]]] = {
    "module": (PARENT, {"pt": "Módulo", "es": "Módulo", "en": "Module"}),
    "unit": (PARENT, {"pt": "Unidade", "es": "Unidad", "en": "Unit"}),
    "chapter": (PARENT, {"pt": "Capítulo", "es": "Capítulo", "en": "Chapter"}),
    "week": (PARENT, {"pt": "Semana", "es": "Semana", "en": "Week"}),
    "part": (PARENT, {"pt": "Parte", "es": "Parte", "en": "Part"}),
    "section": (PARENT, {"pt": "Seção", "es": "Sección", "en": "Section"}),
    "block": (PARENT, {"pt": "Bloco", "es": "Bloque", "en": "Block"}),
    "season": (PARENT, {"pt": "Temporada", "es": "Temporada", "en": "Season"}),
    "level": (PARENT, {"pt": "Nível", "es": "Nivel", "en": "Level"}),
    "stage": (PARENT, {"pt": "Etapa", "es": "Etapa", "en": "Stage"}),
    "lesson": (CHILD, {"pt": "Aula", "es": "Clase", "en": "Lesson"}),
    "topic": (CHILD, {"pt": "Tema", "es": "Tema", "en": "Topic"}),
    "day": (CHILD, {"pt": "Dia", "es": "Día", "en": "Day"}),
    "episode": (CHILD, {"pt": "Episódio", "es": "Episodio", "en": "Episode"}),
    "video": (CHILD, {"pt": "Vídeo", "es": "Video", "en": "Video"}),
    "session": (CHILD, {"pt": "Sessão", "es": "Sesión", "en": "Session"}),
    "step": (CHILD, {"pt": "Passo", "es": "Paso", "en": "Step"}),
    "meeting": (CHILD, {"pt": "Encontro", "es": "Encuentro", "en": "Meeting"}),
}

#: folded keyword -> (family, language or None when shared by several languages)
KEYWORDS: dict[str, tuple[str, str | None]] = {
    "modulo": ("module", None),
    "module": ("module", "en"),
    "mod": ("module", None),
    "unidade": ("unit", "pt"),
    "unidad": ("unit", "es"),
    "unit": ("unit", "en"),
    "unid": ("unit", None),
    "capitulo": ("chapter", None),
    "chapter": ("chapter", "en"),
    "chap": ("chapter", "en"),
    "cap": ("chapter", None),
    "semana": ("week", None),
    "week": ("week", "en"),
    "parte": ("part", None),
    "part": ("part", "en"),
    "secao": ("section", "pt"),
    "seccion": ("section", "es"),
    "section": ("section", "en"),
    "bloco": ("block", "pt"),
    "bloque": ("block", "es"),
    "block": ("block", "en"),
    "temporada": ("season", None),
    "season": ("season", "en"),
    "nivel": ("level", None),
    "level": ("level", "en"),
    "etapa": ("stage", None),
    "stage": ("stage", "en"),
    "fase": ("stage", None),
    "phase": ("stage", "en"),
    "aula": ("lesson", "pt"),
    "licao": ("lesson", "pt"),
    "lesson": ("lesson", "en"),
    "lecture": ("lesson", "en"),
    "class": ("lesson", "en"),
    "clase": ("lesson", "es"),
    "leccion": ("lesson", "es"),
    "tema": ("topic", None),
    "topico": ("topic", None),
    "topic": ("topic", "en"),
    "dia": ("day", None),
    "day": ("day", "en"),
    "episodio": ("episode", None),
    "episode": ("episode", "en"),
    "ep": ("episode", None),
    "video": ("video", None),
    "sessao": ("session", "pt"),
    "sesion": ("session", "es"),
    "session": ("session", "en"),
    "passo": ("step", "pt"),
    "paso": ("step", "es"),
    "step": ("step", "en"),
    "encontro": ("meeting", "pt"),
    "encuentro": ("meeting", "es"),
    "meeting": ("meeting", "en"),
}

#: Spelled cardinals (pt/en/es) up to 20. "dos" (pt "of the") and "once" (en) are left out.
SPELLED: dict[str, int] = {
    "um": 1, "uma": 1, "dois": 2, "duas": 2, "tres": 3, "quatro": 4, "cinco": 5, "seis": 6,
    "sete": 7, "oito": 8, "nove": 9, "dez": 10, "onze": 11, "doze": 12, "treze": 13,
    "quatorze": 14, "catorze": 14, "quinze": 15, "dezesseis": 16, "dezasseis": 16,
    "dezessete": 17, "dezassete": 17, "dezoito": 18, "dezenove": 19, "dezanove": 19, "vinte": 20,
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
    "uno": 1, "una": 1, "cuatro": 4, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10, "doce": 12,
    "trece": 13, "quince": 15, "dieciseis": 16, "diecisiete": 17, "dieciocho": 18,
    "diecinueve": 19, "veinte": 20,
}  # fmt: skip

#: Spelled ordinals (pt/en/es) up to 10, used before a keyword ("Third Episode").
ORDINALS: dict[str, int] = {
    "primeiro": 1, "primeira": 1, "segundo": 2, "segunda": 2, "terceiro": 3, "terceira": 3,
    "quarto": 4, "quarta": 4, "quinto": 5, "quinta": 5, "sexto": 6, "sexta": 6, "setimo": 7,
    "setima": 7, "oitavo": 8, "oitava": 8, "nono": 9, "nona": 9, "decimo": 10, "decima": 10,
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7,
    "eighth": 8, "ninth": 9, "tenth": 10, "primer": 1, "primero": 1, "primera": 1, "tercer": 3,
    "tercero": 3, "tercera": 3, "cuarto": 4, "cuarta": 4, "septimo": 7, "septima": 7,
    "octavo": 8, "octava": 8, "noveno": 9, "novena": 9,
}  # fmt: skip

_ROMAN = ["i", "ii", "iii", "iv", "v", "vi", "vii", "viii", "ix", "x",
          "xi", "xii", "xiii", "xiv", "xv", "xvi", "xvii", "xviii", "xix", "xx"]  # fmt: skip
ROMAN: dict[str, int] = {r: i + 1 for i, r in enumerate(_ROMAN)}


def _alt(words: Iterable[str]) -> str:
    return "|".join(sorted(words, key=len, reverse=True))


_KW_ALT = _alt(KEYWORDS)
_NUM_ALT = rf"[0-9]{{1,3}}(?![0-9])|[ivx]{{1,5}}(?![a-z])|(?:{_alt(SPELLED)})(?![a-z])"

_KW_NUM_RE = re.compile(
    rf"(?<![a-z0-9])(?P<kw>{_KW_ALT})(?![a-z])\.?\s*[-_]?\s*(?:n[o°]\.?\s*|#\s*)?"
    rf"(?P<num>{_NUM_ALT})(?:\.(?P<sub>[0-9]{{1,2}})(?![0-9]))?"
)
_ORD_KW_RE = re.compile(rf"(?<![a-z0-9])(?P<num>[0-9]{{1,2}})\s*[oa°]\.?\s*(?P<kw>{_KW_ALT})(?![a-z])")
_ORDW_KW_RE = re.compile(rf"(?<![a-z0-9])(?P<ord>{_alt(ORDINALS)})\s+(?P<kw>{_KW_ALT})(?![a-z])")


def parse_number(token: str, original: str | None = None) -> int | None:
    """Parse digits, roman numerals I-XX (upper-case in `original`) or spelled numbers <= 20."""
    t = fold(token.strip())
    if t.isascii() and t.isdigit():
        return int(t)
    if t in ROMAN:
        return ROMAN[t] if (original or token).strip().isupper() else None
    return SPELLED.get(t)


@dataclass(frozen=True, slots=True)
class KwNum:
    """A "keyword + number" occurrence, e.g. "Season 02" or "Second Episode"."""

    start: int
    end: int
    family: str
    rank: int
    number: int
    word: str  # keyword as written in the source
    lang: str | None
    sub: int | None = None  # "Season 2.3" -> 3


def _followed_by_separator(f: str, end: int) -> bool:
    j = end
    while j < len(f) and f[j] == " ":
        j += 1
    return j >= len(f) or not f[j].isalnum()


def find_kw_numbers(s: str) -> list[KwNum]:
    """All keyword+number occurrences in `s`, ordered, non-overlapping."""
    f = fold(s)
    found: list[KwNum] = []
    for m in _KW_NUM_RE.finditer(f):
        raw_num = m.group("num")
        if raw_num.isdigit():
            n: int | None = int(raw_num)
        elif raw_num in ROMAN:
            n = parse_number(raw_num, s[m.start("num") : m.end("num")])
        else:
            n = SPELLED.get(raw_num) if _followed_by_separator(f, m.end()) else None
        if n is None:
            continue
        family, lang = KEYWORDS[m.group("kw")]
        sub = int(m.group("sub")) if m.group("sub") else None
        found.append(
            KwNum(
                m.start(), m.end(), family, FAMILIES[family][0], n, s[m.start("kw") : m.end("kw")], lang, sub
            )
        )
    for regex, group in ((_ORD_KW_RE, "num"), (_ORDW_KW_RE, "ord")):
        for m in regex.finditer(f):
            raw = m.group(group)
            n = int(raw) if raw.isdigit() else ORDINALS[raw]
            family, lang = KEYWORDS[m.group("kw")]
            found.append(
                KwNum(
                    m.start(), m.end(), family, FAMILIES[family][0], n, s[m.start("kw") : m.end("kw")], lang
                )
            )
    found.sort(key=lambda k: (k.start, -k.end))
    result: list[KwNum] = []
    for k in found:
        if result and k.start < result[-1].end:
            continue
        result.append(k)
    return result


# ─── Caption / file-name numbering ────────────────────────────

_COMPACT_RE = re.compile(
    r"(?<![a-z0-9])(?P<a>[musct])(?P<an>[0-9]{1,3})[\s\-_.]{0,2}(?P<b>[aelcvp])(?P<bn>[0-9]{1,3})(?![0-9])"
)
_COMPACT_PARENT = {"m": "module", "u": "unit", "c": "chapter", "s": "season", "t": "season"}
_COMPACT_LANG = {"t": "pt"}
_DOTTED_RE = re.compile(r"^[\[(]?(?P<a>[0-9]{1,3})(?:\.|x|-)(?P<b>[0-9]{1,3})[\])]?(?![0-9]|[.\-/,][0-9])")
_BARE_RE = re.compile(r"^[\[(#]?(?P<n>[0-9]{1,3})[\])]?(?P<sep>\s*[-–—.:)|]\s*|\s+)(?P<t>.*)$")
_UNIT_WORDS = word_set(
    "gb mb kb tb h hr hrs hs hora horas hour hours min mins minuto minutos minute minutes seg s % mil "
    "anos ano years year dias days pessoas alunos people"
)
#: Words allowed between a child keyword and a following parent keyword ("Episode 3 of Season 2").
_CONNECTORS = word_set("do da de del of the from no na em in")


@dataclass(frozen=True, slots=True)
class Numbering:
    """Numbering found in a caption or file name."""

    kind: str  # "compact" | "keyword" | "dotted" | "bare"
    module: int | None = None
    module_family: str | None = None  # None = generic parent level (dotted forms)
    module_lang: str | None = None
    lesson: int | None = None
    title: str = ""  # remaining title, cleaned ("" when nothing is left)
    prefix: str = ""  # text before the numbering, cleaned (e.g. a series name)
    module_title: str = ""  # "Season 2 - Islands - Episode 3" -> "Islands"

    @property
    def module_key(self) -> tuple[str, int] | None:
        return None if self.module is None else (self.module_family or "module", self.module)


def _first_word(s: str) -> str:
    m = re.match(r"\s*([^\W_]+|%)", fold(s))
    return m.group(1) if m else ""


def parse_numbering(line: str | None, *, allow_bare: bool = True) -> Numbering | None:
    """Parse parent/child numbering from one caption line or a normalized file stem."""
    s = decor_free(line or "")
    if not s:
        return None
    f = fold(s)

    m = _COMPACT_RE.search(f)
    if m:
        a = m.group("a")
        return Numbering(
            kind="compact",
            module=int(m.group("an")),
            module_family=_COMPACT_PARENT[a],
            module_lang=_COMPACT_LANG.get(a),
            lesson=int(m.group("bn")),
            title=tidy(s[m.end() :]),
            prefix=tidy(s[: m.start()]),
        )

    kws = find_kw_numbers(s)
    if kws:
        res = _from_keywords(s, kws)
        if res is not None:
            return res

    m = _DOTTED_RE.match(f)
    if m:
        rest = s[m.end() :]
        punct = rest.lstrip()[:1] in ("-", "–", "—", ":", "|", ")", "]")
        if (not rest or not rest[0].isalnum()) and (punct or _first_word(rest) not in _UNIT_WORDS):
            return Numbering(
                kind="dotted", module=int(m.group("a")), lesson=int(m.group("b")), title=tidy(rest)
            )

    if allow_bare:
        if f.isdigit() and len(f) <= 3:
            return Numbering(kind="bare", lesson=int(f))
        m = _BARE_RE.match(s)
        if m:
            num, sep, title = m.group("n"), m.group("sep"), m.group("t")
            padded = len(num) >= 2 and num.startswith("0")
            if (
                title
                and title[0].isalpha()
                and (sep.strip() or (padded and _first_word(title) not in _UNIT_WORDS))
            ):
                return Numbering(kind="bare", lesson=int(num), title=tidy(title))
    return None


def _from_keywords(s: str, kws: list[KwNum]) -> Numbering | None:
    parents = [k for k in kws if k.rank == PARENT]
    children = [k for k in kws if k.rank == CHILD]
    if children:
        first_child = children[0]
        kept: list[KwNum] = []
        for p in parents:
            if p.start < first_child.start:
                kept.append(p)
            elif p.family != "part":
                between = fold(s[first_child.end : p.start])
                words = re.findall(r"[^\W\d_]+", between)
                if all(w in _CONNECTORS for w in words) and len(words) <= 2:
                    kept.append(p)
        parents = kept
    elif parents:
        # "Part 2 - X" alone is a child-level split; with two parent families the second is the child.
        if all(p.family == "part" for p in parents):
            children, parents = [parents[0]], []
        else:
            second = next((p for p in parents[1:] if p.family != parents[0].family), None)
            if second is not None:
                children, parents = [second], [parents[0]]
    module_m = parents[0] if parents else None
    lesson_m = children[0] if children else None
    used = sorted((k for k in (module_m, lesson_m) if k is not None), key=lambda k: k.start)
    if not used:
        return None
    title = tidy(s[used[-1].end :])
    between = tidy(s[used[0].end : used[1].start]) if len(used) == 2 else ""
    module_title = ""
    if module_m is not None and lesson_m is not None and module_m.start < lesson_m.start and between:
        module_title = between
    if not title:
        title = between
    lesson = lesson_m.number if lesson_m else (module_m.sub if module_m else None)
    return Numbering(
        kind="keyword",
        module=module_m.number if module_m else None,
        module_family=module_m.family if module_m else None,
        module_lang=module_m.lang if module_m else None,
        lesson=lesson,
        title=title,
        prefix=tidy(s[: used[0].start]),
        module_title=module_title,
    )


# ─── Headings ─────────────────────────────────────────────────

_NUM_TITLE_RE = re.compile(r"^(?P<num>[0-9]{1,3})\s*[-–—.:)|]\s*(?P<title>[^\W\d_].*)$")
_PADDED_TITLE_RE = re.compile(r"^(?P<num>0[0-9]{1,2})\s+(?P<title>[^\W\d_].*)$")
#: First words that mark a short upper-case line as an announcement, not a section title.
_CAPS_STOP = word_set(
    "aviso avisos atencao importante urgente lembrete bom boa obrigado obrigada parabens promocao "
    "oferta sorteio link links grupo novidade novidades live hoje amanha atualizacao ola oi "
    "attention notice important update news hello hi welcome reminder thanks sale free discount "
    "atencion gracias hola bienvenido bienvenidos bienvenida felicidades oferta descuento gratis "
    "bem vindo vindos vinda desconto cupom gratuito"
)


@dataclass(frozen=True, slots=True)
class Heading:
    """A line that looks like a section heading."""

    cls: str  # "P" parent keyword, "C" child keyword, "N" numbered title, "T" upper-case title
    family: str | None
    number: int | None
    name: str  # display name (the cleaned line)
    title: str  # title part after the number ("" when none)
    spaced_lower: bool = False  # keyword heading continued by prose ("Episode 5 is now online")


def is_caps_title(s: str) -> bool:
    letters = [c for c in s if c.isalpha()]
    if len(letters) < 4 or any(c.islower() for c in letters) or len(s) > 60 or len(s.split()) > 8:
        return False
    words = re.findall(r"[a-z0-9]+", fold(s))
    return bool(words) and not any(w in _CAPS_STOP for w in words)


def parse_heading_line(line: str | None) -> Heading | None:
    """Classify one line as a heading, or None."""
    s = tidy(line)
    if not s or len(s) > 90 or not any(ch.isalpha() for ch in s):
        return None
    kws = find_kw_numbers(s)
    if kws and kws[0].start == 0:
        k = kws[0]
        rest = s[k.end :]
        title = tidy(rest)
        nxt = rest.lstrip()[:1]  # a separator ("-", ":") before the title means a real heading
        spaced_lower = bool(title) and nxt.isalpha() and nxt.islower()
        cls = "P" if k.rank == PARENT else "C"
        return Heading(cls, k.family, k.number, s, title, spaced_lower=spaced_lower)
    m = _NUM_TITLE_RE.match(s) or _PADDED_TITLE_RE.match(s)
    if m and len(m.group("title")) >= 2:
        return Heading("N", None, int(m.group("num")), s, tidy(m.group("title")))
    if is_caps_title(s):
        return Heading("T", None, None, s, s)
    return None


# ─── File names ───────────────────────────────────────────────

_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,5}$")
_CAMERA_RE = re.compile(
    r"^(?:img|vid|pxl|dsc|dscn|dscf|mov|mvi|gopr|gp|dji|wp|pic|photo|foto|video|file|document|doc|audio|"
    r"voice|record|recording|rec|screenshot|screen recording|screen|captura|telegram|whatsapp|signal|"
    r"animation|sticker|untitled|sem titulo|new|novo|download)(?![a-z])",
)
_UUID_RE = re.compile(r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}")
_HEX_RE = re.compile(r"^[0-9a-f]{12,}$")


def file_stem(name: str) -> str:
    """Original file name without extension, separators normalized to spaces.

    "Season_1.Episode_02.mp4" -> "Season 1 Episode 02"; numeric dots stay ("01.02 - x" keeps "01.02").
    """
    stem = _EXT_RE.sub("", name.strip())
    stem = re.sub(r"(?<=[0-9])_(?=[0-9])", ".", stem)
    stem = stem.replace("_", " ").replace("+", " ")
    stem = re.sub(r"(?<![0-9])\.|\.(?![0-9])", " ", stem)
    return _WS_RE.sub(" ", stem).strip()


def is_junk_file_name(name: str | None) -> bool:
    """Camera/hash/auto-generated names that carry no structure (IMG_1234, VID-2023..., uuid)."""
    if not name:
        return True
    stem = file_stem(name)
    f = fold(stem)
    if not f or _UUID_RE.search(f.replace(" ", "")) or _HEX_RE.match(f.replace(" ", "")):
        return True
    compact = re.sub(r"[\s\-]", "", f)
    if compact.isdigit() and len(compact) >= 5:
        return True
    if len(compact) >= 20 and " " not in stem and re.search(r"[0-9]", compact) and re.search(r"[A-Z]", stem):
        return True  # base64-like ids
    m = _CAMERA_RE.match(f)
    if m:
        rest = re.sub(r"\bwa[0-9]+\b", " ", f[m.end() :])
        if not re.search(r"[a-z]{2,}", rest):
            return True
    return not re.search(r"[a-z0-9]", f)


# ─── Links ────────────────────────────────────────────────────

_TME_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/(?:s/)?"
    r"(?:c/(?P<cid>[0-9]+)|(?P<user>[a-z][a-z0-9_]{3,31}))"
    r"/(?P<a>[0-9]+)(?:/(?P<b>[0-9]+))?(?:\?(?P<q>[^\s#]*))?"
)
_TG_RE = re.compile(r"tg://(?P<cmd>privatepost|resolve)\?(?P<q>[^\s#]+)")
_RAW_LINK_RE = re.compile(r"(?:https?://|www\.|tg://|(?<![a-z0-9.])(?:t|telegram)\.(?:me|dog)/)\S+")
_RESERVED_USERS = word_set(
    "joinchat addstickers addemoji share proxy socks addtheme setlanguage login boost contact invoice "
    "addlist bg iv confirmphone"
)


@dataclass(frozen=True, slots=True)
class LinkSpan:
    """A link found in a message: position in `text` (python indices) or a button."""

    start: int
    end: int
    url: str
    label: str  # visible text (slice of the message, or button text)
    button: bool = False


@dataclass(frozen=True, slots=True)
class MessageLink:
    chat: str  # "c:<internal id>" or "u:<username>"
    server_id: int


def utf16_offsets(text: str) -> list[int]:
    """`offsets[i]` = UTF-16 offset of `text[i]`; one extra element for the end."""
    out = [0]
    for ch in text:
        out.append(out[-1] + (2 if ord(ch) > 0xFFFF else 1))
    return out


def utf16_span(text: str, offset: int, length: int, offsets: list[int] | None = None) -> tuple[int, int]:
    """Convert a UTF-16 (offset, length) entity span to python string indices."""
    offs = offsets if offsets is not None else utf16_offsets(text)
    start = bisect_left(offs, offset)
    end = bisect_left(offs, offset + length)
    return min(start, len(text)), min(end, len(text))


def extract_links(msg: Message) -> list[LinkSpan]:
    """Links of a message: url/textUrl entities, bare t.me links in the text, URL buttons."""
    text = msg.text or ""
    spans: list[LinkSpan] = []
    offsets: list[int] | None = None
    for e in msg.entities:
        etype = e.type.lower()
        if etype not in ("url", "texturl"):
            continue
        if offsets is None:
            offsets = utf16_offsets(text)
        start, end = utf16_span(text, e.offset, e.length, offsets)
        label = text[start:end]
        url = (e.url or "") if etype == "texturl" else label
        if url:
            spans.append(LinkSpan(start, end, url, label))
    folded = fold(text)
    for m in _RAW_LINK_RE.finditer(folded):
        if any(s.start < m.end() and m.start() < s.end for s in spans):
            continue
        raw = text[m.start() : m.end()].rstrip(").,;!?»”'\"")
        spans.append(LinkSpan(m.start(), m.start() + len(raw), raw, raw))
    spans.sort(key=lambda s: s.start)
    for b in msg.buttons:
        spans.append(LinkSpan(len(text), len(text), b.url, b.text, button=True))
    return spans


def parse_message_link(url: str) -> MessageLink | None:
    """Parse a link to a Telegram post (t.me/c/<id>/<msg>, t.me/<user>/<msg>, tg://...)."""
    u = fold(url.strip())
    m = _TME_RE.search(u)
    if m:
        msg_id = int(m.group("b") or m.group("a"))
        if m.group("cid"):
            return MessageLink(f"c:{m.group('cid')}", msg_id)
        user = m.group("user")
        if user in _RESERVED_USERS:
            return None
        return MessageLink(f"u:{user}", msg_id)
    m = _TG_RE.search(u)
    if m:
        params = dict(p.split("=", 1) for p in m.group("q").split("&") if "=" in p)
        post = params.get("post", "")
        if not post.isdigit():
            return None
        if m.group("cmd") == "privatepost" and params.get("channel", "").isdigit():
            return MessageLink(f"c:{params['channel']}", int(post))
        if m.group("cmd") == "resolve" and params.get("domain"):
            return MessageLink(f"u:{params['domain']}", int(post))
    return None


def is_url_like(s: str) -> bool:
    return bool(_RAW_LINK_RE.match(fold(s.strip())))


def strip_urls(s: str) -> str:
    folded = fold(s)
    out, last = [], 0
    for m in _RAW_LINK_RE.finditer(folded):
        out.append(s[last : m.start()])
        out.append(" ")
        last = m.end()
    out.append(s[last:])
    return "".join(out)


def channel_internal_id(chat_id: int) -> str | None:
    """Internal id used in t.me/c/ links: -1001234567890 -> "1234567890"."""
    if chat_id <= -1_000_000_000_000:
        return str(-chat_id - 1_000_000_000_000)
    return None


SERVER_SHIFT = 20


def server_to_tdlib(server_id: int) -> int:
    """TDLib message id of a server message id (server_id << 20)."""
    return server_id << SERVER_SHIFT


# ─── Language guess ───────────────────────────────────────────

_LANG_WORDS: dict[str, frozenset[str]] = {
    "pt": word_set(
    "aula aulas voce voces nao do da dos das com uma tambem entao isso aqui agora pra ao "
                    "modulo modulos curso"
),
    "es": word_set(
    "clase clases usted ustedes el los del con muy tambien entonces esto ahora y "
                    "leccion curso"
),
    "en": word_set("the and of to you is with this that lesson lessons class module chapter"),
}  # fmt: skip


def guess_language(messages: Iterable[Message], limit: int = 3000) -> str:
    """Rough channel language ("pt", "es" or "en") from frequent function words."""
    counts: Counter[str] = Counter()
    for i, m in enumerate(messages):
        if i >= limit:
            break
        if not m.text:
            continue
        for w in re.findall(r"[a-z]+", fold(m.text[:500])):
            for lang, words in _LANG_WORDS.items():
                if w in words:
                    counts[lang] += 1
    if not counts:
        return "en"
    return max(("pt", "es", "en"), key=lambda lang: counts[lang])


def display_word(family: str, lang: str) -> str:
    return FAMILIES[family][1].get(lang, FAMILIES[family][1]["en"])


# ─── Shared result helpers ────────────────────────────────────


def numbered_title(n: Numbering, source: str) -> str:
    """Name left in a numbered caption/file name once the numbering is removed.

    A meaningful prefix survives ("Desert Crossing - Episode 03 - Part 2" -> "Desert Crossing -
    Part 2"); with nothing left the cleaned source is returned ("Episode 03").
    """
    prefix = n.prefix if is_meaningful_title(n.prefix) else None
    return compose_title(prefix, n.title or None) or tidy(source)


def media_caption(msg: Message) -> tuple[str | None, int | None]:
    """(own caption, seq_hint) of a media message from its caption text.

    A stated file number ("Episode 03 - Maps", "05. Intro") gives the seq_hint and the
    remaining name; otherwise the first caption line is used as is.
    """
    line = first_line(msg.text)
    if not line:
        return None, None
    n = parse_numbering(line)
    if n is not None and n.lesson is not None:
        return numbered_title(n, line) or None, n.lesson
    return extract_caption(msg.text), None


def original_stem(msg: Message) -> str:
    """Cleaned original file name without extension ("" when there is none)."""
    name = msg.media.file_name if msg.media is not None else None
    return tidy(file_stem(name)) if name else ""


def final_caption(msg: Message, own: str | None, lesson: str | None = None) -> str | None:
    """File caption that never drops a name.

    `lesson` is the section or file name known to the strategy (None when it already is the
    leaf folder name); `own` is the file's own caption. Meaningful names are combined with
    `compose_title`; a generic one ("Episode 03") never replaces a meaningful one; with nothing
    meaningful the original file name stem is used.
    """
    lesson_ok, own_ok = is_meaningful_title(lesson), is_meaningful_title(own)
    if lesson_ok or own_ok:
        return compose_title(lesson if lesson_ok else None, own if own_ok else None)
    stem = original_stem(msg)
    if stem and is_meaningful_title(stem):
        return stem
    return compose_title(lesson, own) or stem or None


def group_lesson_runs(numbers: Sequence[int | None]) -> list[int | None]:
    """Split a sequence of file numbers into runs where numbering restarts.

    [1, 2, 3, 1, 2] -> [0, 0, 0, 1, 1]. Out-of-order noise (1, 2, 4, 3, 5) is not a restart:
    a restart must go back to (about) the first number of the current run. Items without a
    number join the current run; items before the first number get None.
    """
    groups: list[int | None] = []
    group = -1
    prev: int | None = None
    run_min: int | None = None
    for n in numbers:
        if n is not None:
            if group < 0:
                group = 0
            elif prev is not None and run_min is not None and n < prev and n <= run_min + 1:
                group += 1
                run_min = None
            prev = n
            run_min = n if run_min is None else min(run_min, n)
        groups.append(group if group >= 0 else None)
    return groups


def dedupe_seq_hints(contexts: Mapping[int, Context], by_id: Mapping[int, Message]) -> None:
    """Drop seq_hints of the videos of a folder when two of them share a number."""
    per_folder: dict[tuple[str, ...], list[Context]] = {}
    for mid, ctx in contexts.items():
        msg = by_id.get(mid)
        if ctx.seq_hint is None or msg is None or msg.media is None or msg.media.kind not in VIDEO_KINDS:
            continue
        per_folder.setdefault(ctx.folders, []).append(ctx)
    for ctxs in per_folder.values():
        hints = [c.seq_hint for c in ctxs]
        if len(set(hints)) < len(hints):
            for c in ctxs:
                c.seq_hint = None


@dataclass(slots=True)
class _TreeNode:
    node: TocNode
    children: dict[str, _TreeNode] = field(default_factory=dict)


def toc_from_contexts(
    title: str,
    messages: Sequence[Message],
    contexts: Mapping[int, Context],
    anchors: Mapping[tuple[str, ...], int] | None = None,
) -> TocNode:
    """Build a TocNode tree from the folders of `contexts` (message order)."""
    root = _TreeNode(TocNode(title=title))
    anchors = anchors or {}
    for m in messages:
        ctx = contexts.get(m.id)
        if ctx is None or not ctx.folders:
            continue
        cur = root
        for depth, name in enumerate(ctx.folders):
            nxt = cur.children.get(name)
            if nxt is None:
                path = ctx.folders[: depth + 1]
                nxt = _TreeNode(TocNode(title=name, msg_id=anchors.get(path)))
                cur.children[name] = nxt
                cur.node.children.append(nxt.node)
            cur = nxt
        cur.node.media_ids.append(m.id)
    return root.node


# ─── Section / part folder naming (caption_numbering, file_names) ──

_PLURAL_LESSONS = {"pt": "Aulas", "es": "Clases", "en": "Lessons"}


@dataclass(slots=True)
class HeadingTitles:
    """Titles announced by parent heading messages ("SEASON 02 – Islands")."""

    exact: dict[tuple[str, int], str] = field(default_factory=dict)  # (family, number) -> title
    by_number: dict[int, str] = field(default_factory=dict)
    ids: dict[tuple[str, int], int] = field(default_factory=dict)  # (family, number) -> message id

    def get(self, key: tuple[str, int]) -> str:
        return self.exact.get(key) or self.by_number.get(key[1], "")


def heading_titles(messages: Iterable[Message]) -> HeadingTitles:
    out = HeadingTitles()
    for m in messages:
        if m.media is not None or not m.text:
            continue
        h = parse_heading_line(first_line(m.text))
        if h is None or h.cls != "P" or h.family is None or h.number is None or not h.title:
            continue
        key = (h.family, h.number)
        out.exact.setdefault(key, h.title)
        out.by_number.setdefault(h.number, h.title)
        out.ids.setdefault(key, m.id)
    return out


def module_names(
    keys: Iterable[tuple[tuple[str, int], str | None]],
    lang: str,
    titles: Mapping[tuple[str, int], str] | None = None,
) -> dict[tuple[str, int], str]:
    """Consistent folder names for numbered sections (`module_key`): "Season 02 - Islands".

    `keys` yields (module_key, keyword language or None). The display word of a family is
    the most common one among its occurrences so one section never splits into two folders.
    """
    words: dict[str, Counter[str]] = {}
    seen: list[tuple[str, int]] = []
    for key, klang in keys:
        words.setdefault(key[0], Counter())[display_word(key[0], klang or lang)] += 1
        if key not in seen:
            seen.append(key)
    if not seen:
        return {}
    width = max(2, len(str(max(k[1] for k in seen))))
    names: dict[tuple[str, int], str] = {}
    for key in seen:
        word = words[key[0]].most_common(1)[0][0]
        title = (titles or {}).get(key, "")
        names[key] = f"{word} {key[1]:0{width}d}" + (f" - {title}" if title else "")
    return names


def lesson_run_names(
    messages: Sequence[Message],
    media: Sequence[Message],
    groups: Sequence[int | None],
    lang: str,
    channel_title: str,
) -> dict[int, str]:
    """Folder name per run of numbered files: the heading posted before the run, else "Part 01".

    A single run becomes one folder named after the channel (file numbers alone are not
    a structure worth one folder per file).
    """
    present = sorted({g for g in groups if g is not None})
    if not present:
        return {}
    if len(present) == 1:
        return {present[0]: tidy(channel_title) or _PLURAL_LESSONS.get(lang, "Lessons")}
    pos = {m.id: i for i, m in enumerate(messages)}
    first: dict[int, int] = {}
    last: dict[int, int] = {}
    for m, g in zip(media, groups, strict=True):
        if g is None:
            continue
        first.setdefault(g, pos[m.id])
        last[g] = pos[m.id]
    part = display_word("part", lang)
    names: dict[int, str] = {}
    used: set[str] = set()
    for g in present:
        lo = last.get(g - 1, -1) + 1
        name = ""
        for i in range(first[g] - 1, lo - 1, -1):
            msg = messages[i]
            if msg.media is None and msg.text:
                h = parse_heading_line(first_line(msg.text))
                if h is not None and h.cls in ("P", "T") and not h.spaced_lower:
                    name = h.name  # parent-level heading; child headings do not name a part
                    break
        if not name or name in used:
            name = f"{part} {g + 1:02d}"
        used.add(name)
        names[g] = name
    return names
