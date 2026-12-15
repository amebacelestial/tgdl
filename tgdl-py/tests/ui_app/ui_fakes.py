"""Fakes for the ui-app tests: scripted prompts, TDLib client/API, download manager, pipeline."""

from __future__ import annotations

import asyncio
import dataclasses
import io
import re
import sys
import types
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import pytest
from rich.console import Console

from tgdl.app import App
from tgdl.config import Settings
from tgdl.downloader.manager import DownloadEvent, DownloadEventKind, DownloadJob, DownloadReport
from tgdl.models import (
    ChannelInfo,
    Chat,
    ChatKind,
    Context,
    Entry,
    EntryStatus,
    IndexResult,
    Layout,
    Message,
    StrategyResult,
    TocNode,
)
from tgdl.tdlib.normalize import InviteLink, LinkType, MessageLink


def make_console(width: int = 140) -> Console:
    return Console(file=io.StringIO(), width=width, force_terminal=False, color_system=None, record=True)


def console_text(console: Console) -> str:
    return console.export_text()


def make_settings(root: Path, **kw: Any) -> Settings:
    return Settings(
        api_id=12345,
        api_hash="0123456789abcdef0123456789abcdef",
        root=root,
        data_dir=root / "data",
        export_dir=root / "export",
        **kw,
    )


# ─── Scripted prompts ─────────────────────────────────────────


class ScriptedPrompts:
    """Replaces the functions of `tgdl.ui.prompts` with answers consumed in order.

    Each answer is `(kind, value)`; `value` may be a callable `(message, choices) -> answer`,
    or an exception (class or instance) to raise, e.g. `PromptBack` for the Esc key.

    The tree picker is scripted too, as kind ``"tree"``: its value is a `PickResult` or a
    callable `(entries, options) -> PickResult` (see `tree_pick`). Pages that only wait for
    a key (`prompts.pause`) need no answer; they are counted in `pauses`.
    """

    KINDS = (
        "select",
        "checkbox",
        "confirm",
        "text",
        "password",
        "choose_media_filter",
        "choose_chat",
        "choose_chats",
    )

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answers: Iterable[tuple[str, Any]] = ()) -> None:
        self.answers: list[tuple[str, Any]] = list(answers)
        self.calls: list[tuple[str, str, Any]] = []
        self.pauses = 0
        self.trees: list[dict[str, Any]] = []  # the options of every tree picker opened
        from tgdl.ui import prompts, treepick

        for kind in self.KINDS:
            monkeypatch.setattr(prompts, kind, self._make(kind))
        monkeypatch.setattr(prompts, "pause", self._pause)
        monkeypatch.setattr(treepick, "pick_files", self._tree)

    async def _pause(self, *args: Any, **kwargs: Any) -> None:
        self.pauses += 1

    async def _tree(self, entries: Sequence[Entry], out_dir: Path, **options: Any) -> Any:
        self.calls.append(("tree", str(options.get("title", "")), list(entries)))
        self.trees.append({"entries": list(entries), "out_dir": out_dir, **options})
        if not self.answers:
            raise AssertionError("unexpected tree picker")
        expected, value = self.answers.pop(0)
        assert expected == "tree", f"expected a {expected} prompt, got the tree picker"
        return value(list(entries), options) if callable(value) else value

    def add(self, *answers: tuple[str, Any]) -> None:
        self.answers.extend(answers)

    def _make(self, kind: str) -> Callable[..., Any]:
        async def fake(*args: Any, **kwargs: Any) -> Any:
            message = args[0] if args and isinstance(args[0], str) else kwargs.get("message", "")
            choices = args[1] if len(args) > 1 else kwargs.get("choices")
            if kind in ("choose_chat", "choose_chats"):
                choices = args[0] if args else kwargs.get("chats")
                message = args[1] if len(args) > 1 else ""
            self.calls.append((kind, str(message), choices))
            if not self.answers:
                raise AssertionError(f"unexpected prompt {kind}: {message!r}")
            expected, value = self.answers.pop(0)
            assert expected == kind, f"expected a {expected} prompt, got {kind}: {message!r}"
            if isinstance(value, BaseException) or (
                isinstance(value, type) and issubclass(value, BaseException)
            ):
                raise value
            return value(message, choices) if callable(value) else value

        return fake


def tree_pick(
    *names: str,
    confirmed: bool = True,
    ops: Sequence[dict[str, Any]] | None = None,
    keep: bool = False,
) -> Callable[[Sequence[Entry], dict[str, Any]], Any]:
    """Answer of the tree picker: choose the pending files called `names` ("*" = every one).

    `ops` is the arrangement the picker hands back (which marks it as changed); `keep` adds
    the files to what the flow remembered instead of replacing it.
    """
    from tgdl.ui.treepick import PickResult

    def pick(entries: Sequence[Entry], options: dict[str, Any]) -> Any:
        wanted = {
            e.msg.id
            for e in entries
            if e.status is not EntryStatus.DONE and ("*" in names or e.path.name in names)
        }
        if keep:
            wanted |= set(options.get("chosen") or ())
        chosen = [e for e in entries if e.msg.id in wanted]
        return PickResult(
            confirmed=confirmed,
            chosen=chosen,
            ops=list(ops if ops is not None else options.get("stored") or ()),
            arranged=ops is not None,
            chosen_ids=wanted,
        )

    return pick


def choice_value(label_part: str) -> Callable[[str, Any], Any]:
    """Answer a select prompt with the value of the first choice whose title contains `label_part`."""

    def pick(message: str, choices: Sequence[Any]) -> Any:
        for c in choices:
            title = getattr(c, "title", None)
            if isinstance(title, str) and label_part in title:
                return c.value
        raise AssertionError(f"no choice containing {label_part!r} in {message!r}")

    return pick


# ─── TDLib fakes ──────────────────────────────────────────────


class FakeClient:
    def __init__(self) -> None:
        self.starts = 0
        self.closed = False

    async def start(self, auth: Any) -> None:
        self.starts += 1

    async def invoke(self, request: dict[str, Any], timeout: float | None = 60) -> dict[str, Any]:
        if request.get("@type") == "getMe":
            return {
                "@type": "user",
                "id": 1,
                "first_name": "Test",
                "last_name": "User",
                "usernames": {"active_usernames": ["tester"]},
            }
        raise AssertionError(f"unexpected request {request}")

    async def close(self) -> None:
        self.closed = True


def fake_link(link: str) -> tuple[str, dict[str, str]]:
    """What TDLib's link parser says about a link, for the forms the tests use: its kind (in
    the words of `tgdl.tdlib.normalize.link_kind`) and the fields read from it.

    It is deliberately stricter than TDLib: only `https://t.me/...` and `tg://...` are links,
    so a test fails when tgdl hands over a link it did not clean up."""
    from tgdl.tdlib.client import TdError

    try:
        parts = urlsplit(link)
    except ValueError:  # brackets where a host is: TDLib knows no such link either
        raise TdError(404, "Not Found") from None
    query: dict[str, str] = {}
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        query.setdefault(key, value)  # TDLib's `get_arg`: the first one, as written
    if parts.scheme == "tg":
        action = parts.netloc
        if action == "join" and query.get("invite"):
            return "chat invite", {"invite": query["invite"]}
        if action == "privatepost" and "post" in query:
            return "message", query
        if action == "resolve" and "post" in query:
            return "message", {**query, "username": query["domain"]}
        if action == "resolve" and "start" in query:
            return "bot start", {}
        if action == "resolve" and "domain" in query:
            return "public chat", {"username": query["domain"]}
        return {"addstickers": "sticker set", "proxy": "proxy"}.get(action, "unknown deep link"), {}
    words = [word for word in parts.path.split("/") if word]
    if parts.scheme != "https" or parts.netloc != "t.me" or not words:
        raise TdError(404, "Not Found")
    first, rest = words[0], words[1:]
    if first.startswith("+") and not first[1:].isdigit():
        return "chat invite", {"invite": first[1:]}
    if first == "joinchat" and len(rest) == 1:
        return "chat invite", {"invite": rest[0]}
    if first in ("addstickers", "proxy"):
        return {"addstickers": "sticker set", "proxy": "proxy"}[first], {}
    # As TDLib reads the path (`parse_t_me_link_query`): a number is the ASCII digits it starts
    # with (`to_integer`), a post is a number above 0, the next number is the post of a topic,
    # and a username followed by anything it cannot read is the public chat itself.
    if first == "c":
        if len(rest) >= 2 and td_integer(rest[0]) > 0 and td_integer(rest[1]) > 0:
            post = rest[2] if len(rest) >= 3 and td_integer(rest[2]) > 0 else rest[1]
            return "message", {**query, "channel": str(td_integer(rest[0])), "post": str(td_integer(post))}
        raise TdError(404, "Not Found")
    if not re.fullmatch(r"[A-Za-z](?:_?[A-Za-z0-9])*", first) or len(first) > 32 or first == "i":
        raise TdError(404, "Not Found")
    if rest and td_integer(rest[0]) > 0:
        post = rest[1] if len(rest) >= 2 and td_integer(rest[1]) > 0 else rest[0]
        return "message", {**query, "username": first, "post": str(td_integer(post))}
    if len(rest) == 2 and rest[0] == "s" and rest[1].isdigit():
        return "story", {}
    if len(rest) == 1 and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", rest[0]):
        return "web app", {}
    return ("bot start", {}) if "start" in query else ("public chat", {"username": first})


def td_integer(word: str) -> int:
    """TDLib's `to_integer`: the ASCII digits `word` starts with (after a "-"); 0 without any."""
    match = re.match(r"(-?)([0-9]*)", word)
    assert match is not None
    value = int(match[2] or 0)
    return -value if match[1] else value


class FakeApi:
    def __init__(
        self,
        chats: Sequence[Chat],
        histories: dict[int, list[Message]] | None = None,
        tag_results: dict[str, tuple[int, ...]] | None = None,
        *,
        public: Sequence[Chat] = (),
    ) -> None:
        self.chats = list(chats)
        self.histories = histories or {}
        self.tag_results = tag_results or {}
        self.fetch_calls: list[tuple[int, int | None]] = []
        self.tag_calls: list[list[str]] = []
        self.list_calls = 0
        #: Public chats that are not in the chat list: found by username, read without joining.
        self.public = list(public)
        #: Invite links by their hash: what `check_invite_link` answers (unknown = expired).
        self.invites: dict[str, InviteLink] = {}
        #: Every request about a username or a link, in order: (method, argument).
        self.link_calls: list[tuple[str, str]] = []
        #: The discussion group of a channel, by channel id: where the comments of its posts are.
        self.discussions: dict[int, Chat] = {}
        #: What `channel_info` says of a chat beyond its title and usernames (forum topics,
        #: pinned messages), by chat id.
        self.infos: dict[int, ChannelInfo] = {}

    # ── usernames and links: mirrors `TdApi`; there is nothing here that joins a chat ──

    def _known(self) -> list[Chat]:
        return [*self.chats, *self.public]

    async def search_public_chat(self, username: str) -> Chat:
        from tgdl.tdlib.client import TdError

        self.link_calls.append(("search_public_chat", username))
        for chat in self._known():
            if username.lower() in chat.usernames:
                return chat
        raise TdError(400, "USERNAME_NOT_OCCUPIED")

    async def link_type(self, link: str) -> LinkType:
        self.link_calls.append(("link_type", link))
        kind, fields = fake_link(link)
        value = {"message": link, "public chat": fields.get("username"), "chat invite": link}.get(kind)
        return LinkType(kind, value or "")

    async def message_link_info(self, url: str) -> MessageLink:
        self.link_calls.append(("message_link_info", url))
        _, fields = fake_link(url)
        if "channel" in fields:  # a private link: any chat TDLib knows, joined or not
            chat_id = -(10**12) - int(fields["channel"])
            chat = next((c for c in self._known() if c.id == chat_id), None)
        else:
            name = fields["username"].lower()
            chat = next((c for c in self._known() if name in c.usernames), None)
        if chat is None:
            return MessageLink(chat_id=0)
        if "comment" in fields and chat.id in self.discussions:  # the comment, in the other chat
            chat, fields = self.discussions[chat.id], {**fields, "post": fields["comment"]}
        wanted = int(fields["post"]) << 20
        message = next((m for m in self.histories.get(chat.id, []) if m.id == wanted), None)
        for_album = message is not None and message.album_id != 0 and "single" not in fields
        return MessageLink(chat.id, message, for_album)

    async def check_invite_link(self, invite_link: str) -> InviteLink:
        from tgdl.tdlib.client import TdError

        self.link_calls.append(("check_invite_link", invite_link))
        _, fields = fake_link(invite_link)
        if fields["invite"] not in self.invites:
            raise TdError(400, "INVITE_HASH_EXPIRED")
        return self.invites[fields["invite"]]

    async def supports_remote_read(self) -> bool:
        return False  # the stock library: downloads go through `_new_manager`

    async def list_chats(self) -> list[Chat]:
        self.list_calls += 1
        return list(self.chats)

    async def get_chat(self, chat_id: int) -> Chat:
        for chat in self._known():
            if chat.id == chat_id:
                return chat
        from tgdl.tdlib.client import TdError

        raise TdError(400, "CHAT_NOT_FOUND")

    async def channel_info(self, chat_id: int) -> ChannelInfo:
        chat = next((c for c in self._known() if c.id == chat_id), None)
        if chat is None:
            return ChannelInfo(chat_id=chat_id)
        if chat_id in self.infos:
            return dataclasses.replace(self.infos[chat_id], chat_id=chat_id, title=chat.title)
        return ChannelInfo(chat_id=chat_id, title=chat.title, usernames=chat.usernames)

    async def fetch_history(
        self, chat_id: int, *, newer_than: int | None = None, on_progress: Callable[[int], None] | None = None
    ) -> list[Message]:
        self.fetch_calls.append((chat_id, newer_than))
        msgs = [m for m in self.histories.get(chat_id, []) if newer_than is None or m.id > newer_than]
        if on_progress:
            on_progress(len(msgs))
        return msgs

    async def get_message(self, chat_id: int, message_id: int) -> Message | None:
        """The message as the channel has it now; None once it is deleted from the history."""
        return next((m for m in self.histories.get(chat_id, []) if m.id == message_id), None)

    async def build_tag_index(
        self,
        chat_id: int,
        tags: Iterable[str],
        *,
        concurrency: int = 3,
        on_progress: Callable[[int, int], None] | None = None,
    ) -> dict[str, tuple[int, ...]]:
        tags = list(tags)
        self.tag_calls.append(tags)
        if on_progress:
            on_progress(len(tags), len(tags))
        return {t: self.tag_results.get(t, ()) for t in tags}


class FakeManager:
    """Writes `expected_size` bytes to each destination; `fail` keys fail; `block` waits for cancel()."""

    def __init__(self, fail: Iterable[int] = (), block: bool = False) -> None:
        self.fail = set(fail)
        self.block = block
        self.cancelled = False
        self.runs: list[list[int]] = []
        self._gate = asyncio.Event()

    async def run(
        self, jobs: Sequence[DownloadJob], on_event: Callable[[DownloadEvent], None] | None = None
    ) -> DownloadReport:
        emit = on_event or (lambda e: None)
        self.runs.append([j.key for j in jobs])
        report = DownloadReport()
        for i, job in enumerate(jobs):
            if self.cancelled:
                break
            emit(DownloadEvent(DownloadEventKind.STARTED, job.key, total=job.expected_size))
            if self.block and i == 1:
                await self._gate.wait()  # released by cancel()
                emit(DownloadEvent(DownloadEventKind.FAILED, job.key, error="cancelled"))
                break
            emit(
                DownloadEvent(
                    DownloadEventKind.PROGRESS,
                    job.key,
                    downloaded=job.expected_size // 2,
                    total=job.expected_size,
                )
            )
            if job.key in self.fail:
                report.failed[job.key] = "boom"
                emit(DownloadEvent(DownloadEventKind.FAILED, job.key, error="boom"))
                continue
            job.dest.parent.mkdir(parents=True, exist_ok=True)
            job.dest.write_bytes(b"x" * job.expected_size)
            report.done.append(job.key)
            report.bytes += job.expected_size
            emit(
                DownloadEvent(
                    DownloadEventKind.DONE, job.key, downloaded=job.expected_size, total=job.expected_size
                )
            )
            await asyncio.sleep(0)
        return report

    def cancel(self) -> None:
        self.cancelled = True
        self._gate.set()


class FakeApp(App):
    """A real App whose TDLib client, API and download manager are fakes."""

    def __init__(
        self,
        settings: Settings,
        api: FakeApi,
        manager: FakeManager | None = None,
        console: Console | None = None,
    ) -> None:
        super().__init__(settings, console=console or make_console())
        self.fake_api = api
        self.fake_manager = manager or FakeManager()
        self.clients: list[FakeClient] = []
        self.interactive = True

    def _new_client(self, settings: Settings) -> Any:
        client = FakeClient()
        self.clients.append(client)
        return client

    def _new_api(self, client: Any) -> Any:
        return self.fake_api

    def _new_manager(self, api: Any) -> Any:
        return self.fake_manager


# ─── Fake indexing pipeline ───────────────────────────────────


def _toc_for(contexts: dict[int, Context]) -> TocNode:
    root = TocNode(title="")
    sections: dict[str, TocNode] = {}
    for msg_id, ctx in contexts.items():
        if not ctx.folders:
            continue
        name = ctx.folders[0]
        if name not in sections:
            sections[name] = TocNode(title=name, msg_id=msg_id)
            root.children.append(sections[name])
        sections[name].media_ids.append(msg_id)
    return root


def fake_strategy(
    strategy_id: str,
    messages: Sequence[Message],
    folder_of: Callable[[Message], str],
    score: float,
    *,
    toc: bool = False,
    layout: Layout = Layout.STRUCTURED,
) -> StrategyResult:
    contexts = {m.id: Context(folders=(folder_of(m),) if folder_of(m) else ()) for m in messages if m.media}
    sections = len({c.folders for c in contexts.values() if c.folders})
    return StrategyResult(
        strategy=strategy_id,
        label=strategy_id.replace("_", " ").title(),
        layout=layout,
        contexts=contexts,
        score=score,
        stats={"sections": sections, "coverage": 1.0, "edges_reply": 3},
        notes=[f"fake {strategy_id}"],
        toc=_toc_for(contexts) if toc else None,
    )


def install_fake_pipeline(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """Replace `tgdl.indexer.pipeline` with a small deterministic implementation."""
    from tgdl.store.layout import disk_status

    module = types.ModuleType("tgdl.indexer.pipeline")
    module.analyze_calls = []  # type: ignore[attr-defined]

    def analyze(
        messages: Sequence[Message], info: ChannelInfo, *, enrich_messages: bool = True
    ) -> list[StrategyResult]:
        module.analyze_calls.append((info.chat_id, len(messages), dict(info.tag_index)))  # type: ignore[attr-defined]
        by_caption = fake_strategy(
            "by_caption", messages, lambda m: (m.text.split() or ["misc"])[0], 0.8, toc=True
        )
        flat = fake_strategy("flat", messages, lambda m: "All files", 0.3)
        return [by_caption, flat]

    def build_entries(
        messages: Sequence[Message], result: StrategyResult, out_dir: Path, media_filter: Any
    ) -> IndexResult:
        entries: list[Entry] = []
        for m in messages:
            if m.media is None or m.id not in result.contexts:
                continue
            if media_filter is not None and not media_filter.accepts(m):
                continue
            ctx = result.contexts[m.id]
            name = m.media.file_name or f"{m.id}.{m.media.ext}"
            path = out_dir.joinpath(*ctx.folders, name) if ctx.folders else out_dir / "_extras" / name
            entry = Entry(msg=m, ctx=ctx, path=path)
            entry.status = disk_status(path, entry.size)
            entries.append(entry)
        return IndexResult(entries=entries, strategy=result, candidates=[])

    def resolve_status(entry: Entry) -> EntryStatus:
        return disk_status(entry.path, entry.size)

    module.analyze = analyze  # type: ignore[attr-defined]
    module.build_entries = build_entries  # type: ignore[attr-defined]
    module.resolve_status = resolve_status  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tgdl.indexer.pipeline", module)
    return module


def install_fake_tags(monkeypatch: pytest.MonkeyPatch) -> None:
    module = types.ModuleType("tgdl.indexer.tags")

    def collect_hashtags(messages: Iterable[Message]) -> list[str]:
        found: dict[str, None] = {}
        for m in messages:
            for tag in re.findall(r"#(\w+)", m.text):
                found.setdefault(tag.lower(), None)
        return list(found)

    module.collect_hashtags = collect_hashtags  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tgdl.indexer.tags", module)


def chats(*titles: str, start: int = -1001) -> list[Chat]:
    return [Chat(id=start - i, title=t, kind=ChatKind.CHANNEL) for i, t in enumerate(titles)]
