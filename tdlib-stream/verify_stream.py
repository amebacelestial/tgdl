"""End-to-end check of `readFileRemotePart` against a real Telegram file.

Reads the media file of one message twice with the patched tdjson library:
  1. through `readFileRemotePart` (1 MiB parts, several requests in flight, nothing cached);
  2. through the regular `downloadFile` into TDLib's file cache;
then compares size and SHA-256 and deletes the cached copy.

It needs an authorized TDLib session. Use a COPY of a session database (for example the folder
created by `tgdl import-session`), never the live one of a running client:

    python verify_stream.py --tdjson dist/tdjson.dll --db-dir <copy>/db --files-dir <copy>/files \
        --chat -1001234567890 --message 123456789 [--api-id N --api-hash H]

Credentials default to the environment variables TGDL_API_ID / TGDL_API_HASH. Only the Python
standard library is used. Exit code 0 means both reads returned identical bytes.
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

PART = 1 << 20  # 1 MiB: the largest part upload.getFile serves


class TdError(RuntimeError):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class Td:
    """Minimal synchronous tdjson client: one client, requests matched by @extra."""

    def __init__(self, library: Path) -> None:
        lib = ctypes.CDLL(str(library))
        lib.td_create_client_id.restype = ctypes.c_int
        lib.td_send.argtypes = [ctypes.c_int, ctypes.c_char_p]
        lib.td_receive.restype = ctypes.c_char_p
        lib.td_receive.argtypes = [ctypes.c_double]
        lib.td_execute.restype = ctypes.c_char_p
        lib.td_execute.argtypes = [ctypes.c_char_p]
        self._lib = lib
        lib.td_execute(json.dumps({"@type": "setLogVerbosityLevel", "new_verbosity_level": 1}).encode())
        self._client = lib.td_create_client_id()
        self._next_extra = 0
        self._answers: dict[int, dict[str, Any]] = {}
        self.updates: list[dict[str, Any]] = []

    def send(self, request: dict[str, Any]) -> int:
        self._next_extra += 1
        self._lib.td_send(self._client, json.dumps({**request, "@extra": self._next_extra}).encode())
        return self._next_extra

    def receive(self, timeout: float = 1.0) -> None:
        raw = self._lib.td_receive(timeout)
        if not raw:
            return
        event = json.loads(raw)
        extra = event.get("@extra")
        if isinstance(extra, int):
            self._answers[extra] = event
        else:
            self.updates.append(event)

    def wait(self, extra: int, timeout: float = 120.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while extra not in self._answers:
            if time.monotonic() > deadline:
                raise TdError(408, "request timed out")
            self.receive()
        answer = self._answers.pop(extra)
        if answer.get("@type") == "error":
            raise TdError(answer.get("code", 0), answer.get("message", ""))
        return answer

    def call(self, request: dict[str, Any], timeout: float = 120.0) -> dict[str, Any]:
        return self.wait(self.send(request), timeout)

    def pop_ready(self) -> list[tuple[int, dict[str, Any]]]:
        ready = list(self._answers.items())
        self._answers.clear()
        return ready


def authorize(td: Td, args: argparse.Namespace) -> None:
    """Open the session; fail instead of prompting if it is not already logged in."""
    td.send({"@type": "getOption", "name": "version"})
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        td.receive()
        for update in td.updates:
            if update.get("@type") != "updateAuthorizationState":
                continue
            state = update["authorization_state"]["@type"]
            if state == "authorizationStateWaitTdlibParameters":
                td.send(
                    {
                        "@type": "setTdlibParameters",
                        "database_directory": str(args.db_dir),
                        "files_directory": str(args.files_dir),
                        "database_encryption_key": "",
                        "use_file_database": True,
                        "use_chat_info_database": True,
                        "use_message_database": True,
                        "use_secret_chats": False,
                        "api_id": args.api_id,
                        "api_hash": args.api_hash,
                        "system_language_code": "en",
                        "device_model": "Unknown device",
                        "application_version": "1.0",
                    }
                )
            elif state == "authorizationStateReady":
                td.updates.clear()
                return
            elif state.startswith("authorizationStateWait"):
                raise TdError(401, f"session is not logged in ({state}); log in with tgdl first")
            elif state in ("authorizationStateClosed", "authorizationStateLoggingOut"):
                raise TdError(401, f"session closed ({state})")
        td.updates.clear()
    raise TdError(408, "timed out waiting for authorization")


def find_file(content: dict[str, Any]) -> dict[str, Any] | None:
    """The main `file` object of a message content (document, video, audio, largest photo...)."""
    kind = content.get("@type", "")
    if kind == "messagePhoto":
        sizes = content.get("photo", {}).get("sizes", [])
        return sizes[-1]["photo"] if sizes else None
    for holder in content.values():
        if isinstance(holder, dict):
            for value in holder.values():
                if isinstance(value, dict) and value.get("@type") == "file":
                    return value
    return None


def read_remote(td: Td, file_id: int, size: int, in_flight: int) -> tuple[str, int, float]:
    """SHA-256, byte count and seconds for a full read through readFileRemotePart."""
    digest = hashlib.sha256()
    parts: dict[int, bytes] = {}
    pending: dict[int, int] = {}  # @extra -> offset
    next_offset = written = total = 0
    started = time.monotonic()
    while next_offset < size or pending:
        while next_offset < size and len(pending) < in_flight:
            extra = td.send(
                {"@type": "readFileRemotePart", "file_id": file_id, "offset": next_offset, "count": PART}
            )
            pending[extra] = next_offset
            next_offset += PART
        td.receive()
        for extra, answer in td.pop_ready():
            if extra not in pending:
                continue  # answer to an earlier, unrelated request
            offset = pending.pop(extra)
            if answer.get("@type") == "error":
                raise TdError(answer.get("code", 0), f"offset {offset}: {answer.get('message', '')}")
            parts[offset] = base64.b64decode(answer["data"])
        while written in parts:  # hash strictly in file order
            chunk = parts.pop(written)
            expected = min(PART, size - written)
            if len(chunk) != expected:
                raise TdError(500, f"offset {written}: got {len(chunk)} bytes, expected {expected}")
            digest.update(chunk)
            total += len(chunk)
            written += PART
    return digest.hexdigest(), total, time.monotonic() - started


def read_cached(td: Td, file_id: int) -> tuple[str, int, float]:
    """SHA-256, byte count and seconds for a regular download into the TDLib cache."""
    started = time.monotonic()
    file = td.call(
        {
            "@type": "downloadFile",
            "file_id": file_id,
            "priority": 32,
            "offset": 0,
            "limit": 0,
            "synchronous": True,
        },
        timeout=3600,
    )
    elapsed = time.monotonic() - started
    digest = hashlib.sha256()
    total = 0
    with open(file["local"]["path"], "rb") as fh:
        while chunk := fh.read(PART):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest(), total, elapsed


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tdjson", type=Path, required=True, help="patched tdjson library")
    p.add_argument("--db-dir", type=Path, required=True, help="COPY of an authorized TDLib database dir")
    p.add_argument(
        "--files-dir", type=Path, required=True, help="TDLib files dir (cache for the reference download)"
    )
    p.add_argument("--chat", type=int, required=True, help="chat id")
    p.add_argument("--message", type=int, required=True, help="TDLib message id with a media file")
    p.add_argument("--api-id", type=int, default=int(os.environ.get("TGDL_API_ID", "0") or 0))
    p.add_argument("--api-hash", default=os.environ.get("TGDL_API_HASH", ""))
    p.add_argument("--in-flight", type=int, default=4, help="simultaneous readFileRemotePart requests")
    args = p.parse_args(argv)
    if not args.api_id or not args.api_hash:
        p.error("pass --api-id/--api-hash or set TGDL_API_ID/TGDL_API_HASH")

    td = Td(args.tdjson)
    try:
        authorize(td, args)
        version = td.call({"@type": "getOption", "name": "version"}).get("value")
        td.call({"@type": "getChat", "chat_id": args.chat})
        message = td.call({"@type": "getMessage", "chat_id": args.chat, "message_id": args.message})
        file = find_file(message["content"])
        if file is None:
            raise TdError(400, "the message has no media file")
        file_id, size = file["id"], file["size"] or file["expected_size"]
        print(f"TDLib {version} · file {file_id} · {size} bytes")

        remote_hash, remote_size, remote_time = read_remote(td, file_id, size, args.in_flight)
        print(f"readFileRemotePart: {remote_size} bytes in {remote_time:.1f}s  sha256={remote_hash}")
        cached_hash, cached_size, cached_time = read_cached(td, file_id)
        print(f"downloadFile      : {cached_size} bytes in {cached_time:.1f}s  sha256={cached_hash}")
        td.call({"@type": "deleteFile", "file_id": file_id})

        if (remote_hash, remote_size) != (cached_hash, cached_size):
            print("MISMATCH: the two reads differ", file=sys.stderr)
            return 1
        print("OK: identical content")
        return 0
    except TdError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        td.send({"@type": "close"})
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            td.receive(0.5)
            if any(
                u.get("@type") == "updateAuthorizationState"
                and u["authorization_state"]["@type"] == "authorizationStateClosed"
                for u in td.updates
            ):
                break


if __name__ == "__main__":
    raise SystemExit(main())
