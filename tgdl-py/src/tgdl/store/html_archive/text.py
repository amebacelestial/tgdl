"""A message's text with its formatting (`TextEntity`) as HTML.

Offsets and lengths are UTF-16 code units, as TDLib gives them. An entity is clamped to the
text and widened to whole characters (an offset inside a surrogate pair takes the whole
character). Entities may nest or, in data that does not follow Telegram's rules, overlap:
the text is cut at every entity boundary and, for each piece, the elements of the entities
covering it are opened in a fixed order (earlier start first, then longer first); an element
that has to end while one opened after it continues is closed and opened again. The result is
always well formed. A link is never opened inside another link.

Entity kinds and what they become (anything else is plain text):

====================  ====================================================================
``bold``              ``<b>``
``italic``            ``<i>``
``underline``         ``<u>``
``strikethrough``     ``<s>``
``spoiler``           ``<span class="spoiler" tabindex="0">`` (revealed on hover/focus)
``code``              ``<code>``
``pre``, ``preCode``  ``<pre>``
``blockQuote``        ``<blockquote>``; ``expandableBlockQuote`` too, shown whole
``textUrl``           a link to `url` when allowed (see `markup.external_url`), else the text
                      followed by "(link not kept: …)"; a visible text that looks like
                      another address than the target is followed by the real target
``url``               a link to the text (``https://`` added when it has no scheme)
``emailAddress``      a ``mailto:`` link
``mention``           a link to ``https://t.me/<username>``
``hashtag``           a link to the archive's page of that hashtag
====================  ====================================================================

A link to a post of this channel that is in the archive becomes a link to that post's page.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from tgdl.models import TextEntity
from tgdl.store.html_archive.markup import (
    Markup,
    SafeUrl,
    clean,
    end_tag,
    esc,
    external_url,
    tag,
    telegram_url,
    void,
)

#: Entities beyond this many are ignored (Telegram allows 100 per message).
MAX_ENTITIES = 500
#: Characters of a link target shown after a link whose text names another address.
TARGET_SHOWN = 120

_FORMAT: dict[str, tuple[str, dict[str, str | bool]]] = {
    "bold": ("b", {}),
    "italic": ("i", {}),
    "underline": ("u", {}),
    "strikethrough": ("s", {}),
    "spoiler": ("span", {"cls": "spoiler", "tabindex": "0"}),
    "code": ("code", {}),
    "pre": ("pre", {}),
    "preCode": ("pre", {}),
    "blockQuote": ("blockquote", {}),
    "expandableBlockQuote": ("blockquote", {"cls": "expandable"}),
}
#: Elements that are blocks: they end their line by themselves, so the line break that follows
#: one in the text is written inside it, at its end, where it adds no line (after it, with
#: ``white-space: pre-wrap``, it would start an empty one). The text stays the same.
_BLOCKS = frozenset({"blockquote", "pre"})
_ASTRAL = re.compile("[\U00010000-\U0010ffff]")
_ADDRESS_RE = re.compile(
    r"(?:[a-z][a-z0-9+.\-]*://)?(?:www\.)?[\w\-]+(?:\.[\w\-]+)+(?::\d+)?(?:[/?#]\S*)?", re.I
)


@dataclass(frozen=True, slots=True)
class Links:
    """What the text needs from the archive: the page of a hashtag (from its text, ``#Tag``)
    and the local page of a post of this channel (from a URL). Both return None when there is
    none."""

    hashtag: Callable[[str], SafeUrl | None]
    post: Callable[[str], SafeUrl | None]


NO_LINKS = Links(hashtag=lambda _text: None, post=lambda _url: None)


@dataclass(slots=True)
class _Span:
    start: int  # index in the str
    end: int
    order: int  # position in the message's list
    open: Markup
    close: Markup
    link: bool = False
    note: Markup | None = None  # written after the element ends
    block: bool = False  # a block element (`_BLOCKS`)


def looks_like_address(text: str) -> bool:
    """True when `text` reads as a web address (``example.com/x``, ``https://…``)."""
    s = text.strip()
    return bool(s) and not any(c.isspace() for c in s) and _ADDRESS_RE.fullmatch(s) is not None


#: Punctuation around an address in a sentence ("see example.com.", "(example.com)").
_AROUND_ADDRESS = ".,;:!?'\"()[]{}<>«»“”‘’"


def _address(url: str) -> tuple[str, int | None, str, str] | None:
    """Where `url` leads, for comparing two addresses: host (lower case, no ``www.``), port,
    path (decoded, no final ``/``) and query (decoded); the scheme and the fragment aside.
    None when it cannot be read."""
    s = url.strip()
    if "://" not in s:
        s = "http://" + s
    try:
        parts = urlsplit(s)
        host, port = (parts.hostname or "").removeprefix("www."), parts.port
    except ValueError:
        return None
    return host, port, unquote(parts.path).rstrip("/"), unquote(parts.query)


def shows_another_address(visible: str, target: str) -> bool:
    """True when the text of a link, `visible`, reads as a web address that is not `target`
    (another site, or another page of the same site): the page must then show the target."""
    shown = visible.strip().strip(_AROUND_ADDRESS)
    if not looks_like_address(shown):
        return False
    address = _address(shown)
    return address is None or address != _address(target)


def _shown_target(url: str) -> str:
    return url if len(url) <= TARGET_SHOWN else url[: TARGET_SHOWN - 1] + "…"


def _link_open(target: SafeUrl, *, external: bool) -> Markup:
    if external:
        return void("a", href=target, cls="ext", rel="noopener noreferrer", title=str(target))
    return void("a", href=target)


def _span(entity: TextEntity, visible: str, start: int, end: int, order: int, links: Links) -> _Span | None:
    """The element of one entity, or None for plain text."""
    kind = entity.type
    if kind in _FORMAT:
        name, attrs = _FORMAT[kind]
        return _Span(start, end, order, void(name, **attrs), end_tag(name), block=name in _BLOCKS)
    target: SafeUrl | None = None
    external = True
    note: Markup | None = None
    if kind == "textUrl":
        raw = entity.url or ""
        target = links.post(raw)
        if target is not None:
            external = False
        else:
            target = external_url(raw)
        if target is None:
            if not raw.strip():
                return None
            note = tag(
                "span", " (link not kept: ", tag("code", _shown_target(clean(raw))), ")", cls="blocked"
            )
            return _Span(start, end, order, Markup(""), Markup(""), note=note)
        if shows_another_address(visible, str(target)):
            note = tag("span", f" ({_shown_target(str(target))})", cls="real-target")
    elif kind == "url":
        raw = visible.strip()
        target = links.post(raw)
        if target is not None:
            external = False
        else:
            has_scheme = re.match(r"[a-z][a-z0-9+.\-]*:", raw, re.I) is not None
            target = external_url(raw if has_scheme else "https://" + raw)
    elif kind == "emailAddress":
        address = visible.strip()
        target = external_url("mailto:" + address) if "@" in address else None
    elif kind == "mention":
        target = telegram_url(visible.strip()[1:]) if visible.startswith("@") else None
    elif kind == "hashtag":
        target = links.hashtag(visible)
        external = False
    if target is None:
        return None
    return _Span(start, end, order, _link_open(target, external=external), end_tag("a"), link=True, note=note)


def _unit_index(text: str) -> list[int] | None:
    """For a text with characters outside the BMP: UTF-16 offset -> index of the character
    that starts there (offsets inside a pair map to their character); None when every
    character is one unit."""
    if text.isascii() or _ASTRAL.search(text) is None:
        return None
    index: list[int] = []
    for i, c in enumerate(text):
        index.append(i)
        if ord(c) >= 0x10000:
            index.append(i)
    index.append(len(text))
    return index


def _spans(text: str, entities: Sequence[TextEntity], links: Links) -> list[_Span]:
    index = _unit_index(text)
    units = len(index) - 1 if index is not None else len(text)
    spans: list[_Span] = []
    for order, e in enumerate(entities[:MAX_ENTITIES]):
        lo = max(0, min(units, e.offset))
        hi = max(0, min(units, e.offset + e.length))
        if hi <= lo:
            continue
        if index is not None:
            start = index[lo]  # a start inside a surrogate pair takes the whole character
            end = index[hi]
            if 0 < hi < units and index[hi - 1] == index[hi]:
                end += 1  # so does an end inside a pair
        else:
            start, end = lo, hi
        if end <= start:
            continue
        span = _span(e, text[start:end], start, end, order, links)
        if span is not None:
            spans.append(span)
    return spans


def render_text(text: str, entities: Sequence[TextEntity] = (), links: Links = NO_LINKS) -> Markup:
    """`text` as HTML with its entities (line breaks stay characters: the pages show the text
    with ``white-space: pre-wrap``)."""
    if not text:
        return Markup("")
    spans = _spans(text, entities, links)
    if not spans:
        return esc(text)
    cuts = sorted({0, len(text), *(s.start for s in spans), *(s.end for s in spans)})
    starting: dict[int, list[_Span]] = {}
    ending: dict[int, list[_Span]] = {}
    for s in spans:
        starting.setdefault(s.start, []).append(s)
        ending.setdefault(s.end, []).append(s)
    block_ends = {s.end for s in spans if s.block}
    out: list[str] = []
    stack: list[_Span] = []
    active: list[_Span] = []  # the spans that cover the piece: every cut is a start or an end
    for a, b in itertools.pairwise(cuts):
        if a in ending:
            active = [s for s in active if s.end > a]
        active.extend(starting.get(a, ()))
        covering = sorted(active, key=lambda s: (s.start, -s.end, s.order))
        wanted: list[_Span] = []
        in_link = False
        for s in covering:
            if s.link:
                if in_link:
                    continue  # no link inside a link: the inner one stays text
                in_link = True
            wanted.append(s)
        keep = 0
        while keep < len(stack) and keep < len(wanted) and stack[keep] is wanted[keep]:
            keep += 1
        piece = text[a:b]
        brk = ""
        if a in block_ends and piece.startswith(("\n", "\r\n")):
            brk, piece = "\n", piece[2 if piece.startswith("\r") else 1 :]
        for s in reversed(stack[keep:]):
            if brk and s.block and s.end == a:
                out.append(brk)  # the line break after a block, inside it
                brk = ""
            out.append(s.close)
        del stack[keep:]
        piece = brk + piece  # the block was closed before (a note): the break stays after it
        for s in wanted[keep:]:
            out.append(s.open)
            stack.append(s)
        if piece.endswith("\r") and text.startswith("\n", b):
            piece = piece[:-1]  # a CRLF cut in two: `clean` makes the pair one line break
        out.append(esc(piece))
        notes = [s.note for s in ending.get(b, ()) if s.note is not None]
        if notes:
            # A note is never inside a link: close down to (and including) the first link.
            first_link = next((i for i, s in enumerate(stack) if s.link), None)
            if first_link is not None:
                for s in reversed(stack[first_link:]):
                    out.append(s.close)
                del stack[first_link:]
            out.extend(notes)
    for s in reversed(stack):
        out.append(s.close)
    return Markup("".join(out))
