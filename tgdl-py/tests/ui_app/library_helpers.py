"""Libraries on the disk for the tests of `tgdl status` and `tgdl doctor`, written with tgdl's
own writers (history cache, manifest, sync state), so they look exactly like real ones."""

from __future__ import annotations

import io
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from rich.console import Console

from factories import doc, text, video
from tgdl import sync
from tgdl.models import ChannelInfo, Context, Entry, EntryStatus, Message
from tgdl.remote.base import RemoteFile
from tgdl.store.cache import MessageCache
from tgdl.store.layout import META_DIR_NAME
from tgdl.store.manifest import Manifest
from tgdl.sync import StandingFilter, SyncState

#: A title made of what breaks markup and terminals: rich tags, an escape sequence, a
#: right-to-left override and a newline.
HOSTILE = "[bold]Evil[/] \x1b[31mred‮ txt\n[link=x]"


def snapshot(folder: Path) -> dict[str, tuple[int, int, bytes] | str]:
    """Every file below `folder` with its size, modification time and bytes, and every folder
    (a reader that makes a folder changes the library as well)."""
    found: dict[str, tuple[int, int, bytes] | str] = {}
    for path in folder.rglob("*"):
        key = path.relative_to(folder).as_posix()
        if path.is_file():
            stat = path.stat()
            found[key] = (stat.st_size, stat.st_mtime_ns, path.read_bytes())
        else:
            found[key] = "folder"
    return found


def recording_console(width: int = 100) -> Console:
    return Console(file=io.StringIO(), width=width, force_terminal=False, color_system=None, record=True)


def file_path(folder: Path, msg: Message) -> Path:
    assert msg.media is not None
    return folder / "Files" / (msg.media.file_name or f"{msg.id}.{msg.media.ext}")


@dataclass
class Channel:
    chat_id: int
    title: str
    messages: list[Message]
    #: The files downloaded (or uploaded, with `drive`).
    downloaded: list[Message] = field(default_factory=list)
    #: Files recorded as partial (half of their bytes on the disk).
    partial: list[Message] = field(default_factory=list)
    usernames: tuple[str, ...] = ()
    #: The channel's folder on Google Drive: its files were uploaded there.
    drive: str | None = None
    state: SyncState | None = None
    strategy: str = "by_caption"
    #: Write the downloaded files to the disk (local channels).
    files: bool = True
    #: Write a manifest (False: a channel that was only looked at).
    manifest: bool = True

    @property
    def folder_name(self) -> str:
        return str(self.chat_id)


def write_channel(export: Path, channel: Channel) -> Path:
    folder = export / channel.folder_name
    meta = folder / META_DIR_NAME
    meta.mkdir(parents=True, exist_ok=True)
    info = ChannelInfo(chat_id=channel.chat_id, title=channel.title, usernames=channel.usernames)
    MessageCache(meta).save(info, channel.messages)
    if not channel.manifest:
        return folder
    manifest = Manifest(meta)
    manifest.strategy = channel.strategy
    for msg, status in [
        *((m, EntryStatus.DONE) for m in channel.downloaded),
        *((m, EntryStatus.PARTIAL) for m in channel.partial),
    ]:
        assert msg.media is not None
        path = file_path(folder, msg)
        entry = Entry(msg=msg, ctx=Context(), path=path, status=status)
        remote = None
        if channel.drive and status is EntryStatus.DONE:
            remote = RemoteFile(id=f"drive-{msg.id}", name=path.name, size=msg.media.size, md5="0" * 32)
        manifest.record(entry, folder, channel.strategy, remote=remote)
        if channel.files and not channel.drive:
            path.parent.mkdir(parents=True, exist_ok=True)
            size = msg.media.size if status is EntryStatus.DONE else msg.media.size // 2
            path.write_bytes(b"x" * size)
    if channel.drive:
        manifest.remote = {
            "provider": "gdrive",
            "folder_id": f"folder{channel.chat_id}",
            "folder": channel.drive,
        }
    manifest.save()
    if channel.state is not None:
        sync.save_state(meta, channel.state)
    return folder


def history(prefix: str, sizes: Sequence[int] = (100, 200, 300)) -> list[Message]:
    """A menu post, one video per size, and a PDF."""
    messages: list[Message] = [text(f"{prefix} menu")]
    for n, size in enumerate(sizes, 1):
        messages.append(video(f"{prefix} part {n}", file_name=f"{prefix.lower()}-{n}.mp4", size=size))
    messages.append(doc(f"{prefix.lower()}-notes.pdf", f"{prefix} notes", size=50))
    return messages


@dataclass
class SampleLibrary:
    root: Path
    alpha: Channel
    beta: Channel
    gamma: Channel
    delta: Channel

    @property
    def export(self) -> Path:
        return self.root / "export"

    def folder(self, channel: Channel) -> Path:
        return self.export / channel.folder_name


def sample_library(root: Path, *, hostile: bool = False) -> SampleLibrary:
    """Four channels and four folders that are not readable channels:

    - Alpha (@alpha): on this computer, 2 of its 3 videos downloaded, its third video failed
      (to retry) and partial, the PDF left out; kept up to date by sync, the mark after the
      second video;
    - Beta: on Google Drive (`tgdl/Beta`), 3 files uploaded, paused;
    - Gamma: on this computer, every video downloaded, never synced (no sync.json);
    - Delta: only looked at (a history, no manifest);
    - `-100999` (manifest that is not JSON), `-100777` (manifest of a newer tgdl),
      `-100888` (files, no .tgdl), `My stuff` (not a channel folder).
    """
    export = root / "export"
    a = history("Alpha")
    alpha = Channel(
        -1001,
        HOSTILE if hostile else "Alpha",
        a,
        downloaded=a[1:3],
        partial=[a[3]],
        usernames=("alpha",),
        state=SyncState(
            mark=a[2].id,
            mark_date=a[2].date,
            origin=sync.ORIGIN_DOWNLOAD,
            filter=StandingFilter(types=("video",)),
            retry=(a[3].id,),
        ),
    )
    b = history("Beta", (1000, 2000))
    beta = Channel(
        -1002,
        "Beta",
        b,
        downloaded=b[1:4],
        drive="tgdl/Beta [/] folder" if hostile else "tgdl/Beta",
        state=SyncState(mark=b[-1].id, paused=True, origin=sync.ORIGIN_DOWNLOAD),
    )
    g = history("Gamma", (10, 20))
    gamma = Channel(-1003, "Gamma", g, downloaded=g[1:3])
    d = history("Delta")
    delta = Channel(-1004, "Delta", d, manifest=False)
    for channel in (alpha, beta, gamma, delta):
        write_channel(export, channel)

    broken = export / "-100999" / META_DIR_NAME
    broken.mkdir(parents=True)
    (broken / "manifest.json").write_text("{not json", encoding="utf-8")
    newer = export / "-100777" / META_DIR_NAME
    newer.mkdir(parents=True)
    (newer / "manifest.json").write_text(json.dumps({"version": 99, "records": []}), encoding="utf-8")
    (export / "-100888").mkdir()
    (export / "-100888" / "video.mp4").write_bytes(b"x" * 10)
    (export / "My stuff").mkdir()
    (export / "My stuff" / "notes.txt").write_text("mine", encoding="utf-8")
    return SampleLibrary(root, alpha, beta, gamma, delta)


def write_config(root: Path, **values: Any) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / "config.json"
    path.write_text(json.dumps(values, indent=1), encoding="utf-8")
    return path


def touch(path: Path, data: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def many_channels(export: Path, count: int, messages: int = 40) -> None:
    """`count` small channels, each with a history, a manifest and a sync state."""
    for n in range(count):
        chat_id = -(10**12) - n
        msgs = [video(f"clip {n} {i}", file_name=f"c{n}-{i}.mp4", size=1000 + i) for i in range(messages)]
        write_channel(
            export,
            Channel(
                chat_id,
                f"Channel {n:03d}",
                msgs,
                downloaded=msgs[: messages // 2],
                files=False,
                state=SyncState(mark=msgs[-1].id),
            ),
        )


def env_without_credentials(monkeypatch: Any) -> None:
    for key in ("TGDL_API_ID", "TGDL_API_HASH", "TGDL_ROOT", "TGDL_TDJSON"):
        monkeypatch.delenv(key, raising=False)


__all__ = [
    "HOSTILE",
    "Channel",
    "SampleLibrary",
    "env_without_credentials",
    "file_path",
    "history",
    "many_channels",
    "recording_console",
    "sample_library",
    "snapshot",
    "touch",
    "write_channel",
    "write_config",
]
