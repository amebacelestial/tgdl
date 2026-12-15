"""`App`, the session object: the last of its layers, with running a session."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from rich.markup import escape

from tgdl.app.drive_moves import AppDriveMoves
from tgdl.app.errors import EXIT_ERROR, EXIT_INTERRUPTED, EXIT_OK, AmbiguousChatError, friendly_error

log = logging.getLogger("tgdl.app")


# ─── App ──────────────────────────────────────────────────────


class App(AppDriveMoves):
    """Session state: settings, the TDLib client, logging and interrupt routing."""

    # ─── running ──────────────────────────────────────────────

    async def __aenter__(self) -> App:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def print_error(self, exc: BaseException) -> int:
        """Print a friendly message for `exc`; returns the exit code to use."""
        message = friendly_error(exc)
        if message is None:
            # The traceback goes to the session log (and to the console with --verbose only).
            log.debug("Unexpected error", exc_info=exc)
            self.console.print(
                f"[bold red]Unexpected error:[/bold red] {type(exc).__name__}: {escape(str(exc))}"
            )
            if self.verbose:
                pass
            elif self.log_path:
                self.console.print(
                    f"[dim]Details in {escape(str(self.log_path))} (or run with --verbose).[/dim]"
                )
            else:
                self.console.print("[dim]Run with --verbose for details.[/dim]")
            return EXIT_ERROR
        log.info("User-facing error: %s", message)
        self.console.print(f"[bold red]Error:[/bold red] {escape(message)}")
        if isinstance(exc, AmbiguousChatError):
            for chat in exc.matches[:30]:
                self.console.print(f"  {chat.id:>16}  {escape(chat.title)}  [dim]\\[{chat.kind}][/dim]")
            if len(exc.matches) > 30:
                self.console.print(f"  … and {len(exc.matches) - 30} more")
        return getattr(exc, "exit_code", EXIT_ERROR)

    async def run(self, main: Callable[[App], Any]) -> int:
        """Run `main(app)` with Ctrl+C routing and friendly errors; always closes the client."""
        from tgdl.app.hooks import finish_hooks
        from tgdl.ui.prompts import PromptCancelled

        self.interrupts.install()
        stopped = False  # stopped at once (Ctrl+C that reached the session): hooks too
        try:
            result = await main(self)
            return int(result or EXIT_OK)
        except asyncio.CancelledError:
            stopped = True
            if not self.interrupts.consume():
                raise
            self.console.print("[yellow]Interrupted.[/yellow]")
            return EXIT_INTERRUPTED
        except PromptCancelled:
            self.console.print("[yellow]Cancelled.[/yellow]")
            return EXIT_INTERRUPTED
        except Exception as exc:
            return self.print_error(exc)
        finally:
            self.screen.flush()  # what was still waiting for a next page
            await finish_hooks(self, stop=stopped)  # while Ctrl+C is still routed here
            self.interrupts.uninstall()
            try:
                await self.close()
            finally:
                if self.log_path is not None:
                    log.info("tgdl session finished")
