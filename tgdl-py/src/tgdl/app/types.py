"""What the layers of `App` share: the results of its methods, constants and small helpers."""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tgdl.models import Chat, Entry

if TYPE_CHECKING:
    from tgdl.downloader.manager import DownloadEvent, DownloadReport
    from tgdl.models import ChannelInfo, Message

#: Modes of `App.tag_search` (see `App._update_tag_index`).
TAG_SEARCH_AUTO = "auto"  # search only the tags the message entities cannot explain (default)
TAG_SEARCH_ALL = "all"  # search every tag: full cross-check, slow
TAG_SEARCH_OFF = "off"  # never search
#: Most tags sent to Telegram in auto mode; more than this is a systematic gap, not a few holes.
MAX_VERIFIED_TAGS = 25

#: `DownloadEvent.error` of jobs stopped by `DownloadManager.cancel()`.
CANCELLED_ERROR = "cancelled"
#: Drive mode: the manifest is saved at most this often while uploads are running.
MANIFEST_SAVE_INTERVAL = 15.0


# ─── Results ──────────────────────────────────────────────────


class HistoryMode(StrEnum):
    INCREMENTAL = "incremental"  # cached messages + only the newer ones from Telegram
    FULL = "full"  # re-fetch everything (refreshes edited captions, drops deleted messages)
    CACHE = "cache"  # cached messages only (offline); falls back to incremental without a cache


@dataclass
class ChannelData:
    chat: Chat
    info: ChannelInfo
    messages: list[Message]
    out_dir: Path
    new_messages: int = 0
    from_cache: bool = False
    #: Drive mode: files are streamed to the cloud drive; `out_dir` only holds the metadata.
    drive: bool = False

    @property
    def title(self) -> str:
        return self.info.title or self.chat.title or str(self.chat.id)


@dataclass
class _DriveState:
    """Per-channel state of a drive-mode session."""

    data: ChannelData
    strategy: str = ""  # strategy of the last index built (recorded with each upload)
    target: Any = None  # RemoteTarget, resolved on the first download
    saved_at: float = 0.0  # monotonic time of the last manifest save
    elsewhere: int = -1  # files on the drive under another layout (last count shown)
    keep_folder: bool = False  # sync: a folder that is gone is an error, never made again


@dataclass
class DownloadOutcome:
    done: list[Entry] = field(default_factory=list)
    failed: dict[int, str] = field(default_factory=dict)  # msg id -> error
    not_started: list[Entry] = field(default_factory=list)
    cancelled: bool = False
    bytes: int = 0
    elapsed: float = 0.0
    report: DownloadReport | None = None
    #: Drive mode: why the run ended before every file was tried (a limit of the drive,
    #: the login revoked) and how far it got, for the user; "" otherwise.
    stopped: str = ""

    def failed_entries(self, entries: Sequence[Entry]) -> list[Entry]:
        return [e for e in entries if e.msg.id in self.failed]


def _terminal_is_interactive() -> bool:
    try:
        return bool(sys.stdin and sys.stdin.isatty() and sys.stdout and sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def _normalize_tags(tags: Any) -> set[str]:
    """Hashtags as lowercase names without '#'."""
    return {str(t).lstrip("#").lower() for t in tags if str(t).strip("#")}


def _event_kind(event: DownloadEvent) -> str:
    kind = event.kind
    return str(getattr(kind, "value", kind)).lower()
