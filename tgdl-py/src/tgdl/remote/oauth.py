"""OAuth 2.0 for installed apps (loopback redirect + PKCE), without any SDK.

The user's own OAuth client (a "Desktop app" client created in the Google Cloud console) is
read from a ``client_secret.json`` file; the login opens the system browser, receives the
authorization code on ``http://127.0.0.1:<port>`` and stores the tokens in a JSON file next
to it. Both files are secrets and live under ``data/`` (never committed, never logged).

`Credentials` hands out access tokens and refreshes them when they are about to expire.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import logging
import os
import secrets
import threading
import time
import webbrowser
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from tgdl.remote.base import RemoteAuthError, RemoteError
from tgdl.remote.http import Http, TransportError

log = logging.getLogger(__name__)

GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
#: Access only to the files and folders tgdl itself creates (Google classifies it as non-sensitive).
SCOPE_DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"

#: Refresh the access token this many seconds before it expires.
EXPIRY_MARGIN = 120
LOGIN_TIMEOUT = 300.0

_DONE_PAGE = (
    "<!doctype html><meta charset='utf-8'><title>tgdl</title>"
    "<body style='font-family:sans-serif;margin:3em'><h2>{title}</h2><p>{text}</p></body>"
)


# ─── Files ────────────────────────────────────────────────────


@dataclass(frozen=True)
class ClientSecrets:
    client_id: str
    client_secret: str = ""
    auth_uri: str = GOOGLE_AUTH_URI
    token_uri: str = GOOGLE_TOKEN_URI

    @classmethod
    def load(cls, path: Path) -> ClientSecrets:
        """Read Google's ``client_secret*.json`` download (the "installed"/Desktop app kind)."""
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            raise RemoteAuthError(f"OAuth client file not found: {path}") from None
        except (OSError, ValueError) as exc:
            raise RemoteAuthError(f"Cannot read the OAuth client file {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise RemoteAuthError(f"{path} is not an OAuth client file.")
        section = data.get("installed")
        if not isinstance(section, dict):
            kind = "a 'Web application' client" if "web" in data else "not an OAuth client file"
            raise RemoteAuthError(
                f"{path} is {kind}. Create an OAuth client of type 'Desktop app' and download its JSON."
            )
        client_id = str(section.get("client_id") or "").strip()
        if not client_id:
            raise RemoteAuthError(f"{path} has no client_id.")
        return cls(
            client_id=client_id,
            client_secret=str(section.get("client_secret") or ""),
            auth_uri=str(section.get("auth_uri") or GOOGLE_AUTH_URI),
            token_uri=str(section.get("token_uri") or GOOGLE_TOKEN_URI),
        )


@dataclass
class Token:
    access_token: str = ""
    refresh_token: str = ""
    expires_at: float = 0.0  # unix time
    scope: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": self.expires_at,
            "scope": self.scope,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Token:
        return cls(
            access_token=str(data.get("access_token") or ""),
            refresh_token=str(data.get("refresh_token") or ""),
            expires_at=float(data.get("expires_at") or 0.0),
            scope=str(data.get("scope") or ""),
        )

    @classmethod
    def from_response(cls, data: dict[str, Any], *, previous: Token | None = None) -> Token:
        """Token from a token-endpoint answer (a refresh answer keeps the old refresh token)."""
        return cls(
            access_token=str(data.get("access_token") or ""),
            refresh_token=str(data.get("refresh_token") or (previous.refresh_token if previous else "")),
            expires_at=time.time() + float(data.get("expires_in") or 0),
            scope=str(data.get("scope") or (previous.scope if previous else "")),
        )


class TokenStore:
    """The saved tokens (a JSON file). Missing or unreadable means "not logged in"."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> Token | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        try:
            token = Token.from_dict(data)
        except (TypeError, ValueError, OverflowError):  # an expiry that is not a number
            return None
        return token if token.refresh_token or token.access_token else None

    def save(self, token: Token) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            tmp.write_text(json.dumps(token.to_dict(), indent=1), encoding="utf-8")
            with contextlib.suppress(OSError):
                os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def delete(self) -> bool:
        try:
            self.path.unlink()
            return True
        except FileNotFoundError:
            return False


# ─── Token endpoint ───────────────────────────────────────────


def _token_request(http: Http, secrets_: ClientSecrets, fields: dict[str, str]) -> dict[str, Any]:
    body = {"client_id": secrets_.client_id, **fields}
    if secrets_.client_secret:
        body["client_secret"] = secrets_.client_secret
    try:
        response = http.request(
            "POST",
            secrets_.token_uri,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=urlencode(body).encode(),
        )
    except TransportError as exc:
        raise RemoteError(f"Could not reach the authorization server: {exc}") from exc
    data = response.json()
    if not isinstance(data, dict):
        data = {}
    if response.ok and data.get("access_token"):
        return data
    error = str(data.get("error") or f"HTTP {response.status}")
    detail = str(data.get("error_description") or "")
    message = f"{error}: {detail}" if detail else error
    if error in ("invalid_grant", "invalid_client", "unauthorized_client", "access_denied"):
        raise RemoteAuthError(f"Authorization refused ({message}).")
    raise RemoteError(f"The authorization server answered {message}.")


class Credentials:
    """Access tokens for API calls, refreshed on demand. Safe to use from several threads."""

    def __init__(self, secrets_: ClientSecrets, store: TokenStore, http: Http | None = None) -> None:
        self.secrets = secrets_
        self.store = store
        self.http = http or Http()
        self._lock = threading.Lock()
        self._token: Token | None = None

    @property
    def logged_in(self) -> bool:
        token = self._token or self.store.load()
        return bool(token and token.refresh_token)

    def access_token(self) -> str:
        """A valid access token (refreshing it first when needed). Raises `RemoteAuthError`."""
        with self._lock:
            token = self._token or self.store.load()
            if token is None or not token.refresh_token:
                raise RemoteAuthError("Not logged in to the drive. Run `tgdl drive login` first.")
            if not token.access_token or token.expires_at - time.time() < EXPIRY_MARGIN:
                token = self._refresh(token)
            self._token = token
            return token.access_token

    def invalidate(self) -> None:
        """Forget the current access token (the server rejected it); the next call refreshes."""
        with self._lock:
            token = self._token or self.store.load()
            if token is not None:
                token.access_token = ""
                self._token = token

    def _refresh(self, token: Token) -> Token:
        try:
            data = _token_request(
                self.http, self.secrets, {"grant_type": "refresh_token", "refresh_token": token.refresh_token}
            )
        except RemoteAuthError as exc:
            raise RemoteAuthError(
                f"The saved drive login no longer works ({exc}). Run `tgdl drive login` again."
            ) from exc
        fresh = Token.from_response(data, previous=token)
        self.store.save(fresh)
        log.debug("Drive access token refreshed")
        return fresh


# ─── Interactive login ────────────────────────────────────────


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class _CallbackServer(HTTPServer):
    result: dict[str, str] | None = None
    expected_state = ""


class _CallbackHandler(BaseHTTPRequestHandler):
    server: _CallbackServer

    def do_GET(self) -> None:
        query = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        if "code" not in query and "error" not in query:
            self._page(404, "Nothing here", "This address only receives the login answer.")
            return
        if query.get("state") != self.server.expected_state:
            self._page(400, "Login not completed", "The answer did not match this login attempt.")
            return
        self.server.result = query
        if "code" in query:
            self._page(200, "tgdl is connected", "You can close this tab and go back to tgdl.")
        else:
            self._page(200, "Login not completed", "Access was not granted. You can close this tab.")

    def _page(self, status: int, title: str, text: str) -> None:
        body = _DONE_PAGE.format(title=title, text=text).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:  # the query string holds the code
        return


def authorize(
    secrets_: ClientSecrets,
    *,
    scopes: Sequence[str] = (SCOPE_DRIVE_FILE,),
    http: Http | None = None,
    open_browser: Callable[[str], Any] | None = webbrowser.open,
    on_url: Callable[[str], None] | None = None,
    timeout: float = LOGIN_TIMEOUT,
    cancelled: threading.Event | None = None,
) -> Token:
    """Run the browser login and return the tokens (blocking; call it from a worker thread).

    `on_url` receives the authorization URL (to show it when the browser cannot be opened).
    Raises `RemoteAuthError` when access is denied, the wait times out or it is cancelled.
    """
    http = http or Http()
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(24)
    server = _CallbackServer(("127.0.0.1", 0), _CallbackHandler)
    server.expected_state = state
    server.timeout = 0.5
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        url = (
            secrets_.auth_uri
            + "?"
            + urlencode(
                {
                    "client_id": secrets_.client_id,
                    "redirect_uri": redirect_uri,
                    "response_type": "code",
                    "scope": " ".join(scopes),
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": state,
                    "access_type": "offline",
                }
            )
        )
        if on_url is not None:
            on_url(url)
        if open_browser is not None:
            try:
                open_browser(url)
            except Exception:
                log.debug("Could not open the browser", exc_info=True)
        deadline = time.monotonic() + timeout
        while server.result is None:
            if cancelled is not None and cancelled.is_set():
                raise RemoteAuthError("Login cancelled.")
            if time.monotonic() > deadline:
                raise RemoteAuthError("Login timed out: no answer from the browser.")
            server.handle_request()
        result = server.result
    finally:
        server.server_close()
    if "code" not in result:
        raise RemoteAuthError(f"Access was not granted ({result.get('error', 'unknown error')}).")
    data = _token_request(
        http,
        secrets_,
        {
            "grant_type": "authorization_code",
            "code": result["code"],
            "code_verifier": verifier,
            "redirect_uri": redirect_uri,
        },
    )
    token = Token.from_response(data)
    if not token.refresh_token:
        raise RemoteAuthError("The authorization server did not return a refresh token.")
    return token


__all__ = [
    "GOOGLE_AUTH_URI",
    "GOOGLE_TOKEN_URI",
    "SCOPE_DRIVE_FILE",
    "ClientSecrets",
    "Credentials",
    "Token",
    "TokenStore",
    "authorize",
]
