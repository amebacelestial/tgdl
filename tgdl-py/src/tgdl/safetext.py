"""Text that came from outside, made safe to show.

A channel title, a caption, a file name, an error text or a hand-edited file may hold
anything: escape sequences that drive a terminal, other control characters, the
bidirectional controls that make ``exe.pdf`` read as ``fdp.exe``. None of it may reach the
terminal, a log file or an exported document the way it came.

- :func:`printable` takes out what is not text; line breaks and tabs stay.
- :func:`one_line` does the same and puts the text on a single line, for what is drawn as
  one line: a prompt, a choice, a row of the tree picker, a page header.
- :func:`has_lone_surrogate` tells whether what a stored JSON file held can be text at all.
- :func:`may_hold_lone_surrogate` tells whether the text of a JSON file can give half a
  surrogate pair at all: when it cannot, :func:`has_lone_surrogate` need not look.
- :func:`without_lone_surrogates` makes what a JSON document holds writable for every reader.

The shared console (`tgdl.log.console`) applies `printable` to everything it prints, and the
prompts and the tree picker apply `one_line` to what they draw; see ARCHITECTURE.md.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

#: What is not text: the C0 controls (tab and line feed aside), DEL and the C1 controls; the
#: bidirectional embeddings, overrides and isolates; the line and paragraph separators; lone
#: surrogates, which cannot be written at all. The marks that text needs stay (LRM and RLM,
#: joiners, variation selectors). All of them take no terminal cell, a surrogate takes one.
_UNSAFE = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2028\u2029\u2066-\u2069\ud800-\udfff]")
#: Everything that ends a line somewhere, and the tab.
_BREAKS = re.compile("[\t\n\x0b\x0c\r\x1c-\x1e\x85\u2028\u2029]+")
_REPLACEMENT = "\ufffd"
_SURROGATE = re.compile("[\ud800-\udfff]")
#: The JSON escape of half a surrogate pair, `\ud800` to `\udfff`, in either case.
_SURROGATE_ESCAPE = re.compile(r"\\u[dD][89a-fA-F][0-9a-fA-F]{2}")


def _clean(match: re.Match[str]) -> str:
    return _REPLACEMENT if "\ud800" <= match[0] <= "\udfff" else ""


def printable(text: str) -> str:
    """`text` without control characters and bidirectional overrides (the same object when
    there is nothing to take out). Line feeds and tabs stay."""
    return _UNSAFE.sub(_clean, text) if _UNSAFE.search(text) else text


def one_line(text: str) -> str:
    """`text` as one printable line: every run of line breaks and tabs becomes one space."""
    return printable(_BREAKS.sub(" ", text) if _BREAKS.search(text) else text)


def has_lone_surrogate(value: object) -> bool:
    """Whether `value` (a string, or what `json.loads` returns) holds half a surrogate pair.

    JSON can carry one (``"\\ud83d"``, typed by hand or written by another tool) and Python
    reads it, but nothing can write it again: not a UTF-8 file, not a path, not a terminal.
    A stored file that holds one is damaged like a file that is not UTF-8 at all.
    """
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if _SURROGATE.search(item):
                return True
        elif isinstance(item, dict):
            stack.extend(item)
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def may_hold_lone_surrogate(json_text: str) -> bool:
    """Whether parsing `json_text` can give half a surrogate pair. Text read as strict UTF-8
    holds no surrogate (the codec refuses them): only an escape from ``\\ud800`` to
    ``\\udfff`` makes one, and a backslash that is itself escaped (``\\\\ud800``: a
    backslash, then the letters) starts none. False is certain; True only says that
    `has_lone_surrogate` must look at what was parsed (two escapes may be one whole pair).
    One pass over the text, where `has_lone_surrogate` looks at every string parsed."""
    for match in _SURROGATE_ESCAPE.finditer(json_text):
        start = before = match.start()
        while before and json_text[before - 1] == "\\":
            before -= 1
        if (start - before) % 2 == 0:  # the backslashes before it escape one another
            return True
    return False


def without_lone_surrogates(value: Any) -> Any:
    """`value` (what a JSON document is made of) with every half surrogate pair, in a string or
    a key, replaced by U+FFFD, tuples as lists. `json.dumps` writes half a pair as ``"\\ud800"``,
    which strict JSON parsers refuse; a name on the disk can hold one (Windows names are UTF-16;
    elsewhere it is how Python reads a byte that is not UTF-8). As the hooks' documents have it
    (`tgdl.hooks.events.clean`), and as the console shows it (`printable`)."""
    if isinstance(value, str):
        return _SURROGATE.sub(_REPLACEMENT, value) if _SURROGATE.search(value) else value
    if isinstance(value, Mapping):
        return {without_lone_surrogates(k): without_lone_surrogates(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [without_lone_surrogates(item) for item in value]
    return value


__all__ = [
    "has_lone_surrogate",
    "may_hold_lone_surrogate",
    "one_line",
    "printable",
    "without_lone_surrogates",
]
