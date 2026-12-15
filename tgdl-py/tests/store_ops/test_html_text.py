"""A message's text with its entities as HTML (`tgdl.store.html_archive.text`)."""

from __future__ import annotations

import random
import time
from collections.abc import Callable

import pytest

from tgdl.models import TextEntity
from tgdl.store.html_archive.markup import SafeUrl, clean
from tgdl.store.html_archive.text import Links, looks_like_address, render_text

from .html_check import Node, parse_ok


def utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def entity(text: str, part: str, kind: str, url: str | None = None, *, nth: int = 0) -> TextEntity:
    """The entity `kind` over the `nth` occurrence of `part` in `text`, in UTF-16 units."""
    start = -1
    for _ in range(nth + 1):
        start = text.index(part, start + 1)
    return TextEntity(utf16_len(text[:start]), utf16_len(part), kind, url)


def render(text: str, *entities: TextEntity, links: Links | None = None) -> Node:
    html = render_text(text, entities, links or LINKS)
    return parse_ok(f"<div>{html}</div>").find("div")


def tag_page(text: str) -> SafeUrl | None:
    return SafeUrl("tag-x.html") if text.lower().startswith("#known") else None


def post_page(url: str) -> SafeUrl | None:
    return SafeUrl("2024-01.html#m1048576") if url.endswith("/mychannel/1") else None


LINKS = Links(hashtag=tag_page, post=post_page)


@pytest.mark.parametrize(
    ("kind", "element", "classes"),
    [
        ("bold", "b", []),
        ("italic", "i", []),
        ("underline", "u", []),
        ("strikethrough", "s", []),
        ("spoiler", "span", ["spoiler"]),
        ("code", "code", []),
        ("pre", "pre", []),
        ("preCode", "pre", []),
        ("blockQuote", "blockquote", []),
        ("expandableBlockQuote", "blockquote", ["expandable"]),
    ],
)
def test_formatting_entities(kind: str, element: str, classes: list[str]) -> None:
    text = "before <x> & after"
    div = render(text, entity(text, "<x> &", kind))
    node = div.find(element)
    assert node.text() == "<x> &" and node.classes() == classes
    assert div.text() == text
    if kind == "spoiler":
        assert node.attrs["tabindex"] == "0"  # reachable with the keyboard, shown on focus


@pytest.mark.parametrize(
    ("text", "kind", "expected"),
    [
        ("Quote\nafter", "blockQuote", "<blockquote>Quote\n</blockquote>after"),
        ("Quote\r\nafter", "blockQuote", "<blockquote>Quote\n</blockquote>after"),
        ("Quote\n\nafter", "blockQuote", "<blockquote>Quote\n</blockquote>\nafter"),  # a blank line typed
        ("Quote\nafter", "expandableBlockQuote", '<blockquote class="expandable">Quote\n</blockquote>after'),
        ("code\nafter", "pre", "<pre>code\n</pre>after"),
        ("Quote", "blockQuote", "<blockquote>Quote</blockquote>"),
        ("bold\nafter", "bold", "<b>bold</b>\nafter"),  # not a block: the line break stays
    ],
)
def test_no_blank_line_after_a_block(text: str, kind: str, expected: str) -> None:
    """A block ends its line by itself: the line break that follows it in the text would show
    as an empty line under the quote (the text is shown with ``white-space: pre-wrap``). It
    is written at the end of the block instead, where it adds no line: the text is the same."""
    assert render_text(text, [TextEntity(0, len(text.split("\n")[0].rstrip("\r")), kind)]) == expected


def test_the_line_break_after_a_block_inside_a_quote_goes_too() -> None:
    text = "a\nb\nc"
    entities = [TextEntity(0, 5, "blockQuote"), TextEntity(0, 1, "pre")]
    assert render_text(text, entities) == "<blockquote><pre>a\n</pre>b\nc</blockquote>"


@pytest.mark.parametrize(
    "kind",
    [
        "cashtag",
        "botCommand",
        "phoneNumber",
        "bankCardNumber",
        "mentionName",
        "customEmoji",
        "mediaTimestamp",
        "new",
    ],
)
def test_other_kinds_are_plain_text(kind: str) -> None:
    text = "see $USD /start +1 555 0100 here"
    div = render(text, entity(text, "$USD /start", kind))
    assert div.text() == text and len(list(div.walk())) == 1


def test_links() -> None:
    text = "site example.com/a, mail me@example.com, ask @some_user, #Known #unknown, and this"
    div = render(
        text,
        entity(text, "example.com/a", "url"),
        entity(text, "me@example.com", "emailAddress"),
        entity(text, "@some_user", "mention"),
        entity(text, "#Known", "hashtag"),
        entity(text, "#unknown", "hashtag"),
        entity(text, "this", "textUrl", "https://example.org/x?a=1&b=2"),
    )
    links = {a.text(): a.attrs for a in div.find_all("a")}
    assert links["example.com/a"]["href"] == "https://example.com/a"
    assert links["me@example.com"]["href"] == "mailto:me@example.com"
    assert links["@some_user"]["href"] == "https://t.me/some_user"
    assert links["#Known"] == {"href": "tag-x.html"}  # inside the archive: not external
    assert "#unknown" not in links  # no page for it: text
    assert links["this"]["href"] == "https://example.org/x?a=1&b=2"
    for name in ("example.com/a", "me@example.com", "@some_user", "this"):
        assert links[name]["class"] == "ext" and links[name]["rel"] == "noopener noreferrer"
    assert div.text() == text


def test_a_mention_that_is_not_a_username_is_text() -> None:
    text = 'ask @evil.example/x or @a"b or @ok_user'
    div = render(
        text,
        entity(text, "@evil.example/x", "mention"),
        entity(text, '@a"b', "mention"),
        entity(text, "@ok_user", "mention"),
    )
    assert [a.attrs["href"] for a in div.find_all("a")] == ["https://t.me/ok_user"]
    assert div.text() == text


def test_a_link_to_a_post_of_the_channel_stays_in_the_archive() -> None:
    text = "see https://t.me/mychannel/1 and the first post"
    div = render(
        text,
        entity(text, "https://t.me/mychannel/1", "url"),
        entity(text, "the first post", "textUrl", "https://t.me/mychannel/1"),
    )
    for a in div.find_all("a"):
        assert a.attrs == {"href": "2024-01.html#m1048576"}


@pytest.mark.parametrize(
    "target",
    [
        "javascript:alert(1)",
        " JaVaScRiPt:alert(1)",
        "java\tscript:alert(1)",
        "\x00javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:x",
        "file:///etc/passwd",
    ],
)
def test_a_disallowed_target_is_shown_as_text(target: str) -> None:
    text = "click here now"
    div = render(text, entity(text, "here", "textUrl", target))
    assert not div.find_all("a")
    note = div.find("span", cls="blocked")
    assert note.find("code").text() == clean(target)
    assert div.text() == "click here (link not kept: " + clean(target) + ") now"


def test_a_visible_address_that_is_not_the_target_shows_the_target() -> None:
    text = "log in at paypal.com or www.example.com/x or here"
    div = render(
        text,
        entity(text, "paypal.com", "textUrl", "https://evil.example/login"),
        entity(text, "www.example.com/x", "textUrl", "https://example.com/other"),  # another page
        entity(text, "here", "textUrl", "https://evil.example/"),  # not an address: no note
    )
    notes = div.find_all("span", cls="real-target")
    assert [n.text() for n in notes] == [" (https://evil.example/login)", " (https://example.com/other)"]
    first = div.find("a")
    assert first.text() == "paypal.com" and first.attrs["href"] == "https://evil.example/login"
    # the note follows the link, outside it
    assert notes[0].parent is div
    assert looks_like_address("https://a.example") and looks_like_address("a.b.example/x?y")
    assert not looks_like_address("click here") and not looks_like_address("v1.2 release")


def test_a_visible_address_of_another_place_on_the_same_site_shows_the_target() -> None:
    text = "join t.me/official, log in at paypal.com. Docs: https://example.com/a or example.com"
    div = render(
        text,
        entity(text, "t.me/official", "textUrl", "https://t.me/scam_copy"),  # same host, other page
        entity(text, "paypal.com.", "textUrl", "https://evil.example/"),  # the sentence's period
        entity(text, "https://example.com/a", "textUrl", "https://example.com/a/"),  # the same page
        entity(text, "example.com", "textUrl", "https://www.example.com", nth=1),
    )
    notes = [n.text() for n in div.find_all("span", cls="real-target")]
    assert notes == [" (https://t.me/scam_copy)", " (https://evil.example/)"]
    assert div.text(skip=frozenset({"real-target"})) == text


def test_utf16_offsets_with_emoji_and_astral_characters() -> None:
    text = "🙂🙂 bold 𝒳𝒴 end 👨‍👩‍👧 tail"
    div = render(
        text,
        entity(text, "bold", "bold"),
        entity(text, "𝒳𝒴", "italic"),
        entity(text, "👨‍👩‍👧", "underline"),
        entity(text, "tail", "code"),
    )
    assert div.find("b").text() == "bold"
    assert div.find("i").text() == "𝒳𝒴"
    assert div.find("u").text() == "👨‍👩‍👧"
    assert div.find("code").text() == "tail"
    assert div.text() == text


def test_offsets_inside_a_surrogate_pair_take_the_whole_character() -> None:
    text = "a𝒳b"  # 𝒳 is units 1-2
    assert render(text, TextEntity(2, 1, "bold")).find("b").text() == "𝒳"  # starts inside
    assert render(text, TextEntity(0, 2, "bold")).find("b").text() == "a𝒳"  # ends inside
    assert render(text, TextEntity(2, 0, "bold")).find_all("b") == []


@pytest.mark.parametrize(
    ("offset", "length"), [(-5, 3), (-5, 100), (2, 10_000), (100, 5), (0, -3), (3, 0), (2**40, 2**40)]
)
def test_out_of_range_entities_are_clamped(offset: int, length: int) -> None:
    text = "abcdef"
    div = render(text, TextEntity(offset, length, "bold"))
    assert div.text() == text


def test_overlapping_entities_stay_well_formed() -> None:
    text = "0123456789"
    div = render(
        text,
        TextEntity(0, 5, "bold"),
        TextEntity(3, 5, "italic"),
        TextEntity(2, 7, "underline"),
        TextEntity(4, 1, "code"),
    )
    assert div.text() == text
    bold = "".join(b.text() for b in div.find_all("b"))
    italic = "".join(i.text() for i in div.find_all("i"))
    assert bold == "01234" and italic == "34567"
    assert "".join(u.text() for u in div.find_all("u")) == "2345678"


def test_a_link_is_never_inside_a_link() -> None:
    text = "see https://a.example/x here"
    div = render(
        text,
        entity(text, "see https://a.example/x here", "textUrl", "https://b.example/"),
        entity(text, "https://a.example/x", "url"),
        TextEntity(2, 10, "textUrl", "https://c.example/"),
    )
    for a in div.find_all("a"):
        assert not [n for n in a.walk() if n is not a and n.tag == "a"]
    assert {a.attrs["href"] for a in div.find_all("a")} == {"https://b.example/"}


def test_render_is_robust_to_random_entities() -> None:
    rng = random.Random(1234)
    alphabet = ["a", "b", " ", "\n", "<", ">", "&", '"', "'", "🙂", "𝒳", "א", "‮", "\x00", "\r", "é"]
    kinds = [
        "bold",
        "italic",
        "underline",
        "strikethrough",
        "spoiler",
        "code",
        "pre",
        "blockQuote",
        "url",
        "hashtag",
    ]
    for _ in range(400):
        text = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 40)))
        units = utf16_len(text)
        entities = [
            TextEntity(rng.randint(-2, units + 2), rng.randint(-1, units + 3), rng.choice(kinds))
            for _ in range(rng.randint(0, 12))
        ]
        div = render(text, *entities)
        assert div.text() == clean(text)


def test_many_entities_are_capped() -> None:
    text = "x" * 2000
    entities = [TextEntity(i, 1, "bold") for i in range(2000)]
    div = render(text, *entities)
    assert len(div.find_all("b")) == 500 and div.text() == text


def _best_seconds(run: Callable[[], object], repeat: int = 3) -> float:
    best = float("inf")
    for _ in range(repeat):
        start = time.perf_counter()
        run()
        best = min(best, time.perf_counter() - start)
    return best


def test_rendering_time_grows_with_the_entities_not_their_square() -> None:
    """50 000 posts with Telegram's 100 entities each, or a 4000-character text with 500,
    must take seconds: one text with 500 entities costs about what ten with 50 cost."""
    kinds = ["bold", "italic", "textUrl", "code"]

    def text_with(n: int) -> tuple[str, list[TextEntity]]:
        url = "https://e.example/"
        return "abcdefgh" * n, [TextEntity(i * 8, 4, kinds[i % 4], url) for i in range(n)]

    big, small = text_with(500), text_with(50)
    one_big = _best_seconds(lambda: render_text(*big))
    ten_small = _best_seconds(lambda: [render_text(*small) for _ in range(10)])
    assert one_big < 2.5 * ten_small, (one_big, ten_small)
