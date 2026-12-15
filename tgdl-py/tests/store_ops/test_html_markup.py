"""The escaping contexts of the HTML archive (`tgdl.store.html_archive.markup`)."""

from __future__ import annotations

import json
import posixpath
import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest

from tgdl.store.html_archive import markup
from tgdl.store.html_archive.markup import (
    ROOT_FROM_PAGES,
    Markup,
    SafeUrl,
    anchor_url,
    clean,
    content_security_policy,
    drive_file_url,
    drive_folder_url,
    esc,
    external_url,
    file_url,
    join,
    json_block,
    name_text,
    page_url,
    tag,
    telegram_url,
    url_scheme,
    void,
)

from .html_check import parse_ok

BLOCKED = [
    "javascript:alert(1)",
    "JaVaScRiPt:alert(1)",
    " javascript:alert(1)",
    "\x00javascript:alert(1)",
    "\x01\x02 javascript:alert(1)",
    "java\tscript:alert(1)",
    "java\nscript:alert(1)",
    "java\rscript:alert(1)",
    "jav&#x61;script:alert(1)",
    "ｊavascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "DATA:text/html;base64,PHNjcmlwdD5hbGVydCgxKTwvc2NyaXB0Pg==",
    "file:///C:/Windows/win.ini",
    "FILE://server/share",
    "vbscript:msgbox(1)",
    "VbScRiPt:msgbox(1)",
    "blob:https://example.com/x",
    "about:blank",
    "chrome://settings",
    "ms-settings:privacy",
    "intent://x#Intent;end",
    "//evil.example/x",
    "/etc/passwd",
    "../../secret",
    "https:evil.example",
    "https:\\\\evil.example",
    "http://",
    "https:///path-only",
    "mailto:",
    "tg:",
    "",
    "   ",
    "https://exa\x00mple.com",
    "https://example.com/\x7f",
    "https://example.com/\x85",
    "https://example.com/\ud800",
]
ALLOWED = [
    ("https://example.com/a?b=1&c=2#frag", "https://example.com/a?b=1&c=2#frag"),
    ("HTTP://Example.com", "http://Example.com"),
    ("  https://example.com/x  ", "https://example.com/x"),
    ("https://example.com/a b", "https://example.com/a%20b"),
    ('https://example.com/"><script>', "https://example.com/%22%3E%3Cscript%3E"),
    ("https://example.com/caf\u00e9", "https://example.com/caf%C3%A9"),
    ("https://example.com/back\\slash", "https://example.com/back%5Cslash"),
    ("https://example.com/%41", "https://example.com/%41"),
    ("tg://resolve?domain=somechannel&post=5", "tg://resolve?domain=somechannel&post=5"),
    ("mailto:someone@example.com", "mailto:someone@example.com"),
    ("https://user:pass@host.example/", "https://user:pass@host.example/"),
]


# ─── Text and attributes ──────────────────────────────────────


def test_clean_replaces_what_a_page_cannot_hold() -> None:
    assert clean("a\r\nb\rc") == "a\nb\nc"
    assert clean("tab\tline\n") == "tab\tline\n"
    for bad in ("\x00", "\x08", "\x0b", "\x0c", "\x1f", "\x7f", "\x85", "\x9f", "\ud800", "\udfff", "\ufffe"):
        assert clean(f"a{bad}b") == "a\ufffdb", repr(bad)
    assert clean("emoji 🙂 and \u05d0") == "emoji 🙂 and \u05d0"


def test_names_cannot_hide_their_extension() -> None:
    assert name_text("photo\u202egpj.exe") == "photo\ufffdgpj.exe"
    for mark in (
        "\u202a",
        "\u202b",
        "\u202c",
        "\u202d",
        "\u2066",
        "\u2067",
        "\u2068",
        "\u2069",
        "\u200e",
        "\u200f",
    ):
        assert mark not in name_text(f"a{mark}b.pdf")
    assert name_text("line\u2028break.txt") == "line\ufffdbreak.txt"


def test_esc_and_tag_escape_every_child_that_is_not_markup() -> None:
    hostile = "</b><script>alert('x')</script>&amp;\""
    html = tag("b", hostile, tag("i", "ok"))
    root = parse_ok(html)
    assert root.find("b").text() == hostile + "ok"
    assert not root.find_all("script")
    assert esc(Markup("<i>")) == "<i>"  # markup is not escaped twice
    assert esc("<i>") == "&lt;i&gt;"
    assert join(["<b>", Markup("<i>"), "x"], "&") == "&lt;b&gt;&amp;<i>&amp;x"  # text parts escaped


def test_attributes_are_quoted_escaped_and_checked() -> None:
    hostile = 'x" onmouseover="alert(1)\' <b>'
    root = parse_ok(tag("span", "t", title=hostile, data_x="1", cls="a b"))
    span = root.find("span")
    assert span.attrs == {"title": hostile, "data-x": "1", "class": "a b"}
    assert parse_ok(void("input", hidden=True, disabled=False, value=None)).find("input").attrs == {
        "hidden": None
    }
    for name in ("onclick", "style", "srcdoc", "srcset", "formaction"):
        with pytest.raises(ValueError):
            tag("a", "x", **{name: "y"})
    with pytest.raises(ValueError):
        tag("a", "x", **{"bad name": "y"})
    with pytest.raises(TypeError):
        tag("a", "x", href="javascript:alert(1)")  # a plain str is not a SafeUrl
    with pytest.raises(TypeError):
        void("img", src="x.png")
    with pytest.raises(TypeError):
        tag("a", "x", title=Markup("<b>"))
    with pytest.raises(ValueError):
        tag("scr ipt", "x")


# ─── URLs ─────────────────────────────────────────────────────


@pytest.mark.parametrize("raw", BLOCKED)
def test_disallowed_and_malformed_links_are_refused(raw: str) -> None:
    assert external_url(raw) is None


@pytest.mark.parametrize(("raw", "expected"), ALLOWED)
def test_allowed_links_are_kept_and_encoded(raw: str, expected: str) -> None:
    url = external_url(raw)
    assert url == expected
    assert isinstance(url, SafeUrl)
    assert url.isascii() and not re.search(r'[\s"<>\\`^{}|]', url)


def test_url_scheme_reads_like_a_browser() -> None:
    assert url_scheme("java\tscript:x") == "javascript"
    assert url_scheme("\x00 JAVASCRIPT:x") == "javascript"
    assert url_scheme("relative/path") is None
    assert url_scheme("jav&#x61;script:x") is None


@pytest.mark.parametrize(
    "name",
    [
        "a#b.mp4",
        "a?b.pdf",
        "100%.txt",
        "50%20off.txt",
        "with space.jpg",
        "Álbum – Introdução.mp4",
        "日本語.pdf",
        "-leading-dash.pdf",
        "javascript:alert(1)",
        "http:example.com",
        "www.example.com",
        "https:",
        "a'b\"c.txt",
        "emoji 🙂.png",
        "&amp;.txt",
    ],
)
def test_file_links_are_encoded_per_component(name: str) -> None:
    url = file_url(("Folder #1", name), base=ROOT_FROM_PAGES)
    assert url is not None and url.isascii()
    parts = urlsplit(url)
    assert parts.scheme == "" and parts.query == "" and parts.fragment == "" and not parts.netloc
    resolved = posixpath.normpath(posixpath.join(".tgdl/html", unquote(parts.path)))
    assert resolved == f"Folder #1/{name}"
    root_url = file_url((name,), base="./")
    assert root_url is not None and urlsplit(root_url).scheme == ""
    assert unquote(root_url) == f"./{name}"


@pytest.mark.parametrize(
    "parts",
    [
        (),
        ("..", "x"),
        ("a", "..", "..", "x"),
        (".", "x"),
        ("a/b",),
        ("a\\b",),
        ("",),
        ("a\x00b",),
        ("a\ud800",),
    ],
)
def test_file_links_never_leave_the_channel_folder(parts: tuple[str, ...]) -> None:
    assert file_url(parts, base=ROOT_FROM_PAGES) is None


def test_file_links_resolve_to_the_file_on_disk(tmp_path: Path) -> None:
    channel = tmp_path / "chan"
    names = ["a#b c%.txt", "-x y.pdf", "Ação ?.jpg".replace("?", "_"), "www.example.com"]
    for name in names:
        path = channel / "Pasta #2" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
        url = file_url(("Pasta #2", name), base=ROOT_FROM_PAGES)
        assert url is not None
        page_dir = channel / ".tgdl" / "html"
        target = (page_dir / unquote(urlsplit(url).path)).resolve()
        assert target == path.resolve() and target.is_file()


def test_page_links_and_ids_are_checked() -> None:
    assert page_url("2024-03.html", "m1048576") == "2024-03.html#m1048576"
    assert page_url("CHANNEL.html", base=ROOT_FROM_PAGES) == "../../CHANNEL.html"
    for bad in ("../x.html", "x.htm", "a/b.html", "javascript:x.html", "x.html?y"):
        with pytest.raises(ValueError):
            page_url(bad)
    with pytest.raises(ValueError):
        page_url("x.html", "bad id")
    with pytest.raises(ValueError):
        page_url("x.html", base="/etc/")
    assert anchor_url("m1048576") == "#m1048576"
    for bad_id in ("bad id", '"x', "m1>", ""):
        with pytest.raises(ValueError):
            anchor_url(bad_id)


def test_drive_and_telegram_links_take_only_ids() -> None:
    assert drive_file_url("1AbC_d-9") == "https://drive.google.com/file/d/1AbC_d-9/view"
    for bad in ("", "a/b", "a?b", "../x", "a b", "<x>", "a#b"):
        assert drive_file_url(bad) is None
        assert drive_folder_url(bad) is None
    assert drive_folder_url("1AbC_d-9") == "https://drive.google.com/drive/folders/1AbC_d-9"
    assert telegram_url("some_channel", 5) == "https://t.me/some_channel/5"
    assert telegram_url("bad name") is None and telegram_url("x/../y") is None


# ─── Data and policy ──────────────────────────────────────────


def test_json_block_cannot_end_its_element() -> None:
    value = {"t": ["</script><script>alert(1)</script>", "<!--", "\u2028\u2029", "'\"\\", "&lt;"]}
    text = json_block(value)
    assert "<" not in text and ">" not in text and "&" not in text
    assert "\u2028" not in text and "\u2029" not in text
    assert json.loads(text) == value
    page = parse_ok(f'<script type="application/json" id="d">{text}</script>')
    assert json.loads(page.find("script").text()) == value


def test_content_security_policy() -> None:
    style, script = "a{}", "x()"
    reading = content_security_policy(style=style, media=True)
    assert reading == (
        "default-src 'none'; img-src 'self' file:; media-src 'self' file:; "
        f"style-src {markup.sha256_source(style)}; base-uri 'none'; form-action 'none'"
    )
    search = content_security_policy(style=style, script=script)
    assert "img-src" not in search and f"script-src {markup.sha256_source(script)}" in search
    assert markup.sha256_source("") == "'sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU='"
