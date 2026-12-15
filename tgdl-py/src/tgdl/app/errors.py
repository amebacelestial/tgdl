"""Exit codes and the errors whose message is meant for the user, with their help texts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from tgdl.models import Chat

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
#: Another tgdl is using the data folder (TDLib's database serves one process): nothing ran.
EXIT_BUSY = 3
EXIT_INTERRUPTED = 130


# ─── Errors ───────────────────────────────────────────────────


class AppError(Exception):
    """An error whose message is meant for the user (no traceback)."""

    exit_code = EXIT_ERROR


class ChatNotFoundError(AppError):
    exit_code = EXIT_USAGE


class AmbiguousChatError(AppError):
    exit_code = EXIT_USAGE

    def __init__(self, query: str, matches: Sequence[Chat]) -> None:
        self.query = query
        self.matches = list(matches)
        super().__init__(f"{len(self.matches)} chats match {query!r}; use the numeric id or a longer title.")


class NotEnoughSpaceError(AppError):
    """A download was not started because its files do not fit where they would be written."""


class DriveFolderGoneError(AppError):
    """Sync found the folder of a drive channel gone (deleted, in the trash, or forgotten by the
    menu and not made again): the channel fails that round, and nothing is changed for it."""

    def __init__(self, folder: str, *, forgotten: bool = False) -> None:
        where = f"The folder of this channel on Google Drive ({folder})"
        if forgotten:
            text = (
                f"{where} was found gone earlier and no new one has been made since: open the channel "
                "in the menu to choose its folder again and send its files there. Until then sync sends "
                "nothing for it, and never puts its files on this computer instead."
            )
        else:
            text = (
                f"{where} is gone: it was deleted, or it is in the trash. Sync sends nothing and changes "
                "nothing for this channel until it is back: restore it on Google Drive, or open the "
                "channel in the menu to choose a folder again."
            )
        super().__init__(text)


class AlreadyRunningError(AppError):
    """Another tgdl holds the data folder (`tgdl.store.lock`), so this one must not touch
    TDLib's database. `holder` is what the other one wrote about itself and `who` the same
    as a short text: `tgdl menu, process 4242, since 2026-12-14 21:03:10`."""

    exit_code = EXIT_BUSY

    def __init__(self, holder: Mapping[str, object] | None = None) -> None:
        self.holder: dict[str, object] = dict(holder or {})
        parts = [str(self.holder.get("command") or "")]
        if self.holder.get("pid"):
            parts.append(f"process {self.holder['pid']}")
        if self.holder.get("started"):
            parts.append(f"since {str(self.holder['started']).replace('T', ' ')}")
        self.who = ", ".join(part for part in parts if part)
        super().__init__(
            "Another tgdl is already running"
            + (f" ({self.who})" if self.who else "")
            + ". Only one at a time can use the Telegram session: close it, or wait until it ends."
        )


class LibraryBusyError(AlreadyRunningError):
    """Another tgdl holds the data folder while this one was about to rewrite a channel's
    files, manifest or arrangement without Telegram (`App.library_lock`, `claim_library`):
    nothing was done."""

    def __init__(self, holder: Mapping[str, object] | None = None) -> None:
        super().__init__(holder)
        who = f" ({self.who})" if self.who else ""
        self.args = (f"Another tgdl is working in this library right now{who}: try again when it ends.",)


TDJSON_HELP = (
    "TDLib could not be loaded. Run `uv sync` to install the `tdjson` package "
    "(or point `tdjson_path` in config.json / the TGDL_TDJSON environment variable to a self-built TDLib)."
)


PATCHED_TDLIB_HELP = (
    "Sending files straight to the drive needs a TDLib build with `readFileRemotePart`; the "
    "library in use does not have it. Build it in ../tdlib-stream (`python build_tdjson.py`) and "
    'set "tdjson_path" in config.json (or the TGDL_TDJSON environment variable) to the built library.'
)


def drive_setup_help(client_path: Path) -> str:
    """What the user has to do once so tgdl may upload to their Google Drive."""
    return (
        "Google Drive is not set up yet. tgdl needs an OAuth client ID of your own:\n"
        "  1. Open https://console.cloud.google.com/ and create a project.\n"
        "  2. Enable the Google Drive API for it "
        "(https://console.cloud.google.com/flows/enableapi?apiid=drive.googleapis.com).\n"
        '  3. Menu > "Google Auth platform" > "Get started": app name, support e-mail, '
        'audience "External", contact e-mail, "Create". Then, under "Audience", add your own '
        'Google account as a test user. In "Testing" the login expires every 7 days; '
        '"Publish app" avoids that.\n'
        '  4. "Google Auth platform" > "Clients" > "Create client" > application type '
        '"Desktop app" > "Create", and download its JSON file.\n'
        f"  5. Save that file as {client_path}\n"
        "  6. Run `tgdl drive login` and approve the access in the browser.\n"
        "tgdl only asks for access to the files and folders it creates itself."
    )


def friendly_error(exc: BaseException) -> str | None:
    """User-facing message for known error types, or None for unexpected ones."""
    from tgdl.config import ConfigError
    from tgdl.remote.base import RemoteError

    if isinstance(exc, AppError):
        return str(exc)
    if isinstance(exc, RemoteError):
        return str(exc)
    if type(exc).__name__ == "PromptUnavailable":
        return (
            "This step needs an interactive terminal (Windows Terminal, cmd or PowerShell). "
            "Run tgdl there, or use command-line options such as `download CHAT --yes`."
        )
    if isinstance(exc, ConfigError):
        return f"Configuration problem: {exc}"
    try:
        from tgdl.tdlib.client import TdAuthError, TdError
    except Exception:  # pragma: no cover - broken tdlib package
        return None
    if isinstance(exc, TdAuthError):
        return f"Login failed: {exc.message}"
    if isinstance(exc, TdError):
        hint = ""
        if exc.code == 401:
            hint = " Your session is not authorized: run `tgdl login`."
        elif exc.code == 429 or exc.retry_after:
            hint = " Telegram is rate-limiting this account; wait a bit and try again."
        elif exc.code == 400 and "CHAT" in exc.message.upper():
            hint = " Check the chat id, and that this account is a member of the chat."
        return f"Telegram error {exc.code}: {exc.message}.{hint}"
    return None
