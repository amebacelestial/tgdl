from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tgdl.models import ChatKind, LinkButton, MediaKind, TextEntity, message_from_dict, message_to_dict
from tgdl.tdlib.normalize import (
    active_usernames,
    entity_type_name,
    file_name_ext,
    normalize_chat,
    normalize_message,
)

CHAT = -1001234567890


@pytest.fixture(scope="module")
def raw() -> dict[str, Any]:
    path = Path(__file__).parents[1] / "fixtures" / "tdlib_messages.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_photo_uses_largest_size(raw: dict[str, Any]) -> None:
    m = normalize_message(raw["photo"])
    assert m.id == 1048576 and m.chat_id == CHAT and m.date == 1700000000
    assert m.content_type == "messagePhoto"
    assert m.text == "Cover"
    assert m.media is not None
    assert m.media.kind is MediaKind.PHOTO
    assert m.media.file_id == 13
    assert m.media.unique_id == "AQADy"
    assert m.media.size == 120000
    assert m.media.ext == "jpg"
    assert m.media.mime_type == "image/jpeg"
    assert m.media.file_name is None
    assert m.album_id == 0 and m.reply_to_id is None and m.topic_id is None


def test_video_with_file_name(raw: dict[str, Any]) -> None:
    m = normalize_message(raw["video"])
    assert m.media is not None
    assert m.media.kind is MediaKind.VIDEO
    assert m.media.file_name == "Episodio 01 - Abertura.mkv"
    assert m.media.ext == "mkv"  # video/x-matroska
    assert m.media.size == 734003200  # size 0 -> expected_size
    assert m.media.duration == 1834
    assert m.media.unique_id == "AgADv21"
    assert m.is_pinned is True
    assert m.edit_date == 1700000200
    assert m.text == "Episódio 01 - Praia #F001"
    assert m.entities == (TextEntity(offset=20, length=5, type="hashtag"),)


def test_document_split_archive_keeps_part_extension(raw: dict[str, Any]) -> None:
    m = normalize_message(raw["document_split"])
    assert m.media is not None
    assert m.media.kind is MediaKind.DOCUMENT
    assert m.media.ext == "001"
    assert m.media.file_name == "Album Completo.7z.001"
    assert m.media.size == 2147483648
    assert m.text == ""


def test_document_long_extension_falls_back_to_mime(raw: dict[str, Any]) -> None:
    m = normalize_message(raw["document_long_ext"])
    assert m.media is not None
    assert m.media.ext == "pdf"  # "markdown" is longer than 5 chars


def test_audio(raw: dict[str, Any]) -> None:
    m = normalize_message(raw["audio"])
    assert m.media is not None
    assert m.media.kind is MediaKind.AUDIO
    assert m.media.ext == "mp3"  # audio/mpeg
    assert m.media.file_name == "track01.mp3"
    assert m.media.duration == 245
    assert m.text == "Podcast ep. 1"


def test_stickers(raw: dict[str, Any]) -> None:
    tgs = normalize_message(raw["sticker_tgs"])
    webp = normalize_message(raw["sticker_webp"])
    assert tgs.media is not None and webp.media is not None
    assert tgs.media.kind is MediaKind.STICKER
    assert tgs.media.ext == "tgs"
    assert webp.media.ext == "webp"
    assert tgs.media.file_name is None


def test_text_entities(raw: dict[str, Any]) -> None:
    m = normalize_message(raw["text_links"])
    assert m.media is None
    assert m.content_type == "messageText"
    assert m.text.startswith("📚 Índice\nCena 1")
    assert m.is_pinned is True
    types = [e.type for e in m.entities]
    assert types == ["bold", "textUrl", "textUrl", "url", "hashtag", "mentionName"]
    links = [e for e in m.entities if e.type == "textUrl"]
    assert [(e.offset, e.length, e.url) for e in links] == [
        (10, 6, "https://t.me/c/1234567890/7"),
        (17, 6, "https://t.me/c/1234567890/9"),
    ]
    assert all(e.url is None for e in m.entities if e.type != "textUrl")


def test_album(raw: dict[str, Any]) -> None:
    a = normalize_message(raw["album_1"])
    b = normalize_message(raw["album_2"])
    assert a.album_id == b.album_id == 13584763523617281
    assert a.text == "Album caption" and b.text == ""
    assert a.media is not None and b.media is not None
    assert a.media.file_name is None  # empty file_name -> None
    assert a.media.ext == "mp4"
    assert b.media.ext == "mov"  # video/quicktime


def test_reply_same_chat_only(raw: dict[str, Any]) -> None:
    assert normalize_message(raw["reply_same_chat"]).reply_to_id == 6291456
    assert normalize_message(raw["reply_other_chat"]).reply_to_id is None


def test_forum_topic(raw: dict[str, Any]) -> None:
    m = normalize_message(raw["forum_topic"])
    assert m.topic_id == 7
    assert m.media is not None
    assert m.media.kind is MediaKind.ANIMATION
    assert m.media.file_name == "funny.mp4"
    assert m.media.ext == "mp4"
    assert normalize_message(raw["thread_topic"]).topic_id is None


def test_forwarded_from_channel(raw: dict[str, Any]) -> None:
    m = normalize_message(raw["forwarded_channel"])
    assert m.forward_origin == "chat -1007777777777"
    assert m.forward_chat_id == -1007777777777
    assert m.forward_message_id == 4194304
    named = normalize_message(raw["forwarded_channel"], chat_titles={-1007777777777: "Source Channel"})
    assert named.forward_origin == "Source Channel"
    assert m.media is not None
    assert m.media.kind is MediaKind.VOICE
    assert m.media.ext == "ogg"
    assert m.media.duration == 12


def test_forwarded_hidden_user_and_source(raw: dict[str, Any]) -> None:
    hidden = normalize_message(raw["forwarded_hidden_user"])
    assert hidden.forward_origin == "Maria Silva"
    assert hidden.forward_chat_id is None and hidden.forward_message_id is None

    user = normalize_message(raw["forwarded_user_with_source"])
    assert user.forward_origin == "user 424242"
    assert normalize_message(raw["forwarded_user_with_source"], {424242: "Ana"}).forward_origin == "Ana"
    # No channel origin: the forward source (last hop) provides the ids.
    assert user.forward_chat_id == -1008888888888
    assert user.forward_message_id == 3145728


def test_inline_url_buttons(raw: dict[str, Any]) -> None:
    m = normalize_message(raw["buttons"])
    assert m.buttons == (
        LinkButton(text="Previous", url="https://t.me/c/1234567890/100"),
        LinkButton(text="Next episode ➡", url="https://t.me/mychannel/120"),
    )
    assert normalize_message(raw["keyboard_markup"]).buttons == ()
    assert normalize_message(raw["photo"]).buttons == ()


def test_video_note_and_non_media(raw: dict[str, Any]) -> None:
    note = normalize_message(raw["video_note"])
    assert note.media is not None
    assert note.media.kind is MediaKind.VIDEO_NOTE
    assert note.media.ext == "mp4"
    assert note.media.size == 1500000
    poll = normalize_message(raw["poll"])
    assert poll.media is None and poll.text == "" and poll.content_type == "messagePoll"


def test_minimal_message_is_robust(raw: dict[str, Any]) -> None:
    m = normalize_message(raw["minimal"])
    assert m.id == 15728640
    assert m.chat_id == 0 and m.text == "" and m.media is None and m.entities == ()
    assert normalize_message({}).id == 0


def test_round_trip_through_dump_format(raw: dict[str, Any]) -> None:
    for name, sample in raw.items():
        if name.startswith("_"):
            continue
        m = normalize_message(sample)
        assert message_from_dict(json.loads(json.dumps(message_to_dict(m)))) == m, name


@pytest.mark.parametrize(
    ("name", "ext"),
    [
        ("a.PDF", "pdf"),
        ("archive.part1.rar", "rar"),
        ("file.7z.001", "001"),
        ("noext", None),
        (".hidden", None),
        ("Ep. 1 intro", None),
        ("book.epub", "epub"),
        ("data.tar.gz", "gz"),
        ("", None),
        (None, None),
    ],
)
def test_file_name_ext(name: str | None, ext: str | None) -> None:
    assert file_name_ext(name) == ext


def test_entity_type_name() -> None:
    assert entity_type_name("textEntityTypeTextUrl") == "textUrl"
    assert entity_type_name("textEntityTypeUrl") == "url"
    assert entity_type_name("textEntityTypeBlockQuote") == "blockQuote"


def test_normalize_chat() -> None:
    channel = normalize_chat(
        {
            "@type": "chat",
            "id": -1001234567890,
            "title": "My Channel",
            "type": {"@type": "chatTypeSupergroup", "supergroup_id": 1234567890, "is_channel": True},
        }
    )
    assert channel.id == -1001234567890 and channel.title == "My Channel"
    assert channel.kind is ChatKind.CHANNEL and channel.is_forum is False
    group = normalize_chat(
        {"id": -1005, "title": "G", "type": {"@type": "chatTypeSupergroup", "is_channel": False}}
    )
    assert group.kind is ChatKind.SUPERGROUP
    assert (
        normalize_chat({"id": 5, "title": "Bob", "type": {"@type": "chatTypePrivate"}}).kind
        is ChatKind.PRIVATE
    )
    assert normalize_chat({"id": -7, "type": {"@type": "chatTypeBasicGroup"}}).kind is ChatKind.GROUP
    untitled = normalize_chat({"id": 9})
    assert untitled.title == "chat 9" and untitled.kind is ChatKind.UNKNOWN


def test_active_usernames() -> None:
    assert active_usernames(
        {
            "active_usernames": ["MyChannel", "alias"],
            "disabled_usernames": ["old"],
            "editable_username": "MyChannel",
        }
    ) == ("mychannel", "alias")
    assert active_usernames({"active_usernames": [], "editable_username": "@Solo"}) == ("solo",)
    # editable_username may name a disabled username (TDLib 1.8.7x)
    assert active_usernames(
        {"active_usernames": ["a"], "disabled_usernames": ["B"], "editable_username": "b"}
    ) == ("a",)
    assert active_usernames(None) == ()
