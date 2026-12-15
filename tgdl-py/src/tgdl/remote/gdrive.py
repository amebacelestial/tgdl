"""Google Drive (API v3) as a `RemoteStore`: folders, listings and resumable uploads.

Uploads follow Drive's resumable protocol: a session is opened with the file's name, folder
and size, then the bytes are sent in chunks (multiples of 256 KiB) as they arrive from
Telegram. A failed chunk is resumed by asking the session how many bytes it holds, so a
network hiccup never restarts a file and never needs the bytes again from Telegram. When
the upload completes, Drive's MD5 of the stored file is compared with the MD5 of the bytes
that were sent.

A file that is already on the drive gets a new place with one `files.update` (`addParents` /
`removeParents` and the name): its content is never sent again.

HTTP is blocking (`tgdl.remote.http`) and runs in worker threads; the public methods are
coroutines. Endpoints are parameters so the tests can point the client at a local server.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlencode

from tgdl.remote.base import (
    RemoteAccount,
    RemoteAuthError,
    RemoteError,
    RemoteFile,
    RemoteListing,
    RemoteNotFoundError,
    RemoteQuotaError,
    RemoteRefusedError,
    RemoteUnavailableError,
)
from tgdl.remote.http import Http, Response, TransportError
from tgdl.remote.oauth import Credentials

log = logging.getLogger(__name__)

API_BASE = "https://www.googleapis.com/drive/v3"
UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"
DEFAULT_MIME = "application/octet-stream"
#: Drive accepts chunks in multiples of this size (the last chunk excepted).
CHUNK_UNIT = 256 * 1024
#: Bytes sent per request: 8 MiB keeps memory low and a retry cheap.
DEFAULT_CHUNK = 32 * CHUNK_UNIT
PAGE_SIZE = 1000
FILE_FIELDS = "id,name,size,md5Checksum,mimeType"
#: What a move needs to know about a file, and what it reads back.
MOVE_FIELDS = FILE_FIELDS + ",parents,trashed"

DEFAULT_RETRIES = 6
BACKOFF_BASE = 1.0
BACKOFF_MAX = 32.0

_TRANSIENT_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_TRANSIENT_REASONS = frozenset(
    {
        "rateLimitExceeded",
        "userRateLimitExceeded",
        "sharingRateLimitExceeded",
        "backendError",
        "internalError",
    }
)
# Error reasons as the "Resolve errors" guide of the Drive API documents them
# (developers.google.com/workspace/drive/api/guides/handle-errors).
#: A limit of the account, of a shared drive or of the Google Cloud project: no other request
#: can succeed either, so a run ends at once. What the limit is, for the message.
_LIMITS = {
    "storageQuotaExceeded": "the storage of the Google account is full",
    "teamDriveFileLimitExceeded": (
        "the shared drive holds as many items as Google allows (1,000,000, trashed ones included)"
    ),
    "activeItemCreationLimitExceeded": (
        "the Google account created as many items as Google allows (500 million)"
    ),
    "dailyLimitExceeded": (
        "the Google Cloud project of the drive login reached the daily request limit set for it (its "
        "Queries per day quota in the Google Cloud console: raise it there, or try again tomorrow)"
    ),
    "quotaExceeded": "a quota of Google Drive was reached",  # Google's generic reason
}
#: About one file or folder (tgdl may not change it, or a limit of that folder): the request
#: is not repeated, and the other files are not concerned.
_REFUSED_REASONS = frozenset(
    {
        "insufficientFilePermissions",
        "appNotAuthorizedToFile",
        "numChildrenInNonRootLimitExceeded",
        "myDriveHierarchyDepthLimitExceeded",
        "teamDriveHierarchyTooDeep",
    }
)
_AUTH_REASONS = frozenset({"authError", "accessNotConfigured", "insufficientPermissions", "forbidden"})


def _reasons(response: Response) -> tuple[set[str], str]:
    """(error reasons, message) of a Drive error body."""
    data = response.json()
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return set(), ""
    reasons = {str(e.get("reason")) for e in error.get("errors") or () if isinstance(e, dict)}
    return reasons, str(error.get("message") or "")


def _is_transient(response: Response) -> bool:
    if response.status in _TRANSIENT_STATUS:
        return True
    return response.status == 403 and bool(_reasons(response)[0] & _TRANSIENT_REASONS)


def _error(response: Response, what: str) -> RemoteError:
    reasons, message = _reasons(response)
    detail = message or f"HTTP {response.status}"
    text = f"Google Drive could not {what}: {detail}"
    limit = next((_LIMITS[reason] for reason in sorted(reasons) if reason in _LIMITS), "")
    if limit:
        return RemoteQuotaError(f"Google Drive could not {what}: {limit} (a Google limit: {detail})")
    if response.status == 401 or (response.status == 403 and reasons & _AUTH_REASONS):
        return RemoteAuthError(text)
    if response.status == 403 and reasons & _REFUSED_REASONS:
        return RemoteRefusedError(text)
    if _is_transient(response):
        return RemoteUnavailableError(text)
    return RemoteError(text)


def _retry_after(response: Response) -> float | None:
    value = response.header("retry-after")
    try:
        return max(0.0, float(value)) if value else None
    except ValueError:
        return None


def _received(response: Response) -> int:
    """Bytes a resumable session holds, from a 308 answer (no Range header = none)."""
    value = response.header("range")
    if not value or "-" not in value:
        return 0
    try:
        return int(value.rsplit("-", 1)[1]) + 1
    except ValueError:
        return 0


def _quote_query(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _file(data: dict[str, Any]) -> RemoteFile:
    return RemoteFile(
        id=str(data.get("id") or ""),
        name=str(data.get("name") or ""),
        size=int(data.get("size") or 0),
        md5=str(data.get("md5Checksum") or "").lower(),
    )


class GoogleDrive:
    provider = "gdrive"
    label = "Google Drive"
    root_id = "root"

    def __init__(
        self,
        credentials: Credentials,
        http: Http | None = None,
        *,
        api_base: str = API_BASE,
        upload_base: str = UPLOAD_BASE,
        chunk_size: int = DEFAULT_CHUNK,
        retries: int = DEFAULT_RETRIES,
        backoff: float = BACKOFF_BASE,
    ) -> None:
        if chunk_size <= 0 or chunk_size % CHUNK_UNIT:
            raise ValueError(f"chunk_size must be a positive multiple of {CHUNK_UNIT}")
        self.credentials = credentials
        self.http = http or credentials.http
        self.api_base = api_base.rstrip("/")
        self.upload_base = upload_base.rstrip("/")
        self.chunk_size = chunk_size
        self.retries = max(0, retries)
        self.backoff = backoff
        self._listings: dict[str, RemoteListing] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ─── blocking core (worker threads) ───────────────────────

    def _send(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        body: bytes | None = None,
        repeatable: bool | None = None,
        retry: bool = True,
    ) -> Response:
        """One authorized request. With `retry`, network failures and transient answers are
        repeated with exponential backoff; the last answer is returned whatever its status."""
        delay = self.backoff
        failures = 0
        refreshed = False
        while True:
            token = self.credentials.access_token()
            send = {**(headers or {}), "Authorization": f"Bearer {token}"}
            try:
                response = self.http.request(method, url, headers=send, body=body, repeatable=repeatable)
            except TransportError as exc:
                failures += 1
                if not retry or failures > self.retries:
                    raise
                log.debug("Drive request failed (%s); retry %d in %.1fs", exc, failures, delay)
                time.sleep(delay)
                delay = min(delay * 2, BACKOFF_MAX)
                continue
            if response.status == 401 and not refreshed:
                refreshed = True
                self.credentials.invalidate()
                continue
            if retry and _is_transient(response) and failures < self.retries:
                failures += 1
                wait = _retry_after(response)
                time.sleep(delay if wait is None else min(wait, BACKOFF_MAX))
                delay = min(delay * 2, BACKOFF_MAX)
                continue
            return response

    def _json(
        self,
        method: str,
        path: str,
        what: str,
        *,
        params: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        retry: bool = True,
    ) -> dict[str, Any]:
        url = f"{self.api_base}{path}"
        if params:
            url += "?" + urlencode(params)
        headers: dict[str, str] = {}
        body: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=UTF-8"
            body = json.dumps(payload).encode("utf-8")
        try:
            response = self._send(method, url, headers=headers, body=body, retry=retry)
        except TransportError as exc:
            raise RemoteUnavailableError(f"Google Drive could not {what}: network error ({exc})") from exc
        if not response.ok:
            raise _error(response, what)
        data = response.json()
        return data if isinstance(data, dict) else {}

    def _fetch_listing(self, folder_id: str) -> RemoteListing:
        listing = RemoteListing()
        page = ""
        while True:
            params = {
                "q": f"'{_quote_query(folder_id)}' in parents and trashed = false",
                "fields": f"nextPageToken,files({FILE_FIELDS})",
                "pageSize": str(PAGE_SIZE),
                "orderBy": "createdTime",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page:
                params["pageToken"] = page
            data = self._json("GET", "/files", "list a folder", params=params)
            for item in data.get("files") or ():
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                if item.get("mimeType") == FOLDER_MIME:
                    listing.add_folder(str(item.get("name") or ""), str(item["id"]))
                else:
                    listing.add_file(_file(item))
            page = str(data.get("nextPageToken") or "")
            if not page:
                return listing

    def _create_folder(self, parent_id: str, name: str) -> str:
        """Create a folder; if the answer is lost, look before creating again (Drive would
        happily keep two folders with the same name)."""
        payload = {"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]}
        params = {"fields": "id", "supportsAllDrives": "true"}
        delay = self.backoff
        for attempt in range(self.retries + 1):
            try:
                data = self._json(
                    "POST", "/files", "create a folder", params=params, payload=payload, retry=False
                )
            except (RemoteAuthError, RemoteQuotaError, RemoteRefusedError):
                raise
            except RemoteError:
                if attempt >= self.retries:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, BACKOFF_MAX)
                existing = self._fetch_listing(parent_id).folder(name)
                if existing:
                    return existing
                continue
            folder_id = str(data.get("id") or "")
            if not folder_id:
                raise RemoteError("Google Drive could not create a folder: no id in the answer")
            return folder_id
        raise RemoteError("Google Drive could not create a folder")  # pragma: no cover

    def _metadata(self, file_id: str, what: str) -> dict[str, Any]:
        """Name, parents and size of a file; `RemoteNotFoundError` when it is deleted or in
        the trash."""
        url = f"{self.api_base}/files/{quote(file_id, safe='')}?" + urlencode(
            {"fields": MOVE_FIELDS, "supportsAllDrives": "true"}
        )
        try:
            response = self._send("GET", url)
        except TransportError as exc:
            raise RemoteUnavailableError(f"Google Drive could not {what}: network error ({exc})") from exc
        if response.status == 404:
            raise RemoteNotFoundError(
                f"Google Drive could not {what}: it was not found (deleted, or not visible to this login)"
            )
        if not response.ok:
            raise _error(response, what)
        data = response.json()
        data = data if isinstance(data, dict) else {}
        if data.get("trashed"):
            raise RemoteNotFoundError(f"Google Drive could not {what}: it is in the trash")
        return data

    def _move(self, file_id: str, folder_id: str, name: str | None, parent_id: str | None) -> dict[str, Any]:
        """Put a file into `folder_id` (and rename it) with one `files.update`.

        A file has one parent, so the request names the folder it leaves (`removeParents`)
        together with the one it enters (`addParents`). The folder it leaves is `parent_id`
        when the caller knows it, else it is read from the file. The request is never
        repeated blindly: after a failure, a lost answer or a refusal the file is read
        again, because the move may have gone through and the parents may not be what was
        assumed. The answer to an accepted request is checked too: it carries the parents
        the file has now.
        """
        what = "move the file"
        parents = [parent_id] if parent_id else None
        verified = False  # whether `parents` was read from the file itself
        delay = self.backoff
        failures = 0
        failure: RemoteError
        while True:
            if parents is None:
                current = self._metadata(file_id, what)
                parents = [str(p) for p in current.get("parents") or ()]
                verified = True
                if folder_id in parents and (name is None or current.get("name") == name):
                    return current  # already there: an earlier request went through
            params = {"fields": MOVE_FIELDS, "supportsAllDrives": "true"}
            leaving = [p for p in parents if p != folder_id]
            if folder_id not in parents:
                params["addParents"] = folder_id
            if leaving:
                params["removeParents"] = ",".join(leaving)
            url = f"{self.api_base}/files/{quote(file_id, safe='')}?" + urlencode(params)
            body = json.dumps({} if name is None else {"name": name}).encode("utf-8")
            headers = {"Content-Type": "application/json; charset=UTF-8"}
            wait: float | None = None
            try:
                response = self._send("PATCH", url, headers=headers, body=body, retry=False)
            except TransportError as exc:
                failure = RemoteUnavailableError(f"Google Drive could not {what}: network error ({exc})")
            else:
                if response.ok:
                    data = response.json()
                    data = data if isinstance(data, dict) else {}
                    if data.get("trashed"):
                        raise RemoteNotFoundError(f"Google Drive could not {what}: it is in the trash")
                    now = [str(p) for p in data.get("parents") or ()]
                    if now and now != [folder_id] and not verified:
                        # Accepted, but the file is not (only) where it belongs: it was not
                        # in the folder the caller named. Finish from what the answer says.
                        parents, verified = now, True
                        continue
                    return data
                if response.status == 404 and verified:
                    self._metadata(file_id, what)  # raises when it is the file that is gone
                    raise RemoteError(f"Google Drive could not {what}: the destination folder is gone")
                failure = _error(response, what)
                if isinstance(failure, RemoteAuthError | RemoteQuotaError):
                    raise failure
                if not _is_transient(response):
                    if verified:
                        raise failure  # refused with the file's real parents: asking again cannot help
                    parents = None  # refused with the caller's hint: read where the file really is
                    continue
                wait = _retry_after(response)
            failures += 1
            if failures > self.retries:
                raise failure
            log.debug("Moving %s failed (%s); looking at the file again in %.1fs", file_id, failure, delay)
            time.sleep(delay if wait is None else min(wait, BACKOFF_MAX))
            delay = min(delay * 2, BACKOFF_MAX)
            parents = None

    def _start_session(
        self, folder_id: str, name: str, size: int, mime_type: str, modified: int | None
    ) -> str:
        metadata: dict[str, Any] = {"name": name, "parents": [folder_id], "mimeType": mime_type}
        if modified:
            metadata["modifiedTime"] = datetime.fromtimestamp(modified, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        url = f"{self.upload_base}/files?" + urlencode(
            {"uploadType": "resumable", "supportsAllDrives": "true", "fields": FILE_FIELDS}
        )
        headers = {
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(size),
        }
        try:
            # Opening a session twice is harmless: an unused session simply expires.
            response = self._send(
                "POST", url, headers=headers, body=json.dumps(metadata).encode("utf-8"), repeatable=True
            )
        except TransportError as exc:
            raise RemoteError(f"Google Drive could not start an upload: network error ({exc})") from exc
        if not response.ok:
            raise _error(response, "start an upload")
        session = response.header("location")
        if not session:
            raise RemoteError("Google Drive could not start an upload: no session address in the answer")
        return session

    def _session_put(self, session: str, content_range: str, body: bytes) -> Response:
        headers = {"Content-Range": content_range, "Content-Type": DEFAULT_MIME}
        token = self.credentials.access_token()
        headers["Authorization"] = f"Bearer {token}"
        return self.http.request("PUT", session, headers=headers, body=body, repeatable=False)

    def _put_chunk(self, session: str, offset: int, chunk: bytes, total: int) -> dict[str, Any] | None:
        """Send the bytes ``offset .. offset+len(chunk)-1`` of the file.

        Returns the file resource when this chunk completed the upload, else None. After any
        failure the session is asked how many bytes it holds and only the rest is sent again.
        """
        end = offset + len(chunk)
        start = offset  # first byte the session still needs
        delay = self.backoff
        failures = 0
        probe = False

        def failed(reason: str, wait: float | None = None) -> None:
            nonlocal failures, delay, probe
            failures += 1
            if failures > self.retries:
                raise RemoteError(f"Google Drive upload failed: {reason}")
            log.debug("Upload chunk at %d failed (%s); attempt %d", offset, reason, failures)
            time.sleep(delay if wait is None else min(wait, BACKOFF_MAX))
            delay = min(delay * 2, BACKOFF_MAX)
            probe = True

        while True:
            try:
                if probe:
                    response = self._session_put(session, f"bytes */{total}", b"")
                else:
                    response = self._session_put(
                        session, f"bytes {start}-{end - 1}/{total}", chunk[start - offset :]
                    )
            except TransportError as exc:
                failed(f"network error ({exc})")
                continue
            status = response.status
            if status in (200, 201):
                data = response.json()
                return data if isinstance(data, dict) else {}
            if status == 308:
                received = _received(response)
                if received >= end:
                    return None
                if received < offset:
                    raise RemoteError("Google Drive upload failed: the session lost bytes already sent")
                if not probe and received <= start:
                    failed("the session did not accept the chunk")
                    continue
                start = received
                probe = False
                continue
            if status == 401:
                self.credentials.invalidate()
                failed("authorization rejected")
                continue
            if status in (404, 410):
                raise RemoteError("Google Drive upload failed: the upload session expired")
            if _is_transient(response):
                failed(f"HTTP {status}", _retry_after(response))
                continue
            raise _error(response, "upload the file")

    # ─── async API ────────────────────────────────────────────

    def _lock(self, folder_id: str) -> asyncio.Lock:
        lock = self._locks.get(folder_id)
        if lock is None:
            lock = self._locks[folder_id] = asyncio.Lock()
        return lock

    async def _load(self, folder_id: str, *, refresh: bool = False) -> RemoteListing:
        """Listing of a folder; the caller holds the folder's lock."""
        listing = None if refresh else self._listings.get(folder_id)
        if listing is None:
            listing = self._listings[folder_id] = await asyncio.to_thread(self._fetch_listing, folder_id)
        return listing

    async def account(self) -> RemoteAccount:
        data = await asyncio.to_thread(
            self._json,
            "GET",
            "/about",
            "read the account",
            params={"fields": "user(displayName,emailAddress),storageQuota(limit,usage)"},
        )
        user = data.get("user")
        quota = data.get("storageQuota")
        user = user if isinstance(user, dict) else {}
        quota = quota if isinstance(quota, dict) else {}
        return RemoteAccount(
            name=str(user.get("displayName") or ""),
            email=str(user.get("emailAddress") or ""),
            limit=int(quota.get("limit") or 0),
            usage=int(quota.get("usage") or 0),
        )

    async def listing(self, folder_id: str, *, refresh: bool = False) -> RemoteListing:
        async with self._lock(folder_id):
            return await self._load(folder_id, refresh=refresh)

    async def ensure_folder(self, parent_id: str, name: str) -> str:
        async with self._lock(parent_id):
            listing = await self._load(parent_id)
            found = listing.folder(name)
            if found:
                return found
            folder_id = await asyncio.to_thread(self._create_folder, parent_id, name)
            listing.add_folder(name, folder_id)
            self._listings.setdefault(folder_id, RemoteListing())  # just created: known to be empty
            log.debug("Created Drive folder %r in %s", name, parent_id)
            return folder_id

    async def ensure_path(self, parent_id: str, parts: Sequence[str]) -> str:
        folder_id = parent_id
        for part in parts:
            folder_id = await self.ensure_folder(folder_id, part)
        return folder_id

    async def folder_exists(self, folder_id: str) -> bool:
        def check() -> bool:
            url = f"{self.api_base}/files/{quote(folder_id, safe='')}?" + urlencode(
                {"fields": "id,mimeType,trashed", "supportsAllDrives": "true"}
            )
            try:
                response = self._send("GET", url)
            except TransportError as exc:
                raise RemoteError(f"Google Drive could not check a folder: network error ({exc})") from exc
            if response.status == 404:
                return False
            if not response.ok:
                raise _error(response, "check a folder")
            data = response.json()
            return data.get("mimeType") == FOLDER_MIME and not data.get("trashed")

        return await asyncio.to_thread(check)

    async def upload(
        self,
        folder_id: str,
        name: str,
        size: int,
        source: AsyncIterator[bytes],
        *,
        mime_type: str | None = None,
        modified: int | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> RemoteFile:
        mime = mime_type or DEFAULT_MIME
        if size <= 0:
            return await self._upload_empty(folder_id, name, mime, modified, source)
        session = await asyncio.to_thread(self._start_session, folder_id, name, size, mime, modified)
        digest = hashlib.md5(usedforsecurity=False)
        buffer = bytearray()
        sent = 0
        resource: dict[str, Any] | None = None

        async def flush(chunk: bytes) -> None:
            nonlocal sent, resource
            if sent + len(chunk) > size:
                raise RemoteError(f"The source sent more than the announced {size} bytes")
            digest.update(chunk)
            resource = await asyncio.to_thread(self._put_chunk, session, sent, chunk, size)
            sent += len(chunk)
            if on_progress is not None:
                on_progress(sent)

        async for part in source:
            buffer += part
            while len(buffer) >= self.chunk_size:
                chunk = bytes(buffer[: self.chunk_size])
                del buffer[: self.chunk_size]
                await flush(chunk)
        produced = sent + len(buffer)
        if produced > size:
            raise RemoteError(f"The source sent more than the announced {size} bytes")
        if produced < size:
            # Checked before sending the tail: a short last chunk would end the session badly.
            raise RemoteError(f"The source ended after {produced} of {size} bytes")
        if buffer:
            await flush(bytes(buffer))
        if resource is None:
            raise RemoteError("Google Drive did not confirm the end of the upload")
        remote = _file(resource)
        if not remote.id:
            raise RemoteError("Google Drive did not return the uploaded file")
        if not remote.md5 or not remote.size:
            remote = await self._stat(remote.id)
        expected = digest.hexdigest()
        if remote.size != size or (remote.md5 and remote.md5 != expected):
            await self._discard(remote.id)
            raise RemoteError(
                f"Google Drive stored a different file than the one sent ({remote.size} bytes, "
                f"MD5 {remote.md5 or '?'}; expected {size} bytes, MD5 {expected})"
            )
        remote = RemoteFile(remote.id, remote.name or name, size, remote.md5 or expected)
        async with self._lock(folder_id):
            (await self._load(folder_id)).add_file(remote, replace=True)
        return remote

    async def _upload_empty(
        self, folder_id: str, name: str, mime: str, modified: int | None, source: AsyncIterator[bytes]
    ) -> RemoteFile:
        async for part in source:
            if part:
                raise RemoteError("The source sent bytes for a file announced as empty")
        payload: dict[str, Any] = {"name": name, "parents": [folder_id], "mimeType": mime}
        if modified:
            payload["modifiedTime"] = datetime.fromtimestamp(modified, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        data = await asyncio.to_thread(
            self._json,
            "POST",
            "/files",
            "create the file",
            params={"fields": FILE_FIELDS, "supportsAllDrives": "true"},
            payload=payload,
        )
        remote = _file(data)
        async with self._lock(folder_id):
            (await self._load(folder_id)).add_file(remote, replace=True)
        return remote

    async def _stat(self, file_id: str) -> RemoteFile:
        data = await asyncio.to_thread(
            self._json,
            "GET",
            f"/files/{quote(file_id, safe='')}",
            "read the uploaded file",
            params={"fields": FILE_FIELDS, "supportsAllDrives": "true"},
        )
        return _file(data)

    async def _discard(self, file_id: str) -> None:
        try:
            await self.trash(file_id)
        except RemoteError:
            log.warning("Could not remove the bad upload %s from Google Drive", file_id)

    async def trash(self, file_id: str) -> None:
        what = "move the file to the trash"
        path = f"/files/{quote(file_id, safe='')}"
        # Never a folder (whatever id a caller passes): it would take along what the user put
        # in it, which this login cannot see.
        found = await asyncio.to_thread(
            self._json, "GET", path, what, params={"fields": "id,mimeType", "supportsAllDrives": "true"}
        )
        if found.get("mimeType") == FOLDER_MIME:
            raise RemoteError(
                f"Google Drive could not {what}: it is a folder, and tgdl never moves a folder to the trash"
            )
        await asyncio.to_thread(
            self._json,
            "PATCH",
            path,
            what,
            params={"fields": "id", "supportsAllDrives": "true"},
            payload={"trashed": True},
        )
        for listing in self._listings.values():
            listing.remove_file(file_id)

    async def move(
        self, file_id: str, folder_id: str, *, name: str | None = None, parent_id: str | None = None
    ) -> RemoteFile:
        data = await asyncio.to_thread(self._move, file_id, folder_id, name, parent_id)
        moved = _file(data)
        remote = RemoteFile(moved.id or file_id, moved.name or name or "", moved.size, moved.md5)
        for listing in self._listings.values():
            listing.remove_file(file_id)
        target = self._listings.get(folder_id)
        if target is not None and remote.name:
            target.add_file(remote, replace=True)
        return remote

    async def close(self) -> None:
        self.http.close()


__all__ = ["API_BASE", "CHUNK_UNIT", "DEFAULT_CHUNK", "FOLDER_MIME", "UPLOAD_BASE", "GoogleDrive"]
