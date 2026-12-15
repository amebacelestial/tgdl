"""The library on the disk: the channels tgdl downloaded, read back for `tgdl status`.

Only what tgdl stored is read: under the export folder, each channel's manifest, history
cache, sync state and arrangement. Nothing is written, nothing is asked from Telegram or
Google Drive and the session lock is not taken, so this works while another tgdl downloads.
No terminal either: the views are in `tgdl.ui.flows.status`.

What costs what:

- the overview (`read_library`) lists the export folder and, per channel, its `.tgdl` folder,
  then reads the manifest (one record per downloaded file), the sync state and only the
  beginning of the history cache (`MessageCache.head`: the title and the usernames are
  written before the messages) — a couple of milliseconds per channel, whatever the size of
  its history;
- the details of one channel (`channel_details`) read its whole history (what is not
  downloaded yet, types, dates) and check its recorded files on the disk;
- the disk check (`disk_check`) walks a channel's folder and looks at every file the manifest
  records there: proportional to the number of files.

Nothing is guessed: what the stored data cannot tell is None or empty, and the views say so.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from tgdl import sync
from tgdl.indexer.filters import MediaFilter
from tgdl.models import ChannelInfo, Chat, ChatKind, EntryStatus, Message
from tgdl.ops import space
from tgdl.ops.integrity import PART_SUFFIX
from tgdl.store.cache import CACHE_FILE_NAME, MessageCache
from tgdl.store.layout import META_DIR_NAME, disk_status
from tgdl.store.manifest import MANIFEST_FILE_NAME, MANIFEST_VERSION, REMOTE_LOST, REMOTE_WANTED, Manifest
from tgdl.sync import SYNC_FILE_NAME, StandingFilter, SyncState

#: Schema names of the JSON documents of `tgdl status --json`.
SCHEMA = "tgdl-status/1"
CHANNEL_SCHEMA = "tgdl-status-channel/1"
#: The version of the history cache format this tgdl writes (`tgdl-channel-dump/<n>`).
HISTORY_VERSION = 1
#: Recorded files named in the details when they are missing or have another size.
EXAMPLES = 5

#: The files the export of a channel writes (`tgdl export`; the offline copy's entry page,
#: `store.html_archive.ENTRY_FILE_NAME`, is added in `channel_details`), and the search catalog.
EXPORT_FILES = ("INDEX.md", "index.json", "index.csv")
CATALOG_FILE = "catalog.sqlite"
ARRANGEMENT_FILE = "arrangement.json"

#: File types of the details, in the order a file is matched against them.
FILE_TYPES = ("video", "image", "audio", "pdf", "archive", "document", "other")

SORT_KEYS = ("activity", "name", "size", "files")


class SyncMode(StrEnum):
    """Where a channel stands for `tgdl sync`."""

    ACTIVE = "active"  # a mark is stored: sync takes what comes after it
    PAUSED = "paused"  # left out of `tgdl sync` (`--resume` puts it back)
    #: Only one-off downloads were made (a link to a post, `--messages`, dates, `--pinned`):
    #: left out of `tgdl sync` until `--resume` or an ordinary download follows it.
    NOT_FOLLOWED = "not_followed"
    NEVER = "never_synced"  # downloaded before sync existed: the next sync adopts it
    NOTHING = "nothing_downloaded"  # nothing was downloaded: nothing to keep up to date
    NO_HISTORY = "no_history"  # no history cache: sync cannot read it (and names it)
    UNREADABLE = "unreadable"  # sync.json cannot be used: sync leaves the channel alone


class ProblemKind(StrEnum):
    NOT_A_CHANNEL = "not_a_channel"  # its name is not a chat id
    NO_METADATA = "no_metadata"  # no `.tgdl` folder, or one with nothing tgdl wrote
    BROKEN_MANIFEST = "broken_manifest"
    BROKEN_HISTORY = "broken_history"
    BROKEN_SYNC_STATE = "broken_sync_state"  # the channel stays; sync leaves it alone
    NEWER_VERSION = "newer_version"
    UNREADABLE = "unreadable"  # the folder could not be listed


@dataclass(frozen=True, slots=True)
class FolderProblem:
    """A folder of the export folder that is not a readable channel (or a part of one)."""

    folder: Path
    kind: ProblemKind
    #: One sentence for the user: what is wrong and what follows from it.
    text: str


@dataclass(frozen=True, slots=True)
class ChannelStatus:
    """One channel as its stored metadata describes it (`read_channel`)."""

    chat_id: int
    folder: Path
    #: From the history cache; "" when there is none or it cannot be read.
    title: str = ""
    usernames: tuple[str, ...] = ()
    #: The strategy of the manifest ("" before the first download).
    strategy: str = ""
    #: New files go to Google Drive: the manifest has the channel's folder there.
    on_drive: bool = False
    #: The channel's folder on the drive: where its files are, or the path chosen for them.
    drive_folder: str = ""
    drive_folder_created: bool = False
    #: Files downloaded (recorded as done, or uploaded: `sync.downloaded_ids`) and their bytes.
    downloaded: int = 0
    downloaded_bytes: int = 0
    #: Downloaded files recorded without a size (they count as 0 bytes).
    unknown_sizes: int = 0
    local_files: int = 0
    local_bytes: int = 0
    drive_files: int = 0
    drive_bytes: int = 0
    #: Files recorded as partial (a verification found them shorter than expected).
    partial_ids: tuple[int, ...] = ()
    #: Files the last download or sync chose and failed to get (`sync.json` `retry`).
    retry: tuple[int, ...] = ()
    #: Files sync gave up on after they failed in `sync.GIVE_UP_AFTER` rounds (`given_up`).
    given_up: tuple[int, ...] = ()
    #: Files the last download left when it was stopped, still not downloaded (`unfinished`).
    unfinished: int = 0
    #: False when only one-off downloads were made from it (also when it is paused as well).
    followed: bool = True
    sync: SyncMode = SyncMode.NOTHING
    #: The stored sync mark (`Message.id`) and its message's date (0 when unknown).
    mark: int | None = None
    mark_date: int = 0
    #: The stored standing filter (None: none stored yet).
    standing: StandingFilter | None = None
    has_history: bool = False
    history_saved_at: datetime | None = None
    manifest_updated_at: datetime | None = None
    sync_updated_at: datetime | None = None
    #: Bytes of the `.tgdl` folder's own files (history cache, manifest, catalog...).
    meta_bytes: int = 0

    @property
    def name(self) -> str:
        """The title, or the folder's name (the chat id) when the title is not known."""
        return self.title or self.folder.name

    @property
    def meta_dir(self) -> Path:
        return self.folder / META_DIR_NAME

    @property
    def failed(self) -> int:
        """Files that failed (to retry, or given up on) or are partial, each counted once."""
        return len(set(self.retry) | set(self.given_up) | set(self.partial_ids))

    @property
    def last_activity(self) -> datetime | None:
        """The last time tgdl fetched the channel's history, recorded a download in its
        manifest or changed its sync state; None when nothing says."""
        known = [t for t in (self.history_saved_at, self.manifest_updated_at, self.sync_updated_at) if t]
        return max(known, default=None)

    @property
    def chat(self) -> Chat:
        """The channel as the flows take it (`ChannelFlow`)."""
        return Chat(id=self.chat_id, title=self.name, kind=ChatKind.UNKNOWN, usernames=self.usernames)


@dataclass(frozen=True, slots=True)
class Library:
    """Every folder of the export folder: the channels, and what could not be read."""

    export_dir: Path
    exists: bool = True
    channels: tuple[ChannelStatus, ...] = ()
    problems: tuple[FolderProblem, ...] = ()
    #: Hidden folders of the export folder, not looked at (system folders of a drive's root).
    hidden: int = 0

    def find(self, chat_id: int) -> ChannelStatus | None:
        return next((c for c in self.channels if c.chat_id == chat_id), None)

    @property
    def files(self) -> int:
        return sum(c.downloaded for c in self.channels)

    @property
    def bytes(self) -> int:
        return sum(c.downloaded_bytes for c in self.channels)

    @property
    def failed(self) -> int:
        return sum(c.failed for c in self.channels)

    @property
    def on_drive(self) -> tuple[ChannelStatus, ...]:
        return tuple(c for c in self.channels if c.on_drive or c.drive_files)


# ─── Reading ──────────────────────────────────────────────────


#: The Unix times a date is shown for: Windows' calendar functions refuse times before 1970
#: and after the year 3000 (a day is kept off both ends for the time zones). A stored time
#: outside them is damaged, and is not known.
_SHOWN_TIMES = range(86_400, 32_503_593_600)


def unix_time(seconds: float) -> datetime | None:
    """A Unix time (`Message.date`, a file's time) as an aware datetime in UTC; None for 0
    and for a time out of `_SHOWN_TIMES`."""
    if not _SHOWN_TIMES.start <= seconds < _SHOWN_TIMES.stop:  # also false for NaN
        return None
    return datetime.fromtimestamp(seconds, UTC)


def _time(text: str) -> datetime | None:
    """A stored ISO 8601 time as an aware datetime (UTC when it has no offset)."""
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return unix_time((moment if moment.tzinfo else moment.replace(tzinfo=UTC)).timestamp())


def _mtime(entry: os.DirEntry[str] | None) -> datetime | None:
    if entry is None:
        return None
    try:
        return unix_time(entry.stat().st_mtime)
    except OSError:
        return None


def _format_version(fmt: str) -> int | None:
    try:
        return int(fmt.rsplit("/", 1)[1])
    except (IndexError, ValueError):
        return None


def _reason(exc: BaseException) -> str:
    if isinstance(exc, OSError):
        return exc.strerror or type(exc).__name__
    return str(exc) or type(exc).__name__


def _chat_id(name: str) -> int | None:
    """The chat id a channel folder is named after (`<export>/<chat id>`): only the name tgdl
    gives it, `str(chat_id)`, since that is the only folder tgdl downloads the chat to."""
    if not (name.removeprefix("-").isdigit() and name.isascii()):
        return None
    chat_id = int(name)
    return chat_id if str(chat_id) == name else None


def _hidden(entry: os.DirEntry[str]) -> bool:
    if entry.name.startswith("."):
        return True
    attributes = getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0))


def read_channel(folder: Path) -> tuple[ChannelStatus | None, list[FolderProblem]]:
    """The channel in `folder` (`<export>/<chat id>`) and what is wrong with the folder.
    The channel is None when there is no channel to show: the folder is not tgdl's, or its
    manifest cannot be read or was written by a newer tgdl (its downloads are not known)."""
    chat_id = _chat_id(folder.name)
    meta = folder / META_DIR_NAME
    if chat_id is None:
        if meta.is_dir():
            text = (
                "holds tgdl metadata, but its name is not a chat id: tgdl only finds channel folders named "
                "after the chat id."
            )
        else:
            text = "not a channel folder of tgdl: no .tgdl metadata, and its name is not a chat id."
        return None, [FolderProblem(folder, ProblemKind.NOT_A_CHANNEL, text)]
    if not folder.exists():  # a link to a folder on a drive that is not there
        text = (
            "a link to a folder that cannot be reached: connect the drive it is on, or remove the link "
            "if the channel is gone."
        )
        return None, [FolderProblem(folder, ProblemKind.UNREADABLE, text)]
    try:
        files = {entry.name: entry for entry in os.scandir(meta) if entry.is_file()}
    except (FileNotFoundError, NotADirectoryError):
        text = "no .tgdl metadata: tgdl has no record of what is in this folder."
        return None, [FolderProblem(folder, ProblemKind.NO_METADATA, text)]
    except OSError as exc:
        text = f"its .tgdl metadata cannot be read ({_reason(exc)})."
        return None, [FolderProblem(folder, ProblemKind.UNREADABLE, text)]
    if MANIFEST_FILE_NAME not in files and CACHE_FILE_NAME not in files:
        text = "its .tgdl folder holds neither a manifest nor a history: nothing was downloaded or looked at."
        return None, [FolderProblem(folder, ProblemKind.NO_METADATA, text)]

    problems: list[FolderProblem] = []
    try:
        manifest = Manifest.read(meta)
    except (OSError, ValueError) as exc:
        text = (
            f"manifest.json cannot be read ({_reason(exc)}), so what was downloaded is not known. The next "
            "download of the channel sets it aside and starts a new one: files on this computer are found "
            "again, files already sent to Google Drive would be sent again."
        )
        return None, [FolderProblem(folder, ProblemKind.BROKEN_MANIFEST, text)]
    if manifest.version > MANIFEST_VERSION:
        text = (
            f"written by a newer tgdl (manifest version {manifest.version}; this tgdl knows "
            f"{MANIFEST_VERSION}): update tgdl before using this channel."
        )
        return None, [FolderProblem(folder, ProblemKind.NEWER_VERSION, text)]

    title, saved_at = "", None
    usernames: tuple[str, ...] = ()
    if CACHE_FILE_NAME in files:
        try:
            head = MessageCache(meta).head()
        except (OSError, ValueError) as exc:
            text = (
                f"its history cache cannot be read ({_reason(exc)}): the title is not known, and the next "
                "visit of the channel fetches its whole history again."
            )
            problems.append(FolderProblem(folder, ProblemKind.BROKEN_HISTORY, text))
        else:
            version = _format_version(head.format)
            if version is not None and version > HISTORY_VERSION:
                text = (
                    f"its history cache was written by a newer tgdl ({head.format}): update tgdl before "
                    "using this channel."
                )
                return None, [FolderProblem(folder, ProblemKind.NEWER_VERSION, text)]
            if head.info is not None:
                title, usernames = head.info.title, head.info.usernames
            saved_at = _time(head.saved_at) or _mtime(files[CACHE_FILE_NAME])
    state = sync.load_state(meta) if SYNC_FILE_NAME in files else SyncState()
    if state.problem:
        problems.append(
            FolderProblem(folder, ProblemKind.BROKEN_SYNC_STATE, sync.unreadable_text(meta, state.problem))
        )

    # What counts as downloaded is `sync.downloaded_ids`: recorded as done, or uploaded.
    downloaded = unknown = local_files = local_bytes = drive_files = drive_bytes = 0
    partial: list[int] = []
    done_ids: set[int] = set()
    for record in manifest.records:
        if record.status is EntryStatus.DONE or record.remote_id:
            downloaded += 1
            done_ids.add(record.msg_id)
            unknown += record.size <= 0
            if record.remote_id:
                drive_files, drive_bytes = drive_files + 1, drive_bytes + max(0, record.size)
            else:
                local_files, local_bytes = local_files + 1, local_bytes + max(0, record.size)
        elif record.status is EntryStatus.PARTIAL:
            partial.append(record.msg_id)

    has_history = CACHE_FILE_NAME in files
    if not has_history:
        mode = SyncMode.NO_HISTORY
    elif state.problem:
        mode = SyncMode.UNREADABLE
    elif state.paused:
        mode = SyncMode.PAUSED
    elif not state.followed:
        mode = SyncMode.NOT_FOLLOWED
    elif state.mark is not None:
        mode = SyncMode.ACTIVE
    else:
        mode = SyncMode.NEVER if downloaded else SyncMode.NOTHING
    remote = manifest.remote
    created = bool(remote.get("folder_id"))
    drive_folder = str(remote.get("folder") or "") if created else ""
    # A channel whose folder was found gone stays a drive channel (`provider`, `lost`).
    lost = str(remote.get(REMOTE_LOST) or "")
    channel = ChannelStatus(
        chat_id=chat_id,
        folder=folder,
        title=title,
        usernames=tuple(usernames),
        strategy=manifest.strategy,
        on_drive=created or bool(remote.get("provider")),
        drive_folder=drive_folder or str(remote.get(REMOTE_WANTED) or "") or lost,
        drive_folder_created=created,
        downloaded=downloaded,
        downloaded_bytes=local_bytes + drive_bytes,
        unknown_sizes=unknown,
        local_files=local_files,
        local_bytes=local_bytes,
        drive_files=drive_files,
        drive_bytes=drive_bytes,
        partial_ids=tuple(partial),
        # A file got since the last download or sync failed it leaves the list at the next sync.
        retry=tuple(i for i in state.retry if i not in done_ids),
        given_up=tuple(i for i in state.given_up if i not in done_ids),
        unfinished=sync.unfinished_left(state, done_ids),
        followed=state.followed,
        sync=mode,
        mark=state.mark,
        mark_date=state.mark_date if unix_time(state.mark_date) else 0,
        standing=state.filter,
        has_history=has_history,
        history_saved_at=saved_at,
        manifest_updated_at=_mtime(files.get(MANIFEST_FILE_NAME)),
        sync_updated_at=_time(state.updated_at) or _mtime(files.get(SYNC_FILE_NAME)),
        meta_bytes=sum(_size(entry) for entry in files.values()),
    )
    return channel, problems


def _size(entry: os.DirEntry[str]) -> int:
    try:
        return entry.stat().st_size
    except OSError:
        return 0


def read_library(export_dir: Path) -> Library:
    """Every channel of the export folder, and one problem per folder that is not one.
    Folders that are hidden (system folders when the export folder is a drive's root) are
    counted, not read."""
    export_dir = Path(export_dir)
    if not export_dir.is_dir():
        return Library(export_dir, exists=False)
    try:
        entries = sorted(os.scandir(export_dir), key=lambda e: e.name)
    except OSError as exc:
        problem = FolderProblem(
            export_dir, ProblemKind.UNREADABLE, f"the export folder cannot be listed ({_reason(exc)})."
        )
        return Library(export_dir, problems=(problem,))
    channels: list[ChannelStatus] = []
    problems: list[FolderProblem] = []
    hidden = 0
    for entry in entries:
        try:
            dangling = _is_link(entry.path) and not os.path.exists(entry.path)  # a drive that is not there
            if not entry.is_dir() and not dangling:
                continue
            if _hidden(entry):
                hidden += 1
                continue
        except OSError:
            pass  # read_channel says what is wrong with it
        channel, found = read_channel(Path(entry.path))
        problems.extend(found)
        if channel is not None:
            channels.append(channel)
    return Library(export_dir, True, tuple(channels), tuple(problems), hidden)


def sort_channels(channels: Iterable[ChannelStatus], key: str = "activity") -> list[ChannelStatus]:
    """`activity` (the most recent first; unknown last), `name`, `size` or `files` (the
    largest first). Ties by name."""
    by_name = sorted(channels, key=lambda c: (c.name.casefold(), c.chat_id))
    if key == "name":
        return by_name
    if key == "size":
        return sorted(by_name, key=lambda c: -c.downloaded_bytes)
    if key == "files":
        return sorted(by_name, key=lambda c: -c.downloaded)
    if key != "activity":
        raise ValueError(f"unknown sort key {key!r}: use one of {', '.join(SORT_KEYS)}")
    oldest = datetime.min.replace(tzinfo=UTC)
    return sorted(by_name, key=lambda c: c.last_activity or oldest, reverse=True)


# ─── Volumes ──────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class VolumeUsage:
    """What the library occupies on one disk volume, and what is free there."""

    #: A folder on the volume: the export folder, or the first channel folder found on it.
    folder: Path
    channels: int = 0
    #: Downloaded files of those channels on this computer, as the manifests record them.
    files: int = 0
    bytes: int = 0
    #: tgdl's own files (`.tgdl` folders: history caches, manifests, catalogs).
    meta_bytes: int = 0
    #: Bytes free; None when the volume does not say (`problem`).
    free: int | None = None
    problem: str = ""


def volume_usage(library: Library) -> tuple[VolumeUsage, ...]:
    """The disk volumes of the channel folders (`ops.space.disk_volume`), with the export
    folder's own volume first. Nothing is measured on the disk: sizes are the recorded ones."""
    groups: dict[object, dict[str, Any]] = {}

    def group(folder: Path) -> dict[str, Any]:
        try:
            volume = space.disk_volume(folder)
        except OSError as exc:
            key: object = ("unknown", str(folder))
            free, problem = None, _reason(exc)
        else:
            key, free, problem = volume.key, volume.free, ""
        return groups.setdefault(
            key,
            {
                "folder": folder,
                "channels": 0,
                "files": 0,
                "bytes": 0,
                "meta": 0,
                "free": free,
                "problem": problem,
            },
        )

    if library.exists:
        group(library.export_dir)
    for channel in library.channels:
        found = group(channel.folder)
        found["channels"] += 1
        found["files"] += channel.local_files
        found["bytes"] += channel.local_bytes
        found["meta"] += channel.meta_bytes
    return tuple(
        VolumeUsage(g["folder"], g["channels"], g["files"], g["bytes"], g["meta"], g["free"], g["problem"])
        for g in groups.values()
    )


# ─── One channel in depth ─────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TypeCount:
    type: str  # one of FILE_TYPES, or "unknown" (the message is not in the cached history)
    files: int
    bytes: int


@dataclass(frozen=True, slots=True)
class HistorySummary:
    """What the cached history says about the channel's files. Exact for that history; posts
    sent after it was saved are not in it, and the channel's index may leave out a few
    messages a strategy reads as structure (a menu's cover picture)."""

    messages: int
    #: Distinct files (a file posted twice counts once, as in the index).
    files: int
    downloaded: int
    not_downloaded: int
    not_downloaded_bytes: int
    #: Of those not downloaded, the ones of the kinds the channel downloads (its filter).
    wanted: int
    wanted_bytes: int
    #: Of `wanted`, the ones a round of `tgdl sync` takes (`RunFilter.takes_message`, the rule
    #: of sync itself): newer than the mark, or to retry, and not given up on.
    for_sync: int
    for_sync_bytes: int
    #: The standing filter: stored, or deduced from the downloaded files (`inferred`).
    filter: StandingFilter | None
    #: The filter has name patterns: they need the index's folders and are not applied here.
    names_ignored: bool
    #: `Message.date` of the oldest and newest downloaded files (0: none).
    first_date: int
    last_date: int
    by_type: tuple[TypeCount, ...]
    #: Downloaded files whose message is no longer in the history.
    not_in_history: int
    #: Of `wanted`, the ones sync gave up on (they failed in `sync.GIVE_UP_AFTER` rounds).
    given_up: int = 0


@dataclass(frozen=True, slots=True)
class DiskCheck:
    """The files of a channel on this computer, compared with its manifest."""

    #: Recorded downloaded files on this computer that were looked at.
    checked: int = 0
    ok: int = 0
    missing: int = 0
    other_size: int = 0
    #: A few of the missing / wrong-size files, as recorded (paths inside the channel folder).
    examples: tuple[str, ...] = ()
    #: Unfinished downloads (`name.part`) left in the folder.
    part_files: int = 0
    part_bytes: int = 0
    #: Every file of the folder, its `.tgdl` metadata excluded.
    bytes_on_disk: int = 0
    files_on_disk: int = 0
    #: Why the folder could not be walked ("" when it was).
    problem: str = ""

    @property
    def problems(self) -> int:
        return self.missing + self.other_size


@dataclass(frozen=True, slots=True)
class ChannelDetails:
    status: ChannelStatus
    #: Folders arranged by hand for the channel's strategy, and how many changes that is.
    arranged: int = 0
    #: Other strategies the user arranged folders for.
    arranged_elsewhere: tuple[str, ...] = ()
    #: Export files present (`INDEX.md`, `index.json`, `index.csv`, `catalog.sqlite`).
    exports: tuple[str, ...] = ()
    history: HistorySummary | None = None
    #: Why `history` is None.
    history_problem: str = ""
    #: None when the manifest records no file on this computer and the folder holds none.
    disk: DiskCheck | None = None
    #: Why sync.json cannot be used (`SyncState.problem`; "" when it can).
    sync_problem: str = ""


def file_type(msg: Message) -> str:
    """The first of `FILE_TYPES` whose media filter takes the message's file."""
    for name in FILE_TYPES:
        if _TYPE_FILTERS[name].accepts(msg):
            return name
    return "other"


_TYPE_FILTERS = {name: MediaFilter.from_choices([name]) for name in FILE_TYPES}


def summarize_history(messages: Sequence[Message], manifest: Manifest, state: SyncState) -> HistorySummary:
    """`HistorySummary` of a cached history (oldest first) and the channel's manifest and sync
    state, by the rules of `tgdl.sync` (mark, standing filter, retry)."""
    done = [r for r in manifest.records if r.status is EntryStatus.DONE or r.remote_id]
    done_ids = {r.msg_id for r in done}
    done_unique = {r.unique_id for r in done if r.unique_id}
    # A sync state that cannot be read leaves the channel out of sync: nothing is "for sync".
    mark = None if state.problem else sync.current_mark(state, manifest, messages)
    standing = state.filter
    if standing is None and mark is not None:
        standing = sync.infer_filter(messages, done_ids)
    media_filter = standing.media_filter() if standing is not None else None
    max_size = standing.max_size if standing is not None else None
    # Its topics and hashtags are worked out on this history, as sync does (`for_channel`).
    within = standing.options().for_channel(messages, ChannelInfo(chat_id=0)).within if standing else None
    # What a round takes is decided by sync's own rule: the filter of a round without options.
    run = None
    if mark is not None and standing is not None:
        run = sync.run_filter(mark.id, standing, retry=state.retry, given_up=state.given_up)
        run = replace(run, selection=run.selection.for_channel(messages, ChannelInfo(chat_id=0)))
    given_up = set(state.given_up)
    abandoned = 0

    seen: set[str] = set()
    files = downloaded = 0
    missing = [0, 0]
    wanted = [0, 0]
    for_sync = [0, 0]
    for msg in messages:
        media = msg.media
        if media is None:
            continue
        key = media.unique_id or (f"file {media.file_id}" if media.file_id else f"message {msg.id}")
        if key in seen:
            continue
        seen.add(key)
        files += 1
        if msg.id in done_ids or (media.unique_id and media.unique_id in done_unique):
            downloaded += 1
            continue
        size = max(0, media.size)
        missing[0], missing[1] = missing[0] + 1, missing[1] + size
        if media_filter is None or not media_filter.accepts(msg):
            continue
        if max_size is not None and size > max_size:
            continue
        if within is not None and msg.id not in within:
            continue
        wanted[0], wanted[1] = wanted[0] + 1, wanted[1] + size
        if run is not None and run.takes_message(msg):
            for_sync[0], for_sync[1] = for_sync[0] + 1, for_sync[1] + size
        abandoned += msg.id in given_up

    by_id = {msg.id: msg for msg in messages}
    types: dict[str, list[int]] = {}
    dates: list[int] = []
    gone = 0
    for record in done:
        found = by_id.get(record.msg_id)
        if found is None or found.media is None:
            gone += 1
            kind = "unknown"
        else:
            kind = file_type(found)
            if unix_time(found.date):
                dates.append(found.date)
        counts = types.setdefault(kind, [0, 0])
        counts[0] += 1
        counts[1] += max(0, record.size)
    order = {name: n for n, name in enumerate((*FILE_TYPES, "unknown"))}
    by_type = tuple(
        TypeCount(kind, count, size)
        for kind, (count, size) in sorted(types.items(), key=lambda i: order[i[0]])
    )
    return HistorySummary(
        messages=len(messages),
        files=files,
        downloaded=downloaded,
        not_downloaded=missing[0],
        not_downloaded_bytes=missing[1],
        wanted=wanted[0],
        wanted_bytes=wanted[1],
        for_sync=for_sync[0],
        for_sync_bytes=for_sync[1],
        filter=standing,
        names_ignored=bool(standing is not None and standing.names),
        first_date=min(dates, default=0),
        last_date=max(dates, default=0),
        by_type=by_type,
        not_in_history=gone,
        given_up=abandoned,
    )


def _is_link(path: str) -> bool:
    """A symbolic link or a Windows junction (a folder that is somewhere else)."""
    try:
        return os.path.islink(path) or os.path.isjunction(path)
    except OSError:
        return True  # what cannot be looked at is not walked into


def disk_check(channel: ChannelStatus, manifest: Manifest | None = None) -> DiskCheck | None:
    """The channel's recorded files on this computer against the disk (`disk_status`: there,
    and of the recorded size), plus what the folder holds: unfinished `.part` files and the
    bytes of every file. None when the manifest records no file on this computer and the
    folder holds nothing but tgdl's metadata."""
    if manifest is None:
        try:
            manifest = Manifest.read(channel.meta_dir)
        except (OSError, ValueError):
            return None
    ok = missing = other = 0
    examples: list[str] = []
    for record in manifest.records:
        if record.remote_id or record.status is not EntryStatus.DONE:
            continue
        status = disk_status(record.resolve(channel.folder), record.size)
        if status is EntryStatus.DONE:
            ok += 1
            continue
        if status is EntryStatus.PARTIAL:
            other += 1
        else:
            missing += 1
        if len(examples) < EXAMPLES:
            examples.append(record.path)
    part_files = part_bytes = total = count = 0
    problem = ""

    def failed(exc: OSError) -> None:
        nonlocal problem
        problem = problem or _reason(exc)

    for top, dirs, names in os.walk(channel.folder, onerror=failed):
        if Path(top) == channel.folder and META_DIR_NAME in dirs:
            dirs.remove(META_DIR_NAME)
        # Links lead out of the folder, or back into it: `os.walk` follows Windows junctions.
        dirs[:] = [d for d in dirs if not _is_link(os.path.join(top, d))]
        for name in names:
            try:
                info = os.lstat(os.path.join(top, name))
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue  # a link to a file takes no room here
            size = info.st_size
            count += 1
            total += size
            if name.endswith(PART_SUFFIX):
                part_files, part_bytes = part_files + 1, part_bytes + size
    checked = ok + missing + other
    if not checked and not count and not problem:
        return None
    return DiskCheck(
        checked, ok, missing, other, tuple(examples), part_files, part_bytes, total, count, problem
    )


def channel_details(channel: ChannelStatus) -> ChannelDetails:
    """Everything stored about one channel: the overview's figures plus its folders'
    arrangement, its exports, a summary of its cached history and a check of its files on
    this computer. Reads the whole history cache."""
    from tgdl.store.arrangement import Arrangement

    meta = channel.meta_dir
    try:
        manifest = Manifest.read(meta)
    except (OSError, ValueError):
        manifest = Manifest(meta)  # read_channel already turned that into a problem
    arrangement = Arrangement.load(meta)
    arranged = len(arrangement.ops_for(channel.strategy)) if channel.strategy else 0
    elsewhere = tuple(
        sorted(s for s, ops in arrangement.by_strategy.items() if ops and s != channel.strategy)
    )
    from tgdl.store.html_archive import ENTRY_FILE_NAME

    exports = tuple(name for name in (*EXPORT_FILES, ENTRY_FILE_NAME) if (channel.folder / name).is_file())
    if (meta / CATALOG_FILE).is_file():
        exports += (CATALOG_FILE,)

    history: HistorySummary | None = None
    reason = ""
    state = sync.load_state(meta)
    if not channel.has_history:
        reason = "there is no history cache: open the channel once (menu, or `tgdl download`) to fetch it."
    else:
        cache = MessageCache(meta)
        try:
            cache.head()
        except (OSError, ValueError) as exc:
            reason = f"the history cache cannot be read ({_reason(exc)})."
        else:
            info, messages = cache.load()
            if info is None and not messages:  # what `load` answers for a file it cannot use
                reason = (
                    "its history cache cannot be read as a whole (the warning says why), so the next "
                    "visit of the channel fetches its whole history again."
                )
            else:
                history = summarize_history(messages, manifest, state)
    return ChannelDetails(
        status=channel,
        arranged=arranged,
        arranged_elsewhere=elsewhere,
        exports=exports,
        history=history,
        history_problem=reason,
        disk=disk_check(channel, manifest),
        sync_problem=state.problem,
    )


# ─── JSON ─────────────────────────────────────────────────────


def iso(moment: datetime | int | None) -> str | None:
    """A time as `tgdl status --json` writes it: ISO 8601 in UTC (`2026-12-14T21:03:10Z`).
    An int is a Unix time (`Message.date`); 0 and None are null."""
    if isinstance(moment, int):
        moment = unix_time(moment)
    if not moment:
        return None
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def channel_json(channel: ChannelStatus) -> dict[str, Any]:
    return {
        "chat_id": channel.chat_id,
        "title": channel.title or None,
        "usernames": list(channel.usernames),
        "folder": str(channel.folder),
        "destination": "drive" if channel.on_drive else "disk",
        "drive_folder": channel.drive_folder or None,
        "drive_folder_created": channel.drive_folder_created,
        "strategy": channel.strategy or None,
        "files": {
            "downloaded": channel.downloaded,
            "bytes": channel.downloaded_bytes,
            "unknown_sizes": channel.unknown_sizes,
            "on_disk": channel.local_files,
            "on_disk_bytes": channel.local_bytes,
            "on_drive": channel.drive_files,
            "on_drive_bytes": channel.drive_bytes,
            "partial": len(channel.partial_ids),
            "to_retry": len(channel.retry),
            "given_up": len(channel.given_up),
            "failed": channel.failed,
        },
        "sync": {
            "state": channel.sync.value,
            "mark": channel.mark,
            "mark_date": iso(channel.mark_date),
            "filter": channel.standing.to_dict() if channel.standing is not None else None,
            "followed": channel.followed,
            "stopped_download_left": channel.unfinished,
        },
        "last_activity": iso(channel.last_activity),
        "history_saved_at": iso(channel.history_saved_at),
        "manifest_updated_at": iso(channel.manifest_updated_at),
        "sync_updated_at": iso(channel.sync_updated_at),
        "metadata_bytes": channel.meta_bytes,
    }


def disk_json(check: DiskCheck | None) -> dict[str, Any] | None:
    if check is None:
        return None
    return {
        "checked": check.checked,
        "ok": check.ok,
        "missing": check.missing,
        "other_size": check.other_size,
        "examples": list(check.examples),
        "part_files": check.part_files,
        "part_bytes": check.part_bytes,
        "files_on_disk": check.files_on_disk,
        "bytes_on_disk": check.bytes_on_disk,
        "problem": check.problem or None,
    }


def problem_json(problem: FolderProblem) -> dict[str, Any]:
    return {"folder": str(problem.folder), "kind": problem.kind.value, "message": problem.text}


def library_json(
    library: Library,
    channels: Sequence[ChannelStatus],
    volumes: Sequence[VolumeUsage],
    disks: Mapping[int, DiskCheck | None] | None = None,
) -> dict[str, Any]:
    """The document of `tgdl status --json` (`SCHEMA`). `channels` in the order shown;
    `disks` (`--details`) adds a `disk` object to each channel."""
    rows = []
    for channel in channels:
        row = channel_json(channel)
        if disks is not None:
            row["disk"] = disk_json(disks.get(channel.chat_id))
        rows.append(row)
    drive = library.on_drive
    return {
        "schema": SCHEMA,
        "export_dir": str(library.export_dir),
        "export_dir_exists": library.exists,
        "channels": rows,
        "problems": [problem_json(p) for p in library.problems],
        "hidden_folders": library.hidden,
        "volumes": [
            {
                "folder": str(v.folder),
                "channels": v.channels,
                "files": v.files,
                "bytes": v.bytes,
                "metadata_bytes": v.meta_bytes,
                "free_bytes": v.free,
                "problem": v.problem or None,
            }
            for v in volumes
        ],
        "drive": {
            "channels": len(drive),
            "files": sum(c.drive_files for c in drive),
            "bytes": sum(c.drive_bytes for c in drive),
        },
        "totals": {
            "channels": len(library.channels),
            "files": library.files,
            "bytes": library.bytes,
            "failed": library.failed,
        },
    }


def details_json(details: ChannelDetails) -> dict[str, Any]:
    """The document of `tgdl status CHAT --json` (`CHANNEL_SCHEMA`)."""
    channel = channel_json(details.status)
    history = details.history
    channel.update(
        arranged_changes=details.arranged,
        arranged_other_strategies=list(details.arranged_elsewhere),
        exports=list(details.exports),
        history=None
        if history is None
        else {
            "messages": history.messages,
            "files": history.files,
            "downloaded": history.downloaded,
            "not_downloaded": history.not_downloaded,
            "not_downloaded_bytes": history.not_downloaded_bytes,
            "wanted": history.wanted,
            "wanted_bytes": history.wanted_bytes,
            "for_sync": history.for_sync,
            "for_sync_bytes": history.for_sync_bytes,
            "given_up": history.given_up,
            "filter": history.filter.to_dict() if history.filter is not None else None,
            "names_ignored": history.names_ignored,
            "first_date": iso(history.first_date),
            "last_date": iso(history.last_date),
            "by_type": [{"type": t.type, "files": t.files, "bytes": t.bytes} for t in history.by_type],
            "not_in_history": history.not_in_history,
        },
        history_problem=details.history_problem or None,
        disk=disk_json(details.disk),
    )
    return {"schema": CHANNEL_SCHEMA, "channel": channel}


__all__ = [
    "CHANNEL_SCHEMA",
    "FILE_TYPES",
    "SCHEMA",
    "SORT_KEYS",
    "ChannelDetails",
    "ChannelStatus",
    "DiskCheck",
    "FolderProblem",
    "HistorySummary",
    "Library",
    "ProblemKind",
    "SyncMode",
    "TypeCount",
    "VolumeUsage",
    "channel_details",
    "channel_json",
    "details_json",
    "disk_check",
    "file_type",
    "iso",
    "library_json",
    "read_channel",
    "read_library",
    "sort_channels",
    "summarize_history",
    "unix_time",
    "volume_usage",
]
