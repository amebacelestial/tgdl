from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from tdlib_fakes import FakeTdJson, ScriptedAuth, auth_state, error

from tgdl.tdlib.client import TdAuthError, TdClient, TdError


def make_client(tmp_path: Path, fake: FakeTdJson, **kw: Any) -> TdClient:
    return TdClient(
        12345, "hash", tmp_path / "tdlib" / "db", tmp_path / "tdlib" / "files", binding=fake, **kw
    )


def receive_threads_alive() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "tdlib-receive" and t.is_alive()]


async def test_full_login_flow_with_retries(tmp_path: Path) -> None:
    fake = FakeTdJson()
    auth = ScriptedAuth(
        phones=["+1 bad", "+15550001111"],
        codes=["00000", "12345"],
        passwords=["wrong", "secret"],
    )
    async with make_client(tmp_path, fake, verbosity=2) as client:
        await client.start(auth)
        assert client.is_ready
        assert client.authorization_state == "authorizationStateReady"

    assert auth.prompts == ["phone", "phone", "code", "code", "password", "password"]
    assert auth.hints == ["pet name", "pet name"]
    assert "Invalid phone number, please try again." in auth.notes
    assert "Invalid code, please try again." in auth.notes
    assert "Wrong password, please try again." in auth.notes
    assert any("Telegram app" in n and "+15550001111" in n for n in auth.notes)
    assert client.is_closed and client.authorization_state == "authorizationStateClosed"
    assert not receive_threads_alive()


async def test_tdlib_parameters_and_log_redirect(tmp_path: Path) -> None:
    fake = FakeTdJson(authorized=True)
    async with make_client(tmp_path, fake, verbosity=3) as client:
        await client.start(ScriptedAuth())

    (params,) = fake.requests("setTdlibParameters")
    assert params["database_directory"] == str((tmp_path / "tdlib" / "db").resolve())
    assert params["files_directory"] == str((tmp_path / "tdlib" / "files").resolve())
    assert params["api_id"] == 12345 and params["api_hash"] == "hash"
    expected = {
        "use_test_dc": False,
        "database_encryption_key": "",
        "use_file_database": True,
        "use_chat_info_database": True,
        "use_message_database": True,
        "use_secret_chats": False,
        "system_language_code": "en",
        "device_model": "Unknown device",
        "system_version": "Unknown",
        "application_version": "1.0",
    }
    assert {k: params[k] for k in expected} == expected

    stream, verbosity = fake.executed
    assert stream["@type"] == "setLogStream"
    assert stream["log_stream"]["@type"] == "logStreamFile"
    assert stream["log_stream"]["path"] == str((tmp_path / "tdlib" / "tdlib.log").resolve())
    assert stream["log_stream"]["redirect_stderr"] is False
    assert verbosity == {"@type": "setLogVerbosityLevel", "new_verbosity_level": 3}
    # The log is configured before the client exists.
    assert fake.sent[0][1]["@type"] == "getOption"


async def test_already_authorized_needs_no_prompt(tmp_path: Path) -> None:
    fake = FakeTdJson(authorized=True)
    auth = ScriptedAuth()
    async with make_client(tmp_path, fake) as client:
        await client.start(auth)
        assert client.is_ready
    assert auth.prompts == []


async def test_email_flow(tmp_path: Path) -> None:
    fake = FakeTdJson(email=True, password=None)
    auth = ScriptedAuth(phones=["+15550001111"], emails=["me@example.com"], email_codes=["111", "12345"])
    async with make_client(tmp_path, fake) as client:
        await client.start(auth)
    assert auth.prompts == ["phone", "email", "email_code", "email_code"]
    (email_req,) = fake.requests("setAuthenticationEmailAddress")
    assert email_req["email_address"] == "me@example.com"
    codes = fake.requests("checkAuthenticationEmailCode")
    assert codes[-1]["code"] == {"@type": "emailAddressAuthenticationCode", "code": "12345"}


@pytest.mark.parametrize(
    ("state", "match"),
    [
        ("authorizationStateWaitRegistration", "no Telegram account"),
        ("authorizationStateWaitPremiumPurchase", "Premium"),
    ],
)
async def test_unsupported_states_raise(tmp_path: Path, state: str, match: str) -> None:
    fake = FakeTdJson(after_phone=state)
    async with make_client(tmp_path, fake) as client:
        with pytest.raises(TdAuthError, match=match):
            await client.start(ScriptedAuth(phones=["+15550001111"]))
    assert client.is_closed


async def test_too_many_invalid_answers(tmp_path: Path) -> None:
    fake = FakeTdJson()
    async with make_client(tmp_path, fake) as client:
        with pytest.raises(TdAuthError, match="Too many invalid answers"):
            await client.start(ScriptedAuth(phones=["bad"] * 10))


async def test_auth_handler_exception_propagates_and_client_still_closes(tmp_path: Path) -> None:
    class Abort(Exception):
        pass

    class AbortingAuth(ScriptedAuth):
        async def phone_number(self) -> str:
            raise Abort

    fake = FakeTdJson()
    client = make_client(tmp_path, fake)
    with pytest.raises(Abort):
        await client.start(AbortingAuth())
    assert client.authorization_state == "authorizationStateWaitPhoneNumber"
    await client.close()
    assert client.is_closed
    assert not receive_threads_alive()


async def test_concurrent_requests_are_matched_by_extra(tmp_path: Path) -> None:
    fake = FakeTdJson(authorized=True)
    held: list[tuple[int, dict[str, Any]]] = []
    lock = threading.Lock()

    def square(cid: int, req: dict[str, Any]) -> None:
        # Answer in reverse order once 20 requests are queued.
        with lock:
            held.append((cid, req))
            if len(held) == 20:
                for c, r in reversed(held):
                    fake.reply(c, r, {"@type": "testInt", "value": r["x"] ** 2})
                held.clear()

    fake.responders["getMessage"] = square
    async with make_client(tmp_path, fake) as client:
        await client.start(ScriptedAuth())
        results = await asyncio.gather(*(client.invoke({"@type": "getMessage", "x": i}) for i in range(20)))
    assert [r["value"] for r in results] == [i * i for i in range(20)]
    assert all("@extra" not in r and "@client_id" not in r for r in results)


async def test_error_response_raises_tderror(tmp_path: Path) -> None:
    fake = FakeTdJson(authorized=True)
    fake.responders["getChat"] = lambda cid, req: error(429, "Too Many Requests: retry after 17")
    async with make_client(tmp_path, fake) as client:
        await client.start(ScriptedAuth())
        with pytest.raises(TdError) as info:
            await client.invoke({"@type": "getChat", "chat_id": 1})
    assert info.value.code == 429
    assert info.value.message == "Too Many Requests: retry after 17"
    assert info.value.retry_after == 17
    assert "429" in str(info.value)
    assert TdError(400, "FLOOD_WAIT_33").retry_after == 33
    assert TdError(400, "CHAT_NOT_FOUND").retry_after is None


async def test_invoke_timeout(tmp_path: Path) -> None:
    fake = FakeTdJson(authorized=True)
    fake.responders["getUser"] = lambda cid, req: None
    async with make_client(tmp_path, fake) as client:
        await client.start(ScriptedAuth())
        with pytest.raises(TdError) as info:
            await client.invoke({"@type": "getUser"}, timeout=0.05)
        assert info.value.code == 408
        assert client._pending == {}


async def test_pending_requests_fail_when_closed(tmp_path: Path) -> None:
    fake = FakeTdJson(authorized=True)
    fake.responders["getUser"] = lambda cid, req: None
    client = make_client(tmp_path, fake)
    await client.start(ScriptedAuth())
    pending = asyncio.ensure_future(client.invoke({"@type": "getUser"}, timeout=None))
    await asyncio.sleep(0.05)
    await client.close()
    with pytest.raises(TdError, match="closed"):
        await pending
    with pytest.raises(TdError, match="closed"):
        await client.invoke({"@type": "getOption", "name": "version"})
    await client.close()  # idempotent


async def test_updates_dispatch_and_unsubscribe(tmp_path: Path) -> None:
    fake = FakeTdJson(authorized=True)
    seen: list[dict[str, Any]] = []
    everything: list[str] = []

    def push_update(cid: int, req: dict[str, Any]) -> dict[str, Any]:
        fake.push(cid, {"@type": "updateFile", "file": {"@type": "file", "id": req["n"]}})
        return {"@type": "ok"}

    fake.responders["downloadFile"] = push_update
    async with make_client(tmp_path, fake) as client:
        client.on_update("*", lambda u: everything.append(u["@type"]))
        unsubscribe = client.on_update("updateFile", seen.append)

        def broken(update: dict[str, Any]) -> None:
            raise RuntimeError("handler bug must not break dispatch")

        client.on_update("updateFile", broken)
        await client.start(ScriptedAuth())
        await client.invoke({"@type": "downloadFile", "n": 1})
        unsubscribe()
        await client.invoke({"@type": "downloadFile", "n": 2})
    assert [u["file"]["id"] for u in seen] == [1]
    assert everything.count("updateFile") == 2
    assert "updateAuthorizationState" in everything


async def test_two_clients_share_one_receive_thread(tmp_path: Path) -> None:
    fake = FakeTdJson(authorized=True)
    a = TdClient(1, "h", tmp_path / "a" / "db", tmp_path / "a" / "files", binding=fake)
    b = TdClient(1, "h", tmp_path / "b" / "db", tmp_path / "b" / "files", binding=fake)
    await a.start(ScriptedAuth())
    await b.start(ScriptedAuth())
    assert len(receive_threads_alive()) == 1
    ra = await a.invoke({"@type": "getOption", "name": "version"})
    rb = await b.invoke({"@type": "getOption", "name": "version"})
    assert ra == rb == {"@type": "optionValueString", "value": "1.8.72"}
    assert fake.receive_threads == {"tdlib-receive"}
    await a.close()
    assert b.is_ready and len(receive_threads_alive()) == 1
    await b.close()
    assert not receive_threads_alive()


async def test_closed_state_during_auth_raises(tmp_path: Path) -> None:
    fake = FakeTdJson()

    def close_instead(cid: int, req: dict[str, Any]) -> list[dict[str, Any]]:
        return [auth_state("authorizationStateClosed"), {"@type": "ok", "@extra": req["@extra"]}]

    fake.responders["setTdlibParameters"] = close_instead
    client = make_client(tmp_path, fake)
    with pytest.raises(TdAuthError, match="closed"):
        await client.start(ScriptedAuth())
    await client.close()
    assert not receive_threads_alive()


# ─── binding loader ───────────────────────────────────────────


def test_local_module_does_not_shadow_tdjson_package() -> None:
    import tdjson as package

    import tgdl.tdlib.tdjson as local

    assert package is not local
    assert Path(package.__file__ or "").parent.name == "tdjson"
    assert callable(package.td_receive)


def test_load_binding_default_is_the_package(monkeypatch: pytest.MonkeyPatch) -> None:
    import tdjson as package

    from tgdl.tdlib.tdjson import ENV_TDJSON, TdJson, load_binding

    monkeypatch.delenv(ENV_TDJSON, raising=False)
    binding = load_binding()
    assert binding is package
    assert isinstance(binding, TdJson)
    assert b"1.8." in (binding.td_execute(b'{"@type":"getOption","name":"version"}') or b"")


def test_load_binding_explicit_missing_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tgdl.tdlib.tdjson import ENV_TDJSON, load_binding

    with pytest.raises(FileNotFoundError):
        load_binding(tmp_path / "nope.dll")
    monkeypatch.setenv(ENV_TDJSON, str(tmp_path / "env.dll"))
    with pytest.raises(FileNotFoundError, match=r"env\.dll"):
        load_binding()


@pytest.mark.skipif(sys.platform != "win32", reason="locates the bundled tdjson DLL of the wheel on Windows")
def test_ctypes_binding_with_explicit_library() -> None:
    import tdjson as package

    from tgdl.tdlib.tdjson import CtypesTdJson, load_binding

    libs = Path(package.__file__ or "").parent.parent / "tdjson.libs"
    candidates = sorted(libs.glob("tdjson*.dll"))
    if not candidates:
        pytest.skip("no standalone tdjson DLL in the installed wheel")
    binding = load_binding(candidates[0])
    assert isinstance(binding, CtypesTdJson)
    assert load_binding(candidates[0]) is binding  # cached
    raw = binding.td_execute(b'{"@type":"getOption","name":"version"}')
    assert raw is not None and b"optionValueString" in raw
