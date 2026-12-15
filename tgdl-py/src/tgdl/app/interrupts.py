"""Ctrl+C routing: `Interrupts` hands SIGINT to whatever is running."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import threading
from collections.abc import Callable, Iterator
from typing import Any

log = logging.getLogger("tgdl.app")


# ─── Ctrl+C routing ───────────────────────────────────────────


class Interrupts:
    """Routes Ctrl+C (SIGINT) to whatever is running.

    Handlers pushed with `handler()` get the first chance (a download cancels gracefully on
    the first press); otherwise the main task is cancelled, which the menu turns into "back
    to the menu" and the CLI into exit code 130. Prompts are not affected: questionary reads
    Ctrl+C as a key and raises `PromptCancelled` itself.
    """

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[Any] | None = None
        self._handlers: list[Callable[[], bool]] = []
        self._at_once: list[Callable[[], bool]] = []
        self._previous: Any = None
        self._installed = False
        self._pending_cancels = 0

    def install(self) -> None:
        """Take over SIGINT for the running task (main thread only; no-op elsewhere)."""
        self._loop = asyncio.get_running_loop()
        self._task = asyncio.current_task()
        if threading.current_thread() is not threading.main_thread():
            return
        try:
            self._previous = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, self._on_signal)
            self._installed = True
        except (ValueError, OSError):  # pragma: no cover - unusual embedding
            self._installed = False

    def uninstall(self) -> None:
        if self._installed:
            with contextlib.suppress(ValueError, OSError, TypeError):
                signal.signal(signal.SIGINT, self._previous or signal.default_int_handler)
            self._installed = False

    def _on_signal(self, signum: int, frame: Any) -> None:
        for fn in reversed(self._at_once):
            if fn():
                return
        loop = self._loop
        if loop is None or loop.is_closed():
            raise KeyboardInterrupt
        loop.call_soon_threadsafe(self.dispatch)

    def dispatch(self) -> None:
        """Handle one Ctrl+C press (called in the event loop)."""
        for handler in reversed(self._handlers):
            try:
                if handler():
                    return
            except Exception:  # pragma: no cover - a handler must not break Ctrl+C
                log.exception("interrupt handler failed")
        if self._task is not None and not self._task.done():
            self._pending_cancels += 1
            self._task.cancel()

    def consume(self) -> bool:
        """Call in `except CancelledError`: True when the cancellation came from Ctrl+C.

        It is then acknowledged (the task is un-cancelled) so the caller may carry on.
        """
        if self._pending_cancels <= 0:
            return False
        self._pending_cancels -= 1
        task = asyncio.current_task()
        if task is not None:
            task.uncancel()
        return True

    @contextlib.contextmanager
    def at_once(self, fn: Callable[[], bool]) -> Iterator[None]:
        """While synchronous work blocks the event loop (where `handler`s run), give `fn` each
        Ctrl+C as it is pressed: it is called by the signal handler, in the main thread, and
        returns True when it took the press (which then goes no further). `fn` must only take
        note, as a flag the work looks at."""
        self._at_once.append(fn)
        try:
            yield
        finally:
            self._at_once.remove(fn)

    @contextlib.contextmanager
    def handler(self, fn: Callable[[], bool]) -> Iterator[None]:
        """Give `fn` the first chance at Ctrl+C while the block runs; it returns True if handled."""
        self._handlers.append(fn)
        try:
            yield
        finally:
            self._handlers.remove(fn)
