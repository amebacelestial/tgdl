from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from tgdl.config import (
    ConfigError,
    MissingCredentialsError,
    Settings,
    default_root,
    load_settings,
    save_config,
    save_settings,
    settings_summary,
)

HASH = "0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("TGDL_API_ID", "TGDL_API_HASH", "TGDL_ROOT"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "proj"
    r.mkdir()
    return r


def write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def test_env_wins_over_config_files(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_json(root / "config.json", {"api_id": 111, "api_hash": "local"})
    write_json(root.parent / "config.json", {"apiId": 222, "apiHash": "legacy"})
    monkeypatch.setenv("TGDL_API_ID", "333")
    monkeypatch.setenv("TGDL_API_HASH", HASH)
    s = load_settings(root)
    assert (s.api_id, s.api_hash) == (333, HASH)
    assert s.credentials_source == "environment"


def test_local_config_wins_over_legacy(root: Path) -> None:
    write_json(root / "config.json", {"api_id": "111", "api_hash": "local", "unknown_key": 1})
    write_json(root.parent / "config.json", {"apiId": 222, "apiHash": "legacy"})
    s = load_settings(root)
    assert (s.api_id, s.api_hash) == (111, "local")
    assert s.credentials_source == str(root / "config.json")


def test_legacy_config_fallback(root: Path) -> None:
    write_json(root.parent / "config.json", {"apiId": 222, "apiHash": "legacy", "sessionId": ""})
    s = load_settings(root)
    assert (s.api_id, s.api_hash) == (222, "legacy")
    assert "legacy" in s.credentials_source


def test_local_options_apply_with_env_credentials(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_json(
        root / "config.json",
        {"export_dir": "../downloads", "concurrency": 8, "retries": 0, "parallel_parts": 0},
    )
    monkeypatch.setenv("TGDL_API_ID", "5")
    monkeypatch.setenv("TGDL_API_HASH", HASH)
    s = load_settings(root)
    assert s.export_dir == (root.parent / "downloads").resolve()
    assert (s.concurrency, s.retries) == (8, 0)
    assert s.parallel_parts == 0  # 0 = let TDLib download


def test_missing_credentials(root: Path) -> None:
    with pytest.raises(MissingCredentialsError) as exc:
        load_settings(root)
    assert isinstance(exc.value, ConfigError)
    msg = str(exc.value)
    assert "TGDL_API_ID" in msg and "config.json" in msg and "my.telegram.org" in msg


def test_require_credentials_false(root: Path) -> None:
    s = load_settings(root, require_credentials=False)
    assert (s.api_id, s.api_hash) == (0, "")
    assert not s.has_credentials
    assert s.export_dir == root.resolve() / "export"


def test_defaults_and_derived_dirs(root: Path) -> None:
    write_json(root / "config.json", {"api_id": 1, "api_hash": HASH})
    s = load_settings(root)
    r = root.resolve()
    assert s.root == r
    assert s.data_dir == r / "data"
    assert s.export_dir == r / "export"
    assert s.tdjson_path is None
    assert (s.concurrency, s.retries) == (4, 3)
    assert s.parallel_parts == 16
    assert s.tdlib_db_dir == r / "data" / "tdlib" / "db" == s.db_dir
    assert s.tdlib_files_dir == r / "data" / "tdlib" / "files" == s.files_dir
    assert s.logs_dir == r / "data" / "logs"
    assert s.config_path == r / "config.json"
    s.ensure_dirs()
    assert s.tdlib_db_dir.is_dir() and s.logs_dir.is_dir() and s.export_dir.is_dir()


def test_relative_and_absolute_paths(root: Path, tmp_path: Path) -> None:
    absolute = tmp_path / "elsewhere"
    write_json(
        root / "config.json",
        {
            "api_id": 1,
            "api_hash": HASH,
            "export_dir": "out/files",
            "tdjson_path": str(absolute / "tdjson.dll"),
        },
    )
    s = load_settings(root)
    assert s.export_dir == root.resolve() / "out" / "files"
    assert s.tdjson_path == (absolute / "tdjson.dll").resolve()


@pytest.mark.parametrize(
    ("data", "fragment"),
    [
        ({"api_id": "abc", "api_hash": HASH}, "api_id"),
        ({"api_id": -5, "api_hash": HASH}, "api_id"),
        ({"api_id": True, "api_hash": HASH}, "api_id"),
        ({"api_id": 1, "api_hash": ""}, "api_hash"),
        ({"api_id": 1, "api_hash": 123}, "api_hash"),
        ({"api_id": 1}, "api_hash"),
        ({"api_id": 1, "api_hash": HASH, "concurrency": "4"}, "concurrency"),
        ({"api_id": 1, "api_hash": HASH, "concurrency": 0}, "concurrency"),
        ({"api_id": 1, "api_hash": HASH, "retries": True}, "retries"),
        ({"api_id": 1, "api_hash": HASH, "parallel_parts": -1}, "parallel_parts"),
        ({"api_id": 1, "api_hash": HASH, "parallel_parts": 65}, "parallel_parts"),
        ({"api_id": 1, "api_hash": HASH, "export_dir": 5}, "export_dir"),
        ({"api_id": 1, "api_hash": HASH, "export_dir": "out\u0000put"}, "export_dir"),  # no path holds NUL
        ({"api_id": 1, "api_hash": HASH, "tdjson_path": "\u0000"}, "tdjson_path"),
        ({"api_id": 1, "api_hash": HASH, "space_check": "no"}, "space_check"),
        ({"api_id": 1, "api_hash": HASH, "space_check": 0}, "space_check"),
        ({"api_id": 1, "api_hash": HASH, "refresh_exports": "no"}, "refresh_exports"),
        ([1, 2], "JSON object"),
    ],
)
def test_invalid_values(root: Path, data: object, fragment: str) -> None:
    write_json(root / "config.json", data)
    with pytest.raises(ConfigError, match=fragment):
        load_settings(root)


@pytest.mark.parametrize(
    ("data", "shown"),
    [
        ({"api_id": True, "api_hash": HASH}, "got true."),
        ({"api_id": "abc", "api_hash": HASH}, 'got "abc".'),
        ({"api_id": 1, "api_hash": HASH, "retries": False}, "got false."),
        ({"api_id": 1, "api_hash": HASH, "concurrency": [4]}, "got [4]."),
        ({"api_id": 1, "api_hash": HASH, "space_check": "no"}, 'got "no".'),
        ({"api_id": 1, "api_hash": HASH, "destination": "cloud"}, 'got "cloud".'),
        ({"api_id": 1, "api_hash": HASH, "drive_folder": {"a": None}}, 'got {"a": null}.'),
    ],
)
def test_wrong_values_are_quoted_the_way_json_writes_them(root: Path, data: object, shown: str) -> None:
    write_json(root / "config.json", data)
    with pytest.raises(ConfigError) as caught:
        load_settings(root)
    assert str(caught.value).endswith(shown)
    assert "True" not in str(caught.value) and "None" not in str(caught.value)


def test_refresh_exports_is_on_unless_turned_off(root: Path) -> None:
    from tgdl.config import settings_summary

    write_json(root / "config.json", {"api_id": 1, "api_hash": HASH})
    assert load_settings(root).refresh_exports is True
    write_json(root / "config.json", {"api_id": 1, "api_hash": HASH, "refresh_exports": False})
    settings = load_settings(root)
    assert settings.refresh_exports is False and settings_summary(settings)["refresh_exports"] == "off"


def test_invalid_json(root: Path) -> None:
    (root / "config.json").write_text('{"api_id": 1,,}', encoding="utf-8")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_settings(root)


def test_partial_env_credentials(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TGDL_API_ID", "1")
    with pytest.raises(ConfigError, match="TGDL_API_HASH"):
        load_settings(root)


def test_save_config_round_trip(root: Path) -> None:
    write_json(root / "config.json", {"custom": "kept", "retries": 7})
    path = save_config(root, api_id=42, api_hash=HASH, export_dir=root / "dl", concurrency=2)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data == {
        "custom": "kept",
        "retries": 7,
        "api_id": 42,
        "api_hash": HASH,
        "export_dir": "dl",
        "concurrency": 2,
    }
    s = load_settings(root)
    assert (s.api_id, s.export_dir, s.concurrency, s.retries) == (42, root.resolve() / "dl", 2, 7)
    assert not list(root.glob(".*.tmp"))
    with pytest.raises(ConfigError):
        save_config(root, api_id=0, api_hash=HASH)


def test_save_settings(root: Path) -> None:
    r = root.resolve()
    s = Settings(api_id=9, api_hash=HASH, root=r, data_dir=r / "data", export_dir=r / "export")
    save_settings(s)
    loaded = load_settings(root)
    assert (loaded.api_id, loaded.api_hash, loaded.export_dir, loaded.tdjson_path) == (
        9,
        HASH,
        r / "export",
        None,
    )


def test_example_config_is_loadable(root: Path) -> None:
    example = Path(__file__).resolve().parents[2] / "config.example.json"
    shutil.copy(example, root / "config.json")
    s = load_settings(root)
    assert s.api_id > 0 and s.tdjson_path is None
    assert "space_check" in json.loads(example.read_text(encoding="utf-8")) and s.space_check
    assert json.loads(example.read_text(encoding="utf-8"))["log_keep"] == s.log_keep == 100


def test_log_keep_setting(root: Path) -> None:
    write_json(root / "config.json", {"api_id": 1, "api_hash": HASH})
    assert load_settings(root).log_keep == 100
    write_json(root / "config.json", {"api_id": 1, "api_hash": HASH, "log_keep": 0})
    settings = load_settings(root)
    assert settings.log_keep == 0 and settings_summary(settings)["log_keep"] == "0 (keep every session log)"
    for wrong in (-1, "10", True):
        write_json(root / "config.json", {"api_id": 1, "api_hash": HASH, "log_keep": wrong})
        with pytest.raises(ConfigError, match="log_keep"):
            load_settings(root)


def test_space_check_setting(root: Path) -> None:
    write_json(root / "config.json", {"api_id": 1, "api_hash": HASH})
    assert load_settings(root).space_check is True
    write_json(root / "config.json", {"api_id": 1, "api_hash": HASH, "space_check": False})
    assert load_settings(root).space_check is False


def test_default_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert (default_root() / "pyproject.toml").is_file()
    assert (default_root() / "src" / "tgdl").is_dir()
    monkeypatch.setenv("TGDL_ROOT", str(tmp_path))
    assert default_root() == tmp_path.resolve()


@pytest.mark.parametrize(
    "content",
    [
        b"\xff\xfe\x00\x80not text",
        '{"api_id": 1, "api_hash": "é"}'.encode("utf-16"),
        '{"api_hash": "é"}'.encode("latin-1"),
        b"[" * 100_000,  # too deep to parse
        b'{"a":' * 100_000,
        b'{"export_dir": "out\\ud83d"}',  # half a surrogate pair: no path, no file can hold it
    ],
)
def test_a_config_that_is_not_json_text_is_a_config_error(root: Path, content: bytes) -> None:
    (root / "config.json").write_bytes(content)
    with pytest.raises(ConfigError, match=r"config\.json"):
        load_settings(root)
    with pytest.raises(ConfigError, match=r"config\.json"):
        load_settings(root, require_credentials=False)
    with pytest.raises(ConfigError, match=r"config\.json"):
        save_config(root, api_id=1, api_hash=HASH)
    assert (root / "config.json").read_bytes() == content  # and it is left as it was
