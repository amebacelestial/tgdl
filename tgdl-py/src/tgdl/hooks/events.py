"""What a hook receives: the event as one JSON document on standard input, and a few
environment variables for the simple cases.

Everything here is a pure function of the run's data (no I/O): `file_document`,
`channel_document` with `channel_records` (the lines of the list of the run's files),
`sync_document`; `encode_document` makes the bytes of standard input, `event_variables` the
variables, `hook_environment` the environment the program gets.

**The document** (schema version 1; docs/hooks-reference.md has it in full) is written as one line of
JSON with every character outside ASCII escaped (``\\u00e9``), so it reads the same whatever
text encoding the hook's language assumes for its standard input (PowerShell 5.1 assumes the
console's code page, Python on Windows the ANSI one). Text is passed as Telegram has it —
captions keep their line breaks — except half a surrogate pair, which no file, terminal or
JSON reader can take: it becomes U+FFFD (`clean`).

**The variables** are made of the same document. Their values are data that strangers wrote
(a channel title, a file name): `env_value` puts each on one line without control characters
or bidirectional controls (`tgdl.safetext.one_line`), and a value over `ENV_VALUE_LIMIT`
characters is left out rather than cut (the document has it). Captions are only in the
document. Telegram's credentials (``TGDL_API_ID``, ``TGDL_API_HASH``) are not passed on.
"""

from __future__ import annotations

import functools
import json
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from tgdl.safetext import one_line

if TYPE_CHECKING:
    from tgdl.indexer.filters import MediaFilter
    from tgdl.models import Entry, Message
    from tgdl.remote.base import RemoteFile

SCHEMA_VERSION = 1

TRIGGER_DOWNLOAD = "download"  # the channel page, the tree, a batch, `tgdl download`
TRIGGER_SYNC = "sync"  # `tgdl sync`, the menu's *Update downloaded channels*
TRIGGER_VERIFY = "verify"  # the files *Verify* (`verify --fix`) downloads again
TRIGGERS = (TRIGGER_DOWNLOAD, TRIGGER_SYNC, TRIGGER_VERIFY)

#: Lines of the list of files of a channel event (`channel_records`).
STATUS_DOWNLOADED = "downloaded"
STATUS_FAILED = "failed"
STATUS_NOT_STARTED = "not_started"

#: A variable whose value is longer than this is not set (the document has the value).
ENV_VALUE_LIMIT = 8192
#: Variables of tgdl's own environment that a hook does not get: Telegram credentials.
WITHHELD = ("TGDL_API_ID", "TGDL_API_HASH")
#: Every variable tgdl sets for a hook. A variable of one of these names that tgdl itself
#: inherited is dropped first, so a hook never sees a stale value.
EVENT_VARIABLES = (
    "TGDL_EVENT",
    "TGDL_HOOK_VERSION",
    "TGDL_ROOT",
    "TGDL_TRIGGER",
    "TGDL_CHAT_ID",
    "TGDL_CHAT_TITLE",
    "TGDL_CHAT_USERNAME",
    "TGDL_DESTINATION",
    "TGDL_CHANNEL_DIR",
    "TGDL_MESSAGE_ID",
    "TGDL_POST",
    "TGDL_FILE",
    "TGDL_FILE_RELATIVE",
    "TGDL_FILE_SIZE",
    "TGDL_FILE_TYPE",
    "TGDL_DRIVE_FILE_ID",
    "TGDL_DRIVE_URL",
    "TGDL_DOWNLOADED",
    "TGDL_FAILED",
    "TGDL_NOT_STARTED",
    "TGDL_CANCELLED",
    "TGDL_FILES_LIST",
    "TGDL_CHANNELS",
    "TGDL_FAILED_CHANNELS",
    "TGDL_GIVEN_UP",
    "TGDL_INTERRUPTED",
)

#: `tgdl.ui.flows.sync.SyncStatus` values as the sync document writes them.
SYNC_STATUS = {
    "up to date": "up_to_date",
    "updated": "updated",
    "failed": "failed",
    "interrupted": "interrupted",
    "would download": "planned",
}

_SERVER_SHIFT = 20  # `tgdl.selection.SERVER_SHIFT`: Message.id = post number << 20
_PRIVATE_BASE = 10**12  # chat id -100xxxxxxxxxx: t.me/c/xxxxxxxxxx
_USERNAME = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_SURROGATE = re.compile("[\ud800-\udfff]")
_TYPE_ORDER = ("pdf", "archive", "image", "video", "audio", "other", "document")


@dataclass(frozen=True, slots=True)
class ChannelRef:
    """What the events of one download run say about its channel."""

    chat_id: int
    title: str
    out_dir: Path  # the channel's local folder (for a drive channel: tgdl's metadata only)
    usernames: tuple[str, ...] = ()
    drive: bool = False
    trigger: str = TRIGGER_DOWNLOAD

    @property
    def username(self) -> str | None:
        return next((name for name in self.usernames if _USERNAME.match(name)), None)


class SyncChannelLike(Protocol):
    chat_id: int
    title: str
    out_dir: Path
    on_drive: bool
    drive_folder: str


class SyncReportLike(Protocol):
    """What `sync_document` reads of a `tgdl.ui.flows.sync.SyncReport`."""

    channel: Any
    status: Any
    new_messages: int
    new_files: int
    downloaded: int
    failed: int
    error: str
    brief: str


# ─── Pieces ───────────────────────────────────────────────────


#: The Unix times a document gives as a date, as `tgdl status` shows them (`library.unix_time`):
#: Windows' calendar functions refuse times before 1970 and after the year 3000 (a day is kept
#: off both ends for the time zones). A history can hold others (imported, damaged): unknown.
_KNOWN_TIMES = range(86_400, 32_503_593_600)


def iso_time(timestamp: float | None) -> str | None:
    """A Unix time as ``2026-12-14T21:03:10Z``; None (``null`` in a document, no variable) for
    0, None and a time out of `_KNOWN_TIMES`. Every time a document carries goes through here."""
    if timestamp is None or not _KNOWN_TIMES.start <= timestamp < _KNOWN_TIMES.stop:  # NaN too
        return None
    try:
        return datetime.fromtimestamp(timestamp, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def post_of(message_id: int) -> int | None:
    """The number a message link shows; None for a message that only exists locally."""
    if message_id > 0 and message_id % (1 << _SERVER_SHIFT) == 0:
        return message_id >> _SERVER_SHIFT
    return None


def message_link(chat_id: int, username: str | None, post: int | None) -> str | None:
    """``https://t.me/<username>/<post>``, or ``https://t.me/c/<id>/<post>`` for a channel
    without a username (it opens for members only)."""
    if post is None:
        return None
    if username:
        return f"https://t.me/{username}/{post}"
    if chat_id <= -_PRIVATE_BASE:
        return f"https://t.me/c/{-chat_id - _PRIVATE_BASE}/{post}"
    return None


def drive_file_url(provider: str, file_id: str) -> str | None:
    if provider == "gdrive" and _DRIVE_ID.match(file_id):
        return f"https://drive.google.com/file/d/{file_id}/view"
    return None


def drive_folder_url(provider: str, folder_id: str) -> str | None:
    if provider == "gdrive" and _DRIVE_ID.match(folder_id):
        return f"https://drive.google.com/drive/folders/{folder_id}"
    return None


@functools.cache
def _type_filters() -> tuple[tuple[str, MediaFilter], ...]:
    from tgdl.indexer.filters import MediaFilter

    return tuple((name, MediaFilter.from_choices([name])) for name in _TYPE_ORDER)


def file_type(msg: Message) -> str:
    """The file type as `--types` names it: pdf, archive, image, video, audio, other or
    document (the first that applies, in that order)."""
    for name, media_filter in _type_filters():
        if media_filter.accepts(msg):
            return name
    return "other"


def relative_path(path: Path, out_dir: Path) -> str:
    """`path` inside the channel folder, with ``/`` between its parts."""
    from tgdl.store.manifest import relative_posix

    return relative_posix(path, out_dir)


def clean(value: Any) -> Any:
    """`value` with half surrogate pairs replaced by U+FFFD in every string, tuples as
    lists: what `encode_document` can always write and every JSON reader takes."""
    if isinstance(value, str):
        return _SURROGATE.sub("�", value) if _SURROGATE.search(value) else value
    if isinstance(value, Mapping):
        return {clean(str(k)): clean(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [clean(item) for item in value]
    return value


def encode_document(document: Mapping[str, Any]) -> bytes:
    """The bytes of standard input: one line of JSON, ASCII only, ending in a line feed."""
    text = json.dumps(clean(document), ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    return (text + "\n").encode("ascii")


def _header(event: str, now: float | None) -> dict[str, Any]:
    from tgdl import __version__

    return {
        "version": SCHEMA_VERSION,
        "event": event,
        "time": iso_time(time.time() if now is None else now),
        "tgdl": __version__,
    }


def _channel_part(channel: ChannelRef) -> dict[str, Any]:
    return {
        "trigger": channel.trigger,
        "chat": {"id": channel.chat_id, "title": channel.title, "username": channel.username},
        "destination": "drive" if channel.drive else "local",
        "channel_dir": str(channel.out_dir),
    }


def _message_part(channel: ChannelRef, msg: Message) -> dict[str, Any]:
    post = post_of(msg.id)
    return {
        "id": msg.id,
        "post": post,
        "date": iso_time(msg.date),
        "link": message_link(channel.chat_id, channel.username, post),
        "caption": msg.text,
        "album_id": str(msg.album_id) if msg.album_id else None,  # int64: a string, like TDLib's
    }


def _remote_part(remote: RemoteFile | None, provider: str) -> dict[str, Any] | None:
    if remote is None:
        return None
    return {
        "provider": provider or None,
        "file_id": remote.id,
        "url": drive_file_url(provider, remote.id),
        "md5": remote.md5 or None,
    }


def _file_part(channel: ChannelRef, entry: Entry, remote: RemoteFile | None, provider: str) -> dict[str, Any]:
    media = entry.msg.media
    return {
        "path": None if channel.drive else str(entry.path),
        "relative_path": relative_path(entry.path, channel.out_dir),
        "name": entry.path.name,
        "size": entry.size or (remote.size if remote is not None else 0),
        "type": file_type(entry.msg),
        "kind": media.kind.value if media else None,
        "mime_type": media.mime_type if media else None,
        "original_name": media.file_name if media else None,
        "drive": _remote_part(remote, provider),
    }


# ─── Documents ────────────────────────────────────────────────


def file_document(
    channel: ChannelRef,
    entry: Entry,
    *,
    remote: RemoteFile | None = None,
    provider: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """The ``file`` event: `entry` is complete at its place (`remote`: on the drive)."""
    document = _header("file", now) | _channel_part(channel)
    document["message"] = _message_part(channel, entry.msg)
    document["file"] = _file_part(channel, entry, remote, provider)
    result: dict[str, Any] = clean(document)
    return result


def channel_records(
    channel: ChannelRef,
    downloaded: Iterable[Entry],
    failed: Iterable[tuple[Entry, str]],
    not_started: Iterable[Entry],
    remote: Mapping[int, tuple[RemoteFile, str]] | None = None,
) -> list[dict[str, Any]]:
    """One record per file of the run: the lines of the list a channel event points to."""
    remote = remote or {}

    def record(entry: Entry, status: str, error: str | None = None) -> dict[str, Any]:
        found = remote.get(entry.msg.id)
        return {
            "status": status,
            "message_id": entry.msg.id,
            "post": post_of(entry.msg.id),
            "relative_path": relative_path(entry.path, channel.out_dir),
            "path": None if channel.drive else str(entry.path),
            "size": entry.size,
            "type": file_type(entry.msg) if entry.msg.media else None,
            "drive_file_id": found[0].id if found and status == STATUS_DOWNLOADED else None,
            "error": error,
        }

    records = [record(e, STATUS_DOWNLOADED) for e in downloaded]
    records += [record(e, STATUS_FAILED, error) for e, error in failed]
    records += [record(e, STATUS_NOT_STARTED) for e in not_started]
    result: list[dict[str, Any]] = clean(records)
    return result


def channel_document(
    channel: ChannelRef,
    *,
    downloaded: Sequence[Entry],
    failed: Sequence[tuple[Entry, str]],
    not_started: Sequence[Entry],
    cancelled: bool,
    elapsed: float,
    stopped: str = "",
    drive_folder: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """The ``channel`` event: one download run of the channel ended. `stopped`: why a drive
    run ended before every file was tried (a limit of Google, the login revoked), as the user
    was told; "" otherwise. ``files`` is None here: the runner writes `channel_records` to a
    file and puts its path there."""

    def count(entries: Iterable[Entry]) -> dict[str, int]:
        listed = list(entries)
        return {"count": len(listed), "bytes": sum(e.size for e in listed)}

    document = _header("channel", now) | _channel_part(channel)
    drive = None
    if channel.drive and drive_folder and drive_folder.get("folder_id"):
        provider = str(drive_folder.get("provider") or "")
        folder_id = str(drive_folder["folder_id"])
        drive = {
            "provider": provider or None,
            "folder_id": folder_id,
            "folder": str(drive_folder.get("folder") or "") or None,
            "url": drive_folder_url(provider, folder_id),
        }
    document["drive"] = drive
    document["cancelled"] = cancelled
    document["stopped"] = stopped or None
    document["downloaded"] = count(downloaded)
    document["failed"] = count(e for e, _ in failed)
    document["not_started"] = count(not_started)
    document["elapsed"] = round(max(0.0, elapsed), 3)
    document["files"] = None
    result: dict[str, Any] = clean(document)
    return result


def _result(status: str, brief: str, error: str) -> str:
    """The *Result* column of the sync summary (`tgdl.ui.flows.sync.result_text`)."""
    if status == "failed":
        return f"failed: {brief or error}"
    return status


def sync_document(
    reports: Sequence[SyncReportLike], *, started_from: str, now: float | None = None
) -> dict[str, Any]:
    """The ``sync`` event: a round ended (`started_from`: ``command`` or ``menu``)."""
    channels: list[dict[str, Any]] = []
    for report in reports:
        channel: SyncChannelLike = report.channel
        status = SYNC_STATUS.get(str(report.status), str(report.status))
        brief = str(getattr(report, "brief", "") or "")
        channels.append(
            {
                "chat": {"id": channel.chat_id, "title": channel.title},
                "destination": "drive" if channel.on_drive else "local",
                "channel_dir": str(channel.out_dir),
                "drive_folder": (channel.drive_folder or None) if channel.on_drive else None,
                "status": status,
                "new_messages": report.new_messages,
                "new_files": report.new_files,
                "downloaded": report.downloaded,
                "failed": report.failed,
                # Files this round stopped trying (`sync.GIVE_UP_AFTER` failed rounds).
                "given_up": int(getattr(report, "given_up", 0) or 0),
                "error": report.error or None,
                "result": _result(str(report.status), brief, report.error),
            }
        )

    def having(status: str) -> int:
        return sum(1 for c in channels if c["status"] == status)

    document = _header("sync", now)
    document["started_from"] = started_from
    document["interrupted"] = having("interrupted") > 0
    document["channels"] = channels
    document["totals"] = {
        "channels": len(channels),
        "updated": having("updated"),
        "up_to_date": having("up_to_date"),
        "failed": having("failed"),
        "interrupted": having("interrupted"),
        "new_files": sum(c["new_files"] for c in channels),
        "downloaded": sum(c["downloaded"] for c in channels),
        "failed_files": sum(c["failed"] for c in channels),
        "given_up": sum(c["given_up"] for c in channels),
    }
    result: dict[str, Any] = clean(document)
    return result


# ─── The environment ──────────────────────────────────────────


def env_value(value: Any) -> str | None:
    """A value as a hook's environment gets it: one line, no control or bidirectional
    characters, no half surrogate; None when it is empty or longer than `ENV_VALUE_LIMIT`."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    text = one_line(str(value))
    if not text or len(text) > ENV_VALUE_LIMIT:
        return None
    return text


def event_variables(document: Mapping[str, Any], root: Path) -> dict[str, str]:
    """The ``TGDL_*`` variables of an event document (see `EVENT_VARIABLES`)."""
    variables: dict[str, str] = {}

    def put(name: str, value: Any) -> None:
        text = env_value(value)
        if text is not None:
            variables[name] = text

    event = document.get("event")
    put("TGDL_EVENT", event)
    put("TGDL_HOOK_VERSION", document.get("version"))
    put("TGDL_ROOT", str(root))
    if event in ("file", "channel"):
        chat = document.get("chat") or {}
        put("TGDL_TRIGGER", document.get("trigger"))
        put("TGDL_CHAT_ID", chat.get("id"))
        put("TGDL_CHAT_TITLE", chat.get("title"))
        put("TGDL_CHAT_USERNAME", chat.get("username"))
        put("TGDL_DESTINATION", document.get("destination"))
        put("TGDL_CHANNEL_DIR", document.get("channel_dir"))
    if event == "file":
        message = document.get("message") or {}
        file = document.get("file") or {}
        drive = file.get("drive") or {}
        put("TGDL_MESSAGE_ID", message.get("id"))
        put("TGDL_POST", message.get("post"))
        put("TGDL_FILE", file.get("path"))
        put("TGDL_FILE_RELATIVE", file.get("relative_path"))
        put("TGDL_FILE_SIZE", file.get("size"))
        put("TGDL_FILE_TYPE", file.get("type"))
        put("TGDL_DRIVE_FILE_ID", drive.get("file_id"))
        put("TGDL_DRIVE_URL", drive.get("url"))
    elif event == "channel":
        put("TGDL_DOWNLOADED", (document.get("downloaded") or {}).get("count"))
        put("TGDL_FAILED", (document.get("failed") or {}).get("count"))
        put("TGDL_NOT_STARTED", (document.get("not_started") or {}).get("count"))
        put("TGDL_CANCELLED", bool(document.get("cancelled")))
        put("TGDL_FILES_LIST", document.get("files"))
    elif event == "sync":
        totals = document.get("totals") or {}
        put("TGDL_CHANNELS", totals.get("channels"))
        put("TGDL_DOWNLOADED", totals.get("downloaded"))
        put("TGDL_FAILED", totals.get("failed_files"))
        put("TGDL_FAILED_CHANNELS", totals.get("failed"))
        put("TGDL_GIVEN_UP", totals.get("given_up"))
        put("TGDL_INTERRUPTED", bool(document.get("interrupted")))
    return variables


def hook_environment(base: Mapping[str, str], variables: Mapping[str, str]) -> dict[str, str]:
    """tgdl's own environment `base` without the credentials and without inherited values
    of the event variables, plus `variables`."""
    dropped = {name.upper() for name in (*WITHHELD, *EVENT_VARIABLES)}
    environment = {name: value for name, value in base.items() if name.upper() not in dropped}
    environment.update(variables)
    return environment


__all__ = [
    "ENV_VALUE_LIMIT",
    "EVENT_VARIABLES",
    "SCHEMA_VERSION",
    "STATUS_DOWNLOADED",
    "STATUS_FAILED",
    "STATUS_NOT_STARTED",
    "TRIGGERS",
    "TRIGGER_DOWNLOAD",
    "TRIGGER_SYNC",
    "TRIGGER_VERIFY",
    "WITHHELD",
    "ChannelRef",
    "channel_document",
    "channel_records",
    "clean",
    "drive_file_url",
    "drive_folder_url",
    "encode_document",
    "env_value",
    "event_variables",
    "file_document",
    "file_type",
    "hook_environment",
    "iso_time",
    "message_link",
    "post_of",
    "sync_document",
]
