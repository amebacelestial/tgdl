"""The search page folds text the way `tgdl search` and the tree's search do.

`tgdl.indexer.text.fold` takes accents and case out of a text: Unicode compatibility
decomposition (NFKD), every combining mark dropped (accents, and the points and vowel marks of
Hebrew, Arabic, Devanagari, Thai… — whatever has a combining class), full case folding (``ß``
→ ``ss``, ``ς`` → ``σ``) and runs of white space made one space. A browser's
``normalize("NFKD")`` and ``toLowerCase()`` do part of that, with another Unicode version.

So the page never folds with the browser's rules:

- the text of every post is folded here, with that very function, and shipped folded;
- the query is folded in the page with `fold_table`: for each character whose fold is not the
  character itself, its fold, as made by the same function. The fold is the same character by
  character (decomposition is per character, the marks it reorders are dropped, case folding
  has no context, and a white space character folds to one space), so the page folds a query
  as `fold` would: one table lookup per character, then the words between spaces.

The table holds only what can matter for one copy (`search_table`): a character whose fold
uses only characters of the folded texts (a query word with any other character matches no
post, folded or not), and every character of those texts.
"""

from __future__ import annotations

import functools
import unicodedata
from collections.abc import Iterable, Mapping

from tgdl.indexer.text import fold


def _fold_char(c: str) -> str:
    """The fold of one character as it is inside a text: `fold` with a letter on each side,
    so that a character that folds to a space is not stripped."""
    return fold(f"a{c}a")[1:-1]


@functools.cache
def fold_table() -> Mapping[str, str]:
    """Every character whose fold is not itself, with its fold (made by `fold`)."""
    table: dict[str, str] = {}
    for code in range(0x110000):
        if 0xD800 <= code <= 0xDFFF:
            continue  # half a surrogate pair is never in a page's text
        c = chr(code)
        if not (unicodedata.decomposition(c) or unicodedata.combining(c) or c.casefold() != c or c.isspace()):
            continue  # nothing of the fold applies to it
        folded = _fold_char(c)
        if folded != c:
            table[c] = folded
    return table


def search_table(folded_texts: Iterable[str]) -> dict[str, str]:
    """The part of `fold_table` a page whose texts fold to `folded_texts` needs: the
    characters whose fold uses only characters of those texts (and the space), and the
    characters of those texts themselves."""
    alphabet = {" "}
    for text in folded_texts:
        alphabet.update(text)
    return table_for(alphabet)


def table_for(alphabet: set[str]) -> dict[str, str]:
    """`search_table` of texts made of the characters of `alphabet` (the space included)."""
    return {
        c: folded
        for c, folded in sorted(fold_table().items())
        if c in alphabet or all(ch in alphabet for ch in folded)
    }


__all__ = ["fold", "fold_table", "search_table", "table_for"]
