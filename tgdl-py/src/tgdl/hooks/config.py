"""The ``hooks`` key of ``config.json``: which program runs for which event.

    "hooks": {
        "file": ["program", "fixed argument", ...],
        "channel": [...],
        "sync": [...],
        "timeout": 300                       (or {"file": 60, "sync": 900})
    }

Every event is optional. A hook is a list of strings, never one string: tgdl does not run a
command line through a shell, so the program and each of its arguments are separate items,
and none of them is ever filled with text from a channel. The program is a path or a bare
name: a path relative to the project root (``hooks/x.cmd``, ``./x.cmd``) is made absolute here;
a bare name (``python``, ``powershell.exe``) is looked up in the folders of ``PATH`` when the
hook first runs (`tgdl.hooks.process.find_program`), never in the current folder.

This module imports nothing else of tgdl: `tgdl.config` uses it while loading the settings.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EVENTS: tuple[str, ...] = ("file", "channel", "sync")
TIMEOUT_KEY = "timeout"
#: Seconds a hook may run before it is ended, unless ``timeout`` says otherwise. A file hook
#: runs once per file, so it gets less than the hooks that run once per channel or round.
DEFAULT_TIMEOUTS: Mapping[str, float] = {"file": 300.0, "channel": 600.0, "sync": 600.0}
MIN_TIMEOUT = 1
MAX_TIMEOUT = 86_400

_EXAMPLE = '["python", "hooks/on_file.py"]'


class HookConfigError(ValueError):
    """The ``hooks`` key is invalid. `key` names the item (``hooks.file``); the message is
    meant for the user."""

    def __init__(self, key: str, message: str) -> None:
        super().__init__(message)
        self.key = key


@dataclass(frozen=True, slots=True)
class HookCommand:
    """One hook: the program and its fixed arguments, and how long it may run."""

    argv: tuple[str, ...]
    timeout: float

    @property
    def program(self) -> str:
        return self.argv[0]

    @property
    def name(self) -> str:
        """The program's file name, for messages."""
        return program_name(self.argv[0])


@dataclass(frozen=True, slots=True)
class HooksConfig:
    """The hooks of ``config.json``; an event without a hook is None."""

    file: HookCommand | None = None
    channel: HookCommand | None = None
    sync: HookCommand | None = None

    def command(self, event: str) -> HookCommand | None:
        if event not in EVENTS:
            raise ValueError(f"unknown hook event {event!r}")
        hook: HookCommand | None = getattr(self, event)
        return hook

    @property
    def events(self) -> tuple[str, ...]:
        """The events that have a hook."""
        return tuple(event for event in EVENTS if self.command(event) is not None)

    def describe(self) -> str:
        """``file: python.exe · sync: powershell.exe``, or ``(none)``: program names only."""
        parts = [f"{event}: {hook.name}" for event in EVENTS if (hook := self.command(event)) is not None]
        return " · ".join(parts) or "(none)"


def program_name(program: str) -> str:
    """The last part of a program path, whichever separator it uses."""
    return re.split(r"[\\/]", program.rstrip("\\/"))[-1] or program


def json_text(value: Any, limit: int = 80) -> str:
    """`value`, read from ``config.json``, written the way JSON writes it (``null``, ``true``,
    ``"text"``), so that a message shows what is in the file; cut at `limit` characters."""
    try:
        text = json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):  # not JSON at all: a value given in code
        text = repr(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _program(value: str, key: str, root: Path) -> str:
    text = os.path.expanduser(value.strip())
    if not text:
        raise HookConfigError(key, f"the program (the first item) is empty. Example: {_EXAMPLE}.")
    if Path(text).is_absolute():  # not os.path.isabs: \x.exe is absolute to it before Python 3.13
        return str(Path(text))
    separators = ("/", "\\") if sys.platform == "win32" else ("/",)
    if sys.platform == "win32" and re.match(r"^[A-Za-z]:", text):
        raise HookConfigError(
            key, f"{json_text(value)} is relative to the current folder of a drive; give the full path."
        )
    if any(sep in text for sep in separators):
        return str((root / text).resolve())  # a path of the project: hooks/x.cmd, ./x.cmd
    return text  # a bare name: looked up in PATH when the hook first runs


def _argv(value: Any, key: str, root: Path) -> tuple[str, ...]:
    if isinstance(value, str):
        raise HookConfigError(
            key,
            f"expected a list: the program, then each of its arguments, e.g. {_EXAMPLE}; got the "
            f"single string {json_text(value)}. tgdl never runs a command line through a shell, so "
            "the program and every argument are separate strings.",
        )
    if not isinstance(value, list) or not value:
        raise HookConfigError(
            key,
            "expected a list of strings (the program and its arguments), "
            f"e.g. {_EXAMPLE}; got {json_text(value)}.",
        )
    for position, item in enumerate(value):
        if not isinstance(item, str):
            raise HookConfigError(
                key,
                f"item {position + 1} is {json_text(item)}; every item must be a string (quote numbers too).",
            )
        if "\x00" in item:
            raise HookConfigError(
                key, f"item {position + 1} holds the character NUL (\\u0000), which no program can take."
            )
    return (_program(value[0], key, root), *value[1:])


def _seconds(value: Any, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise HookConfigError(key, f"expected a number of seconds, got {json_text(value)}.")
    if not MIN_TIMEOUT <= value <= MAX_TIMEOUT:
        raise HookConfigError(key, f"must be between {MIN_TIMEOUT} and {MAX_TIMEOUT} seconds, got {value}.")
    return float(value)


def _timeouts(value: Any) -> dict[str, float]:
    key = f"hooks.{TIMEOUT_KEY}"
    timeouts = dict(DEFAULT_TIMEOUTS)
    if value is None:
        return timeouts
    if isinstance(value, dict):
        for event, seconds in value.items():
            if str(event).startswith("_"):
                continue
            if event not in EVENTS:
                raise HookConfigError(
                    key, f"unknown event {json_text(event)}; the events are {', '.join(EVENTS)}."
                )
            if seconds is not None:
                timeouts[event] = _seconds(seconds, f"{key}.{event}")
        return timeouts
    seconds = _seconds(value, key)
    return dict.fromkeys(EVENTS, seconds)


def parse_hooks(value: Any, root: Path) -> HooksConfig:
    """The `HooksConfig` of the ``hooks`` value of ``config.json`` (None: no hook). Paths of
    programs relative to the project are resolved against `root`. Raises `HookConfigError`."""
    if value is None:
        return HooksConfig()
    if not isinstance(value, dict):
        raise HookConfigError(
            "hooks",
            f"expected an object with the keys {', '.join(EVENTS)} and {TIMEOUT_KEY}, "
            f"got {json_text(value)}.",
        )
    for name in value:
        if not str(name).startswith("_") and name not in (*EVENTS, TIMEOUT_KEY):
            raise HookConfigError(
                "hooks",
                f"unknown key {json_text(name)}; the keys are {', '.join(EVENTS)} and {TIMEOUT_KEY}.",
            )
    timeouts = _timeouts(value.get(TIMEOUT_KEY))
    commands: dict[str, HookCommand | None] = {}
    for event in EVENTS:
        raw = value.get(event)
        commands[event] = (
            None if raw is None else HookCommand(_argv(raw, f"hooks.{event}", root), timeouts[event])
        )
    return HooksConfig(file=commands["file"], channel=commands["channel"], sync=commands["sync"])


__all__ = [
    "DEFAULT_TIMEOUTS",
    "EVENTS",
    "MAX_TIMEOUT",
    "MIN_TIMEOUT",
    "HookCommand",
    "HookConfigError",
    "HooksConfig",
    "json_text",
    "parse_hooks",
    "program_name",
]
