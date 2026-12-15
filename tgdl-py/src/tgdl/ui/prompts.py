"""Thin async wrappers around questionary, plus the domain pickers (media filter, chats).

Keys are the same everywhere: Esc goes back one step, Ctrl+C leaves the whole flow.

- Esc raises `PromptBack`; `select` returns `BACK` instead when it has a choice with that
  value, so menus with a "Back" entry need nothing special.
- Ctrl+C (or a closed input stream) raises `PromptCancelled`; `PromptBack` is a subclass, so a
  flow that only handles `PromptCancelled` still ends up in the menu above.
- An answered question is erased: what stays on the screen is the page (`tgdl.ui.screen`).
- A question and each choice are one line: titles and names come from Telegram, and a line
  break or a control character in them must not redraw the screen (`tgdl.safetext.one_line`).

Flows call these functions through the module (`prompts.select(...)`), which keeps them easy
to replace with fakes in tests.
"""

from __future__ import annotations

import contextlib
import copy
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import TYPE_CHECKING, Any

import questionary
from questionary import Choice, Separator, Style

from tgdl.safetext import one_line

if TYPE_CHECKING:
    from tgdl.indexer.filters import MediaFilter
    from tgdl.models import Chat

#: Sentinel value for "go back" choices (questionary cannot use None as a choice value).
BACK = "__back__"
BACK_LABEL = "↩  Back"

HINT_SELECT = "(↑↓ move · Enter choose · Esc back)"
HINT_SELECT_SEARCH = "(type to filter · ↑↓ move · Enter choose · Esc back)"
HINT_CHECKBOX = "(↑↓ move · Space toggle · a all · i invert · Enter confirm · Esc back)"
HINT_CHECKBOX_SEARCH = "(type to filter · Space toggle · Ctrl+A all · Enter confirm · Esc back)"
HINT_CONFIRM = "(y/n · Enter · Esc back)"
HINT_TEXT = "(Enter confirm · Esc back)"

#: Categories pre-selected in the media filter prompt (same defaults as the Node version).
DEFAULT_CATEGORIES: tuple[str, ...] = ("image", "video", "audio", "pdf", "archive")

CATEGORY_HINTS: dict[str, str] = {
    "image": "photos and image files",
    "video": "videos and video notes",
    "audio": "music and audio files",
    "pdf": "PDF documents",
    "archive": "zip, rar, 7z, ... including split parts",
    "document": "any document",
    "other": "stickers, voice notes, animations",
}

STYLE = Style(
    [
        ("qmark", "fg:#5fafff bold"),
        ("question", "bold"),
        ("answer", "fg:#5fd7af bold"),
        ("pointer", "fg:#5fafff bold"),
        ("highlighted", "fg:#5fafff bold"),
        ("selected", "fg:#5fd7af"),
        ("instruction", "fg:#808080 italic"),
        ("separator", "fg:#6c6c6c"),
        ("disabled", "fg:#6c6c6c italic"),
    ]
)

ChoiceLike = Choice | Separator | str


class PromptCancelled(Exception):
    """The user aborted a prompt (Ctrl+C) or the input stream was closed."""


class PromptBack(PromptCancelled):
    """The user pressed Esc: go back one step. It is a `PromptCancelled`, so a place that
    does not handle it still ends up somewhere sensible (the menu above)."""


class PromptUnavailable(Exception):
    """Prompts need an interactive terminal (e.g. output is redirected or there is no console)."""


def _terminal_refused(exc: BaseException) -> bool:
    """prompt_toolkit cannot drive this terminal (NoConsoleScreenBufferError on Windows when
    the output is not a console, unsupported streams, ...)."""
    return type(exc).__name__ == "NoConsoleScreenBufferError" or isinstance(exc, OSError)


def _prepare(question: questionary.Question) -> questionary.Question:
    """Esc goes back, and an answered question leaves nothing on the screen: what stays
    visible is the page, not a trail of old questions."""
    from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings

    app = question.application
    extra = KeyBindings()

    @extra.add("escape", eager=True)
    def _back(event: Any) -> None:
        event.app.exit(exception=PromptBack())

    app.key_bindings = merge_key_bindings([app.key_bindings, extra]) if app.key_bindings else extra
    app.erase_when_done = True
    app.ttimeoutlen = 0.05
    return question


async def _ask(build: Callable[[], questionary.Question]) -> Any:
    """Build the question and ask it. Building is inside the `try` because that is where
    prompt_toolkit finds out it has no terminal to draw on."""
    try:
        return await _prepare(build()).unsafe_ask_async()
    except PromptCancelled:
        raise
    except (KeyboardInterrupt, EOFError):
        raise PromptCancelled from None
    except Exception as exc:
        if _terminal_refused(exc):
            raise PromptUnavailable(str(exc)) from exc
        raise


async def run_fullscreen[T](run: Callable[[], Awaitable[T]]) -> T:
    """Run a full-screen prompt_toolkit screen with the same failure rules as the prompts."""
    try:
        return await run()
    except PromptCancelled:
        raise
    except (KeyboardInterrupt, EOFError):
        raise PromptCancelled from None
    except Exception as exc:
        if _terminal_refused(exc):
            raise PromptUnavailable(str(exc)) from exc
        raise


def _one_line_choices(choices: Sequence[ChoiceLike]) -> list[ChoiceLike]:
    """`choices` with titles that are one printable line each; the values are untouched (a
    plain string keeps answering with itself) and so are the caller's own objects."""
    out: list[ChoiceLike] = []
    for choice in choices:
        title = choice if isinstance(choice, str) else choice.title
        if isinstance(choice, Separator) or not isinstance(title, str) or one_line(title) == title:
            out.append(choice)
        elif isinstance(choice, str):
            out.append(Choice(one_line(title), value=choice))
        else:
            shown = copy.copy(choice)
            shown.title = one_line(title)
            out.append(shown)
    return out


def _has_value(choices: Sequence[ChoiceLike], value: Any) -> bool:
    for c in choices:
        if isinstance(c, Separator):
            continue
        if isinstance(c, Choice) and c.value == value:
            return True
        if isinstance(c, str) and c == value:
            return True
    return False


async def select(
    message: str,
    choices: Sequence[ChoiceLike],
    *,
    default: Any = None,
    search: bool = False,
    instruction: str | None = None,
) -> Any:
    """Single choice; returns the chosen value. `search=True` enables type-to-filter.

    Esc returns `BACK` when one of the choices has that value, and raises `PromptBack` otherwise.
    """
    kwargs: dict[str, Any] = {}
    if default is not None and _has_value(choices, default):
        kwargs["default"] = default
    if search:
        kwargs.update(use_search_filter=True, use_jk_keys=False)
    if instruction is None:
        instruction = HINT_SELECT_SEARCH if search else HINT_SELECT

    def build() -> questionary.Question:
        return questionary.select(
            one_line(message),
            choices=_one_line_choices(choices),
            style=STYLE,
            instruction=instruction,
            **kwargs,
        )

    try:
        return await _ask(build)
    except PromptBack:
        if _has_value(choices, BACK):
            return BACK
        raise


async def checkbox(
    message: str,
    choices: Sequence[ChoiceLike],
    *,
    validate: Callable[[list[Any]], bool | str] | None = None,
    search: bool = False,
    instruction: str | None = None,
) -> list[Any]:
    """Multiple choice; returns the checked values (in choice order)."""
    kwargs: dict[str, Any] = {}
    if validate is not None:
        kwargs["validate"] = validate
    if search:
        kwargs.update(use_search_filter=True, use_jk_keys=False)
    if instruction is None:
        instruction = HINT_CHECKBOX_SEARCH if search else HINT_CHECKBOX

    def build() -> questionary.Question:
        return questionary.checkbox(
            one_line(message),
            choices=_one_line_choices(choices),
            style=STYLE,
            instruction=instruction,
            **kwargs,
        )

    return list(await _ask(build) or [])


async def confirm(message: str, *, default: bool = True) -> bool:
    """Yes/no. Esc raises `PromptBack` (see `confirm_or_no` for "Esc means no")."""
    return bool(await _ask(lambda: questionary.confirm(one_line(message), default=default, style=STYLE)))


async def confirm_or_no(message: str, *, default: bool = True) -> bool:
    """Yes/no where going back is the same as answering no."""
    try:
        return await confirm(message, default=default)
    except PromptBack:
        return False


async def pause(message: str = "Press Enter to go back") -> None:
    """Wait for a key before leaving a page that only shows something."""
    with contextlib.suppress(PromptBack):
        await _ask(lambda: questionary.press_any_key_to_continue(f" {one_line(message)} ", style=STYLE))


async def text(
    message: str,
    *,
    default: str = "",
    validate: Callable[[str], bool | str] | None = None,
    instruction: str | None = None,
) -> str:

    def build() -> questionary.Question:
        return questionary.text(
            one_line(message),
            default=one_line(default),  # a suggestion is often made from a title
            validate=validate,
            style=STYLE,
            instruction=instruction or HINT_TEXT,
        )

    return str(await _ask(build) or "")


async def password(message: str, *, validate: Callable[[str], bool | str] | None = None) -> str:
    return str(
        await _ask(lambda: questionary.password(one_line(message), validate=validate, style=STYLE)) or ""
    )


# ─── Domain pickers ───────────────────────────────────────────


def parse_extensions(raw: str) -> list[str]:
    """'.epub, MOBI  djvu' -> ['epub', 'mobi', 'djvu'] (lowercase, no dots, de-duplicated)."""
    seen: dict[str, None] = {}
    for token in raw.replace(";", ",").replace(" ", ",").split(","):
        ext = token.strip().lstrip(".").lower()
        if ext:
            seen.setdefault(ext, None)
    return list(seen)


def media_filter_from_values(values: Iterable[str], extensions: Iterable[str] = ()) -> MediaFilter:
    """Build a MediaFilter from checkbox values (categories, "custom", "all")."""
    from tgdl.indexer.filters import CATEGORIES, MediaFilter

    chosen = set(values)
    if "all" in chosen:
        return MediaFilter.all()
    categories = [c for c in CATEGORIES if c in chosen]
    return MediaFilter.from_choices(categories, list(extensions))


def describe_media_filter(media_filter: MediaFilter) -> str:
    """'video, pdf, archive + .epub' / 'every file'."""
    from tgdl.indexer.filters import CATEGORIES

    if media_filter.is_all:
        return "every file"
    parts = [c for c in CATEGORIES if c in media_filter.categories]
    text = ", ".join(parts)
    if media_filter.extensions:
        extra = ", ".join(f".{e}" for e in sorted(media_filter.extensions))
        text = f"{text} + {extra}" if text else extra
    return text or "nothing"


async def choose_media_filter(
    defaults: Iterable[str] = DEFAULT_CATEGORIES, *, current: MediaFilter | None = None
) -> MediaFilter:
    """Ask which file types to include (starting from `current` when given)."""
    from tgdl.indexer.filters import CATEGORIES

    default_set = set(defaults)
    if current is not None:
        default_set = {"all"} if current.is_all else set(current.categories)
    choices: list[ChoiceLike] = [
        Choice(f"{cat:<9} {CATEGORY_HINTS.get(cat, '')}".rstrip(), value=cat, checked=cat in default_set)
        for cat in CATEGORIES
    ]
    choices += [
        Separator(),
        Choice(
            "custom   extra file extensions (you type them)",
            value="custom",
            checked=bool(current is not None and current.extensions and not current.is_all),
        ),
        Choice("all      every file", value="all", checked="all" in default_set),
    ]

    def _validate(selected: list[Any]) -> bool | str:
        return bool(selected) or "Select at least one type."

    values = await checkbox("File types to include:", choices, validate=_validate)
    extensions: list[str] = []
    if "custom" in values:
        raw = await text(
            "Extensions, separated by commas:",
            default=", ".join(sorted(current.extensions)) if current is not None else "",
            instruction="(e.g. epub, mobi, srt · Esc back)",
            validate=lambda s: bool(parse_extensions(s)) or "Type at least one extension.",
        )
        extensions = parse_extensions(raw)
    return media_filter_from_values(values, extensions)


def chat_title(chat: Chat) -> str:
    """One-line label for a chat in pickers and tables."""
    kind = str(chat.kind)
    if chat.is_forum:
        kind += ", forum"
    return f"{chat.title or '(untitled)'}  [{kind}]"


async def choose_chat(
    chats: Sequence[Chat], message: str = "Select a channel:", *, extra: Sequence[ChoiceLike] = ()
) -> Chat | None:
    """Pick one chat (type to filter). Returns None when the user goes back (Esc or "Back").

    `extra` choices are listed above the chats; the value of one is returned as it is."""
    choices: list[ChoiceLike] = [Choice(BACK_LABEL, value=BACK), *extra]
    choices += [Choice(chat_title(c), value=c) for c in chats]
    answer = await select(message, choices, search=True)
    return None if answer == BACK else answer


async def choose_chats(
    chats: Sequence[Chat], message: str = "Select channels:", *, extra: Sequence[ChoiceLike] = ()
) -> list[Chat]:
    """Pick several chats (type to filter, space to toggle). `extra` choices are listed
    above the chats; the value of a checked one is in the result as it is."""
    choices: list[ChoiceLike] = [*extra, *(Choice(chat_title(c), value=c) for c in chats)]
    return await checkbox(message, choices, search=True)


__all__ = [
    "BACK",
    "BACK_LABEL",
    "DEFAULT_CATEGORIES",
    "Choice",
    "PromptBack",
    "PromptCancelled",
    "PromptUnavailable",
    "Separator",
    "chat_title",
    "checkbox",
    "choose_chat",
    "choose_chats",
    "choose_media_filter",
    "confirm",
    "confirm_or_no",
    "describe_media_filter",
    "media_filter_from_values",
    "parse_extensions",
    "password",
    "pause",
    "run_fullscreen",
    "select",
    "text",
]
