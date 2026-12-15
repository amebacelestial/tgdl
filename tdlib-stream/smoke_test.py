"""Account-free smoke test of a tdjson build with the readFileRemotePart patch.

Checks, without logging in to any Telegram account:
  1. the library loads and reports its version;
  2. a client initializes its databases in a temporary directory (this creates the FileManager and
     the new FileRemotePartReader actor);
  3. `readFileRemotePart` is a known request: before authorization TDLib must answer
     "401 Unauthorized", while an unknown method gets a JSON parse error;
  4. the client closes cleanly (the new actor must not keep TDLib alive).

    python smoke_test.py dist/tdjson.dll
    python smoke_test.py <stock tdjson library> --expect-missing   # an unpatched build must fail 3

The API id/hash below are the public sample credentials from the TDLib documentation; they only let
the library initialize. Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SAMPLE_API_ID = 94575
SAMPLE_API_HASH = "a3406de8d171bb422bb6ddf3bbd800e2"


class Client:
    def __init__(self, library: Path) -> None:
        lib = ctypes.CDLL(str(library))
        lib.td_create_client_id.restype = ctypes.c_int
        lib.td_send.argtypes = [ctypes.c_int, ctypes.c_char_p]
        lib.td_receive.restype = ctypes.c_char_p
        lib.td_receive.argtypes = [ctypes.c_double]
        lib.td_execute.restype = ctypes.c_char_p
        lib.td_execute.argtypes = [ctypes.c_char_p]
        self.lib = lib
        self.execute({"@type": "setLogVerbosityLevel", "new_verbosity_level": 0})
        self.id = lib.td_create_client_id()
        self.extra = 0

    def execute(self, request: dict[str, Any]) -> dict[str, Any]:
        return json.loads(self.lib.td_execute(json.dumps(request).encode()) or b"{}")

    def send(self, request: dict[str, Any]) -> int:
        self.extra += 1
        self.lib.td_send(self.id, json.dumps({**request, "@extra": self.extra}).encode())
        return self.extra

    def receive(self, timeout: float = 1.0) -> dict[str, Any] | None:
        raw = self.lib.td_receive(timeout)
        return json.loads(raw) if raw else None

    def wait_for(self, predicate, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            event = self.receive()
            if event is not None and predicate(event):
                return event
        raise TimeoutError("TDLib did not answer in time")

    def wait_state(self, state: str, timeout: float = 30.0) -> None:
        self.wait_for(
            lambda e: (
                e.get("@type") == "updateAuthorizationState" and e["authorization_state"]["@type"] == state
            ),
            timeout,
        )

    def answer(self, request: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        extra = self.send(request)
        return self.wait_for(lambda e: e.get("@extra") == extra, timeout)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("library", type=Path)
    p.add_argument("--expect-missing", action="store_true", help="succeed only if the method is NOT known")
    args = p.parse_args(argv)

    client = Client(args.library)
    version = client.execute({"@type": "getOption", "name": "version"}).get("value")
    print(f"library: {args.library}\nversion: {version}")

    ok = True
    with tempfile.TemporaryDirectory(prefix="tdlib-stream-smoke-", ignore_cleanup_errors=True) as tmp:
        client.send({"@type": "getOption", "name": "version"})
        client.wait_state("authorizationStateWaitTdlibParameters")
        client.send(
            {
                "@type": "setTdlibParameters",
                "database_directory": str(Path(tmp) / "db"),
                "files_directory": str(Path(tmp) / "files"),
                "database_encryption_key": "",
                "use_file_database": True,
                "use_chat_info_database": True,
                "use_message_database": True,
                "use_secret_chats": False,
                "api_id": SAMPLE_API_ID,
                "api_hash": SAMPLE_API_HASH,
                "system_language_code": "en",
                "device_model": "smoke test",
                "application_version": "1.0",
            }
        )
        client.wait_state("authorizationStateWaitPhoneNumber")
        print("initialized: databases opened, waiting for a phone number (no login performed)")

        known = client.answer({"@type": "readFileRemotePart", "file_id": 1, "offset": 0, "count": 4096})
        unknown = client.answer({"@type": "noSuchMethodForSure"})
        print(f"readFileRemotePart -> {known.get('code')} {known.get('message')}")
        print(f"unknown method     -> {unknown.get('code')} {unknown.get('message')}")
        is_known = known.get("@type") == "error" and known.get("code") == 401
        if unknown.get("code") != 400:
            print("FAIL: unexpected answer to an unknown method")
            ok = False
        if is_known == args.expect_missing:
            print("FAIL: readFileRemotePart is " + ("known" if is_known else "not known") + " to this build")
            ok = False

        started = time.monotonic()
        client.send({"@type": "close"})
        try:
            client.wait_state("authorizationStateClosed", timeout=20.0)
            print(f"closed cleanly in {time.monotonic() - started:.1f}s")
        except TimeoutError:
            print("FAIL: TDLib did not close within 20s")
            ok = False

    print("OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
