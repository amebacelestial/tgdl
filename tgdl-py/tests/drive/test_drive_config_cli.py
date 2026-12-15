from __future__ import annotations

import json
from pathlib import Path

import pytest

from factories import video
from tgdl.cli import build_parser
from tgdl.config import ConfigError, load_settings, settings_summary
from tgdl.models import Context, Entry, EntryStatus
from tgdl.remote.base import RemoteFile
from tgdl.store.manifest import Manifest


def write_config(root: Path, **values: object) -> None:
    (root / "config.json").write_text(
        json.dumps({"api_id": 1, "api_hash": "h" * 32, **values}), encoding="utf-8"
    )


def test_drive_settings_defaults(tmp_path: Path) -> None:
    write_config(tmp_path)
    settings = load_settings(tmp_path)
    assert settings.destination == "local"
    assert settings.drive_folder == "tgdl"
    assert settings.drive_client_path == tmp_path / "data" / "drive" / "client_secret.json"
    assert settings.drive_token_path == tmp_path / "data" / "drive" / "token.json"
    assert settings_summary(settings)["drive_login"] == "(not logged in)"


def test_drive_settings_from_config(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        destination="Drive",
        drive_folder="Shows / Telegram",
        drive_credentials="secrets/oauth.json",
    )
    settings = load_settings(tmp_path)
    assert settings.destination == "drive"
    assert settings.drive_folder == "Shows/Telegram"
    assert settings.drive_client_path == (tmp_path / "secrets" / "oauth.json").resolve()


@pytest.mark.parametrize(
    "values",
    [
        {"destination": "cloud"},
        {"destination": 3},
        {"drive_folder": ""},
        {"drive_folder": "a//b"},
        {"drive_folder": "../x"},
    ],
)
def test_invalid_drive_settings_are_rejected(tmp_path: Path, values: dict[str, object]) -> None:
    write_config(tmp_path, **values)
    with pytest.raises(ConfigError):
        load_settings(tmp_path)


def test_destination_options_on_the_command_line() -> None:
    parser = build_parser()
    assert parser.parse_args(["download", "Series"]).drive is None
    assert parser.parse_args(["download", "Series", "--drive"]).drive is True
    assert parser.parse_args(["download", "Series", "--local"]).drive is False
    assert parser.parse_args(["menu", "--drive"]).drive is True
    with pytest.raises(SystemExit):
        parser.parse_args(["download", "Series", "--drive", "--local"])
    assert parser.parse_args(["drive", "login"]).action == "login"
    with pytest.raises(SystemExit):
        parser.parse_args(["drive", "upload"])


def test_drive_folder_option_on_the_command_line(capsys: pytest.CaptureFixture[str]) -> None:
    from tgdl.cli import main

    parser = build_parser()
    assert parser.parse_args(["download", "Series"]).drive_folder is None
    args = parser.parse_args(["download", "Series", "--drive-folder", " Shows / Design "])
    assert args.drive_folder == "Shows/Design" and args.drive is None  # main() turns the drive on
    with pytest.raises(SystemExit):
        parser.parse_args(["download", "Series", "--drive-folder", "a//b"])
    assert "not a folder path" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        parser.parse_args(["menu", "--drive-folder", "Shows"])  # one folder, one channel
    capsys.readouterr()
    with pytest.raises(SystemExit):
        main(["download", "Series", "--local", "--drive-folder", "Shows"])
    assert "--drive-folder cannot be used with --local" in capsys.readouterr().err


def test_save_drive_folder_writes_only_that_key(tmp_path: Path) -> None:
    from tgdl.config import parse_drive_folder, save_drive_folder

    (tmp_path / "config.json").write_text(json.dumps({"tdjson_path": "x.dll", "other": 1}), encoding="utf-8")
    assert save_drive_folder(tmp_path, " Shows\\Telegram ") == "Shows/Telegram"
    assert json.loads((tmp_path / "config.json").read_text(encoding="utf-8")) == {
        "tdjson_path": "x.dll",
        "other": 1,
        "drive_folder": "Shows/Telegram",
    }
    with pytest.raises(ConfigError):
        save_drive_folder(tmp_path, "../x")
    assert parse_drive_folder("A / B/C") == "A/B/C"
    assert save_drive_folder(tmp_path / "new", "Only") == "Only"  # no config.json yet: created
    assert json.loads((tmp_path / "new" / "config.json").read_text(encoding="utf-8")) == {
        "drive_folder": "Only"
    }


def test_forgetting_the_remote_folder_keeps_the_chosen_path(tmp_path: Path) -> None:
    manifest = Manifest(tmp_path)
    manifest.remote = {"provider": "gdrive", "folder_id": "F1", "folder": "A/B", "wanted": "A/B"}
    manifest.forget_remote()
    # Still a drive channel (sync refuses it rather than send its files to this computer).
    assert manifest.remote == {"provider": "gdrive", "lost": "A/B", "wanted": "A/B"}
    manifest.remote = {"provider": "gdrive", "folder_id": "F2", "folder": "tgdl/Series"}
    manifest.forget_remote()
    assert manifest.remote == {"provider": "gdrive", "lost": "tgdl/Series"}  # nobody chose the default


def entry(root: Path, relative: str) -> Entry:
    message = video("Episode", size=1000)
    return Entry(
        msg=message, ctx=Context(), path=root.joinpath(*relative.split("/")), status=EntryStatus.DONE
    )


def test_manifest_remembers_uploads(tmp_path: Path) -> None:
    meta = tmp_path / ".tgdl"
    meta.mkdir()
    manifest = Manifest(meta)
    assert manifest.remote == {}
    first, second = entry(tmp_path, "A/01. Episode.mp4"), entry(tmp_path, "A/02. Episode.mp4")
    manifest.remote = {"provider": "gdrive", "folder_id": "F1", "folder": "tgdl/Series"}
    manifest.record(
        first, tmp_path, "tag_menu", remote=RemoteFile("id-1", "01. Episode.mp4", 1000, "ab" * 16)
    )
    manifest.record(second, tmp_path, "tag_menu")
    manifest.save()

    loaded = Manifest.load(meta)
    assert loaded.remote == {"provider": "gdrive", "folder_id": "F1", "folder": "tgdl/Series"}
    record = loaded.get(first.msg.id)
    assert record is not None
    assert (record.remote_id, record.md5, record.path) == ("id-1", "ab" * 16, "A/01. Episode.mp4")
    assert [r.msg_id for r in loaded.remote_records] == [first.msg.id]
    # Local records carry no drive fields in the file.
    raw = {r["msg_id"]: r for r in json.loads(loaded.path.read_text(encoding="utf-8"))["records"]}
    assert "remote_id" not in raw[second.msg.id] and "md5" not in raw[second.msg.id]

    # Recording the same path again keeps the link; another path drops it (the file is not there).
    loaded.record(first, tmp_path)
    assert loaded.get(first.msg.id).remote_id == "id-1"
    moved = Entry(
        msg=first.msg, ctx=Context(), path=tmp_path / "B" / "01. Episode.mp4", status=EntryStatus.DONE
    )
    loaded.record(moved, tmp_path)
    assert loaded.get(first.msg.id).remote_id == ""


def test_manifest_forget_remote(tmp_path: Path) -> None:
    meta = tmp_path / ".tgdl"
    meta.mkdir()
    manifest = Manifest(meta)
    on_drive, local = entry(tmp_path, "A/1.mp4"), entry(tmp_path, "A/2.mp4")
    manifest.remote = {"provider": "gdrive", "folder_id": "F1"}
    manifest.record(on_drive, tmp_path, remote=RemoteFile("id-1", "1.mp4", 1000))
    manifest.record(local, tmp_path)
    assert manifest.forget_remote() == 1
    assert manifest.remote == {"provider": "gdrive"}  # the channel still belongs on the drive
    assert [r.msg_id for r in manifest.records] == [local.msg.id]
