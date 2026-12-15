"""Prompt helpers, the media-filter picker, chat pickers and the questionary AuthHandler."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from ui_fakes import ScriptedPrompts, chats, make_console

from tgdl.indexer.filters import MediaFilter
from tgdl.models import Chat, ChatKind
from tgdl.ui import auth, fmt_duration, fmt_size, plural, prompts
from tgdl.ui.prompts import BACK, BACK_LABEL, Choice, PromptBack, PromptCancelled, parse_extensions

ESC, ENTER, DOWN, CTRL_C = "\x1b", "\r", "\x1b[B", "\x03"


async def typed(keys: str, ask: Callable[[], Awaitable[Any]]) -> Any:
    """Answer a real prompt by typing `keys`."""
    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        pipe.send_text(keys)
        return await asyncio.wait_for(ask(), 10)


def test_formatting_helpers() -> None:
    assert fmt_size(0) == "0 B"
    assert fmt_size(1536) == "1.5 KB"
    assert fmt_size(3 * 1024**3) == "3.0 GB"
    assert fmt_duration(4.25) == "4.2s"
    assert fmt_duration(75) == "1m 15s"
    assert fmt_duration(3725) == "1h 02m"
    assert plural(1, "file") == "1 file" and plural(2, "file") == "2 files"


def test_parse_extensions() -> None:
    assert parse_extensions(".epub, MOBI  djvu;srt,epub") == ["epub", "mobi", "djvu", "srt"]
    assert parse_extensions(" , ") == []


async def test_choose_media_filter_defaults_and_custom(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, list] = {}

    async def fake_checkbox(message, choices, **kwargs):  # type: ignore[no-untyped-def]
        seen["checked"] = [c.value for c in choices if getattr(c, "checked", False)]
        seen["values"] = [c.value for c in choices if hasattr(c, "value")]
        return ["video", "pdf", "custom"]

    async def fake_text(message, **kwargs):  # type: ignore[no-untyped-def]
        return ".epub, srt"

    monkeypatch.setattr(prompts, "checkbox", fake_checkbox)
    monkeypatch.setattr(prompts, "text", fake_text)
    mf = await prompts.choose_media_filter()
    assert seen["checked"] == ["image", "video", "audio", "pdf", "archive"]
    assert seen["values"][-2:] == ["custom", "all"]
    assert mf == MediaFilter.from_choices(["video", "pdf"], ["epub", "srt"])


async def test_choose_media_filter_all(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_checkbox(message, choices, **kwargs):  # type: ignore[no-untyped-def]
        return ["image", "all"]

    monkeypatch.setattr(prompts, "checkbox", fake_checkbox)
    assert await prompts.choose_media_filter() == MediaFilter.all()


async def test_chat_pickers(monkeypatch: pytest.MonkeyPatch) -> None:
    items = [*chats("Alpha"), Chat(id=-5, title="Forum", kind=ChatKind.SUPERGROUP, is_forum=True)]
    captured: dict[str, object] = {}

    async def fake_select(message, choices, **kwargs):  # type: ignore[no-untyped-def]
        captured["titles"] = [c.title for c in choices]
        captured["search"] = kwargs.get("search")
        return prompts.BACK

    async def fake_checkbox(message, choices, **kwargs):  # type: ignore[no-untyped-def]
        captured["search_multi"] = kwargs.get("search")
        return [choices[1].value]

    monkeypatch.setattr(prompts, "select", fake_select)
    monkeypatch.setattr(prompts, "checkbox", fake_checkbox)
    assert await prompts.choose_chat(items) is None  # "Back"
    assert captured["titles"] == ["↩  Back", "Alpha  [channel]", "Forum  [supergroup, forum]"]
    assert captured["search"] is True
    assert await prompts.choose_chats(items) == [items[1]]
    assert captured["search_multi"] is True


def test_normalize_phone() -> None:
    assert auth.normalize_phone("+55 (11) 98765-4321") == "+5511987654321"
    assert auth.normalize_phone("0044 20 7946 0958") == "+442079460958"
    assert auth.normalize_phone("12345") == ""
    assert auth.normalize_phone("phone") == ""


async def test_questionary_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("text", "+1 555 010 9999"),
            ("text", " 12 345 "),
            ("password", "secret"),
            ("text", " me@example.com "),
            ("text", " 777 "),
        ],
    )
    console = make_console()
    handler = auth.QuestionaryAuth(console)
    assert await handler.phone_number() == "+15550109999"
    assert await handler.code() == "12345"
    assert await handler.password("my pet") == "secret"
    assert "hint: my pet" in script.calls[2][1]
    assert await handler.email_address() == "me@example.com"
    assert await handler.email_code() == "777"
    handler.notify("Code sent via SMS")
    assert "Code sent via SMS" in console.export_text()


def test_prompt_unavailable_is_friendly() -> None:
    from tgdl.app import friendly_error

    assert "interactive terminal" in (friendly_error(prompts.PromptUnavailable("no console")) or "")


# ─── the keys of the real prompts ─────────────────────────────

MENU = [Choice("First", value="a"), Choice("Second", value="b"), Choice(BACK_LABEL, value=BACK)]


async def test_select_keys() -> None:
    assert await typed(DOWN + ENTER, lambda: prompts.select("m", MENU)) == "b"
    assert await typed(ESC, lambda: prompts.select("m", MENU)) == BACK  # Esc is the Back entry
    assert await typed(DOWN + ESC, lambda: prompts.select("m", MENU)) == BACK
    with pytest.raises(PromptBack):  # no Back entry: the caller decides what going back means
        await typed(ESC, lambda: prompts.select("m", ["x", "y"]))
    with pytest.raises(PromptCancelled) as info:
        await typed(CTRL_C, lambda: prompts.select("m", MENU))
    assert not isinstance(info.value, PromptBack)  # Ctrl+C leaves the flow, it is not "back"


async def test_select_with_search_keys() -> None:
    choices = [Choice("Alpha", value=1), Choice("Gamma", value=2), Choice(BACK_LABEL, value=BACK)]
    assert await typed("ga" + ENTER, lambda: prompts.select("m", choices, search=True)) == 2
    assert await typed("ga" + ESC, lambda: prompts.select("m", choices, search=True)) == BACK


async def test_checkbox_confirm_and_text_keys() -> None:
    boxes = [Choice("A", value="a"), Choice("B", value="b")]
    assert await typed(" " + DOWN + " " + ENTER, lambda: prompts.checkbox("m", boxes)) == ["a", "b"]
    with pytest.raises(PromptBack):
        await typed(" " + ESC, lambda: prompts.checkbox("m", boxes))

    assert await typed(ENTER, lambda: prompts.confirm("m", default=True)) is True
    assert await typed("n", lambda: prompts.confirm("m", default=True)) is False
    with pytest.raises(PromptBack):
        await typed(ESC, lambda: prompts.confirm("m"))
    assert await typed(ESC, lambda: prompts.confirm_or_no("m", default=True)) is False
    assert await typed("y", lambda: prompts.confirm_or_no("m", default=False)) is True

    assert await typed("abc" + ENTER, lambda: prompts.text("m")) == "abc"
    with pytest.raises(PromptBack):
        await typed("abc" + ESC, lambda: prompts.text("m"))
    with pytest.raises(PromptBack):  # Esc answers at once, even with more keys behind it
        await typed("abc" + ESC + "b" + ENTER, lambda: prompts.text("m"))


async def test_pause_takes_any_key() -> None:
    for key in (ENTER, " ", "x", ESC):
        assert await typed(key, prompts.pause) is None
    with pytest.raises(PromptCancelled):
        await typed(CTRL_C, prompts.pause)


async def test_answered_prompts_are_erased() -> None:
    import questionary

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        question = prompts._prepare(questionary.select("m", choices=["a", "b"]))
        assert question.application.erase_when_done


async def test_choose_chat_esc_is_back() -> None:
    assert await typed(ESC, lambda: prompts.choose_chat(chats("Alpha", "Beta"))) is None
    picked = await typed("bet" + ENTER, lambda: prompts.choose_chat(chats("Alpha", "Beta")))
    assert picked is not None and picked.title == "Beta"


def test_describe_media_filter() -> None:
    assert prompts.describe_media_filter(MediaFilter.all()) == "every file"
    assert prompts.describe_media_filter(MediaFilter.from_choices(["video", "pdf"])) == "video, pdf"
    described = prompts.describe_media_filter(MediaFilter.from_choices(["archive"], ["srt", "epub"]))
    assert described == "archive + .epub, .srt"
    assert prompts.describe_media_filter(MediaFilter.from_choices([], ["epub"])) == ".epub"


async def test_choose_media_filter_starts_from_the_current_one(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def fake_checkbox(message, choices, **kwargs):  # type: ignore[no-untyped-def]
        seen["checked"] = [c.value for c in choices if getattr(c, "checked", False)]
        return seen["checked"]

    async def fake_text(message, **kwargs):  # type: ignore[no-untyped-def]
        seen["default"] = kwargs.get("default")
        return kwargs.get("default")

    monkeypatch.setattr(prompts, "checkbox", fake_checkbox)
    monkeypatch.setattr(prompts, "text", fake_text)
    current = MediaFilter.from_choices(["video"], ["srt", "epub"])
    assert await prompts.choose_media_filter(current=current) == current
    assert seen["checked"] == ["video", "custom"] and seen["default"] == "epub, srt"
    assert await prompts.choose_media_filter(current=MediaFilter.all()) == MediaFilter.all()
    assert seen["checked"] == ["all"]


async def test_no_terminal_is_reported_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without a console prompt_toolkit fails while the question is being built; that must
    surface as PromptUnavailable (a friendly message), not as an unexpected error."""

    class NoConsoleScreenBufferError(Exception):
        pass

    def refuse(*_args: object, **_kwargs: object) -> None:
        raise NoConsoleScreenBufferError("no console")

    for name in ("select", "checkbox", "confirm", "text", "press_any_key_to_continue"):
        monkeypatch.setattr(prompts.questionary, name, refuse)
    with pytest.raises(prompts.PromptUnavailable):
        await prompts.select("Pick", ["a", "b"])
    with pytest.raises(prompts.PromptUnavailable):
        await prompts.checkbox("Pick", ["a", "b"])
    with pytest.raises(prompts.PromptUnavailable):
        await prompts.confirm("Sure?")
    with pytest.raises(prompts.PromptUnavailable):
        await prompts.text("Name:")
    with pytest.raises(prompts.PromptUnavailable):
        await prompts.pause()
