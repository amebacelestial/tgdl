"""Readers that change nothing and read no more than they need: the beginning of a history
cache (`MessageCache.head`), a manifest as stored (`Manifest.read`) and the settings without
the credentials (`load_settings(read_credentials=False)`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from factories import doc, info, text, video
from tgdl.app import App
from tgdl.config import ConfigError, load_settings
from tgdl.models import ChannelInfo, Context, Entry, dump_channel
from tgdl.safetext import has_lone_surrogate, may_hold_lone_surrogate
from tgdl.store import cache as cache_module
from tgdl.store import manifest as manifest_module
from tgdl.store.cache import MessageCache
from tgdl.store.manifest import MANIFEST_VERSION, Manifest


def saved(meta: Path, channel: ChannelInfo | None = None, count: int = 50) -> MessageCache:
    cache = MessageCache(meta)
    messages = [video(f"Recipe {i} – introdução 🎬", file_name=f"l{i}.mp4", size=i + 1) for i in range(count)]
    cache.save(
        channel or info(title="Canal Ação 🎵", usernames=("canal",)), [text("menu"), *messages, doc("x.pdf")]
    )
    return cache


def test_head_returns_what_comes_before_the_messages(tmp_path: Path) -> None:
    cache = saved(tmp_path)
    head = cache.head()
    assert head.format == "tgdl-channel-dump/1"
    assert (
        head.saved_at.endswith("Z") and head.saved_at == json.loads(cache.path.read_text("utf-8"))["saved_at"]
    )
    assert head.info is not None and head.info.title == "Canal Ação 🎵" and head.info.usernames == ("canal",)
    assert cache.peek_info() == head.info


def test_head_never_reads_the_messages(tmp_path: Path) -> None:
    cache = saved(tmp_path, count=2000)
    data = cache.path.read_bytes()
    cache.path.write_bytes(data[: len(data) // 2])  # the messages are cut off in the middle
    assert cache.load() == (None, [])  # the whole file is not JSON any more
    head = cache.head()
    assert head.info is not None and head.info.title == "Canal Ação 🎵"


def test_head_reads_on_when_the_info_is_long(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cache_module, "HEAD_CHUNK", 7)  # every member, and characters, cut in two
    tags = {f"tag{i}é": tuple(range(i, i + 3)) for i in range(300)}
    cache = saved(tmp_path, info(title="Ação – 📚 [x]", tag_index=tags))
    head = cache.head()
    assert head.info is not None and head.info.title == "Ação – 📚 [x]" and len(head.info.tag_index) == 300


def test_head_of_other_layouts(tmp_path: Path) -> None:
    # A dump written by `tgdl dump`: indented, no saved_at.
    dump = tmp_path / "dump" / "messages.json"
    dump_channel(dump, info(title="Dumped"), [text("a"), video("b", size=3)])
    head = MessageCache(dump.parent).head()
    assert head.info is not None and head.info.title == "Dumped" and head.saved_at == ""
    # Messages before the info: the whole file is read, the answer is the same.
    other = tmp_path / "other" / "messages.json"
    other.parent.mkdir()
    other.write_text(json.dumps({"messages": [], "info": {"chat_id": 1, "title": "Late"}}), "utf-8")
    late = MessageCache(other.parent).head()
    assert late.info is not None and late.info.title == "Late" and late.format == "tgdl-channel-dump/1"
    # No info at all.
    bare = tmp_path / "bare" / "messages.json"
    bare.parent.mkdir()
    bare.write_text('{"format": "tgdl-channel-dump/1", "messages": []}', "utf-8")
    assert MessageCache(bare.parent).head().info is None


@pytest.mark.parametrize("info_last", [True, False])
def test_head_reads_no_more_than_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, info_last: bool
) -> None:
    """A history whose messages come first (or that has no info) was parsed whole for its
    title: 100 MB took 5 s and 400 MB of memory per channel of `tgdl status`, and a history
    of a few GB could not be read at all. Past `HEAD_LIMIT` the head is not known."""
    monkeypatch.setattr(cache_module, "HEAD_CHUNK", 1024)
    monkeypatch.setattr(cache_module, "HEAD_LIMIT", 16 * 1024)
    messages = [{"id": i, "chat_id": 1, "date": 1, "text": "x" * 100} for i in range(1000)]
    payload: dict[str, Any] = {"format": "tgdl-channel-dump/1", "messages": messages}
    if info_last:
        payload["info"] = {"chat_id": 1, "title": "Late"}
    (tmp_path / "messages.json").write_text(json.dumps(payload), "utf-8")
    read: list[int] = []
    real_open = open

    def counting_open(path: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        handle = real_open(path, mode, *args, **kwargs)
        real_read = handle.read

        def read_some(size: int = -1) -> Any:
            data = real_read(size)
            read.append(len(data))
            return data

        handle.read = read_some
        return handle

    monkeypatch.setattr("builtins.open", counting_open)
    head = MessageCache(tmp_path).head()
    assert head.info is None and head.format == "tgdl-channel-dump/1" and head.saved_at == ""
    assert sum(read) <= 16 * 1024 < (tmp_path / "messages.json").stat().st_size


@pytest.mark.parametrize(
    "content",
    [
        "",
        "[]",
        "{",
        '{"format": "something-else/1", "messages": []}',
        '{"info": 3 4}',
        '{"info": {"chat_id": "x"}}',
    ],
)
def test_head_of_what_is_not_a_cache(tmp_path: Path, content: str) -> None:
    (tmp_path / "messages.json").write_text(content, "utf-8")
    cache = MessageCache(tmp_path)
    with pytest.raises(ValueError):
        cache.head()
    assert cache.peek_info() is None


def test_head_of_a_missing_cache(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        MessageCache(tmp_path).head()
    assert MessageCache(tmp_path).peek_info() is None


def test_manifest_read_changes_nothing(tmp_path: Path) -> None:
    assert len(Manifest.read(tmp_path)) == 0  # no file: empty
    path = tmp_path / "manifest.json"
    path.write_text("{broken", "utf-8")
    with pytest.raises(ValueError):
        Manifest.read(tmp_path)
    path.write_text('{"records": 5}', "utf-8")
    with pytest.raises(ValueError):
        Manifest.read(tmp_path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["manifest.json"]  # nothing set aside
    Manifest.load(tmp_path)  # load still sets a broken file aside
    assert any(p.name.startswith("manifest.corrupt-") for p in tmp_path.iterdir())


def test_manifest_version(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps({"version": 7, "strategy": "s", "records": [{"msg_id": 1, "path": "a"}]}), "utf-8"
    )
    newer = Manifest.read(tmp_path)
    assert newer.version == 7 and len(newer) == 1 and not caplog.records
    assert Manifest.load(tmp_path).version == 7 and "reading it anyway" in caplog.text
    path.write_text(json.dumps({"version": "two", "records": []}), "utf-8")
    assert Manifest.read(tmp_path).version == -1
    assert Manifest(tmp_path).version == MANIFEST_VERSION


# ─── Half a surrogate pair: looked for only where an escape can make one ─────

#: A JSON string as it is stored, and whether parsing it can give half a surrogate pair. Text
#: read as strict UTF-8 holds no surrogate (the codec refuses them): only an escape makes one.
ESCAPES = [
    (r'"clip \ud800"', True),  # half a pair, high, lowercase hexadecimal
    (r'"clip \uDBFF"', True),  # high, uppercase
    (r'"clip \udc00"', True),  # low
    (r'"clip \uDE00 x"', True),  # low, uppercase
    (r'"clip \ud83d\ude00"', True),  # a whole pair, which is text: the check runs and keeps it
    (r'"clip \uD83D\uDE00"', True),  # the same, uppercase
    (r'"clip \\ud800"', False),  # an escaped backslash, then the letters ud800: no escape at all
    (r'"clip \\\\ud800"', False),  # two escaped backslashes, then the letters
    (r'"clip \\\ud800"', True),  # an escaped backslash, then an escape
    (r'"clip \u00e9\u001b\u2028"', False),  # escapes of other characters
    ('"clip é 🎬 ‮ \\n \\" \\\\"', False),  # text as tgdl writes it (`ensure_ascii=False`)
]


@pytest.mark.parametrize(("stored", "may"), ESCAPES)
def test_only_an_escape_can_give_half_a_surrogate_pair(stored: str, may: bool) -> None:
    assert may_hold_lone_surrogate(stored) is may
    assert may or not has_lone_surrogate(json.loads(stored))  # never wrong when it says no


@pytest.mark.parametrize(("stored", "may"), ESCAPES)
def test_a_manifest_reads_as_it_did_whatever_its_escapes(tmp_path: Path, stored: str, may: bool) -> None:
    """Records are looked at for half a surrogate pair only when the file has such an escape:
    what is kept, and what is left out, is what looking at every record gave."""
    records = f'[{{"msg_id": 1, "path": {stored}, "size": 5}}, {{"msg_id": 2, "path": "b.mp4"}}]'
    text = f'{{"version": 1, "strategy": "s", "note": {stored}, "records": {records}}}'
    (tmp_path / "manifest.json").write_text(text, "utf-8")
    path = json.loads(stored)
    damaged = has_lone_surrogate(path)
    manifest = Manifest.read(tmp_path)
    assert [r.msg_id for r in manifest.records] == ([2] if damaged else [1, 2])
    assert damaged or manifest.records[0].path == path
    manifest.save()  # what is kept can be written again
    assert ("note" in json.loads((tmp_path / "manifest.json").read_text("utf-8"))) is not damaged


@pytest.mark.parametrize(("stored", "may"), ESCAPES)
def test_a_history_reads_as_it_did_whatever_its_escapes(tmp_path: Path, stored: str, may: bool) -> None:
    cache = saved(tmp_path, count=3)
    data = cache.path.read_text("utf-8")
    cache.path.write_text(data.replace('"Recipe 1 – introdução 🎬"', stored), "utf-8")
    assert data != cache.path.read_text("utf-8")
    channel, messages = cache.load()
    if has_lone_surrogate(json.loads(stored)):
        assert (channel, messages) == (None, [])  # damaged: fetched again
    else:
        assert json.loads(stored) in [m.text for m in messages]


def test_records_are_looked_at_only_when_an_escape_can_make_half_a_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Looking at every record took 60 % of the overview of a 300-channel library; tgdl writes
    its files with `ensure_ascii=False`, so their text holds no such escape."""
    looked: list[Any] = []

    def counted(value: Any) -> bool:
        looked.append(value)
        return has_lone_surrogate(value)

    for module in (manifest_module, cache_module):
        monkeypatch.setattr(module, "has_lone_surrogate", counted)
    cache = saved(tmp_path, count=100)  # accents and emoji; the paths below hold an escaped control
    manifest = Manifest(tmp_path)
    for message in cache.load()[1]:
        if message.media is not None:
            manifest.record(Entry(msg=message, ctx=Context(), path=tmp_path / f"é \x1b {message.id}.mp4"))
    manifest.save()
    assert "\\u001b" in (tmp_path / "manifest.json").read_text("utf-8")
    assert len(Manifest.read(tmp_path)) == 101
    records = [value for value in looked if isinstance(value, dict)]
    assert records == []  # nor the whole history above (the strategy, one name, is looked at)
    text = (tmp_path / "manifest.json").read_text("utf-8")
    (tmp_path / "manifest.json").write_text(text.replace("é", "\\ud83d\\ude00"), "utf-8")
    assert len(Manifest.read(tmp_path)) == 101  # a whole pair: looked at, and kept
    assert len([value for value in looked if isinstance(value, dict)]) == 101


def test_settings_without_the_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("TGDL_API_ID", "TGDL_API_HASH"):
        monkeypatch.delenv(key, raising=False)
    (tmp_path / "config.json").write_text(json.dumps({"api_id": "nope", "concurrency": 7}), "utf-8")
    with pytest.raises(ConfigError):
        load_settings(tmp_path, require_credentials=False)
    settings = load_settings(tmp_path, read_credentials=False)  # also with require_credentials (default)
    assert (settings.api_id, settings.api_hash, settings.concurrency) == (0, "", 7)


def test_local_channels_read_only_the_beginning_of_each_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgdl.config import Settings

    meta = tmp_path / "export" / "-100123" / ".tgdl"
    saved(meta, info(chat_id=-100123, title="Named", usernames=("named",)))
    broken = tmp_path / "export" / "-100456" / ".tgdl"
    broken.mkdir(parents=True)
    (broken / "messages.json").write_text("{nope", "utf-8")

    def whole(self: MessageCache) -> Any:
        raise AssertionError("a channel is named without reading its messages")

    monkeypatch.setattr(MessageCache, "load", whole)
    settings = Settings(1, "h", root=tmp_path, data_dir=tmp_path / "data", export_dir=tmp_path / "export")
    found = {c.id: (c.title, c.usernames) for c in App(settings).local_channels()}
    assert found == {-100123: ("Named", ("named",)), -100456: ("-100456", ())}
