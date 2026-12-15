"""The exports tgdl keeps up to date: what each one was made with, in ``.tgdl/exports.json``.

When the user exports ``INDEX.md``, ``index.json``, ``index.csv`` or the offline copy
(``CHANNEL.html``), tgdl records, per format, what the file is (the SHA-256 of its bytes as
written), what it was made with (the organization, and whether it was the channel's own, and
the file types) and the state of the channel's records it describes (`manifest_digest`).
After that, whenever tgdl itself changes what such an export describes — it downloads files,
or moves them to another layout, which shows in the manifest — the export is made again with
the same options (`tgdl.app.exports.refresh_exports`).

An export is tgdl's when the record names it and the file holds exactly the bytes tgdl wrote:
a file the user replaced or edited under that name is never touched again (its record is
dropped), and an export that is gone is not made again. An export with no record (made by
an earlier version) is left as it is: what it was made with is unknown, and refreshing an
offline copy made with ``--types video`` with all types would make it another copy.

Format (JSON, written atomically)::

    {"format": "tgdl-exports/1",
     "exports": {"md": {"file": "INDEX.md", "sha256": "…", "strategy": "caption_sections",
                        "follows_channel": true,
                        "types": {"categories": ["all"], "extensions": []},
                        "manifest": "…", "made_at": "2026-12-14T21:03:10Z"}, …}}
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tgdl.indexer.filters import CATEGORIES, MediaFilter
from tgdl.store.layout import atomic_write_text
from tgdl.store.manifest import Manifest

log = logging.getLogger(__name__)

FILE_NAME = "exports.json"
FORMAT = "tgdl-exports/1"
#: The exports kept up to date (``sqlite``, the search catalog, is rebuilt after every
#: download anyway).
KEPT = ("md", "json", "csv", "html")
_TEMPORARY = re.compile(rf"\.{re.escape(FILE_NAME)}\.(?P<pid>[0-9]+)\.tmp")


@dataclass(slots=True)
class ExportRecord:
    file: str  # the file's name in the channel folder
    sha256: str  # of the bytes tgdl wrote
    strategy: str  # the organization it was made with
    follows_channel: bool  # it was the channel's own then: the export follows the channel's
    types: MediaFilter
    manifest: str  # `manifest_digest` of the records it describes
    made_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "sha256": self.sha256,
            "strategy": self.strategy,
            "follows_channel": self.follows_channel,
            "types": {
                "categories": sorted(self.types.categories),
                "extensions": sorted(self.types.extensions),
            },
            "manifest": self.manifest,
            "made_at": self.made_at,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ExportRecord:
        types = raw["types"]
        categories = [str(c) for c in types["categories"]]
        if not categories or not all(c in (*CATEGORIES, "all") for c in categories):
            raise ValueError(f"unknown file types {categories!r}")
        return cls(
            file=str(raw["file"]),
            sha256=str(raw["sha256"]),
            strategy=str(raw["strategy"]),
            follows_channel=bool(raw["follows_channel"]),
            types=MediaFilter.from_choices(categories, [str(e) for e in types.get("extensions", ())]),
            manifest=str(raw["manifest"]),
            made_at=str(raw.get("made_at", "")),
        )


@dataclass(slots=True)
class ExportRecords:
    path: Path
    exports: dict[str, ExportRecord] = field(default_factory=dict)

    @classmethod
    def load(cls, meta_dir: Path) -> ExportRecords:
        """The records of ``meta_dir/exports.json``; none when it is missing. A record that
        cannot be read is left out (that export is not kept up to date)."""
        path = meta_dir / FILE_NAME
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls(path)
        except (OSError, ValueError, RecursionError) as exc:
            log.warning("Ignoring unreadable %s (%s): no export is kept up to date", path, exc)
            return cls(path)
        records = cls(path)
        exports = raw.get("exports") if isinstance(raw, dict) and raw.get("format") == FORMAT else None
        if not isinstance(exports, dict):
            log.warning("Ignoring %s: not a list of exports this version knows", path)
            return records
        for fmt, value in exports.items():
            if fmt not in KEPT or not isinstance(value, dict):
                continue
            try:
                records.exports[fmt] = ExportRecord.from_dict(value)
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                log.warning("Ignoring the record of the %s export in %s (%s)", fmt, path, exc)
        return records

    def save(self) -> None:
        from tgdl.store.leftovers import sweep

        sweep(self.path.parent, _TEMPORARY)  # what a killed run left while writing it
        if not self.exports:
            self.path.unlink(missing_ok=True)
            return
        payload = {"format": FORMAT, "exports": {fmt: r.to_dict() for fmt, r in sorted(self.exports.items())}}
        atomic_write_text(self.path, json.dumps(payload, ensure_ascii=False, indent=1) + "\n")


def file_digest(path: Path) -> str | None:
    """The SHA-256 of a regular file's bytes, or None (missing, a link, a folder, unreadable)."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def manifest_digest(manifest: Manifest) -> str:
    """What the exports describe of the channel's records, as one digest: every record's
    path, file, size, status and place on the drive, the channel's organization and its
    folder on the drive (the times of the records left out). It changes when tgdl downloads,
    uploads, moves or forgets a file, and only then."""
    remote = manifest.remote
    state = {
        "strategy": manifest.strategy,
        "remote": [str(remote.get(k) or "") for k in ("provider", "folder_id", "folder")],
        "records": [
            [r.msg_id, r.path, r.unique_id, r.size, r.status.value, r.remote_id, r.md5]
            for r in manifest.records
        ],
    }
    return hashlib.sha256(json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = ["FILE_NAME", "KEPT", "ExportRecord", "ExportRecords", "file_digest", "manifest_digest", "now_iso"]
