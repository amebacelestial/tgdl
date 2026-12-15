"""Download manifest (``.tgdl/manifest.json``): where each message's file was saved.

Unlike the Node version (which only looked at file existence), the manifest remembers the
path, unique id, size and status per message id, and the strategy that produced the paths.
That is what makes reorganizing files after a strategy change possible.

In drive mode the files live on a cloud drive instead of the channel folder: the top-level
``remote`` object names the storage and the channel's folder there, and each record of an
uploaded file carries its ``remote_id`` and ``md5``. Such records are the only local trace of
those files, so their status comes from the manifest, not from the disk.

Format (versioned, unknown fields are ignored on read and top-level ones kept on save)::

    {"version": 1, "strategy": "toc_hierarchical", "updated_at": "...",
     "records": [{"msg_id": 1, "path": "Part 1/01. Intro.mp4", "unique_id": "...",
                  "size": 123, "status": "done", "strategy": "toc_hierarchical",
                  "updated_at": "2026-12-12T19:55:00Z"}, ...]}

Drive mode adds ``"remote": {"provider": "gdrive", "folder_id": "...", "folder": "tgdl/My channel"}``
at the top level and ``"remote_id"`` / ``"md5"`` in the records.
"""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from tgdl.models import Entry, EntryStatus
from tgdl.safetext import has_lone_surrogate, may_hold_lone_surrogate
from tgdl.store.layout import atomic_write_text, read_text_settled

if TYPE_CHECKING:
    from tgdl.remote.base import RemoteFile

log = logging.getLogger(__name__)

MANIFEST_FILE_NAME = "manifest.json"
MANIFEST_VERSION = 1
_RESERVED_KEYS = frozenset({"version", "strategy", "updated_at", "records"})
REMOTE_KEY = "remote"
REMOTE_WANTED = "wanted"  # in `remote`: the folder path the user chose for the channel
REMOTE_LOST = "lost"  # in `remote`: the path of the channel's folder, found gone from the drive


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _status(value: Any) -> EntryStatus:
    try:
        return EntryStatus(value)
    except ValueError:
        return EntryStatus.PENDING


@dataclass(slots=True)
class ManifestRecord:
    msg_id: int
    path: str  # POSIX, relative to the channel dir (absolute only if outside it)
    unique_id: str = ""
    size: int = 0
    status: EntryStatus = EntryStatus.PENDING
    strategy: str = ""
    updated_at: str = ""  # ISO 8601, UTC
    remote_id: str = ""  # drive mode: id of the file on the remote storage
    md5: str = ""  # drive mode: MD5 of the uploaded bytes (lowercase hex)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        for key in ("remote_id", "md5"):  # only written for files that live on a drive
            if not d[key]:
                del d[key]
        return d

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> ManifestRecord:
        return cls(
            msg_id=int(d["msg_id"]),
            path=str(d.get("path", "")),
            unique_id=str(d.get("unique_id", "") or ""),
            size=int(d.get("size", 0) or 0),
            status=_status(d.get("status")),
            strategy=str(d.get("strategy", "") or ""),
            updated_at=str(d.get("updated_at", "") or ""),
            remote_id=str(d.get("remote_id", "") or ""),
            md5=str(d.get("md5", "") or ""),
        )

    def resolve(self, channel_dir: Path) -> Path:
        """Absolute path of the recorded file."""
        p = Path(self.path)
        return p if p.is_absolute() else channel_dir.joinpath(*PurePosixPath(self.path).parts)


def relative_posix(path: Path, channel_dir: Path) -> str:
    """`path` relative to `channel_dir` as a POSIX string (absolute POSIX if outside it)."""
    if not path.is_absolute():
        return path.as_posix()
    try:
        return path.relative_to(channel_dir).as_posix()
    except ValueError:
        try:
            return path.resolve().relative_to(channel_dir.resolve()).as_posix()
        except ValueError:
            return path.as_posix()


class Manifest:
    """In-memory manifest bound to a meta dir; call :meth:`save` to persist."""

    def __init__(
        self,
        meta_dir: Path,
        records: Iterable[ManifestRecord] = (),
        strategy: str = "",
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        self.meta_dir = Path(meta_dir)
        self._records: dict[int, ManifestRecord] = {r.msg_id: r for r in records}
        self._strategy = strategy
        self._extra: dict[str, Any] = dict(extra or {})
        #: The version of the file it was read from (`read`); `save` writes `MANIFEST_VERSION`.
        self.version = MANIFEST_VERSION

    # ── persistence ──

    @property
    def path(self) -> Path:
        return self.meta_dir / MANIFEST_FILE_NAME

    @property
    def channel_dir(self) -> Path:
        """The channel folder (parent of the meta dir)."""
        return self.meta_dir.parent

    @classmethod
    def read(cls, meta_dir: Path) -> Manifest:
        """The manifest as it is stored, for a reader that must change nothing: a missing file
        gives an empty manifest, and a file that cannot be read raises `OSError` or
        `ValueError` (where `load` copies it aside and starts empty). `version` is the
        version the file says it has (-1 when that is not a number)."""
        meta_dir = Path(meta_dir)
        path = meta_dir / MANIFEST_FILE_NAME
        if not path.is_file():
            return cls(meta_dir)
        try:
            text = read_text_settled(path)  # another tgdl may be replacing it
            payload = json.loads(text)
            escaped = may_hold_lone_surrogate(text)  # else no record holds half a surrogate pair
            if not isinstance(payload, dict):
                raise ValueError("top-level value is not an object")
            records: list[ManifestRecord] = []
            stored = payload.get("records") or []
            if not isinstance(stored, list):
                # Another shape of manifest: keep it aside instead of saving an empty one over it.
                raise ValueError("the records are not a list")
            for raw in stored:
                try:
                    if escaped and has_lone_surrogate(raw):
                        raise ValueError("half a surrogate pair, which is not text")
                    records.append(ManifestRecord.from_dict(raw))
                except (KeyError, ValueError, TypeError, AttributeError, OverflowError) as exc:
                    log.warning("Skipping malformed manifest record %r (%s)", raw, exc)
            # What holds half a surrogate pair could not be saved again: it is left out.
            extra = {
                k: v for k, v in payload.items() if k not in _RESERVED_KEYS and not has_lone_surrogate([k, v])
            }
            if len(extra) + len(_RESERVED_KEYS.intersection(payload)) < len(payload):
                log.warning("Leaving out fields of %s that hold half a surrogate pair", path)
            strategy = str(payload.get("strategy", "") or "")
            manifest = cls(meta_dir, records, "" if has_lone_surrogate(strategy) else strategy, extra)
        except (TypeError, AttributeError, RecursionError) as exc:
            raise ValueError(str(exc) or type(exc).__name__) from exc
        version = payload.get("version", MANIFEST_VERSION)
        manifest.version = version if isinstance(version, int) else -1
        return manifest

    @classmethod
    def load(cls, meta_dir: Path) -> Manifest:
        """Load the manifest; a missing file gives an empty one. A corrupt file is copied aside
        (``manifest.corrupt-<timestamp>.json``) and an empty manifest is returned."""
        meta_dir = Path(meta_dir)
        path = meta_dir / MANIFEST_FILE_NAME
        try:
            manifest = cls.read(meta_dir)
        except (OSError, ValueError) as exc:
            backup = path.with_name(f"manifest.corrupt-{datetime.now():%Y%m%d-%H%M%S}.json")
            try:
                shutil.copy2(path, backup)
            except OSError:
                backup = path
            log.warning(
                "Manifest %s is unreadable (%s); starting empty (copy kept at %s).", path, exc, backup
            )
            return cls(meta_dir)
        if not 0 <= manifest.version <= MANIFEST_VERSION:
            log.warning(
                "Manifest %s has version %r (expected %d); reading it anyway.",
                path,
                manifest.version,
                MANIFEST_VERSION,
            )
        return manifest

    def save(self) -> None:
        """Write the manifest atomically."""
        payload: dict[str, Any] = {
            **self._extra,
            "version": MANIFEST_VERSION,
            "strategy": self._strategy,
            "updated_at": utc_now_iso(),
            "records": [r.to_dict() for r in self.records],
        }
        atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False, indent=1))
        log.debug("Saved manifest with %d records to %s", len(self._records), self.path)

    # ── access ──

    @property
    def strategy(self) -> str:
        """Strategy id of the most recent recording ("" when unknown)."""
        return self._strategy

    @strategy.setter
    def strategy(self, value: str) -> None:
        self._strategy = value

    @property
    def remote(self) -> dict[str, Any]:
        """Drive mode: ``{"provider", "folder_id", "folder"}`` of the channel's remote folder
        (empty for channels stored locally). ``wanted`` is the folder path the user chose; it
        can be there alone, before the folder exists. A channel whose folder was found gone
        keeps ``provider`` and the old path as ``lost`` until a new folder is made: it is
        still a drive channel, and never becomes one on this computer."""
        value = self._extra.get(REMOTE_KEY)
        return dict(value) if isinstance(value, dict) else {}

    @remote.setter
    def remote(self, value: Mapping[str, Any] | None) -> None:
        if value:
            self._extra[REMOTE_KEY] = dict(value)
        else:
            self._extra.pop(REMOTE_KEY, None)

    @property
    def remote_records(self) -> list[ManifestRecord]:
        """Records of files that were uploaded to the remote storage."""
        return [r for r in self.records if r.remote_id]

    @property
    def records(self) -> list[ManifestRecord]:
        """All records, ordered by message id."""
        return [self._records[k] for k in sorted(self._records)]

    def get(self, msg_id: int) -> ManifestRecord | None:
        return self._records.get(msg_id)

    def find_by_unique_id(self, unique_id: str) -> ManifestRecord | None:
        if not unique_id:
            return None
        return next((r for r in self._records.values() if r.unique_id == unique_id), None)

    def __len__(self) -> int:
        return len(self._records)

    def __contains__(self, msg_id: object) -> bool:
        return msg_id in self._records

    # ── mutation ──

    def record(
        self,
        entry: Entry,
        channel_dir: Path | None = None,
        strategy: str | None = None,
        *,
        remote: RemoteFile | None = None,
    ) -> ManifestRecord:
        """Insert/replace the record of `entry` (path, unique id, size, current status).

        `channel_dir` defaults to the meta dir's parent; `strategy` defaults to the
        manifest's current strategy and becomes the new current strategy when given.
        `remote` is the file an upload created (drive mode); without it, a record that
        already points to a remote file under the same path keeps pointing to it.
        """
        base = Path(channel_dir) if channel_dir is not None else self.channel_dir
        if strategy is not None:
            self._strategy = strategy
        media = entry.msg.media
        path = relative_posix(entry.path, base)
        previous = self._records.get(entry.msg.id)
        remote_id = remote.id if remote is not None else ""
        md5 = remote.md5 if remote is not None else ""
        if remote is None and previous is not None and previous.remote_id and previous.path == path:
            remote_id, md5 = previous.remote_id, previous.md5
        rec = ManifestRecord(
            msg_id=entry.msg.id,
            path=path,
            unique_id=media.unique_id if media else "",
            size=entry.size,
            status=entry.status,
            strategy=strategy if strategy is not None else self._strategy,
            updated_at=utc_now_iso(),
            remote_id=remote_id,
            md5=md5,
        )
        self._records[rec.msg_id] = rec
        return rec

    def record_many(
        self, entries: Iterable[Entry], channel_dir: Path | None = None, strategy: str | None = None
    ) -> int:
        """:meth:`record` every entry; returns how many were recorded."""
        n = 0
        for entry in entries:
            self.record(entry, channel_dir, strategy)
            n += 1
        return n

    def forget(self, msg_id: int) -> bool:
        """Drop the record of `msg_id`; True if it existed."""
        return self._records.pop(msg_id, None) is not None

    def forget_remote(self) -> int:
        """Drop the remote folder and every record of an uploaded file (the folder is gone
        from the drive); returns how many records were dropped. The folder path the user
        chose for the channel (``wanted``) is kept: that is where it is created again. So are
        the ``provider`` and, as ``lost``, the old path: the channel still belongs on the
        drive (sync refuses it rather than download its files to this computer)."""
        gone = [r.msg_id for r in self._records.values() if r.remote_id]
        for msg_id in gone:
            del self._records[msg_id]
        info = self.remote
        kept = {
            "provider": info.get("provider"),
            REMOTE_LOST: info.get("folder") or info.get(REMOTE_LOST),
            REMOTE_WANTED: info.get(REMOTE_WANTED),
        }
        self.remote = {key: value for key, value in kept.items() if value}
        return len(gone)
