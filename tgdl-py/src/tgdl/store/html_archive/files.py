"""Where the files of the archive are, and writing it next to the downloaded files.

On disk::

    <channel>/CHANNEL.html               the entry page (the one file to open)
    <channel>/.tgdl/html/*.html          every other page
    <channel>/.tgdl/html/archive.json    the pages this archive wrote

The pages live in tgdl's own metadata folder: no folder a strategy or the user's arrangement
makes can be called that (and if a downloaded file were there, nothing is written), it keeps
the channel folder showing the downloaded tree and single-file exports only, and stale pages
can be removed from a folder that holds nothing the user put there.

Writing never touches a downloaded file: every page is written atomically (temporary file and
rename) and only when its bytes changed; the entry page is replaced only when it is one the
archive wrote (its ``generator`` mark); a page of an earlier run that is no longer part of the
archive is removed only when ``archive.json`` lists it (or, when that list is missing or
unreadable, the folder holds it), it is a regular file directly in ``.tgdl/html``, its name
is one the archive gives its pages and it carries the mark.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import stat
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath

from tgdl.models import ChannelInfo, EntryStatus, IndexResult, Message
from tgdl.store.html_archive.build import (
    ENTRY_FILE_NAME,
    GENERATOR_NAME,
    Archive,
    ArchiveStream,
    FileLocation,
    FileState,
    RemoteFolder,
    stream_archive,
)
from tgdl.store.html_archive.markup import is_page_name, safe_part
from tgdl.store.layout import META_DIR_NAME, atomic_write_bytes, disk_status, meta_dir
from tgdl.store.manifest import Manifest

log = logging.getLogger(__name__)

PAGES_DIR_NAME = "html"
LIST_FILE_NAME = "archive.json"
LIST_FORMAT = "tgdl-html-archive/1"
#: What every page tgdl wrote holds near its start, whichever version of the archive wrote it.
_MARK = f'<meta name="generator" content="{GENERATOR_NAME} '.encode()
#: The temporary files of `atomic_write_bytes` (``.<name>.<pid>.tmp``) that the copy writes: the
#: entry page in the channel folder, the pages and their list in the pages folder. A run that
#: was killed leaves them; the next one removes those of a process that is gone
#: (`tgdl.store.leftovers.sweep`), in these two folders only.
_ENTRY_TEMPORARY = re.compile(rf"\.{re.escape(ENTRY_FILE_NAME)}\.(?P<pid>[0-9]+)\.tmp")
_PAGE_TEMPORARY = re.compile(
    rf"\.(?:[a-z0-9][a-z0-9._-]*\.html|{re.escape(LIST_FILE_NAME)})\.(?P<pid>[0-9]+)\.tmp"
)


class ArchiveError(Exception):
    """The archive cannot be written without touching a file it did not write."""


@dataclass(slots=True)
class WriteReport:
    written: list[str] = field(default_factory=list)  # pages whose bytes changed
    unchanged: int = 0
    removed: list[str] = field(default_factory=list)  # stale pages of an earlier run


def pages_dir(channel_dir: Path) -> Path:
    return channel_dir / META_DIR_NAME / PAGES_DIR_NAME


# ─── Where the files are ──────────────────────────────────────


def _inside(path: Path, channel_dir: Path) -> tuple[str, ...]:
    """`path` as components inside `channel_dir`, or () when it is not inside it."""
    try:
        parts = path.relative_to(channel_dir).parts
    except ValueError:
        return ()
    return parts if parts and all(safe_part(p) for p in parts) else ()


def _recorded(path: str) -> tuple[str, ...]:
    """A manifest path (POSIX, relative to the channel folder) as components, or ()."""
    if not path or PurePosixPath(path).is_absolute() or PureWindowsPath(path).drive:
        return ()
    parts = tuple(path.split("/"))
    return parts if all(safe_part(p) for p in parts) else ()


def locate_files(index: IndexResult, channel_dir: Path, manifest: Manifest) -> dict[int, FileLocation]:
    """Where the file of every entry is, judged from the disk and the manifest.

    In this order: complete at the entry's path; complete where a local download recorded it
    (an earlier layout); on the drive (a record with a ``remote_id`` and the entry's size);
    incomplete at the entry's path; else not downloaded. Paths outside the channel folder are
    never used.

    A message the index leaves out (a type or a selection not asked for this time) whose file
    the manifest records is where the record says: complete on this computer, or on the drive.
    Its post then shows the file as it is, not as "not downloaded".
    """
    out: dict[int, FileLocation] = {}
    for entry in index.entries:
        layout = _inside(entry.path, channel_dir)
        status = disk_status(entry.path, entry.size) if layout else EntryStatus.PENDING
        if status is EntryStatus.DONE:
            out[entry.msg.id] = FileLocation(FileState.LOCAL, layout, layout)
            continue
        record = manifest.get(entry.msg.id)
        if record is not None and not record.remote_id:
            parts = _recorded(record.path)
            if (
                parts
                and parts != layout
                and disk_status(channel_dir.joinpath(*parts), entry.size) is EntryStatus.DONE
            ):
                out[entry.msg.id] = FileLocation(FileState.LOCAL, layout, parts)
                continue
        if record is not None and record.remote_id and (not entry.size or record.size == entry.size):
            out[entry.msg.id] = FileLocation(FileState.DRIVE, layout, remote_id=record.remote_id)
            continue
        if status is EntryStatus.PARTIAL:
            out[entry.msg.id] = FileLocation(FileState.PARTIAL, layout, layout)
            continue
        out[entry.msg.id] = FileLocation(FileState.MISSING, layout)
    for record in manifest.records:
        if record.msg_id in out:
            continue
        if record.remote_id:
            out[record.msg_id] = FileLocation(FileState.DRIVE, remote_id=record.remote_id)
            continue
        parts = _recorded(record.path)
        if parts and disk_status(channel_dir.joinpath(*parts), record.size) is EntryStatus.DONE:
            out[record.msg_id] = FileLocation(FileState.LOCAL, local=parts)
    return out


def _check_no_download_in_the_way(locations: Iterable[FileLocation]) -> None:
    entry = ENTRY_FILE_NAME.casefold()
    for loc in locations:
        for parts in (loc.layout, loc.local):
            if not parts:
                continue
            folded = [p.casefold() for p in parts]
            if folded == [entry] or (
                folded[0] == META_DIR_NAME and (len(folded) < 3 or folded[1] == PAGES_DIR_NAME)
            ):
                raise ArchiveError(
                    f"A downloaded file is stored at {'/'.join(parts)}, where the offline copy would "
                    "be written; nothing was written. Move that file (arrange the folders) first."
                )


# ─── Writing ──────────────────────────────────────────────────


def _is_ours(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return _MARK in fh.read(2048)
    except OSError:
        return False


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _holds(path: Path, data: bytes, known: str | None = None, digest: str | None = None) -> bool:
    """Whether the file at `path` already holds `data`. `known` is the digest the list recorded
    for the file, which spares reading it back (`digest`: that of `data`, when computed)."""
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size != len(data):
            return False
        if known is not None:
            return known == (digest or _digest(data))
        return path.read_bytes() == data
    except OSError:
        return False


def _write(path: Path, data: bytes, known: str | None = None) -> bool:
    """Write `data` unless the file already holds it (`_holds`). True when it was written."""
    if _holds(path, data, known):
        return False
    atomic_write_bytes(path, data)
    return True


#: The line of the entry page that says when the copy was made (`build.generated`).
_GENERATED_LINE = re.compile(rb'<p class="generated">[^<]*</p>')


def _same_but_when(entry_path: Path, data: bytes) -> bool:
    """Whether the entry page at `entry_path` is `data` but for the line that says when it was
    made: then nothing changed since, and that line stays (with the file's bytes and time)."""
    try:
        old = entry_path.read_bytes()
    except OSError:
        return False
    was, now = _GENERATED_LINE.search(old), _GENERATED_LINE.search(data)
    return (
        was is not None and now is not None and data[: now.start()] + was.group(0) + data[now.end() :] == old
    )


def _read_list(folder: Path) -> dict[str, str | None]:
    """The pages an earlier run wrote, with the digest of their bytes when it is known. Without
    a readable list, the pages in `folder` that carry the archive's mark (`_marked_pages`)."""
    path = folder / LIST_FILE_NAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _marked_pages(folder)
    except (OSError, ValueError) as exc:
        log.warning("Ignoring unreadable %s (%s); the pages are known by their mark.", path, exc)
        return _marked_pages(folder)
    if not isinstance(payload, dict) or not isinstance(payload.get("pages"), list):
        log.warning("Ignoring %s: it is not a list of pages; the pages are known by their mark.", path)
        return _marked_pages(folder)
    found = payload.get("sha256")
    digests: dict[str, object] = found if isinstance(found, dict) else {}
    return {
        name: (d if isinstance(d := digests.get(name), str) else None)
        for name in payload["pages"]
        if isinstance(name, str)
    }


def _marked_pages(folder: Path) -> dict[str, str | None]:
    """The page files directly in `folder` that carry the archive's mark: what an earlier run
    wrote, when its list was lost (else those pages would never be removed)."""
    try:
        paths = list(folder.iterdir())
    except OSError:
        return {}
    return {
        p.name: None
        for p in sorted(paths)
        if is_page_name(p.name) and not p.is_symlink() and p.is_file() and _is_ours(p)
    }


def _write_list(folder: Path, pages: Mapping[str, str | None]) -> None:
    payload = {
        "format": LIST_FORMAT,
        "pages": sorted(pages),
        "sha256": {name: d for name, d in sorted(pages.items()) if d},
    }
    _write(folder / LIST_FILE_NAME, (json.dumps(payload, indent=1) + "\n").encode("utf-8"))


def write_archive(
    channel_dir: Path, archive: Archive | ArchiveStream, *, should_stop: Callable[[], bool] | None = None
) -> WriteReport:
    """Write the archive into `channel_dir` (see the module docstring) and remove the pages of
    an earlier run that it no longer has. An `ArchiveStream` is written page by page as it is
    built, so the copy is never all in memory; the entry page comes last. `should_stop` is
    asked before every page: when it says so, `ExportStopped` is raised (every page written is
    whole, the list names them, the entry page is the earlier one)."""
    from tgdl.store.catalog import ExportStopped

    if isinstance(archive, Archive):
        whole = archive
        archive = ArchiveStream(sorted(whole.pages), iter(sorted(whole.pages.items())), lambda: whole.entry)
    report = WriteReport()
    entry_path = channel_dir / ENTRY_FILE_NAME
    if entry_path.is_symlink() or (
        entry_path.exists() and not (entry_path.is_file() and _is_ours(entry_path))
    ):
        raise ArchiveError(
            f"{entry_path} exists and was not written by tgdl; nothing was written. "
            "Move or rename it to make the offline copy."
        )
    names = list(archive.names)
    bad = [n for n in names if not is_page_name(n) or n.lower() == LIST_FILE_NAME]
    if len({n.lower() for n in names}) != len(names):
        bad += sorted(n for n in names if [m.lower() for m in names].count(n.lower()) > 1)
    if bad:
        raise ValueError(f"not page names: {bad!r}")
    folder = meta_dir(channel_dir) / PAGES_DIR_NAME
    if folder.is_symlink() or folder.is_junction():  # a junction is the Windows link of a folder
        raise ArchiveError(f"{folder} is a link; nothing was written.")
    folder.mkdir(parents=True, exist_ok=True)
    from tgdl.store.leftovers import sweep

    sweep(channel_dir, _ENTRY_TEMPORARY)
    sweep(folder, _PAGE_TEMPORARY)
    previous = _read_list(folder)
    planned = set(names)
    written: dict[str, str | None] = {}
    listed = False

    def list_first() -> None:
        # Before the first page is written, the list names every page of this run and of the
        # last one, so that a run that stops half-way leaves no page unaccounted for; a page not
        # found unchanged yet is listed without a digest (its bytes are not known yet).
        nonlocal listed
        if not listed:
            listed = True
            _write_list(
                folder,
                {
                    **{n: written.get(n) for n in names},
                    **{n: d for n, d in previous.items() if n not in planned},
                },
            )

    if planned - set(previous):
        list_first()  # a new page: listed even if the run stops before it is written
    for name, text in archive.pages:
        if should_stop is not None and should_stop():
            raise ExportStopped(f"the offline copy was stopped after {len(written)} of {len(names)} pages")
        if name not in planned or name in written:
            raise ValueError(f"page {name!r} was not announced, or came twice")
        data = text.encode("utf-8")
        del text  # one page at a time
        digest = _digest(data)
        if _holds(folder / name, data, previous.get(name), digest):
            report.unchanged += 1
        else:
            list_first()
            atomic_write_bytes(folder / name, data)
            report.written.append(name)
        written[name] = digest
    if len(written) != len(names):
        raise ValueError(f"pages announced but not built: {sorted(planned - set(written))!r}")
    entry = archive.entry().encode("utf-8")
    if _holds(entry_path, entry) or (not report.written and _same_but_when(entry_path, entry)):
        report.unchanged += 1  # no page changed: the copy is still of the moment it says
    else:
        atomic_write_bytes(entry_path, entry)
        report.written.append(ENTRY_FILE_NAME)
    for name in sorted(set(previous) - set(names)):
        path = folder / name
        if (
            not is_page_name(name)
            or name.lower() == LIST_FILE_NAME
            or path.is_symlink()
            or not path.is_file()
            or not _is_ours(path)  # the list names it, but tgdl did not write what is there
        ):
            continue
        try:
            path.unlink()
            report.removed.append(name)
        except OSError as exc:
            log.warning("Could not remove the stale page %s (%s)", path, exc)
    _write_list(folder, written)
    return report


def _generated(when: datetime | None) -> str:
    moment = (when or datetime.now(UTC)).astimezone(UTC)
    return f"Made on {moment:%Y-%m-%d %H:%M} UTC."


def export_html(
    result: IndexResult,
    channel_dir: Path,
    messages: Iterable[Message] | None = None,
    info: ChannelInfo | None = None,
    title: str | None = None,
    *,
    generated_at: datetime | None = None,
    should_stop: Callable[[], bool] | None = None,
) -> Path:
    """Write the browsable offline copy of the channel; returns the entry page
    (``<channel_dir>/CHANNEL.html``).

    `messages` should be the whole history (text-only posts are part of the copy); where each
    file is comes from the disk and the channel's manifest (the drive's file ids).
    """
    history: Sequence[Message] = list(messages or ())
    manifest = Manifest.load(meta_dir(channel_dir))
    if info is None:
        chat_id = next((m.chat_id for m in history), 0) or next((e.msg.chat_id for e in result.entries), 0)
        info = ChannelInfo(chat_id=chat_id, title=channel_dir.name)
    locations = locate_files(result, channel_dir, manifest)
    _check_no_download_in_the_way(locations.values())
    remote: Mapping[str, object] = manifest.remote
    folder = RemoteFolder(
        provider=str(remote.get("provider") or ""),
        folder=str(remote.get("folder") or ""),
        folder_id=str(remote.get("folder_id") or ""),
    )
    archive = stream_archive(
        info,
        history,
        result,
        locations,
        title=title or info.title or channel_dir.name,
        remote=folder,
        generated=_generated(generated_at),
    )
    report = write_archive(channel_dir, archive, should_stop=should_stop)
    path = channel_dir / ENTRY_FILE_NAME
    log.info(
        "Exported %s (%d pages written, %d unchanged, %d stale removed)",
        path,
        len(report.written),
        report.unchanged,
        len(report.removed),
    )
    return path


__all__ = [
    "LIST_FILE_NAME",
    "PAGES_DIR_NAME",
    "ArchiveError",
    "WriteReport",
    "export_html",
    "locate_files",
    "pages_dir",
    "write_archive",
]
