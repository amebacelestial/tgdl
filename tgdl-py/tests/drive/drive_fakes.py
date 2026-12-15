"""An in-memory Google Drive (API v3 subset) and OAuth token endpoint behind a real local
HTTP server, so the drive client is tested through its actual HTTP code.

Implemented: token endpoint (authorization code + PKCE, refresh), about, files.list
(``'<id>' in parents and trashed = false``, paged), files.create (folders, empty files),
files.get, files.update (trash, rename, ``addParents`` / ``removeParents``) and resumable
uploads (session start, chunks, status query).
The upload endpoint is strict the way Drive is: chunks must start where the session ends and
be multiples of 256 KiB unless they finish the file. files.update is strict too: a file keeps
exactly one parent (unless `strict_parents` is switched off), the folder it enters must exist,
and ``parents`` / ``trashed`` only come back when ``fields`` asks for them.
Like Drive, an item is trashed "either explicitly or from a trashed parent folder" (so a folder
goes to the trash with everything in it), and with the ``drive.file`` scope the app only sees
what it created: items added with ``by_user=True`` are missing from listings and answer 404.

tgdl never puts a folder in the trash: a request that does is remembered (`folders_trashed`) and
fails the test when the fake is closed, so no test of the drive suite can pass with one.

`fail_next(method, prefix, mode)` scripts a failure for the next matching request. Besides the
named modes, ``"<status>:<reason>"`` answers with that HTTP status and Drive error reason (for
example ``"403:dailyLimitExceeded"``), with the message Google documents for it.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
import socket
import threading
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from tgdl.remote.gdrive import CHUNK_UNIT, FOLDER_MIME, GoogleDrive
from tgdl.remote.http import Http
from tgdl.remote.oauth import ClientSecrets, Credentials, Token, TokenStore

CLIENT_ID = "client-123"
CLIENT_SECRET = "s3cret"
SCOPE = "https://www.googleapis.com/auth/drive.file"
_PARENT_RE = re.compile(r"^'((?:[^'\\]|\\.)*)' in parents and trashed = false$")
#: Error reasons of the Drive API and their messages, as the "Resolve errors" guide of the
#: Drive API documents them (developers.google.com/workspace/drive/api/guides/handle-errors).
REASON_MESSAGES = {
    "dailyLimitExceeded": "Daily Limit Exceeded",
    "storageQuotaExceeded": "The user's Drive storage quota has been exceeded.",
    "teamDriveFileLimitExceeded": "The file limit for this shared drive has been exceeded.",
    "activeItemCreationLimitExceeded": "This account has exceeded the creation limit of 500 million items.",
    "insufficientFilePermissions": "The user does not have sufficient permissions for file {fileId}.",
    "appNotAuthorizedToFile": "The user has not granted the app {appId} {verb} access to the file {fileId}.",
    "numChildrenInNonRootLimitExceeded": (
        "The limit for this folder's number of children (files and folders) has been exceeded."
    ),
    "myDriveHierarchyDepthLimitExceeded": "Your My Drive can't contain more than 100 levels of folders.",
    "teamDriveHierarchyTooDeep": "The shared drive hierarchy depth will exceed the limit.",
    "userRateLimitExceeded": "User Rate Limit Exceeded",
    "rateLimitExceeded": "Rate Limit Exceeded",
}


class FakeDrive:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str]] = []
        self.details: list[dict[str, Any]] = []  # method, path, query and JSON body of the API calls
        self.ranges: list[str] = []  # Content-Range of every session PUT
        self.failures: list[tuple[str, str, str]] = []
        self.codes: dict[str, dict[str, str]] = {}
        self.valid_tokens: set[str] = set()
        self.refresh_token = "refresh-1"
        self.expires_in = 3600
        self.page_size = 1000
        self.strict_parents = True  # False: a move that names the wrong old parent keeps both
        self.quota_limit = 15 * 1024**3
        self.quota_usage = 1024**3
        self.corrupt_next = False
        self.folders_trashed: list[str] = []  # ids of folders a request put in the trash
        self.token_calls: list[dict[str, str]] = []
        self._counter = 0
        self._lock = threading.RLock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(self))
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # ── lifecycle ──

    def __enter__(self) -> FakeDrive:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self.folders_trashed:
            raise AssertionError(f"a request put folders in the trash: {self.folders_trashed}")

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    # ── helpers for tests ──

    def next_id(self, prefix: str) -> str:
        with self._lock:
            self._counter += 1
            return f"{prefix}{self._counter}"

    def fail_next(self, method: str, prefix: str, mode: str, times: int = 1) -> None:
        with self._lock:
            self.failures.extend([(method, prefix, mode)] * times)

    def take_failure(self, method: str, path: str) -> str | None:
        with self._lock:
            for i, (m, prefix, mode) in enumerate(self.failures):
                if m == method and path.startswith(prefix):
                    del self.failures[i]
                    return mode
        return None

    def add(
        self,
        name: str,
        parent: str = "root",
        *,
        content: bytes | None = None,
        trashed: bool = False,
        by_user: bool = False,
    ) -> str:
        """Create a folder (no content) or a file directly in the fake. `by_user`: put there
        by the user on the website, so an app with the ``drive.file`` scope cannot see it."""
        with self._lock:
            item_id = self.next_id("F" if content is None else "f")
            self.items[item_id] = {
                "id": item_id,
                "name": name,
                "mimeType": FOLDER_MIME if content is None else "application/octet-stream",
                "parents": [parent],
                "trashed": trashed,
                "content": content,
                "order": self._counter,
                "by_app": not by_user,
            }
            return item_id

    def is_trashed(self, item_id: str) -> bool:
        """Whether the item is in the trash, "either explicitly or from a trashed parent
        folder" (the `trashed` field of the Drive v3 files resource)."""
        with self._lock:
            item = self.items.get(item_id)
            while item is not None:
                if item["trashed"]:
                    return True
                item = self.items.get(item["parents"][0]) if item["parents"] else None
            return False

    def visible(self, item: dict[str, Any]) -> bool:
        """What the app sees with the ``drive.file`` scope: only the items it created."""
        return bool(item.get("by_app", True))

    def children(self, parent: str = "root") -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                i["name"]: i
                for i in self.items.values()
                if parent in i["parents"] and not self.is_trashed(i["id"])
            }

    def tree(self, parent: str = "root", prefix: str = "") -> dict[str, bytes | None]:
        """Path -> content (None for folders) of everything below `parent`."""
        out: dict[str, bytes | None] = {}
        for name, item in sorted(self.children(parent).items()):
            path = f"{prefix}{name}"
            out[path] = item["content"]
            if item["content"] is None:
                out.update(self.tree(item["id"], path + "/"))
        return out

    def count(self, method: str, prefix: str) -> int:
        with self._lock:
            return sum(1 for m, p in self.requests if m == method and p.startswith(prefix))

    def resource(self, item: dict[str, Any], fields: str = "") -> dict[str, Any]:
        data: dict[str, Any] = {"id": item["id"], "name": item["name"], "mimeType": item["mimeType"]}
        if item["content"] is not None:
            data["size"] = str(len(item["content"]))
            data["md5Checksum"] = hashlib.md5(item["content"]).hexdigest()
        if item.get("modifiedTime"):
            data["modifiedTime"] = item["modifiedTime"]
        wanted = fields.split(",")
        if "parents" in wanted:  # like Drive: only when asked for
            data["parents"] = list(item["parents"])
        if "trashed" in wanted:
            data["trashed"] = self.is_trashed(item["id"])
        return data

    def find(self, path: str, parent: str = "root") -> dict[str, Any]:
        """The item at `path` ("a/b/c.bin") below `parent`."""
        item: dict[str, Any] = {"id": parent}
        for name in path.split("/"):
            item = self.children(item["id"])[name]
        return item

    def calls(self, method: str, prefix: str) -> list[dict[str, Any]]:
        """Query parameters and JSON body of every `method` request to a path starting with
        `prefix`, in order: ``{"path", "query", "body"}``."""
        with self._lock:
            return [c for c in self.details if c["method"] == method and c["path"].startswith(prefix)]

    # ── OAuth ──

    def browser(self, *, deny: bool = False, wrong_state: bool = False) -> Callable[[str], None]:
        """A stand-in for `webbrowser.open`: "the user approves" and the redirect is followed."""

        def visit(url: str) -> None:
            query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            code = self.next_id("code-")
            self.codes[code] = query
            answer = {"error": "access_denied"} if deny else {"code": code}
            answer["state"] = "other" if wrong_state else query["state"]
            target = query["redirect_uri"] + "/?" + urlencode(answer)

            def follow() -> None:
                with contextlib.suppress(Exception):
                    urllib.request.urlopen(target, timeout=10).read()

            threading.Thread(target=follow, daemon=True).start()

        return visit

    def issue_token(self) -> str:
        with self._lock:
            token = self.next_id("access-")
            self.valid_tokens.add(token)
            return token

    def secrets(self) -> ClientSecrets:
        return ClientSecrets(
            CLIENT_ID, CLIENT_SECRET, auth_uri=f"{self.url}/auth", token_uri=f"{self.url}/token"
        )

    def client(
        self, tmp_path: Path, *, chunk_size: int = CHUNK_UNIT, retries: int = 4, logged_in: bool = True
    ) -> GoogleDrive:
        """A `GoogleDrive` wired to this fake, with a saved (still valid) login."""
        store = TokenStore(tmp_path / "token.json")
        if logged_in:
            store.save(Token(self.issue_token(), self.refresh_token, 4_000_000_000.0, SCOPE))
        credentials = Credentials(self.secrets(), store, Http(timeout=10))
        return GoogleDrive(
            credentials,
            api_base=f"{self.url}/drive/v3",
            upload_base=f"{self.url}/upload/drive/v3",
            chunk_size=chunk_size,
            retries=retries,
            backoff=0.001,
        )


def _handler_for(drive: FakeDrive) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        # ── plumbing ──

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _reply(self, status: int, payload: Any = None, headers: dict[str, str] | None = None) -> None:
            body = b"" if payload is None else json.dumps(payload).encode()
            self.send_response(status)
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            if payload is not None:
                self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _error(self, status: int, reason: str, message: str) -> None:
            self._reply(
                status,
                {"error": {"code": status, "message": message, "errors": [{"reason": reason}]}},
            )

        def _drop(self) -> None:
            self.close_connection = True
            with contextlib.suppress(OSError):
                self.connection.shutdown(socket.SHUT_RDWR)

        def _authorized(self) -> bool:
            token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
            if token in drive.valid_tokens:
                return True
            self._error(401, "authError", "Invalid Credentials")
            return False

        def _dispatch(self, method: str) -> None:
            parts = urlsplit(self.path)
            path = parts.path
            query = {k: v[0] for k, v in parse_qs(parts.query).items()}
            body = self._body()
            with drive._lock:
                drive.requests.append((method, path))
                if path.startswith("/drive/v3/"):
                    sent = json.loads(body) if body[:1] == b"{" else None
                    drive.details.append({"method": method, "path": path, "query": query, "body": sent})
            mode = drive.take_failure(method, path)
            if mode == "drop":
                self._drop()
                return
            if mode == "503":
                self._error(503, "backendError", "Backend Error")
                return
            if mode == "429":
                self._error(403, "userRateLimitExceeded", "User Rate Limit Exceeded")
                return
            if mode == "quota":
                self._error(403, "storageQuotaExceeded", "The user's Drive storage quota has been exceeded.")
                return
            if mode == "404":
                self._error(404, "notFound", "Not Found")
                return
            if mode == "400":
                self._error(400, "invalid", "Invalid Value")
                return
            if mode is not None and ":" in mode:  # "<status>:<reason>"
                status, reason = mode.split(":", 1)
                self._error(int(status), reason, REASON_MESSAGES.get(reason, reason))
                return
            if path == "/token" and method == "POST":
                self._token(body)
                return
            if not self._authorized():
                return
            if path == "/drive/v3/about" and method == "GET":
                self._reply(
                    200,
                    {
                        "user": {"displayName": "Test User", "emailAddress": "user@example.com"},
                        "storageQuota": {"limit": str(drive.quota_limit), "usage": str(drive.quota_usage)},
                    },
                )
            elif path == "/drive/v3/files" and method == "GET":
                self._list(query)
            elif path == "/drive/v3/files" and method == "POST":
                self._create(json.loads(body or b"{}"), mode)
            elif path.startswith("/drive/v3/files/") and method == "GET":
                self._get(path.rsplit("/", 1)[1], query)
            elif path.startswith("/drive/v3/files/") and method == "PATCH":
                self._patch(path.rsplit("/", 1)[1], query, json.loads(body or b"{}"), mode)
            elif path == "/upload/drive/v3/files" and method == "POST":
                self._start(query, json.loads(body or b"{}"))
            elif path.startswith("/upload/session/") and method == "PUT":
                self._put(path.rsplit("/", 1)[1], body, mode)
            else:
                self._error(404, "notFound", f"No route for {method} {path}")

        def do_GET(self) -> None:
            self._dispatch("GET")

        def do_POST(self) -> None:
            self._dispatch("POST")

        def do_PUT(self) -> None:
            self._dispatch("PUT")

        def do_PATCH(self) -> None:
            self._dispatch("PATCH")

        # ── OAuth ──

        def _token(self, body: bytes) -> None:
            form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            drive.token_calls.append(form)
            if form.get("client_id") != CLIENT_ID or form.get("client_secret") != CLIENT_SECRET:
                self._reply(401, {"error": "invalid_client"})
                return
            if form.get("grant_type") == "authorization_code":
                request = drive.codes.pop(form.get("code", ""), None)
                verifier = form.get("code_verifier", "")
                challenge = (
                    base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                )
                if (
                    request is None
                    or request.get("code_challenge") != challenge
                    or request.get("redirect_uri") != form.get("redirect_uri")
                ):
                    self._reply(400, {"error": "invalid_grant", "error_description": "Bad Request"})
                    return
                self._reply(
                    200,
                    {
                        "access_token": drive.issue_token(),
                        "expires_in": drive.expires_in,
                        "refresh_token": drive.refresh_token,
                        "scope": request.get("scope", ""),
                        "token_type": "Bearer",
                    },
                )
            elif form.get("grant_type") == "refresh_token":
                if not drive.refresh_token or form.get("refresh_token") != drive.refresh_token:
                    self._reply(
                        400,
                        {"error": "invalid_grant", "error_description": "Token has been expired or revoked."},
                    )
                    return
                self._reply(
                    200,
                    {
                        "access_token": drive.issue_token(),
                        "expires_in": drive.expires_in,
                        "scope": SCOPE,
                        "token_type": "Bearer",
                    },
                )
            else:
                self._reply(400, {"error": "unsupported_grant_type"})

        # ── files ──

        def _list(self, query: dict[str, str]) -> None:
            match = _PARENT_RE.match(query.get("q", ""))
            if match is None:
                self._error(400, "invalid", f"Unsupported query: {query.get('q')!r}")
                return
            parent = match.group(1).replace("\\'", "'").replace("\\\\", "\\")
            with drive._lock:
                items = sorted(
                    (
                        i
                        for i in drive.items.values()
                        if parent in i["parents"] and drive.visible(i) and not drive.is_trashed(i["id"])
                    ),
                    key=lambda i: i["order"],
                )
            start = int(query.get("pageToken") or 0)
            size = min(int(query.get("pageSize") or 100), drive.page_size)
            payload: dict[str, Any] = {"files": [drive.resource(i) for i in items[start : start + size]]}
            if start + size < len(items):
                payload["nextPageToken"] = str(start + size)
            self._reply(200, payload)

        def _create(self, meta: dict[str, Any], mode: str | None) -> None:
            is_folder = meta.get("mimeType") == FOLDER_MIME
            item_id = drive.add(
                str(meta.get("name") or ""),
                (meta.get("parents") or ["root"])[0],
                content=None if is_folder else b"",
            )
            drive.items[item_id]["mimeType"] = meta.get("mimeType") or "application/octet-stream"
            drive.items[item_id]["modifiedTime"] = meta.get("modifiedTime")
            if mode == "drop_after":  # created, but the answer never arrives
                self._drop()
                return
            self._reply(200, drive.resource(drive.items[item_id]))

        def _get(self, item_id: str, query: dict[str, str]) -> None:
            item = drive.items.get(item_id)
            if item is None or not drive.visible(item):
                self._error(404, "notFound", f"File not found: {item_id}.")
                return
            self._reply(200, drive.resource(item, query.get("fields", "")))

        def _patch(
            self, item_id: str, query: dict[str, str], changes: dict[str, Any], mode: str | None
        ) -> None:
            with drive._lock:
                item = drive.items.get(item_id)
                if item is None or not drive.visible(item):
                    self._error(404, "notFound", f"File not found: {item_id}.")
                    return
                add = [p for p in query.get("addParents", "").split(",") if p]
                remove = [p for p in query.get("removeParents", "").split(",") if p]
                for parent in add:
                    folder = drive.items.get(parent)
                    if parent != "root" and (
                        folder is None or folder["content"] is not None or not drive.visible(folder)
                    ):
                        self._error(404, "notFound", f"File not found: {parent}.")
                        return
                parents = [p for p in item["parents"] if p not in remove]
                parents += [p for p in add if p not in parents]
                if len(parents) != 1 and (drive.strict_parents or not parents):  # one folder per file
                    reason = "cannotAddParent" if parents else "invalid"
                    self._error(403, reason, "Increasing the number of parents is not allowed")
                    return
                item["parents"] = parents
                if changes.get("trashed") and item["mimeType"] == FOLDER_MIME:
                    drive.folders_trashed.append(item_id)  # never by tgdl: fails the test
                for key in ("trashed", "name"):
                    if key in changes:
                        item[key] = changes[key]
            if mode == "drop_after":  # changed, but the answer never arrives
                self._drop()
                return
            self._reply(200, drive.resource(item, query.get("fields", "")))

        # ── resumable uploads ──

        def _start(self, query: dict[str, str], meta: dict[str, Any]) -> None:
            if query.get("uploadType") != "resumable":
                self._error(400, "invalid", "Only resumable uploads are supported")
                return
            session = drive.next_id("session-")
            drive.sessions[session] = {
                "meta": meta,
                "total": int(self.headers.get("X-Upload-Content-Length") or 0),
                "mime": self.headers.get("X-Upload-Content-Type") or "application/octet-stream",
                "data": bytearray(),
                "item": None,
            }
            self._reply(200, None, {"Location": f"{drive.url}/upload/session/{session}"})

        def _progress(self, session: dict[str, Any]) -> None:
            if session["item"] is not None:
                self._reply(200, drive.resource(drive.items[session["item"]]))
                return
            have = len(session["data"])
            self._reply(308, None, {"Range": f"bytes=0-{have - 1}"} if have else {})

        def _put(self, session_id: str, body: bytes, mode: str | None) -> None:
            session = drive.sessions.get(session_id)
            if session is None or mode == "expired":
                self._error(404, "notFound", "Upload session not found")
                return
            content_range = self.headers.get("Content-Range") or ""
            drive.ranges.append(content_range)
            total = session["total"]
            if content_range == f"bytes */{total}":
                self._progress(session)
                return
            match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", content_range)
            if match is None or int(match.group(3)) != total:
                self._error(400, "invalid", f"Bad Content-Range: {content_range!r}")
                return
            first, last = int(match.group(1)), int(match.group(2))
            if first != len(session["data"]) or last - first + 1 != len(body):
                self._error(400, "invalid", f"Chunk {content_range!r} does not continue the upload")
                return
            if last + 1 < total and len(body) % CHUNK_UNIT:
                self._error(400, "invalid", "Chunks must be multiples of 256 KiB")
                return
            if mode == "partial":  # keep only the first half of the chunk
                body = body[: (len(body) // 2 // CHUNK_UNIT) * CHUNK_UNIT]
            session["data"] += body
            if len(session["data"]) == total:
                meta = session["meta"]
                content = bytes(session["data"])
                if drive.corrupt_next:
                    drive.corrupt_next = False
                    content = bytes([content[0] ^ 0xFF]) + content[1:]
                item_id = drive.add(
                    str(meta.get("name") or ""), (meta.get("parents") or ["root"])[0], content=content
                )
                drive.items[item_id]["mimeType"] = session["mime"]
                drive.items[item_id]["modifiedTime"] = meta.get("modifiedTime")
                session["item"] = item_id
            if mode == "drop_after":  # stored, but the answer never arrives
                self._drop()
                return
            self._progress(session)

    return Handler


class StreamApi:
    """Duck-typed TdApi for drive mode: messages with media and `read_remote_part`.

    `files` maps message ids to their bytes. `errors[(message_id, offset)]` is a list of
    exceptions raised by successive reads of that part; `delay(offset)` shapes latency.
    `reads` lists the parts read (message id, offset) and `lookups` the messages asked for.
    """

    PART = 1 << 20

    def __init__(self, files: dict[int, bytes], chat_id: int = -100123) -> None:
        import asyncio

        self._asyncio = asyncio
        self.files = dict(files)
        self.chat_id = chat_id
        self.errors: dict[tuple[int, int], list[BaseException]] = {}
        self.delay: Callable[[int], float] = lambda offset: 0.0
        self.reads: list[tuple[int, int]] = []
        self.lookups: list[int] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.cancelled_reads = 0
        self.missing: set[int] = set()
        self.dates: dict[int, int] = {}
        self.gate: Any = None  # an asyncio.Event the reads wait for, when set

    @staticmethod
    def file_id(message_id: int) -> int:
        return 5000 + message_id

    async def supports_remote_read(self) -> bool:
        return True

    async def get_message(self, chat_id: int, message_id: int) -> Any:
        from tgdl.models import Media, MediaKind, Message

        assert chat_id == self.chat_id
        self.lookups.append(message_id)
        if message_id in self.missing:
            return None
        data = self.files[message_id]
        media = Media(
            MediaKind.VIDEO, self.file_id(message_id), f"U{message_id}", len(data), "mp4", "video/mp4"
        )
        return Message(id=message_id, chat_id=chat_id, date=self.dates.get(message_id, 0), media=media)

    async def read_remote_part(self, file_id: int, offset: int, count: int = PART) -> bytes:
        message_id = file_id - 5000
        self.reads.append((message_id, offset))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.gate is not None:
                await self.gate.wait()
            await self._asyncio.sleep(self.delay(offset))
            script = self.errors.get((message_id, offset))
            if script:
                raise script.pop(0)
            return self.files[message_id][offset : offset + count]
        except self._asyncio.CancelledError:
            self.cancelled_reads += 1
            raise
        finally:
            self.in_flight -= 1


class AppApi(StreamApi):
    """StreamApi plus what `App` needs to load a channel: history, channel info, chats.

    `messages` is the channel (oldest first); `files` maps the ids of its media messages to
    their bytes. Every `get_message` hands out a fresh file id, as TDLib sessions do.
    """

    def __init__(self, messages: list[Any], files: dict[int, bytes], title: str = "Series") -> None:
        chat_id = messages[0].chat_id
        super().__init__(files, chat_id)
        self.messages = list(messages)
        self.title = title
        self.remote_read = True
        self.fetches: list[int | None] = []
        self._owners: dict[int, int] = {}
        self._next_file = 9000

    async def supports_remote_read(self) -> bool:
        return self.remote_read

    async def list_chats(self) -> list[Any]:
        return [await self.get_chat(self.chat_id)]

    async def get_chat(self, chat_id: int) -> Any:
        from tgdl.models import Chat, ChatKind

        return Chat(chat_id, self.title, ChatKind.CHANNEL)

    async def channel_info(self, chat_id: int) -> Any:
        from tgdl.models import ChannelInfo

        return ChannelInfo(chat_id=chat_id, title=self.title)

    async def fetch_history(self, chat_id: int, *, newer_than: int | None = None, on_progress: Any = None):
        self.fetches.append(newer_than)
        return [m for m in self.messages if newer_than is None or m.id > newer_than]

    async def build_tag_index(self, chat_id: int, tags: Any, **kwargs: Any) -> dict[str, tuple[int, ...]]:
        return {}

    async def get_message(self, chat_id: int, message_id: int) -> Any:
        import dataclasses

        self.lookups.append(message_id)
        if message_id in self.missing:
            return None
        message = next(m for m in self.messages if m.id == message_id)
        self._next_file += 1
        self._owners[self._next_file] = message_id
        return dataclasses.replace(message, media=dataclasses.replace(message.media, file_id=self._next_file))

    async def read_remote_part(self, file_id: int, offset: int, count: int = StreamApi.PART) -> bytes:
        return await super().read_remote_part(5000 + self._owners[file_id], offset, count)

    # ── usernames and links: the requests of `TdApi`, none of which joins a chat ──

    def _post(self, link: str) -> int | None:
        """The post number of a link to a post of this channel (`https://t.me/c/<n>/<post>`,
        the form a private channel has); None for any other text."""
        match = re.fullmatch(r"https://t\.me/c/(\d+)/(\d+)(\?single)?", link)
        if match is None or -(10**12) - int(match[1]) != self.chat_id:
            return None
        return int(match[2])

    async def search_public_chat(self, username: str) -> Any:
        from tgdl.tdlib.client import TdError

        raise TdError(400, "USERNAME_NOT_OCCUPIED")  # the channel has no public username

    async def link_type(self, link: str) -> Any:
        from tgdl.tdlib.client import TdError
        from tgdl.tdlib.normalize import LINK_MESSAGE, LinkType

        if self._post(link) is None:
            raise TdError(404, "Not Found")
        return LinkType(LINK_MESSAGE, link)

    async def message_link_info(self, url: str) -> Any:
        from tgdl.tdlib.normalize import MessageLink

        number = self._post(url)
        message = next((m for m in self.messages if number and m.id == number << 20), None)
        album = message is not None and message.album_id != 0 and not url.endswith("?single")
        return MessageLink(self.chat_id, message, album)

    async def check_invite_link(self, invite_link: str) -> Any:
        from tgdl.tdlib.client import TdError

        raise TdError(400, "INVITE_HASH_EXPIRED")
