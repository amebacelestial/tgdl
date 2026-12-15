"""A small checker of the HTML archive's pages, built on `html.parser`.

`parse(text)` gives a tree of `Node`s and the problems of the markup itself: an end tag that
does not close the element open at that point, an element left open, an end tag for a void
element, an attribute given twice. `check_archive(...)` adds what must hold across the pages:
unique ids, every internal link and every file link pointing at something that exists, no
link leaving the channel folder, only allowed URL schemes, no event handler or style
attribute, no element the archive does not write, scripts only where expected.
"""

from __future__ import annotations

import posixpath
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)
ALLOWED_TAGS = frozenset(
    {
        "html", "head", "meta", "title", "style", "body", "a", "header", "nav", "ul", "ol", "li", "main",
        "footer", "div", "p", "span", "bdi", "h1", "h2", "h3", "time", "article", "figure", "figcaption",
        "img", "video", "audio", "b", "i", "u", "s", "code", "pre", "blockquote", "section", "dl", "dt",
        "dd", "label", "input", "noscript", "script",
    }
)  # fmt: skip
SCHEMES = frozenset({"http", "https", "tg", "mailto"})
PAGES = ".tgdl/html"
ENTRY = "CHANNEL.html"


@dataclass
class Node:
    tag: str
    attrs: dict[str, str | None] = field(default_factory=dict)
    children: list[Node | str] = field(default_factory=list)
    parent: Node | None = None

    def text(self, *, skip: frozenset[str] = frozenset()) -> str:
        """The text of the subtree, leaving out elements with a class in `skip`."""
        return "".join(
            c if isinstance(c, str) else ("" if skip & set(c.classes()) else c.text(skip=skip))
            for c in self.children
        )

    def walk(self) -> Iterator[Node]:
        yield self
        for c in self.children:
            if isinstance(c, Node):
                yield from c.walk()

    def find_all(self, tag: str | None = None, **attrs: str) -> list[Node]:
        out = []
        for n in self.walk():
            if tag is not None and n.tag != tag:
                continue
            if all(
                (name == "cls" and value in (n.attrs.get("class") or "").split())
                or (name != "cls" and n.attrs.get(name) == value)
                for name, value in attrs.items()
            ):
                out.append(n)
        return out

    def find(self, tag: str | None = None, **attrs: str) -> Node:
        found = self.find_all(tag, **attrs)
        assert found, f"no <{tag} {attrs}>"
        return found[0]

    def by_id(self, value: str) -> Node:
        return self.find(id=value)

    def classes(self) -> list[str]:
        return (self.attrs.get("class") or "").split()


class _Parser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Node("#document")
        self.stack: list[Node] = [self.root]
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        names = [name for name, _ in attrs]
        if len(names) != len(set(names)):
            self.errors.append(f"<{tag}> repeats an attribute: {names}")
        node = Node(tag, dict(attrs), parent=self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.errors.append(f"self-closing <{tag}/>")
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID:
            self.errors.append(f"end tag of the void element <{tag}>")
            return
        if len(self.stack) == 1 or self.stack[-1].tag != tag:
            self.errors.append(f"</{tag}> closes <{self.stack[-1].tag}>")
            return
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        self.stack[-1].children.append(data)

    def handle_comment(self, data: str) -> None:
        self.errors.append(f"comment {data!r}")

    def handle_decl(self, decl: str) -> None:
        if decl.lower() != "doctype html":
            self.errors.append(f"declaration {decl!r}")


def parse(text: str) -> tuple[Node, list[str]]:
    parser = _Parser()
    parser.feed(text)
    parser.close()
    errors = list(parser.errors)
    if len(parser.stack) > 1:
        errors.append("left open: " + " > ".join(n.tag for n in parser.stack[1:]))
    return parser.root, errors


def parse_ok(text: str) -> Node:
    root, errors = parse(text)
    assert not errors, errors
    return root


@dataclass
class Checked:
    pages: dict[str, Node]  # path inside the channel folder -> document
    file_links: list[str]  # paths inside the channel folder of the downloaded files linked
    external: list[str]  # absolute URLs


def check_archive(
    entry: str,
    pages: dict[str, str],
    *,
    file_exists: Callable[[str], bool] = lambda _path: True,
    script: str | None = None,
) -> Checked:
    """Check the archive (the entry page and the pages by name). `file_exists` says whether a
    downloaded file (path inside the channel folder) exists; `script` is the search script."""
    docs: dict[str, Node] = {}
    problems: list[str] = []
    for path, text in [(ENTRY, entry), *((f"{PAGES}/{name}", t) for name, t in pages.items())]:
        root, errors = parse(text)
        problems += [f"{path}: {e}" for e in errors]
        docs[path] = root
    ids: dict[str, set[str]] = {}
    for path, root in docs.items():
        counted = Counter(n.attrs["id"] for n in root.walk() if n.attrs.get("id") is not None)
        problems += [f"{path}: id {i!r} used {k} times" for i, k in counted.items() if k > 1]
        ids[path] = {str(i) for i in counted}
    file_links: list[str] = []
    external: list[str] = []
    for path, root in docs.items():
        here = posixpath.dirname(path)
        scripts = root.find_all("script")
        if path.endswith("/search.html"):
            kinds = sorted(n.attrs.get("type") or "" for n in scripts)
            if kinds != ["", "application/json"]:
                problems.append(f"{path}: scripts {kinds}")
            for n in scripts:
                if not n.attrs.get("type") and script is not None and n.text() != script:
                    problems.append(f"{path}: an inline script that is not the search script")
        elif scripts:
            problems.append(f"{path}: has a script")
        for node in root.walk():
            if node.tag == "#document":
                continue
            if node.tag not in ALLOWED_TAGS:
                problems.append(f"{path}: element <{node.tag}>")
            for name in node.attrs:
                if name.startswith("on") or name in ("style", "srcdoc", "srcset", "formaction", "action"):
                    problems.append(f"{path}: attribute {name} on <{node.tag}>")
            for name in ("href", "src"):
                value = node.attrs.get(name)
                if value is None:
                    continue
                parts = urlsplit(value)
                if parts.scheme:
                    if parts.scheme.lower() not in SCHEMES:
                        problems.append(f"{path}: {name}={value!r}")
                    external.append(value)
                    continue
                if value.startswith("//") or "\\" in value:
                    problems.append(f"{path}: {name}={value!r}")
                    continue
                target_path = unquote(parts.path)
                target = path if not target_path else posixpath.normpath(posixpath.join(here, target_path))
                if target.startswith("../") or target == ".." or posixpath.isabs(target):
                    problems.append(f"{path}: {name}={value!r} leaves the channel folder")
                    continue
                if target in docs:
                    if parts.fragment and parts.fragment not in ids[target]:
                        problems.append(f"{path}: {value!r} names a missing id")
                elif target.startswith(PAGES + "/") or target == ENTRY:
                    problems.append(f"{path}: {value!r} names a missing page")
                else:
                    file_links.append(target)
                    if not file_exists(target):
                        problems.append(f"{path}: {value!r} names a missing file")
    assert not problems, "\n".join(problems[:40])
    return Checked(docs, file_links, external)
