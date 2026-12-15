from __future__ import annotations

import dataclasses
import json
import logging
from pathlib import Path

import pytest

from factories import doc, info, text, video
from tgdl.models import ChannelInfo, TextEntity, load_channel
from tgdl.store.cache import MessageCache
from tgdl.store.layout import META_DIR_NAME, channel_dir, meta_dir

from .builders import load_fixture


def test_layout_dirs(tmp_path: Path) -> None:
    from tgdl.config import Settings

    s = Settings(
        api_id=1, api_hash="h", root=tmp_path, data_dir=tmp_path / "data", export_dir=tmp_path / "export"
    )
    cdir = channel_dir(s, -100123)
    assert cdir == tmp_path / "export" / "-100123" and cdir.is_dir()
    mdir = meta_dir(cdir)
    assert mdir == cdir / META_DIR_NAME and mdir.is_dir()
    assert meta_dir(cdir) == mdir  # idempotent


def test_round_trip(tmp_path: Path) -> None:
    msgs = [
        text("Índice #F001", entities=[TextEntity(7, 5, "hashtag")], is_pinned=True),
        video("Faixa 1 – acústicos", file_name="faixa1.mp4", album_id=77, reply_to_id=5),
        doc("slides.pdf", "Material", forward_origin="Outro Canal"),
    ]
    ch = info(title="Canal Ação", topics={3: "Tópico"}, pinned_ids=frozenset({msgs[0].id}))
    cache = MessageCache(tmp_path)
    assert not cache.exists
    cache.save(ch, list(reversed(msgs)))
    assert cache.exists and cache.max_id == msgs[-1].id
    assert not list(tmp_path.glob("*.tmp"))

    loaded_info, loaded = MessageCache(tmp_path).load()
    assert loaded_info == ch
    assert loaded == msgs  # oldest first, all fields preserved
    assert MessageCache(tmp_path).max_id == msgs[-1].id  # lazy load

    # Same format as `tgdl dump`: readable by models.load_channel.
    dump_info, dump_msgs = load_channel(cache.path)
    assert dump_info == ch and dump_msgs == msgs


def test_fixture_dump_round_trip(tmp_path: Path) -> None:
    ch, msgs = load_fixture()
    cache = MessageCache(tmp_path)
    cache.save(ch, msgs)
    assert cache.load() == (ch, msgs)
    payload = json.loads(cache.path.read_text(encoding="utf-8"))
    assert payload["format"] == "tgdl-channel-dump/1"
    assert "Música" in cache.path.read_text(encoding="utf-8")  # stored as UTF-8, not \\u escapes


def test_merge_newer_wins_oldest_first() -> None:
    a, b, c = text("a", id=10), text("b", id=20), text("c", id=30)
    c2 = dataclasses.replace(c, text="c edited", edit_date=5)
    d = text("d", id=25)
    merged = MessageCache.merge([c, a, b], [d, c2])
    assert [m.id for m in merged] == [10, 20, 25, 30]
    assert merged[-1] is c2
    assert MessageCache.merge([], []) == []


def test_incremental_update(tmp_path: Path) -> None:
    ch = ChannelInfo(chat_id=1, title="x")
    cache = MessageCache(tmp_path)
    cache.save(ch, [text("1", id=1), text("2", id=2)])
    _, old = cache.load()
    newer = [text("3", id=3)]
    cache.save(ch, MessageCache.merge(old, newer))
    assert cache.max_id == 3
    assert [m.id for m in MessageCache(tmp_path).load()[1]] == [1, 2, 3]


@pytest.mark.parametrize(
    "content",
    [
        '{"format": "tgdl-channel-dump/1", "messages": [',
        "[]",
        '{"format": "other/1"}',
        '{"messages": [{"no_id": 1}]}',
        '{"messages": [{"id": 1, "media": {"kind": "bogus"}}]}',
    ],
)
def test_corrupt_cache_is_empty(tmp_path: Path, content: str, caplog: pytest.LogCaptureFixture) -> None:
    cache = MessageCache(tmp_path)
    cache.path.write_text(content, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="tgdl.store.cache"):
        assert cache.load() == (None, [])
    assert cache.max_id == 0
    assert any("unreadable message cache" in r.getMessage() for r in caplog.records)


def test_missing_cache_and_clear(tmp_path: Path) -> None:
    cache = MessageCache(tmp_path / "nope")
    assert cache.load() == (None, []) and cache.max_id == 0
    cache.save(ChannelInfo(chat_id=1), [text("x", id=9)])
    cache.clear()
    assert not cache.exists and cache.max_id == 0


GOOD = {
    "id": 2097152,
    "chat_id": -1001,
    "date": 1700000000,
    "text": "Intro episode",
    "content_type": "messageVideo",
    "media": {
        "kind": "video",
        "file_id": 3,
        "unique_id": "U3",
        "size": 120,
        "ext": "mp4",
        "mime_type": "video/mp4",
        "file_name": "intro.mp4",
        "duration": 61,
    },
    "entities": [{"offset": 0, "length": 5, "type": "bold"}],
    "buttons": [{"text": "Next", "url": "https://t.me/c/1/2"}],
}
INFO = {"chat_id": -1001, "title": "Channel A", "topics": {"7": "Topic"}}


def dump_with(target: str, path: tuple[object, ...], value: object) -> str:
    """A cache whose one field (`path` inside the message or the info) holds `value`."""
    import copy

    message, channel = copy.deepcopy(GOOD), copy.deepcopy(INFO)
    node: object = message if target == "message" else channel
    for key in path[:-1]:
        node = node[key]  # type: ignore[index]
    node[path[-1]] = value  # type: ignore[index]
    return json.dumps({"format": "tgdl-channel-dump/1", "info": channel, "messages": [message]})


def test_a_well_formed_cache_is_read(tmp_path: Path) -> None:
    cache = MessageCache(tmp_path)
    cache.path.write_text(dump_with("message", ("text",), "other"), encoding="utf-8")
    channel, messages = cache.load()
    assert channel is not None and channel.title == "Channel A" and channel.topics == {7: "Topic"}
    assert [m.text for m in messages] == ["other"] and cache.max_id == 2097152


@pytest.mark.parametrize(
    ("target", "path", "value"),
    [
        ("message", ("text",), 12345),
        ("message", ("text",), ["a"]),
        ("message", ("content_type",), 5),
        ("message", ("id",), 10**40),
        ("message", ("id",), 1e400),
        ("message", ("date",), 10**20),
        ("message", ("date",), -(10**12)),
        ("message", ("reply_to_id",), [9]),
        ("message", ("topic_id",), [1]),
        ("message", ("topic_id",), "1"),
        ("message", ("forward_origin",), 99),
        ("message", ("forward_origin",), ["x"]),
        ("message", ("forward_chat_id",), "x"),
        ("message", ("entities",), [{"offset": "x", "length": None, "type": 5}]),
        ("message", ("buttons",), [{"url": 5, "text": None}]),
        ("message", ("media", "file_name"), 77),
        ("message", ("media", "file_name"), ["x"]),
        ("message", ("media", "mime_type"), 5),
        ("message", ("media", "duration"), "long"),
        ("message", ("media", "ext"), "../x"),
        ("message", ("media", "ext"), "a/b"),
        ("message", ("media", "ext"), "e" * 500),
        ("message", ("media", "ext"), ""),
        ("message", ("media", "size"), -5),
        ("message", ("media", "size"), 10**30),
        ("info", ("title",), ["a", "b"]),
        ("info", ("title",), 5),
        ("info", ("topics",), {"1": 5, "2": None}),
    ],
)
def test_a_cache_with_a_field_of_the_wrong_type_is_fetched_again(
    tmp_path: Path, target: str, path: tuple[object, ...], value: object, caplog: pytest.LogCaptureFixture
) -> None:
    """The cache is trusted by the whole indexer: a caption that is a number or an extension
    that is a path must not get that far. A cache is only a cache, so it is dropped whole."""
    cache = MessageCache(tmp_path)
    cache.path.write_text(dump_with(target, path, value), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="tgdl.store.cache"):
        assert cache.load() == (None, [])
    assert cache.max_id == 0
    assert any("unreadable message cache" in r.getMessage() for r in caplog.records)


def test_a_cache_too_deep_to_parse_is_fetched_again(tmp_path: Path) -> None:
    cache = MessageCache(tmp_path)
    cache.path.write_text("[" * 100_000, encoding="utf-8")
    assert cache.load() == (None, [])
    cache.path.write_bytes(b"\xff\xfe\x00not text")
    assert cache.load() == (None, [])
