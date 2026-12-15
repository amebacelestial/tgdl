"""The search page folds text the way `tgdl search` does (`tgdl.indexer.text.fold`): the posts
are folded in Python when the page is built, and the page folds the query with a table made
from the same function. The page's own fold is one table lookup per character; the test
reads it with `js_fold`, its transcription, and checks that the script still holds exactly
that code."""

from __future__ import annotations

import json
import random
from pathlib import Path

from tgdl.indexer.text import fold
from tgdl.models import ChannelInfo, IndexResult, Layout, Message, StrategyResult
from tgdl.store.html_archive import build_archive
from tgdl.store.html_archive.assets import SCRIPT
from tgdl.store.html_archive.fold import fold_table, search_table

from .html_check import parse_ok

CHAT = -1001234567890

SAMPLES = [
    "Ação São Paulo — ÁGUA fresca",
    "MÜLLER straße STRASSE Straße",
    "ﬁnancial ﬀ ﬃ office",
    "Ελληνικά ΣΊΣΥΦΟΣ ς σ",
    "עִבְרִית שָׁלוֹם",  # Hebrew points
    "العَرَبِيَّة السَّلَام",  # Arabic vowel marks
    "हिन्दी नमस्ते",  # Devanagari virama
    "ภาษาไทย น้ำ",  # Thai tone marks
    "Tiếng Việt Đà Nẵng",
    "ＦＵＬＬ　ｗｉｄｔｈ　１２３",  # full width, ideographic space
    "İstanbul KIRMIZI",
    "Ǆ ǅ ǆ ĳ",
    "①②③ ½ ㎏ ℡",
    "ᏣᎳᎩ ꮳꮃꭹ",  # Cherokee folds to upper case
    "x y a¨b é ŉ",
    "😀👍🏽 family 👨‍👩‍👧 𝒳𝓨",
    "tab\there\nnew line sep",
]

#: The fold of the page's script, as it is in `SCRIPT`; `js_fold` is its transcription.
JS_FOLD = """  function foldText(s) {
    var out = "";
    for (var i = 0; i < s.length; ) {
      var ch = String.fromCodePoint(s.codePointAt(i));
      out += has(table, ch) ? table[ch] : ch;
      i += ch.length;
    }
    return out;
  }"""


def js_fold(text: str, table: dict[str, str]) -> list[str]:
    """What the page does with a query: `foldText`, then the words between spaces."""
    return [w for w in "".join(table.get(ch, ch) for ch in text).split(" ") if w]


def py_words(text: str) -> list[str]:
    return [w for w in fold(text).split(" ") if w]


def search_data(texts: list[str]) -> dict[str, object]:
    messages = [
        Message(id=(n + 1) << 20, chat_id=CHAT, date=1_700_000_000, text=t) for n, t in enumerate(texts)
    ]
    sr = StrategyResult("test", "Test", Layout.STRUCTURED, {}, 0.9)
    archive = build_archive(ChannelInfo(CHAT, "S"), messages, IndexResult([], sr, [sr]), {})
    page = parse_ok(archive.pages["search.html"])
    data: dict[str, object] = json.loads(page.find("script", type="application/json").text())
    return data


def test_the_script_folds_with_the_transcribed_code() -> None:
    assert JS_FOLD in SCRIPT


def test_the_posts_are_folded_by_tgdl_itself() -> None:
    data = search_data(SAMPLES)
    posts = data["posts"]
    assert isinstance(posts, list)
    assert [p[4] for p in posts] == [fold(text) for text in SAMPLES]


def test_a_query_is_folded_as_tgdl_search_folds_it() -> None:
    data = search_data(SAMPLES)
    table = data["fold"]
    assert isinstance(table, dict)
    for text in SAMPLES:
        assert js_fold(text, table) == py_words(text), text
    # Typed another way: upper case, accents left out, compatibility forms.
    for query, words in [
        ("ACAO sao", ["acao", "sao"]),
        ("STRASSE", ["strasse"]),
        ("ΣΙΣΥΦΟΣ", ["σισυφοσ"]),
        ("financial", ["financial"]),
        ("נוֹת", ["נות"]),
    ]:
        assert js_fold(query, table) == words == py_words(query)


def test_any_query_matches_the_posts_python_would_match() -> None:
    """A query may hold characters that are in no post: the page's table leaves them out, and
    then no post matches, as with Python's fold."""
    data = search_data(SAMPLES)
    table = data["fold"]
    posts = data["posts"]
    assert isinstance(table, dict) and isinstance(posts, list)
    folded = [p[4] for p in posts]
    rng = random.Random(7)
    pool = sorted({*"".join(SAMPLES), *list(fold_table())[:3000:7], "Q", "Ω", "ẞ", "́"})
    for _ in range(3000):
        query = "".join(rng.choice(pool) for _ in range(rng.randint(1, 6)))
        page = [all(w in f for w in js_fold(query, table)) for f in folded]
        python = [all(w in f for w in py_words(query)) for f in folded]
        assert page == python, query


def test_the_table_is_the_fold_of_every_character() -> None:
    table = fold_table()
    rng = random.Random(3)
    chars = [*table, *map(chr, range(32, 0x3000))]
    for _ in range(5000):
        text = "".join(rng.choice(chars) for _ in range(rng.randint(1, 12)))
        assert js_fold(text, dict(table)) == py_words(text), repr(text)
    assert all(table.get(c, c) == c for folded in table.values() for c in folded)  # folding twice


def test_the_page_carries_only_the_table_it_needs() -> None:
    table = search_table(["acao sao paulo"])
    assert table["Ã"] == "a" and table["Ç"] == "c" and table["́"] == ""
    assert "Ω" not in table and "Ж" not in table  # their folds hold letters of no post
    assert len(table) < len(fold_table()) // 2


def test_an_empty_copy_has_a_table(tmp_path: Path) -> None:
    data = search_data([])
    assert data["posts"] == [] and isinstance(data["fold"], dict)
