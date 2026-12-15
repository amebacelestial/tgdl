"""Interactive Telegram login: an `AuthHandler` implementation backed by questionary."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from rich.markup import escape

from tgdl.ui import prompts

if TYPE_CHECKING:
    from rich.console import Console

_PHONE_JUNK = re.compile(r"[\s\-().]")


def normalize_phone(raw: str) -> str:
    """'+55 (11) 98765-4321' -> '+5511987654321'. Returns '' when it does not look valid."""
    digits = _PHONE_JUNK.sub("", raw.strip())
    if digits.startswith("00"):
        digits = digits[2:]
    digits = digits.lstrip("+")
    if not digits.isdigit() or not 7 <= len(digits) <= 15:
        return ""
    return f"+{digits}"


def _validate_phone(raw: str) -> bool | str:
    return bool(normalize_phone(raw)) or "Enter the full number with country code, e.g. +55 11 98765-4321."


def _validate_code(raw: str) -> bool | str:
    code = raw.strip().replace(" ", "")
    return (code.isdigit() and 4 <= len(code) <= 8) or "The login code is made of digits (usually 5)."


def _validate_email(raw: str) -> bool | str:
    value = raw.strip()
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value)) or "Enter a valid e-mail address."


class QuestionaryAuth:
    """Asks the user for login data when TDLib needs it (implements `tdlib.client.AuthHandler`)."""

    def __init__(self, console: Console | None = None) -> None:
        if console is None:
            from tgdl.log import console as shared_console

            console = shared_console
        self._console = console

    async def phone_number(self) -> str:
        raw = await prompts.text(
            "Phone number (with country code):",
            instruction="(e.g. +55 11 98765-4321)",
            validate=_validate_phone,
        )
        return normalize_phone(raw)

    async def code(self) -> str:
        raw = await prompts.text(
            "Login code (sent by Telegram to your app or by SMS):", validate=_validate_code
        )
        return raw.strip().replace(" ", "")

    async def password(self, hint: str) -> str:
        label = "Two-step verification password"
        if hint:
            label += f" (hint: {hint})"
        return await prompts.password(f"{label}:", validate=lambda s: bool(s) or "The password is required.")

    async def email_address(self) -> str:
        raw = await prompts.text("E-mail address for login codes:", validate=_validate_email)
        return raw.strip()

    async def email_code(self) -> str:
        raw = await prompts.text(
            "Code sent to your e-mail:", validate=lambda s: bool(s.strip()) or "Required."
        )
        return raw.strip()

    def notify(self, message: str) -> None:
        self._console.print(f"[cyan]i[/cyan] {escape(message)}")


__all__ = ["QuestionaryAuth", "normalize_phone"]
