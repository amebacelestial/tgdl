"""The documents and the environment a hook receives: pure functions of the run's data."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from factories import CHAT_ID, doc, photo, video
from tgdl.hooks import events
from tgdl.hooks.events import (
    ENV_VALUE_LIMIT,
    ChannelRef,
    channel_document,
    channel_records,
    encode_document,
    env_value,
    event_variables,
    file_document,
    hook_environment,
    sync_document,
)
from tgdl.models import Context, Entry, Message
from tgdl.remote.base import RemoteFile

NOW = 1_765_746_190.0  # 2025-12-14T21:03:10Z
HOSTILE = [
    "[bold]x[/] [link=https://evil]y[/link]",
    "bell\x07 esc\x1b[31m del\x7f c1\x9b nul\x00 end",
    "quotes \" ' ` and & | ^ % ! < > ; $(calc) %PATH% !PATH!",
    "two\nlines\r\nand\ttab \u2028 \u2029",
    "rtl \u202eexe.pdf\u202c and \u2066isolate\u2069",
    "half \ud83d surrogate and \udc00 low",
    "emoji 😀 Ação 中文",
    "N" * 1000,
]


def entry(msg: Message, out_dir: Path, *parts: str) -> Entry:
    return Entry(msg=msg, ctx=Context(), path=out_dir.joinpath(*parts))


def channel(tmp_path: Path, **kw: Any) -> ChannelRef:
    values: dict[str, Any] = {
        "chat_id": CHAT_ID,
        "title": "My channel",
        "out_dir": tmp_path / "export" / str(CHAT_ID),
        "usernames": ("mychannel",),
    }
    values.update(kw)
    return ChannelRef(**values)


def round_trip(document: dict[str, Any]) -> Any:
    data = encode_document(document)
    assert data.endswith(b"\n") and data.count(b"\n") == 1  # one line
    assert data.isascii()  # readable whatever encoding a hook's language assumes
    return json.loads(data)


# ─── file ─────────────────────────────────────────────────────


def test_file_document_of_a_local_file(tmp_path: Path) -> None:
    ref = channel(tmp_path)
    msg = video("Episode one\nSeason A", file_name="episode.mp4", size=1234, id=456 << 20)
    item = entry(msg, ref.out_dir, "Season A", "01. Episode one.mp4")
    document = file_document(ref, item, now=NOW)
    assert round_trip(document) == document
    assert document["version"] == 1 and document["event"] == "file"
    assert document["time"] == "2025-12-14T21:03:10Z"
    assert document["trigger"] == "download"
    assert document["chat"] == {"id": CHAT_ID, "title": "My channel", "username": "mychannel"}
    assert document["destination"] == "local"
    assert document["channel_dir"] == str(ref.out_dir)
    assert document["message"] == {
        "id": 456 << 20,
        "post": 456,
        "date": events.iso_time(msg.date),
        "link": "https://t.me/mychannel/456",
        "caption": "Episode one\nSeason A",
        "album_id": None,
    }
    assert document["file"] == {
        "path": str(item.path),
        "relative_path": "Season A/01. Episode one.mp4",
        "name": "01. Episode one.mp4",
        "size": 1234,
        "type": "video",
        "kind": "video",
        "mime_type": "video/mp4",
        "original_name": "episode.mp4",
        "drive": None,
    }


def test_file_document_of_a_drive_file_has_no_local_path(tmp_path: Path) -> None:
    ref = channel(tmp_path, drive=True, usernames=())
    msg = doc("notes.pdf", "Notes", size=99, id=7 << 20)
    item = entry(msg, ref.out_dir, "material", "notes.pdf")
    remote = RemoteFile(id="1AbC-_xyz", name="notes.pdf", size=99, md5="0" * 32)
    document = file_document(ref, item, remote=remote, provider="gdrive", now=NOW)
    assert round_trip(document) == document
    assert document["destination"] == "drive"
    assert document["file"]["path"] is None
    assert document["file"]["relative_path"] == "material/notes.pdf"
    assert document["file"]["type"] == "pdf"
    assert document["file"]["drive"] == {
        "provider": "gdrive",
        "file_id": "1AbC-_xyz",
        "url": "https://drive.google.com/file/d/1AbC-_xyz/view",
        "md5": "0" * 32,
    }
    # A channel without a username: the private link form (members only).
    assert document["message"]["link"] == f"https://t.me/c/{-CHAT_ID - 10**12}/7"


def test_a_drive_id_that_is_not_an_id_gets_no_url(tmp_path: Path) -> None:
    ref = channel(tmp_path, drive=True)
    item = entry(doc("a.pdf", "a", size=1), ref.out_dir, "a.pdf")
    weird = RemoteFile(id="../x?y=<z>", name="a.pdf", size=1)
    document = file_document(ref, item, remote=weird, provider="gdrive")
    assert document["file"]["drive"]["file_id"] == "../x?y=<z>"
    assert document["file"]["drive"]["url"] is None


def test_local_message_without_post_number(tmp_path: Path) -> None:
    ref = channel(tmp_path)
    item = entry(photo("pic", id=12345), ref.out_dir, "p.jpg")
    document = file_document(ref, item)
    assert document["message"]["post"] is None and document["message"]["link"] is None
    assert document["file"]["type"] == "image"


@pytest.mark.parametrize("text", HOSTILE)
def test_hostile_text_survives_as_data(tmp_path: Path, text: str) -> None:
    ref = channel(tmp_path, title=text, usernames=(text, "ok_name"))
    msg = video(text, file_name=text, size=10, id=9 << 20)
    item = entry(msg, ref.out_dir, "folder", "file.mp4")
    document = file_document(ref, item, now=NOW)
    parsed = round_trip(document)
    assert parsed == document
    expected = events.clean(text)
    assert parsed["chat"]["title"] == expected  # as the channel wrote it, but for half surrogates
    assert parsed["message"]["caption"] == expected
    assert parsed["file"]["original_name"] == expected
    assert "\ud83d" not in json.dumps(parsed) and '\\ud83d"' not in encode_document(document).decode()
    assert parsed["chat"]["username"] == "ok_name"  # only a real username is used, and linked
    assert parsed["message"]["link"] == "https://t.me/ok_name/9"


def test_half_surrogates_become_replacement_characters(tmp_path: Path) -> None:
    ref = channel(tmp_path, title="a\ud83db\udc00c")
    document = file_document(ref, entry(video("x", size=1), ref.out_dir, "x.mp4"))
    assert document["chat"]["title"] == "a\ufffdb\ufffdc"
    encode_document(document).decode("ascii")  # never raises


# ─── channel ──────────────────────────────────────────────────


def test_channel_document_and_records(tmp_path: Path) -> None:
    ref = channel(tmp_path, trigger="sync")
    one = entry(video("one", size=100, id=1 << 20), ref.out_dir, "A", "one.mp4")
    two = entry(video("two", size=50, id=2 << 20), ref.out_dir, "A", "two.mp4")
    bad = entry(doc("bad.pdf", "bad", size=7, id=3 << 20), ref.out_dir, "bad.pdf")
    later = entry(doc("later.zip", "later", size=9, id=4 << 20), ref.out_dir, "later.zip")
    document = channel_document(
        ref,
        downloaded=[one, two],
        failed=[(bad, "boom")],
        not_started=[later],
        cancelled=True,
        elapsed=12.34567,
        now=NOW,
    )
    assert round_trip(document) == document
    assert document["event"] == "channel" and document["trigger"] == "sync"
    assert document["cancelled"] is True and document["stopped"] is None
    assert document["downloaded"] == {"count": 2, "bytes": 150}
    assert document["failed"] == {"count": 1, "bytes": 7}
    assert document["not_started"] == {"count": 1, "bytes": 9}
    assert document["elapsed"] == 12.346
    assert document["drive"] is None and document["files"] is None
    records = channel_records(ref, [one, two], [(bad, "boom")], [later])
    assert [(r["status"], r["relative_path"], r["error"]) for r in records] == [
        ("downloaded", "A/one.mp4", None),
        ("downloaded", "A/two.mp4", None),
        ("failed", "bad.pdf", "boom"),
        ("not_started", "later.zip", None),
    ]
    assert records[0]["path"] == str(one.path) and records[0]["post"] == 1
    assert records[3]["type"] == "archive"


def test_channel_document_of_a_drive_channel(tmp_path: Path) -> None:
    ref = channel(tmp_path, drive=True)
    one = entry(video("one", size=1, id=1 << 20), ref.out_dir, "one.mp4")
    remote = RemoteFile(id="F1", name="one.mp4", size=1)
    folder = {"provider": "gdrive", "folder_id": "Fold3r", "folder": "tgdl/My channel", "wanted": "x"}
    stop = "The uploads were stopped: a Google limit. 1 of 3 files was sent; the other 2 were not."
    document = channel_document(
        ref,
        downloaded=[one],
        failed=[],
        not_started=[],
        cancelled=False,
        elapsed=1,
        stopped=stop,
        drive_folder=folder,
    )
    assert round_trip(document)["stopped"] == stop
    assert document["drive"] == {
        "provider": "gdrive",
        "folder_id": "Fold3r",
        "folder": "tgdl/My channel",
        "url": "https://drive.google.com/drive/folders/Fold3r",
    }
    records = channel_records(ref, [one], [], [], {one.msg.id: (remote, "gdrive")})
    assert records[0]["path"] is None and records[0]["drive_file_id"] == "F1"


# ─── sync ─────────────────────────────────────────────────────


@dataclass
class _Channel:
    chat_id: int
    title: str
    out_dir: Path
    on_drive: bool = False
    drive_folder: str = ""


@dataclass
class _Report:
    channel: _Channel
    status: str = "up to date"
    new_messages: int = 0
    new_files: int = 0
    downloaded: int = 0
    failed: int = 0
    error: str = ""
    brief: str = ""
    paths: list[str] = field(default_factory=list)


def test_sync_document(tmp_path: Path) -> None:
    reports = [
        _Report(_Channel(1, "A & <b>", tmp_path / "1"), "updated", 3, 2, 2, 0),
        _Report(_Channel(2, "B", tmp_path / "2", True, "tgdl/B"), "up to date", 1),
        _Report(_Channel(3, "C\u202e", tmp_path / "3"), "failed", 0, 4, 1, 3, "Not enough space in X.", "x"),
        _Report(_Channel(4, "D", tmp_path / "4"), "interrupted", 2, 2, 1, 0),
    ]
    document = sync_document(reports, started_from="command", now=NOW)
    assert round_trip(document) == document
    assert document["event"] == "sync" and document["started_from"] == "command"
    assert [c["status"] for c in document["channels"]] == ["updated", "up_to_date", "failed", "interrupted"]
    # The Result column of the summary table, as the user saw it.
    assert [c["result"] for c in document["channels"]] == [
        "updated",
        "up to date",
        "failed: x",
        "interrupted",
    ]
    assert document["channels"][1]["drive_folder"] == "tgdl/B"
    assert document["channels"][1]["destination"] == "drive"
    assert document["channels"][2]["error"] == "Not enough space in X."
    assert document["channels"][2]["chat"] == {"id": 3, "title": "C\u202e"}
    assert document["interrupted"] is True
    assert document["totals"] == {
        "channels": 4,
        "updated": 1,
        "up_to_date": 1,
        "failed": 1,
        "interrupted": 1,
        "new_files": 8,
        "downloaded": 4,
        "failed_files": 3,
        "given_up": 0,
    }
    assert [c["given_up"] for c in document["channels"]] == [0, 0, 0, 0]


# ─── the environment ──────────────────────────────────────────


@pytest.mark.parametrize("text", HOSTILE)
def test_environment_values_are_one_clean_line(text: str) -> None:
    value = env_value(text)
    if value is None:
        return
    assert "\n" not in value and "\r" not in value and "\t" not in value and "\x00" not in value
    assert not any(ch in value for ch in "\x07\x1b\x7f\x9b\u202e\u202c\u2066\u2069\u2028\u2029")
    assert not any("\ud800" <= ch <= "\udfff" for ch in value)
    value.encode("utf-8")  # always encodable


def test_every_variable_of_every_event_is_one_clean_line(tmp_path: Path) -> None:
    """Whatever the channel wrote — its title, the folder and file names deduced from it —
    every variable of every event is one clean line: no value reaches the environment
    without `env_value`."""
    bad = "x\ny\r\tz \x1b[31m\x07 ‮exe.pdf   \x00 \ud83d end"
    ref = channel(tmp_path / bad, title=bad, usernames=(bad,))
    item = entry(doc(bad, bad, size=5, id=3 << 20), ref.out_dir, bad, bad + ".pdf")
    remote = RemoteFile(id="ID1", name=bad, size=5)
    reports = [_Report(_Channel(1, bad, tmp_path / bad, True, bad), "failed", 1, 1, 0, 1, bad, bad)]
    documents = [
        file_document(ref, item),
        file_document(channel(tmp_path / bad, title=bad, drive=True), item, remote=remote, provider="gdrive"),
        channel_document(
            ref,
            downloaded=[item],
            failed=[(item, bad)],
            not_started=[item],
            cancelled=True,
            elapsed=1,
            stopped=bad,
        )
        | {"files": str(tmp_path / bad)},
        sync_document(reports, started_from="command"),
    ]
    for document in documents:
        variables = event_variables(document, tmp_path / bad)
        assert set(variables) <= set(events.EVENT_VARIABLES)
        for name, value in variables.items():
            assert value == env_value(value), name  # already as clean as it gets
            assert not any(ch in value for ch in "\n\r\t\x00\x07\x1b‮ "), name
            assert not any("\ud800" <= ch <= "\udfff" for ch in value), name
    file_variables = event_variables(documents[0], tmp_path)
    assert file_variables["TGDL_FILE_RELATIVE"].startswith("x y z ")


def test_too_long_values_are_left_out_not_cut() -> None:
    assert env_value("x" * ENV_VALUE_LIMIT) == "x" * ENV_VALUE_LIMIT
    assert env_value("x" * (ENV_VALUE_LIMIT + 1)) is None
    assert env_value("") is None and env_value(None) is None
    assert env_value(True) == "1" and env_value(False) == "0" and env_value(0) == "0"


def test_variables_of_a_file_event(tmp_path: Path) -> None:
    ref = channel(tmp_path, title="Title\nwith & | ^ % ! \u202e")
    item = entry(video("cap\ntion", size=5, id=3 << 20), ref.out_dir, "A", "x.mp4")
    variables = event_variables(file_document(ref, item), tmp_path)
    assert variables == {
        "TGDL_EVENT": "file",
        "TGDL_HOOK_VERSION": "1",
        "TGDL_ROOT": str(tmp_path),
        "TGDL_TRIGGER": "download",
        "TGDL_CHAT_ID": str(CHAT_ID),
        "TGDL_CHAT_TITLE": "Title with & | ^ % ! ",
        "TGDL_CHAT_USERNAME": "mychannel",
        "TGDL_DESTINATION": "local",
        "TGDL_CHANNEL_DIR": str(ref.out_dir),
        "TGDL_MESSAGE_ID": str(3 << 20),
        "TGDL_POST": "3",
        "TGDL_FILE": str(item.path),
        "TGDL_FILE_RELATIVE": "A/x.mp4",
        "TGDL_FILE_SIZE": "5",
        "TGDL_FILE_TYPE": "video",
    }
    assert set(variables) <= set(events.EVENT_VARIABLES)


def test_variables_of_drive_channel_and_sync_events(tmp_path: Path) -> None:
    ref = channel(tmp_path, drive=True, usernames=())
    item = entry(video("v", size=5, id=3 << 20), ref.out_dir, "x.mp4")
    remote = RemoteFile(id="ID1", name="x.mp4", size=5)
    file_vars = event_variables(file_document(ref, item, remote=remote, provider="gdrive"), tmp_path)
    assert "TGDL_FILE" not in file_vars and "TGDL_CHAT_USERNAME" not in file_vars
    assert file_vars["TGDL_DRIVE_FILE_ID"] == "ID1"
    assert file_vars["TGDL_DRIVE_URL"] == "https://drive.google.com/file/d/ID1/view"

    document = channel_document(ref, downloaded=[item], failed=[], not_started=[], cancelled=False, elapsed=0)
    document["files"] = str(tmp_path / "list.jsonl")
    channel_vars = event_variables(document, tmp_path)
    assert channel_vars["TGDL_DOWNLOADED"] == "1" and channel_vars["TGDL_FAILED"] == "0"
    assert channel_vars["TGDL_NOT_STARTED"] == "0" and channel_vars["TGDL_CANCELLED"] == "0"
    assert channel_vars["TGDL_FILES_LIST"] == str(tmp_path / "list.jsonl")

    reports = [_Report(_Channel(1, "A", tmp_path), "interrupted", downloaded=2, failed=1)]
    sync_vars = event_variables(sync_document(reports, started_from="menu"), tmp_path)
    assert {k: v for k, v in sync_vars.items() if k not in ("TGDL_ROOT",)} == {
        "TGDL_EVENT": "sync",
        "TGDL_HOOK_VERSION": "1",
        "TGDL_CHANNELS": "1",
        "TGDL_DOWNLOADED": "2",
        "TGDL_FAILED": "1",
        "TGDL_FAILED_CHANNELS": "0",
        "TGDL_GIVEN_UP": "0",
        "TGDL_INTERRUPTED": "1",
    }


def test_environment_drops_credentials_and_stale_event_variables() -> None:
    base = {
        "PATH": "/bin",
        "TGDL_API_ID": "1",
        "tgdl_api_hash": "secret",
        "TGDL_FILE": "stale",
        "TGDL_TDJSON": "kept",
        "OTHER": "kept",
    }
    environment = hook_environment(base, {"TGDL_EVENT": "sync"})
    assert environment == {"PATH": "/bin", "TGDL_TDJSON": "kept", "OTHER": "kept", "TGDL_EVENT": "sync"}


@pytest.mark.parametrize("when", [0, -5, 2**36 - 1, 10**20, float("nan"), float("inf"), None])
def test_a_time_no_calendar_takes_is_unknown(when: float | None) -> None:
    assert events.iso_time(when) is None


def test_a_time_in_range() -> None:
    assert events.iso_time(1_765_746_190) == "2025-12-14T21:03:10Z"
