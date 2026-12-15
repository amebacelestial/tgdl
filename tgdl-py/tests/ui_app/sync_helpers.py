"""What the tests of `tgdl sync` share: three small channels, and ways to download them,
post to them and read what sync left behind."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from ui_fakes import FakeApi, FakeApp, chats, console_text, install_fake_pipeline, make_console, make_settings

from factories import doc, text, video
from tgdl import sync
from tgdl.app import App
from tgdl.indexer.filters import MediaFilter
from tgdl.models import Message
from tgdl.ui.flows import ChannelFlow, SyncReport, sync_round
from tgdl.ui.flows.sync import summary_table

CHATS = chats("Channel A", "Channel B", "Channel C")
A, B, C = CHATS
VIDEO = MediaFilter.from_choices(["video"])
DATE = 1_700_000_000  # of every message the factories make


def history(prefix: str) -> list[Message]:
    """The fake pipeline files a message under the first word of its caption."""
    return [
        text(f"{prefix} menu"),
        video(f"Intro {prefix} one", file_name=f"{prefix}-one.mp4", size=120),
        video(f"Intro {prefix} two", file_name=f"{prefix}-two.mp4", size=80),
        doc(f"{prefix}-slides.pdf", f"Slides {prefix}", size=50),
    ]


def make_app(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeApp:
    """Three channels with the same small history each, the fake pipeline installed."""
    install_fake_pipeline(monkeypatch)
    return FakeApp(make_settings(tmp_path), FakeApi(CHATS, {c.id: history(c.title[-1]) for c in CHATS}))


def out_dir(app: App, chat: Any = A) -> Path:
    return app.settings.export_dir / str(chat.id)


def meta(app: App, chat: Any = A) -> Path:
    return out_dir(app, chat) / ".tgdl"


def state(app: App, chat: Any = A) -> sync.SyncState:
    return sync.load_state(meta(app, chat))


def on_disk(app: App, chat: Any = A) -> list[str]:
    out = out_dir(app, chat)
    return sorted(p.name for p in out.rglob("*") if p.is_file() and ".tgdl" not in p.parts)


def snapshot(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def channel(app: App, chat: Any = A) -> sync.SyncChannel:
    found = sync.read_channel(out_dir(app, chat))
    assert found is not None
    return found


def channels(app: App) -> list[sync.SyncChannel]:
    return [c for c in sync.sync_channels(app.settings.export_dir) if c.candidate]


def post(app: FakeApp, *messages: Message, chat: Any = A) -> list[int]:
    """New messages appear in the channel."""
    app.fake_api.histories[chat.id].extend(messages)
    return [m.id for m in messages]


def newest(app: FakeApp, chat: Any = A) -> int:
    return max(m.id for m in app.fake_api.histories[chat.id])


def clip(name: str, size: int = 10, folder: str = "Intro") -> Message:
    return video(f"{folder} {name}", file_name=name, size=size)


async def download(app: App, chat: Any = A, **kw: Any) -> ChannelFlow:
    """`tgdl download CHAT --yes`."""
    kw.setdefault("media_filter", MediaFilter.all())
    flow = ChannelFlow(app, chat, auto=True, **kw)
    await flow.run()
    return flow


async def one(app: FakeApp, chat: Any = A, **kw: Any) -> SyncReport:
    """One sync round over one channel."""
    (report,) = await sync_round(app, [channel(app, chat)], **kw)
    return report


def squeezed(value: object) -> str:
    return "".join(str(value).split())


def output(app: App) -> str:
    """Everything printed so far (reading it does not clear it)."""
    return app.console.export_text(clear=False)


def says(app: App, sentence: str) -> bool:
    """Whether the output has `sentence`, however it was wrapped."""
    return squeezed(sentence) in squeezed(output(app))


def table_text(reports: Sequence[SyncReport], title: str = "Sync summary") -> str:
    console = make_console(200)
    console.print(summary_table(reports, title=title))
    return console_text(console)
