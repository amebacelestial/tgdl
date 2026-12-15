"""The escaping contexts of the HTML archive, in one place.

Everything a page shows comes from strangers (channel titles, posts, file and folder names,
link targets), so a value can reach a page in exactly these ways, and no other:

- **Text content** — `esc(value)`, or a child of `tag(...)`: every child that is not `Markup`
  is escaped (`&`, `<`, `>`, `"`, `'`), after `clean` replaced the characters that have no
  place in an HTML document (C0/C1 controls but tab and line feed, lone surrogates,
  non-characters). `Markup` is only made here, by `tag`/`void`/`esc`/`join`, or from constant
  strings of the page builders.
- **Attribute values** — keyword arguments of `tag`/`void`: always double-quoted and escaped.
  Names are checked (no `on…` handlers, no `style`); a `Markup` value is refused.
- **URLs** (`href`, `src`) — `tag`/`void` accept only a `SafeUrl` there, and a `SafeUrl` is
  only made by: `external_url` (scheme allow-list `http`, `https`, `tg`, `mailto`, read the
  way a browser reads it), `file_url` (path components inside the channel folder, each
  percent-encoded), `page_url` / `anchor_url` (the archive's own page names and ids, which
  never contain channel text) and the fixed Telegram / Google Drive builders, which accept
  only the characters of a username or a file id.
- **JSON data** — `json_block`: the search data, a `<script type="application/json">` block
  that is never executed; `<`, `>`, `&`, U+2028 and U+2029 are written as `\\uXXXX`, so no
  text can end the element.

No channel text is ever written into CSS, a script, an element or attribute name, an id, a
class or a page name.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import re
from collections.abc import Iterable, Sequence
from typing import Any
from urllib.parse import quote, urlsplit

# ─── Typed strings ────────────────────────────────────────────


class Markup(str):
    """A piece of HTML that is already escaped (never channel text as such)."""

    __slots__ = ()


class SafeUrl(str):
    """A URL that may be written into `href`/`src` (still attribute-escaped there)."""

    __slots__ = ()


AttrValue = str | int | bool | None

# ─── Text ─────────────────────────────────────────────────────

#: Characters an HTML document should not contain: C0 controls but tab and line feed (carriage
#: returns are turned into line feeds first), DEL, C1 controls, lone surrogates (they cannot
#: even be encoded) and the non-characters U+FFFE/U+FFFF.
_BAD_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]")
#: Characters that change the direction or the lines of what follows them. In a file or folder
#: name they could make `photo\u202egpj.exe` read as `photoexe.jpg`: names show them as U+FFFD.
_NAME_HIDDEN = re.compile("[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069\u2028\u2029]")
REPLACEMENT = "\ufffd"


def clean(value: str) -> str:
    """`value` with line ends as `\\n` and the characters of `_BAD_CHARS` replaced by U+FFFD."""
    if "\r" in value:
        value = value.replace("\r\n", "\n").replace("\r", "\n")
    return _BAD_CHARS.sub(REPLACEMENT, value)


def name_text(value: str) -> str:
    """A file or folder name as the pages show it: `clean`, and no direction or line marks."""
    return _NAME_HIDDEN.sub(REPLACEMENT, clean(value))


#: What `_escape` has to change: the characters `html.escape` replaces and those of `clean`.
_TO_ESCAPE = re.compile("[&<>\"'\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]")


def _escape(value: str) -> str:
    """`html.escape(clean(value), quote=True)`, without the work when nothing has to change."""
    if _TO_ESCAPE.search(value) is None:
        return value
    return html.escape(clean(value), quote=True)


def esc(value: str) -> Markup:
    """Text content: `value` escaped (a `Markup` is returned as it is)."""
    if isinstance(value, Markup):
        return value
    return Markup(_escape(value))


def join(parts: Iterable[str], sep: str = "") -> Markup:
    """Concatenate, escaping every part (and the separator) that is not `Markup`."""
    return Markup(esc(sep).join(esc(p) for p in parts))


# ─── Elements ─────────────────────────────────────────────────

_ATTR_NAME_RE = re.compile(r"[a-z][a-z0-9-]*")
_URL_ATTRS = frozenset({"href", "src"})
#: Attributes the archive never writes; refused so that no later change slips one in.
_FORBIDDEN_ATTRS = frozenset(
    {"style", "srcdoc", "srcset", "formaction", "action", "poster", "background", "ping", "xmlns"}
)
_TAG_NAME_RE = re.compile(r"[a-z][a-z0-9]*")


_NAMES: dict[str, str] = {}  # keyword -> checked attribute name


def _attr_name(key: str) -> str:
    name = _NAMES.get(key)
    if name is None:
        name = "class" if key == "cls" else key.rstrip("_").replace("_", "-")
        if not _ATTR_NAME_RE.fullmatch(name) or name.startswith("on") or name in _FORBIDDEN_ATTRS:
            raise ValueError(f"attribute {name!r} is not written by the archive")
        _NAMES[key] = name
    return name


def _attrs(attrs: dict[str, AttrValue]) -> str:
    out: list[str] = []
    for key, value in attrs.items():
        if value is None or value is False:
            continue
        name = _attr_name(key)
        if value is True:
            out.append(f" {name}")
            continue
        if isinstance(value, Markup):
            raise TypeError(f"attribute {name!r}: markup is not an attribute value")
        if name in _URL_ATTRS and not isinstance(value, SafeUrl):
            raise TypeError(f"attribute {name!r} takes a SafeUrl")
        out.append(f' {name}="{_escape(str(value))}"')
    return "".join(out)


_ELEMENTS: set[str] = set()  # element names already checked


def _element(name: str) -> str:
    if name not in _ELEMENTS:
        if not _TAG_NAME_RE.fullmatch(name):
            raise ValueError(f"element {name!r}")
        _ELEMENTS.add(name)
    return name


def tag(element: str, /, *children: str, **attrs: AttrValue) -> Markup:
    """``<element attrs>children</element>``; children that are not `Markup` are escaped.

    Keyword names: ``cls`` is ``class``, a trailing ``_`` is dropped and ``_`` becomes ``-``
    (``aria_label`` → ``aria-label``). ``True`` writes a bare attribute; ``None`` and
    ``False`` write nothing.
    """
    _element(element)
    return Markup(f"<{element}{_attrs(attrs)}>{''.join(esc(c) for c in children)}</{element}>")


def void(element: str, /, **attrs: AttrValue) -> Markup:
    """A void element (``<img …>``, ``<meta …>``), or the start tag of an element whose end
    tag the caller writes (`text.render_text` opens and closes elements around text)."""
    return Markup(f"<{_element(element)}{_attrs(attrs)}>")


def end_tag(name: str) -> Markup:
    return Markup(f"</{_element(name)}>")


# ─── URLs ─────────────────────────────────────────────────────

#: Schemes written as links; anything else (`javascript:`, `data:`, `file:`, `vbscript:`…) is
#: shown as text.
ALLOWED_SCHEMES = frozenset({"http", "https", "tg", "mailto"})
_SCHEME_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*):")
#: Browsers drop tabs and line breaks anywhere in a URL and C0 controls and spaces around it,
#: so `java\tscript:` is `javascript:` for them: the check reads the URL the same way.
_DROPPED_ANYWHERE = re.compile(r"[\t\n\r]")
_STRIPPED_AROUND = "".join(chr(c) for c in range(0x21))
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
#: Characters kept as they are in an external URL; everything else (space, quotes, `<>`,
#: backslash, non-ASCII…) is percent-encoded. `%` stays so existing escapes are not doubled.
_URL_KEEP = "!#$%&'()*+,/:;=?@[]~"
MAX_URL_LENGTH = 4096


def url_scheme(raw: str) -> str | None:
    """The scheme a browser would see in `raw` (lower case), or None for a relative URL."""
    s = _DROPPED_ANYWHERE.sub("", raw).strip(_STRIPPED_AROUND)
    m = _SCHEME_RE.match(s)
    return m.group(1).lower() if m else None


def external_url(raw: str) -> SafeUrl | None:
    """`raw` as a link target when its scheme is allowed and it is well formed, else None.

    `http`/`https` need `//` and a host. The result is percent-encoded ASCII.
    """
    s = _DROPPED_ANYWHERE.sub("", raw).strip(_STRIPPED_AROUND)
    if not s or len(s) > MAX_URL_LENGTH or _CONTROL.search(s):
        return None
    m = _SCHEME_RE.match(s)
    if not m:
        return None
    scheme = m.group(1).lower()
    if scheme not in ALLOWED_SCHEMES:
        return None
    rest = s[m.end() :]
    if scheme in ("http", "https"):
        if not rest.startswith("//"):
            return None
        try:
            host = urlsplit(f"{scheme}:{rest}").hostname
        except ValueError:
            return None
        if not host:
            return None
    elif not rest:
        return None
    return SafeUrl(quote(f"{scheme}:{rest}", safe=_URL_KEEP))


_PAGE_RE = re.compile(r"[a-z0-9][a-z0-9._-]*\.html", re.IGNORECASE)
_ID_RE = re.compile(r"[a-z][a-z0-9_-]*")


def is_page_name(name: str) -> bool:
    """True for a name the archive gives its pages (ASCII, no folder, ends in ``.html``)."""
    return _PAGE_RE.fullmatch(name) is not None and ".." not in name


def element_id(value: str) -> str:
    """Check an id the archive builds (never from channel text)."""
    if not _ID_RE.fullmatch(value):
        raise ValueError(f"id {value!r}")
    return value


def page_url(page: str, anchor: str | None = None, *, base: str = "") -> SafeUrl:
    """A link to one of the archive's pages (``base`` is the way to its folder)."""
    if not is_page_name(page) or base not in ("", PAGES_FROM_ROOT, ROOT_FROM_PAGES):
        raise ValueError(f"page {page!r}")
    return SafeUrl(base + page + (f"#{element_id(anchor)}" if anchor else ""))


def anchor_url(anchor: str) -> SafeUrl:
    return SafeUrl("#" + element_id(anchor))


#: The way from the channel folder to the pages, and back (pages are two levels down).
PAGES_FROM_ROOT = ".tgdl/html/"
ROOT_FROM_PAGES = "../../"


def safe_part(part: str) -> bool:
    """True for a path component that may be part of a link inside the channel folder."""
    return (
        bool(part)
        and part not in (".", "..")
        and not any(c in part for c in "/\\")
        and not _CONTROL.search(part)
    )


def file_url(parts: Sequence[str], *, base: str) -> SafeUrl | None:
    """Relative URL of a file whose path inside the channel folder is `parts`.

    Every component is percent-encoded (``#``, ``?``, ``%``, ``:``, spaces, non-ASCII), so a
    name can neither end the path nor start a scheme; a component that could leave the folder
    (``..``, a separator) gives None. `base` is ``"./"`` from the channel folder and
    `ROOT_FROM_PAGES` from the pages.
    """
    if base not in ("./", ROOT_FROM_PAGES) or not parts or not all(safe_part(p) for p in parts):
        return None
    return SafeUrl(base + "/".join(quote(p, safe="") for p in parts))


_DRIVE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,256}")
_USERNAME_RE = re.compile(r"[A-Za-z0-9_]{1,64}")


def drive_file_url(file_id: str) -> SafeUrl | None:
    """Google Drive's page of a file, from the file id the manifest recorded."""
    if not _DRIVE_ID_RE.fullmatch(file_id):
        return None
    return SafeUrl(f"https://drive.google.com/file/d/{file_id}/view")


def drive_folder_url(folder_id: str) -> SafeUrl | None:
    if not _DRIVE_ID_RE.fullmatch(folder_id):
        return None
    return SafeUrl(f"https://drive.google.com/drive/folders/{folder_id}")


def telegram_url(username: str, post: int | None = None) -> SafeUrl | None:
    """``https://t.me/<username>[/<post>]`` for a public username."""
    if not _USERNAME_RE.fullmatch(username):
        return None
    return SafeUrl(f"https://t.me/{username}" + (f"/{post}" if post else ""))


# ─── Data and policies ────────────────────────────────────────


def json_block(value: Any, *, ascii: bool = False) -> Markup:
    """JSON for a ``<script type="application/json">`` element: data, never code.

    Strings must already be `clean` (a lone surrogate cannot be encoded). With `ascii`, every
    other character is written as an escape: a table of rare characters then does not make
    the whole page a string of wide characters in memory.
    """
    text = json.dumps(value, ensure_ascii=ascii, separators=(",", ":"))
    for ch, escaped in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026")):
        text = text.replace(ch, escaped)
    text = text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    return Markup(text)


def sha256_source(text: str) -> str:
    """CSP hash source of an inline element's exact text."""
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return f"'sha256-{base64.b64encode(digest).decode('ascii')}'"


def content_security_policy(*, style: str, script: str | None = None, media: bool = False) -> str:
    """The policy of a page: nothing from anywhere, but the page's own inline style (and
    script) by hash and, for pages that show downloaded files, images and media from the
    disk (``file:``) or from where the pages are served (``'self'``)."""
    parts = ["default-src 'none'"]
    if media:
        parts += ["img-src 'self' file:", "media-src 'self' file:"]
    parts.append(f"style-src {sha256_source(style)}")
    if script is not None:
        parts.append(f"script-src {sha256_source(script)}")
    parts += ["base-uri 'none'", "form-action 'none'"]
    return "; ".join(parts)
