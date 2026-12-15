"""Test doubles for the TDLib layer: a scripted fake TDLib JSON binding and a fake TdClient."""

from __future__ import annotations

import json
import queue
import threading
from collections.abc import Callable
from typing import Any

Responder = Callable[[int, dict[str, Any]], "dict[str, Any] | list[dict[str, Any]] | None"]


def error(code: int, message: str) -> dict[str, Any]:
    return {"@type": "error", "code": code, "message": message}


def auth_state(kind: str, **fields: Any) -> dict[str, Any]:
    return {"@type": "updateAuthorizationState", "authorization_state": {"@type": kind, **fields}}


class FakeTdJson:
    """Implements the TdJson protocol (bytes in/out) and simulates TDLib's auth flow.

    Per client: the first request triggers ``authorizationStateWaitTdlibParameters``; then
    ``setTdlibParameters`` → WaitPhoneNumber (or Ready when ``authorized``) → WaitCode →
    WaitPassword → Ready, with configurable "valid" answers. Extra methods are answered by
    ``responders[@type](client_id, request)`` returning a response dict, a list of objects to
    push verbatim (updates and/or a response carrying ``@extra``), or None (no answer).
    """

    def __init__(
        self,
        *,
        authorized: bool = False,
        phone: str = "+15550001111",
        code: str = "12345",
        password: str | None = "secret",
        password_hint: str = "pet name",
        email: bool = False,
        after_phone: str | None = None,
    ) -> None:
        self.authorized = authorized
        self.phone = phone
        self.code = code
        self.password = password
        self.password_hint = password_hint
        self.email = email
        self.after_phone = after_phone  # force a state after the phone number (e.g. registration)
        self.responders: dict[str, Responder] = {}
        self.sent: list[tuple[int, dict[str, Any]]] = []
        self.executed: list[dict[str, Any]] = []
        self.receive_threads: set[str] = set()
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._next_id = 0
        self._started: set[int] = set()
        self._lock = threading.Lock()

    # ── protocol ──

    def td_create_client_id(self) -> int:
        with self._lock:
            self._next_id += 1
            return self._next_id

    def td_send(self, client_id: int, request: bytes) -> None:
        assert isinstance(request, bytes)
        req = json.loads(request)
        with self._lock:
            self.sent.append((client_id, req))
            first = client_id not in self._started
            self._started.add(client_id)
        if first:
            self.push(client_id, auth_state("authorizationStateWaitTdlibParameters"))
        self._handle(client_id, req)

    def td_receive(self, timeout: float) -> bytes | None:
        self.receive_threads.add(threading.current_thread().name)
        try:
            obj = self._queue.get(timeout=timeout)
        except queue.Empty:
            return None
        return json.dumps(obj, ensure_ascii=False).encode("utf-8")

    def td_execute(self, request: bytes) -> bytes | None:
        req = json.loads(request)
        self.executed.append(req)
        return b'{"@type":"ok"}'

    # ── helpers ──

    def push(self, client_id: int, obj: dict[str, Any]) -> None:
        self._queue.put({**obj, "@client_id": client_id})

    def reply(self, client_id: int, req: dict[str, Any], obj: dict[str, Any]) -> None:
        self.push(client_id, {**obj, "@extra": req["@extra"]} if "@extra" in req else obj)

    def requests(self, type_: str) -> list[dict[str, Any]]:
        return [r for _, r in self.sent if r.get("@type") == type_]

    def _ok_then_state(self, cid: int, req: dict[str, Any], state: str, **fields: Any) -> None:
        self.push(cid, auth_state(state, **fields))
        self.reply(cid, req, {"@type": "ok"})

    def _after_code(self, cid: int, req: dict[str, Any]) -> None:
        if self.password is not None:
            self._ok_then_state(
                cid,
                req,
                "authorizationStateWaitPassword",
                password_hint=self.password_hint,
                has_recovery_email_address=False,
            )
        else:
            self._ok_then_state(cid, req, "authorizationStateReady")

    def _handle(self, cid: int, req: dict[str, Any]) -> None:
        kind = req.get("@type")
        if kind in self.responders:
            result = self.responders[kind](cid, req)
            if isinstance(result, list):
                for obj in result:
                    self.push(cid, obj)
            elif result is not None:
                self.reply(cid, req, result)
            return
        match kind:
            case "getOption":
                self.reply(cid, req, {"@type": "optionValueString", "value": "1.8.72"})
            case "setTdlibParameters":
                if self.authorized:
                    self._ok_then_state(cid, req, "authorizationStateReady")
                else:
                    self._ok_then_state(cid, req, "authorizationStateWaitPhoneNumber")
            case "setAuthenticationPhoneNumber":
                if req.get("phone_number") != self.phone:
                    self.reply(cid, req, error(400, "PHONE_NUMBER_INVALID"))
                elif self.after_phone:
                    self._ok_then_state(cid, req, self.after_phone)
                elif self.email:
                    self._ok_then_state(cid, req, "authorizationStateWaitEmailAddress", allow_apple_id=False)
                else:
                    self._ok_then_state(
                        cid,
                        req,
                        "authorizationStateWaitCode",
                        code_info={
                            "@type": "authenticationCodeInfo",
                            "phone_number": self.phone,
                            "type": {"@type": "authenticationCodeTypeTelegramMessage", "length": 5},
                        },
                    )
            case "setAuthenticationEmailAddress":
                self._ok_then_state(cid, req, "authorizationStateWaitEmailCode")
            case "checkAuthenticationEmailCode":
                if req.get("code", {}).get("code") != self.code:
                    self.reply(cid, req, error(400, "EMAIL_CODE_INVALID"))
                else:
                    self._after_code(cid, req)
            case "checkAuthenticationCode":
                if req.get("code") != self.code:
                    self.reply(cid, req, error(400, "PHONE_CODE_INVALID"))
                else:
                    self._after_code(cid, req)
            case "checkAuthenticationPassword":
                if req.get("password") != self.password:
                    self.reply(cid, req, error(400, "PASSWORD_HASH_INVALID"))
                else:
                    self._ok_then_state(cid, req, "authorizationStateReady")
            case "close":
                self.push(cid, auth_state("authorizationStateClosing"))
                self.reply(cid, req, {"@type": "ok"})
                self.push(cid, auth_state("authorizationStateClosed"))
            case _:
                self.reply(cid, req, error(400, f"Unknown method {kind}"))


class ScriptedAuth:
    """AuthHandler returning queued answers; records prompts and notifications."""

    def __init__(
        self,
        phones: list[str] | None = None,
        codes: list[str] | None = None,
        passwords: list[str] | None = None,
        emails: list[str] | None = None,
        email_codes: list[str] | None = None,
    ) -> None:
        self.phones = list(phones or [])
        self.codes = list(codes or [])
        self.passwords = list(passwords or [])
        self.emails = list(emails or [])
        self.email_codes = list(email_codes or [])
        self.prompts: list[str] = []
        self.hints: list[str] = []
        self.notes: list[str] = []

    @staticmethod
    def _pop(values: list[str], what: str) -> str:
        if not values:
            raise AssertionError(f"unexpected prompt: {what}")
        return values.pop(0)

    async def phone_number(self) -> str:
        self.prompts.append("phone")
        return self._pop(self.phones, "phone")

    async def code(self) -> str:
        self.prompts.append("code")
        return self._pop(self.codes, "code")

    async def password(self, hint: str) -> str:
        self.prompts.append("password")
        self.hints.append(hint)
        return self._pop(self.passwords, "password")

    async def email_address(self) -> str:
        self.prompts.append("email")
        return self._pop(self.emails, "email")

    async def email_code(self) -> str:
        self.prompts.append("email_code")
        return self._pop(self.email_codes, "email_code")

    def notify(self, message: str) -> None:
        self.notes.append(message)


class FakeClient:
    """Duck-typed TdClient for TdApi tests: ``invoke`` dispatches to per-method handlers."""

    def __init__(self) -> None:
        self.handlers: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self.calls: list[dict[str, Any]] = []
        self._subs: dict[str, list[Callable[[dict[str, Any]], None]]] = {}

    async def invoke(self, request: dict[str, Any], timeout: float | None = 60) -> dict[str, Any]:
        from tgdl.tdlib.client import TdError

        self.calls.append(request)
        handler = self.handlers.get(request["@type"])
        if handler is None:
            raise TdError(400, f"Unknown method {request['@type']}")
        result = handler(request)
        if hasattr(result, "__await__"):
            result = await result
        if isinstance(result, BaseException):
            raise result
        return result

    def on_update(self, type_: str, handler: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        self._subs.setdefault(type_, []).append(handler)
        return lambda: self._subs[type_].remove(handler)

    def emit(self, update: dict[str, Any]) -> None:
        for handler in list(self._subs.get(update["@type"], ())):
            handler(update)

    def subscribers(self, type_: str) -> int:
        return len(self._subs.get(type_, ()))

    def called(self, type_: str) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["@type"] == type_]
