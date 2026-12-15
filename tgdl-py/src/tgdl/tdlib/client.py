"""Asynchronous TDLib client.

One background thread per binding calls ``td_receive`` (the call is global across clients and
must only ever be made from a single thread) and hands every object to the asyncio loop of the
client it belongs to with ``call_soon_threadsafe``. Requests are matched with their responses
through ``@extra``; everything else is an update dispatched to handlers registered by type.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import re
import threading
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol, Self

from tgdl.tdlib.tdjson import TdJson, load_binding

log = logging.getLogger(__name__)

#: Seconds each ``td_receive`` call blocks; bounds how long the receive thread takes to stop.
RECEIVE_TIMEOUT = 0.5
#: Seconds :meth:`TdClient.close` waits for ``authorizationStateClosed``.
CLOSE_TIMEOUT = 30.0
#: How many times a prompt is repeated after an "invalid value" answer before giving up.
MAX_AUTH_ATTEMPTS = 5
#: Maximum size of the TDLib log file before TDLib rotates it.
LOG_MAX_FILE_SIZE = 10 * 1024 * 1024

_RETRY_AFTER_RE = re.compile(r"(?:retry after|FLOOD_WAIT_)\s*(\d+)", re.IGNORECASE)

#: Every request tgdl sends to TDLib. Each one sets up or authorizes the session, reads, or
#: downloads a file; none joins or leaves a chat, sends anything from the account, or marks
#: anything as read or opened. `TdClient` refuses any other request before it reaches TDLib,
#: so a request added anywhere in the program must be added here, on purpose.
REQUESTS = frozenset(
    {
        # the session
        *("getOption", "setTdlibParameters", "setAuthenticationPhoneNumber", "checkAuthenticationCode"),
        *("checkAuthenticationPassword", "setAuthenticationEmailAddress", "checkAuthenticationEmailCode"),
        *("getMe", "close"),
        # chats and messages
        *("loadChats", "getChats", "getChat", "getSupergroup", "getUser", "getForumTopics"),
        *("getChatHistory", "getMessage", "searchChatMessages"),
        # usernames and links
        *("searchPublicChat", "getInternalLinkType", "getMessageLinkInfo", "checkChatInviteLink"),
        # files
        *("downloadFile", "cancelDownloadFile", "readFileRemotePart"),
    }
)


class TdError(Exception):
    """An ``error`` object returned by TDLib (or a client-side failure with a TDLib-like code)."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(code, message)
        self.code = code
        self.message = message

    def __str__(self) -> str:
        return f"{self.message} (code {self.code})"

    @property
    def retry_after(self) -> int | None:
        """Seconds to wait for a flood-wait error ("Too Many Requests: retry after N"), else None."""
        m = _RETRY_AFTER_RE.search(self.message)
        if m:
            return int(m.group(1))
        return None


class TdAuthError(TdError):
    """Authorization cannot be completed (unsupported state, too many invalid answers...)."""

    def __init__(self, message: str, code: int = 401) -> None:
        super().__init__(code, message)


class AuthHandler(Protocol):
    """Interactive answers for the TDLib authorization flow (implemented by the UI)."""

    async def phone_number(self) -> str: ...

    async def code(self) -> str: ...

    async def password(self, hint: str) -> str: ...

    async def email_address(self) -> str: ...

    async def email_code(self) -> str: ...

    def notify(self, message: str) -> None: ...


UpdateHandler = Callable[[dict[str, Any]], None]


# ─── Receive loop (one thread per binding) ────────────────────


class _Receiver:
    """Owns the single thread that calls ``td_receive`` for one binding."""

    def __init__(self, binding: TdJson) -> None:
        self.binding = binding
        self._clients: dict[int, TdClient] = {}
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def register(self, client_id: int, client: TdClient) -> None:
        with self._lock:
            self._clients[client_id] = client
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="tdlib-receive", daemon=True)
                self._thread.start()

    def unregister(self, client_id: int) -> threading.Thread | None:
        """Forget a client; returns the thread if it is going to stop (no clients left)."""
        with self._lock:
            self._clients.pop(client_id, None)
            return self._thread if not self._clients else None

    def _run(self) -> None:
        log.debug("TDLib receive thread started")
        while True:
            with self._lock:
                if not self._clients:
                    self._thread = None
                    break
            try:
                raw = self.binding.td_receive(RECEIVE_TIMEOUT)
            except Exception:  # pragma: no cover - defensive: never let the thread die silently
                log.exception("td_receive failed")
                continue
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                log.warning("Undecodable TDLib object: %r", raw[:200])
                continue
            if not isinstance(obj, dict):
                continue
            client_id = obj.pop("@client_id", None)
            with self._lock:
                client = self._clients.get(client_id) if isinstance(client_id, int) else None
            if client is None:
                log.debug("Dropping %s for unknown client %s", obj.get("@type"), client_id)
                continue
            client._deliver(obj)
        log.debug("TDLib receive thread stopped")


_receivers: dict[int, _Receiver] = {}
_receivers_lock = threading.Lock()


def _receiver_for(binding: TdJson) -> _Receiver:
    with _receivers_lock:
        receiver = _receivers.get(id(binding))
        if receiver is None or receiver.binding is not binding:
            receiver = _Receiver(binding)
            _receivers[id(binding)] = receiver
        return receiver


# ─── Client ───────────────────────────────────────────────────


class TdClient:
    """A TDLib client bound to one database directory.

    Typical use::

        async with TdClient(api_id, api_hash, db_dir, files_dir) as client:
            await client.start(auth_handler)
            me = await client.invoke({"@type": "getMe"})
    """

    def __init__(
        self,
        api_id: int,
        api_hash: str,
        db_dir: Path,
        files_dir: Path,
        tdjson_path: Path | None = None,
        verbosity: int = 1,
        binding: TdJson | None = None,
    ) -> None:
        self.api_id = api_id
        self.api_hash = api_hash
        self.db_dir = Path(db_dir)
        self.files_dir = Path(files_dir)
        self.tdjson_path = tdjson_path
        self.verbosity = verbosity
        #: TDLib's own log file (``setLogStream``).
        self.log_file = self.db_dir.parent / "tdlib.log"

        self._binding = binding
        self._receiver: _Receiver | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client_id: int | None = None
        self._extra = itertools.count(1)
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._handlers: dict[str, list[UpdateHandler]] = {}

        self._auth_state: dict[str, Any] | None = None
        self._auth_version = 0
        self._auth_changed: asyncio.Event | None = None
        self._closed_event: asyncio.Event | None = None
        self._closed = False

    # ── properties ──

    @property
    def authorization_state(self) -> str | None:
        """``@type`` of the latest authorization state (e.g. ``"authorizationStateReady"``)."""
        return self._auth_state.get("@type") if self._auth_state else None

    @property
    def is_ready(self) -> bool:
        return self.authorization_state == "authorizationStateReady"

    @property
    def is_closed(self) -> bool:
        return self._closed

    # ── lifecycle ──

    def _ensure_created(self) -> None:
        if self._closed:
            raise TdError(500, "TDLib client is closed")
        if self._client_id is not None:
            return
        self._loop = asyncio.get_running_loop()
        self._auth_changed = asyncio.Event()
        self._closed_event = asyncio.Event()
        if self._binding is None:
            self._binding = load_binding(self.tdjson_path)
        self._configure_logging(self._binding)
        self._receiver = _receiver_for(self._binding)
        self._client_id = self._binding.td_create_client_id()
        self._receiver.register(self._client_id, self)
        log.debug("Created TDLib client %s", self._client_id)
        # TDLib instantiates the client on its first request; this one also reveals the version.
        self._send({"@type": "getOption", "name": "version"})

    def _configure_logging(self, binding: TdJson) -> None:
        """Send TDLib's log to a file next to the database, never to the console."""
        try:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            log.warning("Cannot create the TDLib log directory %s: %s", self.log_file.parent, e)
        requests: list[dict[str, Any]] = [
            {
                "@type": "setLogStream",
                "log_stream": {
                    "@type": "logStreamFile",
                    "path": str(self.log_file.resolve()),
                    "max_file_size": LOG_MAX_FILE_SIZE,
                    "redirect_stderr": False,
                },
            },
            {"@type": "setLogVerbosityLevel", "new_verbosity_level": self.verbosity},
        ]
        for request in requests:
            raw = binding.td_execute(json.dumps(request).encode("utf-8"))
            result = json.loads(raw) if raw else None
            if isinstance(result, dict) and result.get("@type") == "error":
                log.warning("TDLib %s failed: %s", request["@type"], result.get("message"))

    async def start(self, auth: AuthHandler) -> None:
        """Drive the authorization state machine; returns once TDLib is ready.

        Raises:
            TdAuthError: unsupported state (registration, premium purchase...), too many invalid
                answers, or TDLib closed during authorization.
            TdError: any other TDLib error during authorization.
        """
        self._ensure_created()
        assert self._auth_changed is not None
        handled_version = 0
        while True:
            while self._auth_version == handled_version:
                self._auth_changed.clear()
                await self._auth_changed.wait()
            handled_version = self._auth_version
            state = self._auth_state or {}
            kind = state.get("@type", "")
            log.debug("Authorization state: %s", kind)
            if kind == "authorizationStateReady":
                return
            try:
                await self._handle_auth_state(kind, state, auth)
            except TdError as e:
                if self._closed and not isinstance(e, TdAuthError):
                    raise self._closed_during_auth() from e
                raise

    def _closed_during_auth(self) -> TdAuthError:
        return TdAuthError(
            f"TDLib closed during authorization (is the database in use by another process? "
            f"see {self.log_file})",
            code=500,
        )

    async def _handle_auth_state(self, kind: str, state: dict[str, Any], auth: AuthHandler) -> None:
        match kind:
            case "authorizationStateWaitTdlibParameters":
                await self.invoke(self._tdlib_parameters())
            case "authorizationStateWaitPhoneNumber":
                await self._ask_until_valid(
                    auth,
                    auth.phone_number,
                    lambda v: {"@type": "setAuthenticationPhoneNumber", "phone_number": v.strip()},
                    invalid={"PHONE_NUMBER_INVALID", "PHONE_NUMBER_EMPTY"},
                    retry_text="Invalid phone number, please try again.",
                )
            case "authorizationStateWaitCode":
                auth.notify(_describe_code_info(state.get("code_info")))
                await self._ask_until_valid(
                    auth,
                    auth.code,
                    lambda v: {"@type": "checkAuthenticationCode", "code": v.strip()},
                    invalid={"PHONE_CODE_INVALID", "PHONE_CODE_EMPTY"},
                    retry_text="Invalid code, please try again.",
                )
            case "authorizationStateWaitPassword":
                hint = str(state.get("password_hint") or "")

                async def ask_password() -> str:
                    return await auth.password(hint)

                await self._ask_until_valid(
                    auth,
                    ask_password,
                    lambda v: {"@type": "checkAuthenticationPassword", "password": v},
                    invalid={"PASSWORD_HASH_INVALID"},
                    retry_text="Wrong password, please try again.",
                )
            case "authorizationStateWaitEmailAddress":
                await self._ask_until_valid(
                    auth,
                    auth.email_address,
                    lambda v: {"@type": "setAuthenticationEmailAddress", "email_address": v.strip()},
                    invalid={"EMAIL_INVALID", "EMAIL_NOT_ALLOWED"},
                    retry_text="Invalid email address, please try again.",
                )
            case "authorizationStateWaitEmailCode":
                await self._ask_until_valid(
                    auth,
                    auth.email_code,
                    lambda v: {
                        "@type": "checkAuthenticationEmailCode",
                        "code": {"@type": "emailAddressAuthenticationCode", "code": v.strip()},
                    },
                    invalid={"EMAIL_CODE_INVALID", "CODE_INVALID"},
                    retry_text="Invalid email code, please try again.",
                )
            case "authorizationStateWaitOtherDeviceConfirmation":
                auth.notify(f"Confirm this login on another device: {state.get('link', '')}")
            case "authorizationStateWaitRegistration":
                raise TdAuthError(
                    "This phone number has no Telegram account. Sign up with an official Telegram "
                    "app first, then log in here."
                )
            case "authorizationStateWaitPremiumPurchase":
                raise TdAuthError(
                    "Telegram requires a Premium purchase to log in with this number; "
                    "this is not supported. Log in with an official app first."
                )
            case "authorizationStateLoggingOut" | "authorizationStateClosing":
                pass  # wait for the next state
            case "authorizationStateClosed":
                raise self._closed_during_auth()
            case _:
                raise TdAuthError(f"Unsupported authorization state: {kind or '(none)'}")

    async def _ask_until_valid(
        self,
        auth: AuthHandler,
        ask: Callable[[], Any],
        build: Callable[[str], dict[str, Any]],
        *,
        invalid: set[str],
        retry_text: str,
    ) -> None:
        for _attempt in range(MAX_AUTH_ATTEMPTS):
            value = await ask()
            try:
                await self.invoke(build(value))
                return
            except TdError as e:
                if e.message not in invalid:
                    raise
                auth.notify(retry_text)
        raise TdAuthError(f"Too many invalid answers ({MAX_AUTH_ATTEMPTS}); giving up.")

    def _tdlib_parameters(self) -> dict[str, Any]:
        # Same values as the `tdl` defaults used by the Node version, so an imported session
        # keeps working.
        self.db_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
        return {
            "@type": "setTdlibParameters",
            "use_test_dc": False,
            "database_directory": str(self.db_dir.resolve()),
            "files_directory": str(self.files_dir.resolve()),
            "database_encryption_key": "",
            "use_file_database": True,
            "use_chat_info_database": True,
            "use_message_database": True,
            "use_secret_chats": False,
            "api_id": self.api_id,
            "api_hash": self.api_hash,
            "system_language_code": "en",
            "device_model": "Unknown device",
            "system_version": "Unknown",
            "application_version": "1.0",
        }

    async def close(self) -> None:
        """Close TDLib (waits for ``authorizationStateClosed``) and stop the receive thread."""
        if self._client_id is None or self._receiver is None:
            self._closed = True
            return
        assert self._closed_event is not None
        if not self._closed:
            try:
                self._send({"@type": "close"})
            except Exception as e:  # pragma: no cover - defensive
                log.warning("Sending close to TDLib failed: %s", e)
            try:
                await asyncio.wait_for(self._closed_event.wait(), CLOSE_TIMEOUT)
            except TimeoutError:
                log.warning("TDLib did not report authorizationStateClosed within %.0fs", CLOSE_TIMEOUT)
            self._mark_closed()
        thread = self._receiver.unregister(self._client_id)
        if thread is not None and thread is not threading.current_thread():
            await asyncio.to_thread(thread.join, RECEIVE_TIMEOUT * 4 + 1)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    # ── requests ──

    def _send(self, request: dict[str, Any]) -> None:
        assert self._binding is not None and self._client_id is not None
        if request.get("@type") not in REQUESTS:
            raise TdError(500, f"tgdl does not send {request.get('@type')!r} to Telegram (see REQUESTS)")
        self._binding.td_send(self._client_id, json.dumps(request, ensure_ascii=False).encode("utf-8"))

    async def invoke(self, request: dict[str, Any], timeout: float | None = 60) -> dict[str, Any]:
        """Send a request and wait for its response.

        Raises:
            TdError: TDLib answered with an ``error`` object, the client is/was closed, or the
                request timed out (code 408).
        """
        self._ensure_created()
        assert self._loop is not None
        extra = f"tgdl:{next(self._extra)}"
        future: asyncio.Future[dict[str, Any]] = self._loop.create_future()
        self._pending[extra] = future
        payload = dict(request)
        payload["@extra"] = extra
        try:
            self._send(payload)
            if timeout is None:
                response = await future
            else:
                response = await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise TdError(408, f"{request.get('@type')}: no response within {timeout:g}s") from None
        finally:
            self._pending.pop(extra, None)
        if response.get("@type") == "error":
            raise TdError(int(response.get("code", 0) or 0), str(response.get("message", "")))
        return response

    # ── updates ──

    def on_update(self, type_: str, handler: UpdateHandler) -> Callable[[], None]:
        """Call ``handler(update)`` for every update of ``type_`` (``"*"`` = all updates).

        Handlers run on the event loop thread and must not block. Returns an unsubscribe function.
        """
        self._handlers.setdefault(type_, []).append(handler)

        def unsubscribe() -> None:
            handlers = self._handlers.get(type_)
            if handlers and handler in handlers:
                handlers.remove(handler)

        return unsubscribe

    # ── dispatch (receive thread → loop) ──

    def _deliver(self, obj: dict[str, Any]) -> None:
        """Called from the receive thread."""
        loop = self._loop
        if loop is None:
            return
        try:
            loop.call_soon_threadsafe(self._dispatch, obj)
        except RuntimeError:  # loop closed
            log.debug("Event loop closed; dropping %s", obj.get("@type"))

    def _dispatch(self, obj: dict[str, Any]) -> None:
        """Runs on the event loop."""
        extra = obj.pop("@extra", None)
        if extra is not None:
            future = self._pending.get(str(extra))
            if future is not None and not future.done():
                future.set_result(obj)
            return
        kind = obj.get("@type", "")
        if kind == "updateAuthorizationState":
            self._on_auth_state(obj.get("authorization_state") or {})
        for key in (kind, "*"):
            for handler in list(self._handlers.get(key, ())):
                try:
                    handler(obj)
                except Exception:
                    log.exception("Update handler for %s failed", kind)

    def _on_auth_state(self, state: dict[str, Any]) -> None:
        self._auth_state = state
        self._auth_version += 1
        if self._auth_changed is not None:
            self._auth_changed.set()
        if state.get("@type") == "authorizationStateClosed":
            self._mark_closed()

    def _mark_closed(self) -> None:
        self._closed = True
        if self._closed_event is not None:
            self._closed_event.set()
        for future in self._pending.values():
            if not future.done():
                future.set_exception(TdError(500, "TDLib client closed"))
        self._pending.clear()


def _describe_code_info(code_info: Any) -> str:
    """Human-readable "where was the code sent" message for authorizationStateWaitCode."""
    if not isinstance(code_info, dict):
        return "A login code was sent to you."
    kind = (code_info.get("type") or {}).get("@type", "")
    where = {
        "authenticationCodeTypeTelegramMessage": "to your Telegram app",
        "authenticationCodeTypeSms": "by SMS",
        "authenticationCodeTypeSmsWord": "by SMS",
        "authenticationCodeTypeSmsPhrase": "by SMS",
        "authenticationCodeTypeCall": "by phone call",
        "authenticationCodeTypeFlashCall": "by flash call",
        "authenticationCodeTypeMissedCall": "by missed call",
        "authenticationCodeTypeFragment": "via Fragment",
        "authenticationCodeTypeFirebaseAndroid": "by SMS",
        "authenticationCodeTypeFirebaseIos": "by SMS",
    }.get(kind, "")
    parts = ["A login code was sent"]
    if where:
        parts.append(where)
    if phone := code_info.get("phone_number"):
        parts.append(f"for {phone}")
    return " ".join(parts) + "."
