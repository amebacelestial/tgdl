"""Room for a download: what the files still need and what is free where their bytes land.

Where the bytes of a local download are written depends on who downloads:

- the manager that reads files in parts (`downloader/local.py`) writes straight to
  ``<dest>.part`` in the channel folder and continues an unfinished one, so the folder's
  volume needs what is still missing of every file;
- TDLib's own downloader (`downloader/manager.py`) fills its files folder under the data
  directory and the finished file is then moved to the channel folder. On the same volume
  that is a rename and the volume needs every file once. On another volume the channel
  folder's volume needs every file, and TDLib's volume needs room for the files in flight:
  at most `concurrency` of them at a time, the largest ones in the worst case.

In drive mode nothing is written locally: the cloud account needs the files' sizes.

Files whose size is unknown count as 0 and are reported in `SpaceReport.unknown_sizes`.
The functions only measure; what to do about a shortage is up to the caller. The disk is
read through `disk_volume`, which callers and tests can replace (`probe=`).
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from tgdl.models import Entry
from tgdl.ops.integrity import PART_SUFFIX


@dataclass(frozen=True, slots=True)
class Volume:
    """A disk volume as far as a download cares."""

    key: object  # equal for two folders of the same volume
    free: int  # bytes available to this user


@dataclass(frozen=True, slots=True)
class SpaceNeed:
    """Room needed in one place: a local volume or the cloud account."""

    where: str  # the folder asked about, or the name of the cloud drive
    needed: int  # bytes that will be written there
    free: int | None  # bytes free there; None when unknown (see `problem`)
    #: True for TDLib's files folder: the room is only held while files are in flight.
    temporary: bool = False
    #: True for the cloud account.
    remote: bool = False
    #: Why `free` could not be read; "" with `free` None means the place reports no limit.
    problem: str = ""

    @property
    def missing(self) -> int:
        """Bytes that do not fit (0 when everything fits or the free space is unknown)."""
        return max(0, self.needed - self.free) if self.free is not None else 0


@dataclass(frozen=True, slots=True)
class SpaceReport:
    needs: tuple[SpaceNeed, ...] = ()
    #: Files whose size is unknown: they count as 0.
    unknown_sizes: int = 0

    @property
    def enough(self) -> bool:
        """False only when a place is known to lack room: an unknown free space never blocks."""
        return all(need.missing == 0 for need in self.needs)

    @property
    def short(self) -> tuple[SpaceNeed, ...]:
        """The places that lack room."""
        return tuple(need for need in self.needs if need.missing)


def existing_ancestor(path: Path) -> Path:
    """`path` itself when it exists, else the nearest folder above it that does."""
    for candidate in (path, *path.parents):
        if candidate.exists():
            return candidate
    return path


def disk_volume(path: Path) -> Volume:
    """The volume `path` is on, or will be on once created. Raises `OSError` when it cannot
    be read (a drive that is not there, a share that went away) or reports a total size of
    0 (some shares and virtual drives: their free space is not known, it is not 0)."""
    folder = existing_ancestor(path)
    usage = shutil.disk_usage(folder)
    if usage.total <= 0:
        raise OSError("the volume does not report its size")
    return Volume(key=os.stat(folder).st_dev, free=usage.free)


def _unknown_sizes(entries: Sequence[Entry]) -> int:
    return sum(1 for entry in entries if entry.size <= 0)


def _still_missing(entry: Entry) -> int:
    """Bytes the parts reader still has to write for `entry`: its size minus what the
    unfinished ``.part`` file already holds (a longer one is started again in place)."""
    try:
        have = os.stat(entry.path.with_name(entry.path.name + PART_SUFFIX)).st_size
    except OSError:
        have = 0
    return max(0, entry.size - have)


def local_space(
    entries: Sequence[Entry],
    destination: Path,
    *,
    staging: Path | None = None,
    concurrency: int = 1,
    probe: Callable[[Path], Volume] | None = None,
) -> SpaceReport:
    """What a local download of `entries` into the channel folder `destination` needs.

    `staging` is TDLib's files folder when its own downloader fetches the files, None when
    they are written straight to the destination (then unfinished ``.part`` files count for
    what they already hold). `concurrency` is how many files are downloaded at a time.
    """
    probe = probe or disk_volume
    unknown = _unknown_sizes(entries)
    total = sum(max(0, e.size) for e in entries) if staging is not None else sum(map(_still_missing, entries))
    target: Volume | None
    try:
        target = probe(destination)
    except OSError as exc:
        target = None
        needs = [SpaceNeed(str(destination), total, None, problem=_reason(exc))]
    else:
        needs = [SpaceNeed(str(destination), total, target.free)]
    if staging is not None:
        in_flight = _largest(entries, concurrency)
        try:
            buffer = probe(staging)
        except OSError as exc:
            if target is not None:  # nothing at all could be read: the destination says so
                needs.append(SpaceNeed(str(staging), in_flight, None, temporary=True, problem=_reason(exc)))
        else:
            # The same volume: the move is a rename. A destination that did not answer is
            # not known to be that volume, and the files in flight need their room anyway.
            if target is None or buffer.key != target.key:
                needs.append(SpaceNeed(str(staging), in_flight, buffer.free, temporary=True))
    return SpaceReport(tuple(needs), unknown)


def remote_space(entries: Sequence[Entry], free: int | None, *, label: str, problem: str = "") -> SpaceReport:
    """What sending `entries` to the cloud drive `label` needs. `free` is the account's
    free space: None when it reports no limit, or when it could not be read (`problem`)."""
    total = sum(max(0, e.size) for e in entries)
    need = SpaceNeed(label, total, None if problem else free, remote=True, problem=problem)
    return SpaceReport((need,), _unknown_sizes(entries))


def _largest(entries: Sequence[Entry], count: int) -> int:
    """Bytes of the `count` largest files: the most that can be in flight at a time."""
    return sum(sorted((max(0, e.size) for e in entries), reverse=True)[: max(1, count)])


def _reason(exc: OSError) -> str:
    return exc.strerror or str(exc) or type(exc).__name__


__all__ = [
    "SpaceNeed",
    "SpaceReport",
    "Volume",
    "disk_volume",
    "existing_ancestor",
    "local_space",
    "remote_space",
]
