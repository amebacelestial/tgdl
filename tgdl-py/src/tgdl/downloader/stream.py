"""A Telegram file as an ordered stream of bytes, read with ``readFileRemotePart``.

Parts of 1 MiB are requested a few at a time (`window`) and yielded strictly in file
order, so the consumer can forward them to a cloud upload, or append them to a file, while
later parts are still on their way. Nothing is written to disk here and at most `window`
parts are held in memory.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncGenerator, Callable
from typing import TYPE_CHECKING

from tgdl.downloader.manager import flood_wait_seconds
from tgdl.tdlib.api import REMOTE_PART_SIZE
from tgdl.tdlib.client import TdError

if TYPE_CHECKING:
    from tgdl.tdlib.api import TdApi

log = logging.getLogger(__name__)

PART_SIZE = REMOTE_PART_SIZE
#: Part requests kept in flight per file.
DEFAULT_WINDOW = 8
#: Retries of one part after a timeout or a server-side error.
PART_RETRIES = 4
#: Flood waits one part sits through before giving up.
MAX_FLOOD_WAITS = 10
BACKOFF_BASE = 1.0
BACKOFF_MAX = 30.0

_TRANSIENT_CODES = frozenset({408, 500, 502, 503, 504})


async def _sleep(seconds: float) -> None:
    """Indirection so tests can skip real waits."""
    await asyncio.sleep(seconds)


def _is_refusal(exc: TdError) -> bool:
    """A file kept on a CDN is never served by the reader: asking again changes nothing."""
    return "CDN" in exc.message


async def read_part(api: TdApi, file_id: int, offset: int) -> bytes:
    """One part, waiting out flood waits and retrying transient failures."""
    failures = 0
    flood_waits = 0
    while True:
        try:
            return await api.read_remote_part(file_id, offset, PART_SIZE)
        except TdError as exc:
            wait = flood_wait_seconds(exc)
            if wait is not None and flood_waits < MAX_FLOOD_WAITS:
                flood_waits += 1
                log.warning("Flood wait %ss while reading file %s at %d", wait, file_id, offset)
                await _sleep(max(wait, 1))
                continue
            if exc.code in _TRANSIENT_CODES and not _is_refusal(exc) and failures < PART_RETRIES:
                failures += 1
                delay = min(BACKOFF_BASE * 2 ** (failures - 1), BACKOFF_MAX)
                log.info("Reading file %s at %d failed (%s); retry in %.0fs", file_id, offset, exc, delay)
                await _sleep(delay)
                continue
            raise


async def read_file(
    api: TdApi,
    file_id: int,
    size: int,
    *,
    window: int | Callable[[], int] = DEFAULT_WINDOW,
    start: int = 0,
) -> AsyncGenerator[bytes]:
    """Yield the bytes `start .. size-1` of a file in order, in parts of up to `PART_SIZE`.

    `start` is a multiple of `PART_SIZE` (an interrupted download continues from there).
    `window` is how many part requests are kept in flight; a callable is asked again before
    every request, so the share of one file can change while other files start and finish.

    Raises `TdError` when a part cannot be read or comes back with the wrong length (the
    file changed, or the announced size was wrong).
    """
    if size <= 0:
        raise TdError(400, f"File {file_id} has no known size; it cannot be streamed")
    if start < 0 or start % PART_SIZE:
        raise ValueError(f"start must be a multiple of {PART_SIZE}, got {start}")
    limit = window if callable(window) else (lambda: window)
    pending: deque[tuple[int, asyncio.Task[bytes]]] = deque()
    next_offset = start
    try:
        while next_offset < size or pending:
            while next_offset < size and len(pending) < max(1, limit()):
                task = asyncio.create_task(read_part(api, file_id, next_offset))
                pending.append((next_offset, task))
                next_offset += PART_SIZE
            offset, task = pending[0]
            data = await task
            pending.popleft()
            expected = min(PART_SIZE, size - offset)
            if len(data) != expected:
                raise TdError(
                    500, f"File {file_id}: got {len(data)} bytes at offset {offset}, expected {expected}"
                )
            yield data
    finally:
        for _, task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*(task for _, task in pending), return_exceptions=True)


__all__ = ["DEFAULT_WINDOW", "PART_SIZE", "read_file", "read_part"]
