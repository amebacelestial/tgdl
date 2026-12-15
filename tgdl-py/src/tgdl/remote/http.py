"""Small blocking HTTP client (standard library only) for the cloud-storage back ends.

Requests run in worker threads (`asyncio.to_thread`); every thread keeps its own keep-alive
connection per host. Nothing is retried here except the classic keep-alive race (an idle
connection the server already closed) for requests the caller marks as safe to repeat:
upload protocols need to decide for themselves what to do after a broken request.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import ssl
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

#: An idle connection older than this is reopened instead of reused.
MAX_IDLE_SECONDS = 20.0
DEFAULT_TIMEOUT = 120.0
USER_AGENT = "tgdl"

_STALE_ERRORS = (
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
)


class TransportError(Exception):
    """The request did not produce an HTTP response (network down, timeout, reset...)."""


@dataclass(frozen=True)
class Response:
    status: int
    headers: Mapping[str, str] = field(default_factory=dict)  # header names in lower case
    body: bytes = b""

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    def json(self) -> Any:
        """The body as JSON; an empty or non-JSON body gives an empty dict."""
        if not self.body:
            return {}
        try:
            return json.loads(self.body)
        except ValueError:
            return {}

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


@dataclass
class _Connection:
    conn: http.client.HTTPConnection
    last_used: float
    used: bool = False


class Http:
    """Thread-safe: connections are per thread, the object itself holds no shared state."""

    def __init__(self, *, timeout: float = DEFAULT_TIMEOUT, user_agent: str = USER_AGENT) -> None:
        self.timeout = timeout
        self.user_agent = user_agent
        self._local = threading.local()
        self._ssl: ssl.SSLContext | None = None

    # ── connections ──

    def _pool(self) -> dict[tuple[str, str, int], _Connection]:
        pool = getattr(self._local, "pool", None)
        if pool is None:
            pool = self._local.pool = {}
        return pool

    def _connect(self, scheme: str, host: str, port: int) -> http.client.HTTPConnection:
        if scheme == "https":
            if self._ssl is None:
                self._ssl = ssl.create_default_context()
            return http.client.HTTPSConnection(host, port, timeout=self.timeout, context=self._ssl)
        return http.client.HTTPConnection(host, port, timeout=self.timeout)

    def _drop(self, key: tuple[str, str, int]) -> None:
        entry = self._pool().pop(key, None)
        if entry is not None:
            with contextlib.suppress(Exception):
                entry.conn.close()

    def close(self) -> None:
        """Close the calling thread's connections."""
        for key in list(self._pool()):
            self._drop(key)

    # ── requests ──

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        repeatable: bool | None = None,
    ) -> Response:
        """Send one request and read the whole response.

        `repeatable` (default: True for GET/HEAD/DELETE) allows one silent retry when a reused
        connection turns out to be dead. Raises `TransportError` when no response arrives.
        """
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https") or not parts.hostname:
            raise ValueError(f"unsupported URL: {url!r}")
        port = parts.port or (443 if scheme == "https" else 80)
        key = (scheme, parts.hostname, port)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        if repeatable is None:
            repeatable = method.upper() in ("GET", "HEAD", "DELETE")
        send_headers = {"User-Agent": self.user_agent, "Accept": "application/json"}
        send_headers.update(headers or {})
        if body is not None or method.upper() in ("POST", "PUT", "PATCH"):
            send_headers.setdefault("Content-Length", str(len(body or b"")))

        attempts = 2 if repeatable else 1
        for attempt in range(attempts):
            pool = self._pool()
            entry = pool.get(key)
            if entry is not None and time.monotonic() - entry.last_used > MAX_IDLE_SECONDS:
                self._drop(key)
                entry = None
            if entry is None:
                entry = pool[key] = _Connection(self._connect(scheme, parts.hostname, port), time.monotonic())
            reused = entry.used
            try:
                entry.conn.request(method.upper(), target, body=body, headers=send_headers)
                raw = entry.conn.getresponse()
                data = raw.read()
            except _STALE_ERRORS as exc:
                self._drop(key)
                if reused and attempt + 1 < attempts:
                    continue
                raise TransportError(f"{type(exc).__name__}: {exc}") from exc
            except (OSError, http.client.HTTPException) as exc:
                self._drop(key)
                raise TransportError(f"{type(exc).__name__}: {exc}") from exc
            entry.used = True
            entry.last_used = time.monotonic()
            response = Response(raw.status, {k.lower(): v for k, v in raw.getheaders()}, data)
            if raw.will_close:
                self._drop(key)
            return response
        raise TransportError("request was not sent")  # pragma: no cover - loop always returns/raises


__all__ = ["DEFAULT_TIMEOUT", "Http", "Response", "TransportError"]
