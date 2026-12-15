"""`tgdl doctor`: a healthy fake installation, then each predictable way of being broken,
with the level of its line and the next step it names; `--online` with the fakes; no secret
in any output; the Settings page of the menu."""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from library_helpers import recording_console, sample_library, touch, write_config
from rich.console import Console
from ui_fakes import FakeApi, FakeApp, ScriptedPrompts, chats, make_settings

from tgdl import cli, docref, doctor
from tgdl.app import App
from tgdl.doctor import Level
from tgdl.ops import space
from tgdl.remote.base import RemoteAccount, RemoteAuthError, RemoteUnavailableError
from tgdl.safetext import has_lone_surrogate
from tgdl.store.lock import LOCK_FILE_NAME, FileLock, drop, hold
from tgdl.ui.flows.doctor import DoctorOptions, doctor_command, doctor_page
from tgdl.ui.flows.menu import settings_info
from tgdl.ui.prompts import BACK, PromptBack

API_ID = 98765432
API_HASH = "f00dfeedcafebabe1234567890abcdef"
CLIENT_ID = "client-id-SECRET-1234.apps.example"
CLIENT_SECRET = "GOCSPX-client-SECRET-5678"
ACCESS = "ya29.ACCESS-token-SECRET-9012"
REFRESH = "1//REFRESH-token-SECRET-3456"
SECRETS = (str(API_ID), API_HASH, CLIENT_ID, CLIENT_SECRET, ACCESS, REFRESH)
#: The real probe of a process (the `binding` fixture replaces it).
PROCESS_ALIVE = doctor.process_alive


class FakeBinding:
    """A TDLib library as `td_execute` shows it: version, commit and whether it knows
    `readFileRemotePart` (answered the way TDLib 1.8.72 answers)."""

    def __init__(self, streaming: bool = True) -> None:
        self.streaming = streaming
        self.verbosity = 5
        self.requests: list[str] = []

    def td_execute(self, request: bytes) -> bytes:
        data = json.loads(request)
        kind = data["@type"]
        self.requests.append(kind)
        answer: dict[str, Any]
        if kind == "getLogVerbosityLevel":
            answer = {"@type": "logVerbosityLevel", "verbosity_level": self.verbosity}
        elif kind == "setLogVerbosityLevel":
            self.verbosity = data["new_verbosity_level"]
            answer = {"@type": "ok"}
        elif kind == "getOption":
            value = "1.8.72" if data["name"] == "version" else "13dc0eb1222c037858df722cb0141ec436bb23b2"
            answer = {"@type": "optionValueString", "value": value}
        elif kind == "readFileRemotePart" and self.streaming:
            answer = {"@type": "error", "code": 400, "message": "The method can't be executed synchronously"}
        else:
            message = f'Failed to parse JSON object as TDLib request: Unknown class "{kind}"'
            answer = {"@type": "error", "code": 400, "message": message}
        return json.dumps(answer).encode()


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> Console:
    console = recording_console(100)
    import tgdl.log

    monkeypatch.setattr(tgdl.log, "console", console)
    return console


@pytest.fixture
def binding(monkeypatch: pytest.MonkeyPatch) -> FakeBinding:
    """No test loads a real library; the machine's switches and processes are not asked."""
    fake = FakeBinding()
    monkeypatch.setattr(doctor, "load_library", lambda path: fake)
    monkeypatch.setattr(doctor, "long_paths_enabled", lambda: True)
    monkeypatch.setattr(doctor, "process_alive", lambda pid: False)
    for key in ("TGDL_API_ID", "TGDL_API_HASH", "TGDL_ROOT", "TGDL_TDJSON"):
        monkeypatch.delenv(key, raising=False)
    return fake


def healthy(root: Path, **config: Any) -> Path:
    """An installation that can work: credentials, a session, Google Drive set up and logged
    in, a small library."""
    values: dict[str, Any] = {"api_id": API_ID, "api_hash": API_HASH, **config}
    write_config(root, **{k: v for k, v in values.items() if v is not None})
    touch(root / "data" / "tdlib" / "db" / "td.binlog")
    client = {"installed": {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET}}
    touch(root / "data" / "drive" / "client_secret.json", json.dumps(client).encode())
    token = {"access_token": ACCESS, "refresh_token": REFRESH, "expires_at": 0, "scope": "drive.file"}
    touch(root / "data" / "drive" / "token.json", json.dumps(token).encode())
    (root / "export").mkdir()
    return root


def run(root: Path, *args: str) -> int:
    return cli.main(["--root", str(root), "doctor", *args])


def checks(root: Path, captured: Console, *args: str) -> tuple[int, dict[str, dict[str, Any]]]:
    """`tgdl doctor --json`: the exit code and the checks by id."""
    captured.export_text(clear=True)
    code = run(root, "--json", *args)
    document = json.loads(captured.export_text(clear=True))
    assert document["schema"] == "tgdl-doctor/1"
    return code, {c["id"]: c for c in document["checks"]}


def squeezed(text: str) -> str:
    """`text` without its spaces and line breaks, however a table wrapped it."""
    return "".join(text.split())


def levels(found: dict[str, dict[str, Any]]) -> dict[str, str]:
    return {key: check["level"] for key, check in found.items()}


# ─── Healthy ──────────────────────────────────────────────────


def test_a_healthy_installation(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The path length of tmp_path is the machine's (user name, pytest's counter): it has its test.
    monkeypatch.setattr(doctor, "WINDOWS", False)
    root = healthy(tmp_path / "tgdl-py")
    code, found = checks(root, captured)
    assert code == 0
    expected = {
        "python",
        "root",
        "config",
        "credentials",
        "data",
        "export",
        "space",
        "tdjson",
        "session",
        "drive",
        "lock",
        "library",
        "hooks",
        "configuration",
        "terminal",
    }
    assert expected <= set(found) and set(found) - expected <= {"paths"}
    assert set(levels(found).values()) == {"ok"}, levels(found)
    assert found["credentials"]["summary"] == f"set (in {root / 'config.json'})."
    tdjson = found["tdjson"]
    assert tdjson["data"]["streaming"] is True and tdjson["data"]["version"] == "1.8.72"
    assert "with the streaming patch" in tdjson["summary"]
    assert binding.verbosity == 5  # TDLib's log level is set back after the questions
    assert found["lock"]["summary"].startswith("free")


def test_the_text_view(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The export folder sits under pytest's temporary folder, and how deep that one is differs
    # from machine to machine: a deep one alone earns a "Path length" warning. Here it is short.
    monkeypatch.setattr(doctor, "_units", lambda text: 40)
    root = healthy(tmp_path / "tgdl-py")
    assert run(root) == 0
    out = captured.export_text()
    assert out.startswith("tgdl doctor — offline checks: nothing is sent and nothing is changed.")
    for title in (
        "Python",
        "config.json",
        "Credentials",
        "TDLib library",
        "Telegram session",
        "Google Drive",
    ):
        assert any(line.startswith("ok") and title in line for line in out.splitlines()), title
    assert "No problem found: this installation can work." in out


def test_offline_doctor_changes_nothing(tmp_path: Path, captured: Console, binding: FakeBinding) -> None:
    from library_helpers import snapshot

    root = healthy(tmp_path / "tgdl-py")
    sample_library(root)
    before = snapshot(root)
    assert run(root) == 0 or True
    assert snapshot(root) == before
    assert not (root / "data" / "logs").exists()  # no session log either


# ─── Broken, one way at a time ────────────────────────────────


def test_no_config_json(tmp_path: Path, captured: Console, binding: FakeBinding) -> None:
    root = tmp_path / "fresh"
    root.mkdir()
    code, found = checks(root, captured)
    assert code == 1
    assert found["config"]["level"] == "warning" and "config.example.json" in found["config"]["advice"]
    assert found["credentials"]["level"] == "problem" and "my.telegram.org" in found["credentials"]["advice"]
    assert found["session"]["level"] == "warning" and "`tgdl login`" in found["session"]["advice"]
    assert found["data"]["level"] == "ok" and "does not exist yet" in found["data"]["summary"]
    assert found["library"]["summary"] == "nothing downloaded yet."


@pytest.mark.parametrize("kind", ["not json", "a folder", "bad value"])
def test_an_unreadable_config_json(
    tmp_path: Path, captured: Console, binding: FakeBinding, kind: str
) -> None:
    root = healthy(tmp_path / "tgdl-py")
    config = root / "config.json"
    if kind == "not json":
        config.write_text('{"api_id": 1,', "utf-8")
    elif kind == "a folder":
        config.unlink()
        config.mkdir()
    else:
        config.write_text(
            json.dumps({"api_id": API_ID, "api_hash": API_HASH, "concurrency": "four"}), "utf-8"
        )
    code, found = checks(root, captured)
    assert code == 1
    assert found["config"]["level"] == "problem" and str(docref.SETTINGS) in found["config"]["advice"]
    if kind == "not json":
        assert "is not valid JSON (line 1" in found["config"]["summary"]
    if kind == "bad value":
        assert "Invalid concurrency" in found["config"]["summary"]
    assert found["credentials"]["level"] == "problem"
    assert found["tdjson"]["level"] == "ok"  # the other checks still ran, with the defaults


def test_the_example_credentials(tmp_path: Path, captured: Console, binding: FakeBinding) -> None:
    root = healthy(tmp_path / "tgdl-py")
    example = Path(__file__).resolve().parents[2] / "config.example.json"
    (root / "config.json").write_text(example.read_text("utf-8"), "utf-8")
    code, found = checks(root, captured)
    assert code == 1
    assert found["credentials"]["level"] == "problem"
    assert "still the example values of config.example.json" in found["credentials"]["summary"]
    assert "1234567" not in json.dumps(found["credentials"])


def test_credentials_from_the_environment(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = healthy(tmp_path / "tgdl-py")
    monkeypatch.setenv("TGDL_API_ID", "11112222")
    monkeypatch.setenv("TGDL_API_HASH", "abcdefabcdefabcdefabcdefabcdef12")
    _, found = checks(root, captured)
    assert found["credentials"]["level"] == "warning"
    assert "the api_id and api_hash of config.json are not used" in found["credentials"]["summary"]
    monkeypatch.delenv("TGDL_API_HASH")
    code, found = checks(root, captured)
    assert code == 1 and found["credentials"]["level"] == "problem"
    assert "sets TGDL_API_ID but not TGDL_API_HASH" in found["credentials"]["summary"]
    assert "11112222" not in json.dumps(found)


def test_an_invalid_api_id_is_never_shown(tmp_path: Path, captured: Console, binding: FakeBinding) -> None:
    root = healthy(tmp_path / "tgdl-py")
    write_config(root, api_id=f"{API_ID}x", api_hash=API_HASH)
    code, found = checks(root, captured)
    assert code == 1 and found["credentials"]["level"] == "problem"
    text = json.dumps(found)
    assert f"{API_ID}x" not in text and str(API_ID) not in text and "(hidden)" in text


@pytest.mark.parametrize(
    ("where", "value"),
    [
        ("config.json", [API_ID]),
        ("config.json", float(API_ID)),
        ("config.json", {"id": API_ID}),
        ("legacy", [API_ID]),
    ],
)
def test_a_credential_of_another_type_is_never_shown(
    tmp_path: Path, captured: Console, binding: FakeBinding, where: str, value: Any
) -> None:
    """The configuration's own message quotes a value it cannot use (`got [98765432]`), and
    `redact` only knew the strings and integers of the files: a list or a number with a
    decimal point was shown as it is."""
    root = healthy(tmp_path / "tgdl-py")
    if where == "legacy":
        write_config(root)
        legacy = {"apiId": value, "apiHash": API_HASH}
        (root.parent / "config.json").write_text(json.dumps(legacy), "utf-8")
    else:
        write_config(root, api_id=value, api_hash=API_HASH)
    code, found = checks(root, captured)
    assert code == 1 and found["credentials"]["level"] == "problem", found["credentials"]
    text = json.dumps(found)
    assert str(API_ID) not in text and "(hidden)" in text, found["credentials"]["summary"]


def test_tdjson_path_to_a_missing_library(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgdl.tdlib.tdjson import load_binding

    monkeypatch.setattr(doctor, "load_library", load_binding)  # the real loader: the file is not there
    root = healthy(tmp_path / "tgdl-py", tdjson_path="../tdlib-stream/dist/tdjson.dll")
    code, found = checks(root, captured)
    assert code == 1
    line = found["tdjson"]
    assert line["level"] == "problem" and "not found at" in line["summary"]
    assert "tdjson_path in config.json" in line["summary"] and "tdjson_path" in line["advice"]


@pytest.mark.parametrize("where", ["config.json", "environment"])
def test_tdjson_path_to_a_folder(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """A folder was reported as "not found at <folder>", which is there."""
    from tgdl.tdlib.tdjson import load_binding

    monkeypatch.setattr(doctor, "load_library", load_binding)  # the real loader
    folder = tmp_path / "tdlib-stream" / "dist"
    folder.mkdir(parents=True)
    if where == "environment":
        monkeypatch.setenv("TGDL_TDJSON", str(folder))
        root = healthy(tmp_path / "tgdl-py")
    else:
        root = healthy(tmp_path / "tgdl-py", tdjson_path=str(folder))
    code, found = checks(root, captured)
    line = found["tdjson"]
    assert code == 1 and line["level"] == "problem" and "not found" not in line["summary"]
    assert line["summary"].startswith(f"{folder} (") and line["summary"].endswith(
        "is a folder: the setting names the library file itself."
    )
    name = "tdjson.dll" if doctor.WINDOWS else "libtdjson"
    assert name in line["advice"] and "remove it to use the tdjson package" in line["advice"]


@pytest.mark.parametrize(
    ("error", "words", "advice"),
    [
        (ImportError("No module named 'tdjson'"), "the tdjson package is not installed", "`uv sync`"),
        (
            OSError("[WinError 193] %1 is not a valid Win32 application"),
            "cannot be loaded",
            "built for this system",
        ),
    ],
)
def test_a_library_that_cannot_be_loaded(
    tmp_path: Path,
    captured: Console,
    binding: FakeBinding,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    words: str,
    advice: str,
) -> None:
    def fail(path: Any) -> Any:
        raise error

    monkeypatch.setattr(doctor, "load_library", fail)
    code, found = checks(healthy(tmp_path / "tgdl-py"), captured)
    assert code == 1 and found["tdjson"]["level"] == "problem"
    assert words in found["tdjson"]["summary"] and advice in found["tdjson"]["advice"]


@pytest.fixture
def loader(monkeypatch: pytest.MonkeyPatch, binding: FakeBinding) -> list[Path | None]:
    """The libraries doctor loads, kept as `load_binding` keeps them (its cache; the tdjson
    package in `sys.modules`). Nothing is loaded when the test starts."""
    from tgdl.tdlib import tdjson

    monkeypatch.setattr(tdjson, "_cache", {})
    monkeypatch.delitem(sys.modules, "tdjson", raising=False)
    loads: list[Path | None] = []

    def load(path: Path | None) -> Any:
        loads.append(path)
        if path is None:  # the package: a module that loads the library when it is imported
            package = types.ModuleType("tdjson")
            package.__file__ = str(PACKAGE_FOLDER / "__init__.py")
            package.td_execute = binding.td_execute  # type: ignore[attr-defined]
            monkeypatch.setitem(sys.modules, "tdjson", package)
            return package
        tdjson._cache[str(Path(path).resolve())] = binding
        return binding

    monkeypatch.setattr(doctor, "load_library", load)
    return loads


#: Where the tdjson package of the `loader` fixture is.
PACKAGE_FOLDER = Path("site-packages") / "tdjson"


def two_libraries(root: Path) -> tuple[Path, Path]:
    return touch(root.parent / "tdlib-a" / "tdjson.dll"), touch(root.parent / "tdlib-b" / "tdjson.dll")


async def test_the_menu_check_never_loads_a_second_library(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, loader: list[Path | None]
) -> None:
    """The menu's session has loaded a TDLib library; the user points tdjson_path to another
    one and chooses *Check again*: the check loaded that one too, into the same process. It
    says instead when the new setting takes effect, and what the session has loaded."""
    root = healthy(tmp_path / "tgdl-py")
    first, second = two_libraries(root)
    write_config(root, api_id=API_ID, api_hash=API_HASH, tdjson_path=str(first))
    app = App(root=root, console=recording_console(140))

    def edit_then_check_again(message: str, choices: Any) -> str:
        write_config(root, api_id=API_ID, api_hash=API_HASH, tdjson_path=str(second))
        return "again"

    script = ScriptedPrompts(monkeypatch, [("select", edit_then_check_again), ("select", BACK)])
    await doctor_page(app)
    assert not script.answers
    assert loader == [first]  # the first check loaded it; the second one loaded nothing
    out = squeezed(app.console.export_text())
    assert (
        squeezed(
            f"{second} (tdjson_path in config.json) is used when tgdl is started again; this session has "
            f"loaded TDLib 1.8.72 (commit 13dc0eb122) from {first}, with the streaming patch."
        )
        in out
    )
    assert squeezed("warning TDLib library") in out and squeezed("Start tgdl again to use it") in out


async def test_the_menu_check_names_the_package_the_session_loaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, loader: list[Path | None]
) -> None:
    root = healthy(tmp_path / "tgdl-py")
    first, _ = two_libraries(root)
    doctor.load_library(None)  # the session started with the tdjson package
    write_config(root, api_id=API_ID, api_hash=API_HASH, tdjson_path=str(first))
    app = App(root=root, console=recording_console(140))
    ScriptedPrompts(monkeypatch, [("select", BACK)])
    await doctor_page(app)
    assert loader == [None]
    out = squeezed(app.console.export_text())
    assert (
        squeezed(
            f"is used when tgdl is started again; this session has loaded TDLib 1.8.72 (commit 13dc0eb122) "
            f"from the tdjson package ({PACKAGE_FOLDER}), with the streaming patch."
        )
        in out
    )


def test_the_command_line_checks_the_library_it_is_given(
    tmp_path: Path, captured: Console, loader: list[Path | None]
) -> None:
    """`tgdl doctor` is a process of its own: it loads what the settings name, as before."""
    root = healthy(tmp_path / "tgdl-py")
    first, second = two_libraries(root)
    doctor.load_library(first)
    write_config(root, api_id=API_ID, api_hash=API_HASH, tdjson_path=str(second))
    _, found = checks(root, captured)
    assert loader == [first, second]
    assert found["tdjson"]["level"] == "ok" and found["tdjson"]["data"]["path"] == str(second)


def test_the_stock_library(tmp_path: Path, captured: Console, binding: FakeBinding) -> None:
    binding.streaming = False
    root = healthy(tmp_path / "tgdl-py")
    code, found = checks(root, captured)
    assert code == 0  # it works; a warning says what it cannot do
    assert found["tdjson"]["level"] == "warning" and "the stock build" in found["tdjson"]["summary"]
    assert "build_tdjson.py" in found["tdjson"]["advice"] and found["tdjson"]["data"]["streaming"] is False
    write_config(root, api_id=API_ID, api_hash=API_HASH, destination="drive", parallel_parts=32)
    code, found = checks(root, captured)
    assert code == 1
    contradictions = [c for key, c in found.items() if key.startswith("configuration")]
    assert {c["level"] for c in contradictions} == {"problem", "warning"}
    text = json.dumps(contradictions)
    assert (
        "the TDLib library cannot stream" in text and "parallel_parts is 32" in text and "no effect" in text
    )


@pytest.mark.parametrize(("parts", "words"), [(0, "parallel_parts is 0"), (32, "more bring nothing")])
def test_parallel_parts_with_the_streaming_library(
    tmp_path: Path, captured: Console, binding: FakeBinding, parts: int, words: str
) -> None:
    code, found = checks(healthy(tmp_path / "tgdl-py", parallel_parts=parts), captured)
    assert code == 0
    (line,) = [c for key, c in found.items() if key.startswith("configuration")]
    assert line["level"] == "warning" and words in line["summary"]


def test_tgdl_tdjson_ignored_beside_tdjson_path(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TGDL_TDJSON", str(tmp_path / "other.dll"))
    _, found = checks(healthy(tmp_path / "tgdl-py", tdjson_path="lib/tdjson.dll"), captured)
    lines = [c for key, c in found.items() if key.startswith("configuration")]
    assert any("TGDL_TDJSON is set" in c["summary"] for c in lines)


def test_no_session_yet(tmp_path: Path, captured: Console, binding: FakeBinding) -> None:
    root = healthy(tmp_path / "tgdl-py")
    (root / "data" / "tdlib" / "db" / "td.binlog").unlink()
    code, found = checks(root, captured)
    assert code == 0 and found["session"]["level"] == "warning"
    assert "`tgdl login`" in found["session"]["advice"] and "import-session" in found["session"]["advice"]


def test_google_drive_half_set_up(tmp_path: Path, captured: Console, binding: FakeBinding) -> None:
    root = healthy(tmp_path / "tgdl-py")
    drive = root / "data" / "drive"
    (drive / "token.json").unlink()
    code, found = checks(root, captured)
    assert code == 0 and found["drive"]["level"] == "warning"
    assert found["drive"]["advice"] == "Run `tgdl drive login` (it opens the browser)."
    # With "destination": "drive" that is a problem.
    write_config(root, api_id=API_ID, api_hash=API_HASH, destination="drive")
    code, found = checks(root, captured)
    assert code == 1
    assert any(
        'destination is "drive"' in c["summary"] for k, c in found.items() if k.startswith("configuration")
    )
    # A client file of the wrong kind.
    (drive / "client_secret.json").write_text(json.dumps({"web": {"client_id": CLIENT_ID}}), "utf-8")
    code, found = checks(root, captured)
    assert found["drive"]["level"] == "problem" and "'Desktop app'" in found["drive"]["advice"]
    # Not set up at all: fine, as long as nothing goes to the drive.
    write_config(root, api_id=API_ID, api_hash=API_HASH)
    (drive / "client_secret.json").unlink()
    code, found = checks(root, captured)
    assert code == 0 and found["drive"]["level"] == "ok" and "not set up" in found["drive"]["summary"]


def test_drive_channels_without_a_drive_login(
    tmp_path: Path, captured: Console, binding: FakeBinding
) -> None:
    root = healthy(tmp_path / "tgdl-py")
    sample_library(root)  # Beta is on Google Drive
    (root / "data" / "drive" / "token.json").unlink()
    code, found = checks(root, captured)
    assert code == 1
    assert any(
        "1 channel send their files" in c["summary"]
        for k, c in found.items()
        if k.startswith("configuration")
    )
    assert found["library"]["level"] == "warning" and "`tgdl status`" in found["library"]["advice"]


def test_folders_that_cannot_be_written(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = healthy(tmp_path / "tgdl-py")
    real = doctor.writable

    def denied(folder: Path) -> tuple[bool, str]:
        return (False, "Access is denied") if folder.name == "data" else real(folder)

    monkeypatch.setattr(doctor, "writable", denied)
    code, found = checks(root, captured)
    assert code == 1 and found["data"]["level"] == "problem"
    assert (
        "cannot be written (Access is denied)" in found["data"]["summary"]
        and "--root" in found["data"]["advice"]
    )
    # An export "folder" that is a file.
    write_config(root, api_id=API_ID, api_hash=API_HASH, export_dir="downloads.txt")
    touch(root / "downloads.txt")
    code, found = checks(root, captured)
    assert found["export"]["level"] == "problem" and "is a file, not a folder" in found["export"]["summary"]


def refuse_new_entries(monkeypatch: pytest.MonkeyPatch, folder: Path) -> list[str]:
    """`folder` refuses new files and folders, as Windows does when the user has no right to
    write in it: creating one there raises `PermissionError`. Returns the paths tried."""
    tried: list[str] = []
    real_open, real_mkdir = os.open, os.mkdir

    def refused(path: Any) -> bool:
        if Path(path).parent != folder:
            return False
        tried.append(str(path))
        return True

    def open_(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if flags & os.O_CREAT and refused(path):
            raise PermissionError(13, "Access is denied", str(path))
        return real_open(path, flags, *args, **kwargs)

    def mkdir(path: Any, *args: Any, **kwargs: Any) -> None:
        if refused(path):
            raise PermissionError(13, "Access is denied", str(path))
        real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_)
    monkeypatch.setattr(os, "mkdir", mkdir)
    return tried


@pytest.mark.parametrize("missing", [False, True])
def test_a_folder_that_refuses_new_files_is_reported_at_once(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch, missing: bool
) -> None:
    """On Windows `tempfile.mkstemp` (and `mkdtemp`) take a refused name for one that is taken
    and try another, up to `tempfile.TMP_MAX` (2 147 483 647) times: `tgdl doctor` hung on an
    export folder the user may not write in. The bound here only keeps a regression finite."""
    import tempfile

    monkeypatch.setattr(tempfile, "TMP_MAX", 500)
    root = healthy(tmp_path / "tgdl-py")
    locked = tmp_path / "locked"
    locked.mkdir()
    export = locked / "export" if missing else locked
    write_config(root, api_id=API_ID, api_hash=API_HASH, export_dir=str(export))
    tried = refuse_new_entries(monkeypatch, locked)
    code, found = checks(root, captured)
    line = found["export"]
    assert code == 1 and line["level"] == "problem", line
    assert "Access is denied" in line["summary"] and len(tried) == 1, (line["summary"], len(tried))
    assert not list(locked.iterdir()) and not list(root.glob(".tgdl-doctor-*"))


def test_the_writability_probes_leave_nothing_behind(
    tmp_path: Path, captured: Console, binding: FakeBinding
) -> None:
    """An existing folder is probed with an empty file, a missing one with an empty folder in
    the nearest folder that exists (what tgdl creates there itself); both go at once."""
    root = healthy(tmp_path / "tgdl-py")
    shutil.rmtree(root / "export")
    write_config(root, api_id=API_ID, api_hash=API_HASH, export_dir=str(tmp_path / "new" / "export"))
    (tmp_path / "new").mkdir()
    _, found = checks(root, captured)
    assert found["export"]["level"] == "ok" and "does not exist yet" in found["export"]["summary"]
    assert found["data"]["level"] == "ok" and "(can be written)" in found["data"]["summary"]
    assert not list((tmp_path / "new").iterdir()) and not list(root.rglob(".tgdl-doctor-*"))


def test_a_project_folder_that_does_not_exist(
    tmp_path: Path, captured: Console, binding: FakeBinding
) -> None:
    code, found = checks(tmp_path / "nowhere", captured)
    assert code == 1 and found["root"]["level"] == "problem" and "--root" in found["root"]["advice"]


def test_path_length_on_windows(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(doctor, "WINDOWS", True)
    monkeypatch.setattr(doctor, "long_paths_enabled", lambda: False)
    root = healthy(tmp_path / "tgdl-py")
    _, found = checks(root, captured)
    # tmp_path is as long as the machine makes it (user name, pytest's counter).
    from tgdl.indexer.paths import MAX_PATH

    room = MAX_PATH - len(os.path.abspath(root / "export")) - doctor.CHANNEL_FOLDER_UNITS
    level = "ok" if room >= doctor.SHORT_PATHS else "warning" if room >= doctor.CRAMPED_PATHS else "problem"
    assert found["paths"]["level"] == level and "Windows long paths: off" in found["paths"]["summary"]
    assert f"leaves {room} for a channel's folders" in found["paths"]["summary"]
    deep = "D:/" + "/".join(["a-rather-long-folder-name"] * 6)  # ~160 characters
    write_config(root, api_id=API_ID, api_hash=API_HASH, export_dir=deep)
    _, found = checks(root, captured)
    assert found["paths"]["level"] in ("warning", "problem")
    assert "export_dir" in found["paths"]["advice"]
    deeper = "D:/" + "/".join(["a-rather-long-folder-name"] * 8)  # ~210 characters
    write_config(root, api_id=API_ID, api_hash=API_HASH, export_dir=deeper)
    code, found = checks(root, captured)
    assert code == 1 and found["paths"]["level"] == "problem"
    monkeypatch.setattr(doctor, "WINDOWS", False)
    _, found = checks(root, captured)
    assert "paths" not in found


def test_free_space(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = healthy(tmp_path / "tgdl-py")
    monkeypatch.setattr(space, "disk_volume", lambda path: space.Volume("v", 100 * 1024**2))
    code, found = checks(root, captured)
    assert code == 1 and found["space"]["level"] == "problem"
    assert "export folder and data folder: 100.0 MB free" in found["space"]["summary"]

    def unknown(path: Path) -> space.Volume:
        raise OSError(5, "the volume does not report its size")

    monkeypatch.setattr(space, "disk_volume", unknown)
    code, found = checks(root, captured)
    assert found["space"]["level"] == "warning" and "free space unknown" in found["space"]["summary"]


def test_the_session_lock(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = healthy(tmp_path / "tgdl-py")
    lock = FileLock(root / "data" / LOCK_FILE_NAME)
    assert lock.acquire({"pid": 4242, "command": "tgdl sync", "started": "2026-12-14 21:03:10"})
    try:
        monkeypatch.setattr(doctor, "process_alive", lambda pid: pid == 4242)
        code, found = checks(root, captured)
        assert code == 0 and found["lock"]["level"] == "warning"
        assert (
            "held by another tgdl (tgdl sync, process 4242, since 2026-12-14 21:03:10)"
            in found["lock"]["summary"]
        )
        assert found["lock"]["data"]["holder"] == {
            "pid": 4242,
            "command": "tgdl sync",
            "started": "2026-12-14 21:03:10",
        }
        monkeypatch.setattr(doctor, "process_alive", lambda pid: False)  # its line stayed: it crashed
        _, found = checks(root, captured)
        assert (
            found["lock"]["level"] == "ok"
            and "process 4242, which held it, has ended" in found["lock"]["summary"]
        )
    finally:
        lock.release()
    path = root / "data" / LOCK_FILE_NAME
    hold(path, {"pid": os.getpid(), "command": "tgdl menu", "started": "now"})
    try:
        _, found = checks(root, captured)
        assert found["lock"]["level"] == "ok" and found["lock"]["summary"].startswith(
            "held by this tgdl (tgdl menu"
        )
    finally:
        drop(path)


def test_unknown_keys_in_config_json(tmp_path: Path, captured: Console, binding: FakeBinding) -> None:
    code, found = checks(healthy(tmp_path / "tgdl-py", concurency=8, _comment="mine"), captured)
    assert code == 0 and found["config"]["level"] == "warning"
    assert found["config"]["data"]["unknown_keys"] == ["concurency"]


def test_hooks(tmp_path: Path, captured: Console, binding: FakeBinding) -> None:
    import sys

    root = healthy(tmp_path / "tgdl-py")
    _, found = checks(root, captured)
    assert found["hooks"]["level"] == "ok" and found["hooks"]["summary"] == "none configured."
    hooks = {"file": [sys.executable, "-c", "pass"], "sync": ["no-such-program-xyz", "--token", "s3cret-arg"]}
    write_config(root, api_id=API_ID, api_hash=API_HASH, hooks=hooks)
    code, found = checks(root, captured)
    line = found["hooks"]
    assert code == 1 and line["level"] == "problem"
    assert "sync (no-such-program-xyz)" in line["summary"] and "file" not in line["summary"]
    assert str(docref.HOOKS) in line["advice"] and "s3cret-arg" not in json.dumps(line)
    assert line["data"]["hooks"]["file"]["found"] is True


def test_hooks_are_found_where_tgdl_looks_for_them(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The doctor says a hook's program is there only when tgdl would start it: not a name
    found only in the current folder (tgdl never looks there; Windows' own search does), nor,
    on Windows, a script that is not a program (a .ps1 without its interpreter)."""
    import sys

    root = healthy(tmp_path / "tgdl-py")
    here = tmp_path / "cwd"
    here.mkdir()
    name = "only-here-tool.cmd" if sys.platform == "win32" else "only-here-tool"
    (here / name).write_text("echo\n")
    (here / name).chmod(0o755)
    monkeypatch.chdir(here)
    script = tmp_path / "notify.ps1"
    script.write_text("x")
    hooks = {"file": ["only-here-tool"], "sync": [str(script)] if sys.platform == "win32" else None}
    write_config(root, api_id=API_ID, api_hash=API_HASH, hooks=hooks)
    code, found = checks(root, captured)
    line = found["hooks"]
    assert code == 1 and line["level"] == "problem"
    assert line["data"]["hooks"]["file"]["found"] is False
    if sys.platform == "win32":
        assert line["data"]["hooks"]["sync"]["found"] is False


def test_a_console_that_cannot_show_unicode() -> None:
    class Cp1252(io.StringIO):
        encoding = "cp1252"
        errors = "replace"

        def isatty(self) -> bool:
            return True

    console = Console(file=io.StringIO(), width=120, force_terminal=True, color_system="standard")
    line = doctor.terminal_check(console, Cp1252(), Cp1252())
    assert (
        line.level is Level.WARNING
        and "replaced by ?" in line.summary
        and "PYTHONIOENCODING=utf-8" in line.advice
    )
    narrow = Console(
        file=io.StringIO(), width=60, force_terminal=True, color_system="standard", legacy_windows=False
    )

    class Utf8(Cp1252):
        encoding = "utf-8"

    assert doctor.terminal_check(narrow, Utf8(), Utf8()).advice == "Make the window wider."
    redirected = doctor.terminal_check(Console(file=io.StringIO(), width=100), io.StringIO(), io.StringIO())
    assert redirected.level is Level.OK and "not a terminal" in redirected.summary


def test_doctor_and_its_help_work_when_everything_is_broken(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "broken"
    root.mkdir()
    (root / "config.json").write_text("\x00\xff not even text", "latin-1")
    (root / "data").write_text("a file where the data folder should be", "utf-8")
    monkeypatch.setenv("TGDL_ROOT", str(root))

    def missing(path: Any) -> Any:
        raise ImportError("No module named 'tdjson'")

    monkeypatch.setattr(doctor, "load_library", missing)
    with pytest.raises(SystemExit) as stop:
        cli.main(["doctor", "--help"])
    assert stop.value.code == 0
    assert cli.main(["doctor"]) == 1
    out = captured.export_text()
    assert "Traceback" not in out and "problem  config.json" in out and "problem  Data folder" in out
    assert "problem  TDLib library" in out


def test_a_check_that_fails_is_one_line_and_the_others_stay(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One check that raises used to replace the whole report with one "a check failed" line."""

    def broken(facts: Any) -> Any:
        raise RuntimeError(f"broken while looking at {API_HASH}")

    monkeypatch.setattr(doctor, "hooks_check", broken)
    code, found = checks(healthy(tmp_path / "tgdl-py"), captured)
    assert code == 1 and {"python", "credentials", "tdjson", "lock", "library", "terminal"} <= set(found)
    line = found["hooks"]
    assert line["level"] == "problem" and line["title"] == "Hooks"
    assert "could not be checked (RuntimeError: broken while looking at (hidden))" in line["summary"]
    others = {key: c["level"] for key, c in found.items() if key not in ("hooks", "paths")}  # paths: tmp_path
    assert set(others.values()) == {"ok"}, others


def test_a_damaged_drive_login_file(tmp_path: Path, captured: Console, binding: FakeBinding) -> None:
    """A token.json whose expiry is not a number made `TokenStore.load` raise: the doctor
    showed one "a check failed" line instead of its report."""
    root = healthy(tmp_path / "tgdl-py")
    token = {"refresh_token": REFRESH, "expires_at": "soon"}
    (root / "data" / "drive" / "token.json").write_text(json.dumps(token), "utf-8")
    code, found = checks(root, captured)
    assert {"python", "credentials", "tdjson", "lock", "library", "terminal"} <= set(found)
    assert found["drive"]["level"] == "warning" and "not logged in" in found["drive"]["summary"]
    assert found["drive"]["advice"] == "Run `tgdl drive login` (it opens the browser)."
    assert code == 0 and REFRESH not in json.dumps(found)


@pytest.mark.parametrize("pid", ["parent", 2**40])
def test_a_lock_line_left_by_a_tgdl_that_crashed(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch, pid: Any
) -> None:
    """A tgdl that is killed leaves its line in data/tgdl.lock, and Windows soon gives its
    process id to another program: the lock is free all the same, which only the lock itself
    can tell. A damaged line with a process id beyond 32 bits made the check raise."""
    monkeypatch.setattr(doctor, "process_alive", PROCESS_ALIVE)
    root = healthy(tmp_path / "tgdl-py")
    pid = os.getppid() if pid == "parent" else pid  # a live process that is no tgdl
    holder = {"pid": pid, "command": "tgdl menu", "started": "2026-12-01 10:00:00"}
    (root / "data" / LOCK_FILE_NAME).write_text(json.dumps(holder), "utf-8")
    code, found = checks(root, captured)
    line = found["lock"]
    assert code == 0 and line["level"] == "ok" and line["summary"].startswith("free"), line
    # The same line while the lock is held (here by this process, through another handle).
    lock = FileLock(root / "data" / LOCK_FILE_NAME)
    assert lock.acquire({**holder, "pid": os.getppid()}), "the lock really was free"
    try:
        _, found = checks(root, captured)
        assert found["lock"]["level"] == "warning" and "held by another tgdl" in found["lock"]["summary"]
    finally:
        lock.release()


# ─── Online ───────────────────────────────────────────────────


class Store:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def account(self) -> RemoteAccount:
        if self.error is not None:
            raise self.error
        return RemoteAccount(name="Me", email="me@example.com", limit=15 * 1024**3, usage=1024**3)

    async def close(self) -> None:
        return None


def online_app(root: Path, store: Store | None = None, *, streaming: bool = False) -> FakeApp:
    app = FakeApp(make_settings(root), FakeApi(chats("A")), console=recording_console(100))

    async def supports_remote_read() -> bool:
        return streaming

    app.fake_api.supports_remote_read = supports_remote_read  # type: ignore[method-assign]

    async def remote_store() -> Any:
        return store or Store()

    app.remote_store = remote_store  # type: ignore[method-assign]
    return app


async def test_online_when_everything_works(
    tmp_path: Path, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = online_app(healthy(tmp_path / "tgdl-py"))
    ScriptedPrompts(monkeypatch)  # no question may be asked
    code = await doctor_command(app, DoctorOptions(online=True))
    out = app.console.export_text()
    assert code == 0
    assert "Online checks: connecting to Telegram" in out
    assert "logged in." in out and "Test User" not in out and "tester" not in out
    assert "the stock build" in out  # the fake API's library does not stream: confirmed online
    assert "logged in; 14.0 GB free." in out and "me@example.com" not in out
    assert app.clients and app.clients[0].starts == 1


async def test_online_when_another_tgdl_is_running(tmp_path: Path, binding: FakeBinding) -> None:
    root = healthy(tmp_path / "tgdl-py")
    app = online_app(root)
    lock = FileLock(root / "data" / LOCK_FILE_NAME)
    assert lock.acquire({"pid": 4242, "command": "tgdl sync", "started": "2026-12-14 21:03:10"})
    try:
        app.console = recording_console(100)
        code = await doctor_command(app, DoctorOptions(online=True, json=True))
    finally:
        lock.release()
    document = json.loads(app.console.export_text())
    line = next(c for c in document["checks"] if c["id"] == "telegram")
    assert line["level"] == "warning" and line["online"] and line["data"]["busy"] is True
    assert "busy: another tgdl is using the session (tgdl sync, process 4242" in line["summary"]
    assert code == 0 and not app.clients  # busy is a line, not a failure; nothing was started


async def test_online_when_the_session_is_not_logged_in(
    tmp_path: Path, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ui_fakes import FakeClient

    class LoggedOut(FakeClient):
        async def start(self, auth: Any) -> None:
            self.starts += 1
            await auth.phone_number()  # TDLib asks for a login

    app = online_app(healthy(tmp_path / "tgdl-py"))
    monkeypatch.setattr(app, "_new_client", lambda settings: LoggedOut())
    ScriptedPrompts(monkeypatch)  # a question would fail the test
    code = await doctor_command(app, DoctorOptions(online=True))
    out = app.console.export_text()
    assert code == 1
    assert "the session is not logged in (or the login expired)" in out and "Run `tgdl login`." in out
    assert not app.connected


@pytest.mark.parametrize(
    ("error", "level", "words"),
    [
        (RemoteAuthError("invalid_grant"), "problem", "the saved login no longer works"),
        (RemoteUnavailableError("timed out"), "warning", "could not be reached: timed out"),
    ],
)
async def test_online_google_drive(
    tmp_path: Path, binding: FakeBinding, error: Exception, level: str, words: str
) -> None:
    app = online_app(healthy(tmp_path / "tgdl-py"), Store(error))
    await doctor_command(app, DoctorOptions(online=True, json=True))
    document = json.loads(app.console.export_text())
    line = next(c for c in document["checks"] if c["id"] == "drive-online")
    assert line["level"] == level and words in line["summary"]


async def test_a_drive_login_that_no_longer_works_is_said_once(tmp_path: Path, binding: FakeBinding) -> None:
    """The line quoted the login's own error inside its own: "the saved login no longer works
    (The saved drive login no longer works (Authorization refused (...)). Run `tgdl drive login`
    again.)", and its next step said to run `tgdl drive login` again. One sentence, its reason,
    then the step."""
    from drive.drive_fakes import SCOPE, FakeDrive  # tests/drive
    from tgdl.remote.oauth import Token, TokenStore

    with FakeDrive() as drive:
        (tmp_path / "drive").mkdir()
        store = drive.client(tmp_path / "drive", logged_in=False)
        TokenStore(tmp_path / "drive" / "token.json").save(Token("", "revoked", 0.0, SCOPE))  # expired
        app = online_app(healthy(tmp_path / "tgdl-py"), store)  # type: ignore[arg-type]
        await doctor_command(app, DoctorOptions(online=True, json=True))
    line = next(c for c in json.loads(app.console.export_text())["checks"] if c["id"] == "drive-online")
    assert line["summary"] == (
        "the saved login no longer works: Authorization refused (invalid_grant: Token has been expired or "
        "revoked.)."
    )
    assert line["advice"].startswith("Run `tgdl drive login` again; with the app in Testing, Google ends")


async def test_online_without_credentials(tmp_path: Path, binding: FakeBinding) -> None:
    root = tmp_path / "fresh"
    root.mkdir()
    app = online_app(root)
    code = await doctor_command(app, DoctorOptions(online=True, json=True))
    document = json.loads(app.console.export_text())
    line = next(c for c in document["checks"] if c["id"] == "telegram")
    assert line["level"] == "warning" and "not checked" in line["summary"] and not app.clients
    assert code == 1  # the credentials line offline


def test_online_drive_check_with_a_malformed_telegram_credential(
    tmp_path: Path, captured: Console, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Drive check loads the settings, which read the Telegram credentials: a malformed
    api_id made its line "could not be reached: ConfigError: Invalid api_id ...". Telegram is
    not checked (the credentials line says why); the drive is."""
    root = healthy(tmp_path / "tgdl-py")
    monkeypatch.setenv("TGDL_API_ID", f"{API_ID}x")
    monkeypatch.setenv("TGDL_API_HASH", API_HASH)
    monkeypatch.setattr(App, "_new_store", lambda self, settings: Store())
    _, found = checks(root, captured, "--online")
    assert found["telegram"]["summary"].startswith("not checked")
    drive = found["drive-online"]
    assert (drive["level"], drive["summary"]) == ("ok", "logged in; 14.0 GB free.")


async def test_online_json_has_the_document_alone_on_stdout(
    tmp_path: Path, binding: FakeBinding, capsys: pytest.CaptureFixture[str]
) -> None:
    app = online_app(healthy(tmp_path / "tgdl-py"))
    await doctor_command(app, DoctorOptions(online=True, json=True))
    document = json.loads(app.console.export_text())  # "Connecting to Telegram…" is not in it
    assert document["online"] is True and any(c["online"] for c in document["checks"])
    assert "Connecting to Telegram" in capsys.readouterr().err


async def test_online_report_names_no_one(
    tmp_path: Path, binding: FakeBinding, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report is what people paste when they ask for help: `--online` said "logged in as
    Ana Personal (@ana_personal)" and "logged in as <e-mail>", and `--json` carried the name in
    `data`. It says that the login works, and the free space of the drive."""
    from ui_fakes import FakeClient

    class Account(FakeClient):
        async def invoke(self, request: dict[str, Any], timeout: float | None = 60) -> dict[str, Any]:
            assert request.get("@type") == "getMe"
            return {
                "@type": "user",
                "id": 777001234,
                "first_name": "Ana",
                "last_name": "Personal",
                "phone_number": "5511987654321",
                "usernames": {"active_usernames": ["ana_personal"]},
            }

    class PersonalStore(Store):
        async def account(self) -> RemoteAccount:
            return RemoteAccount(name="Ana Drive", email="ana.personal@example.com", limit=15 * 1024**3)

    personal = ("Ana", "Personal", "ana_personal", "777001234", "5511987654321", "ana.personal@example.com")
    outputs = []
    lines = {}
    for as_json in (False, True):
        app = online_app(healthy(tmp_path / f"json-{as_json}"), PersonalStore())
        monkeypatch.setattr(app, "_new_client", lambda settings: Account())
        assert await doctor_command(app, DoctorOptions(online=True, json=as_json)) == 0
        outputs.append(out := app.console.export_text())
        if as_json:
            lines = {c["id"]: c for c in json.loads(out)["checks"] if c["online"]}
    for value in personal:
        assert not [out for out in outputs if value in out], value
    assert "Telegram (online)" in outputs[0] and "logged in." in outputs[0]
    assert "logged in; 15.0 GB free." in outputs[0]
    assert lines["telegram"]["summary"] == "logged in." and lines["telegram"]["data"] == {"logged_in": True}
    assert lines["drive-online"]["summary"] == "logged in; 15.0 GB free."
    assert lines["drive-online"]["data"] == {"logged_in": True, "free_bytes": 15 * 1024**3}


# ─── No secret anywhere ───────────────────────────────────────


def test_no_secret_in_any_output(
    tmp_path: Path,
    captured: Console,
    binding: FakeBinding,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import asyncio

    caplog.set_level(logging.DEBUG)
    root = healthy(tmp_path / "tgdl-py")
    sample_library(root)
    outputs = []
    for args in (
        ["-v", "doctor"],
        ["doctor", "--json"],
        ["-v", "status"],
        ["status", "--json"],
        ["status", "Beta"],
    ):
        cli.main(["--root", str(root), *args])
        outputs.append(captured.export_text(clear=True))
    for as_json in (False, True):
        app = online_app(root)
        asyncio.run(app.run(lambda a, j=as_json: doctor_command(a, DoctorOptions(online=True, json=j))))
        outputs.append(app.console.export_text())
    # A credential that is not valid is quoted by the configuration's own error message.
    write_config(root, api_id=f"{API_ID}x", api_hash=API_HASH)
    cli.main(["--root", str(root), "-v", "doctor"])
    outputs.append(captured.export_text(clear=True))
    std = capsys.readouterr()
    everything = "\n".join([*outputs, std.out, std.err, caplog.text])
    for secret in (*SECRETS, f"{API_ID}x"):
        assert secret not in everything, secret
    assert "Credentials" in everything and "logged in; 14.0 GB free." in everything


# ─── The menu ─────────────────────────────────────────────────


async def test_settings_page_opens_the_doctor_and_goes_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, binding: FakeBinding
) -> None:
    app = online_app(healthy(tmp_path / "tgdl-py"))
    script = ScriptedPrompts(
        monkeypatch,
        [
            ("select", "doctor"),  # Settings: check this installation
            ("select", "online"),  # the doctor page: the online checks too
            ("select", PromptBack),  # Esc: back to Settings
            ("select", "doctor"),
            ("select", BACK),
            ("select", BACK),  # Settings: back to the main menu
        ],
    )
    await settings_info(app)
    assert not script.answers
    out = app.console.export_text()
    assert "api_hash" in out and "Check this installation" in str(script.calls[0][2][1].title)
    assert "No problem" in out and "logged in." in out and "Test User" not in out
    assert app._auth_handler().__class__.__name__ == "QuestionaryAuth"  # its own login questions again


async def test_settings_page_with_a_broken_config_still_offers_the_doctor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, binding: FakeBinding
) -> None:
    root = tmp_path / "tgdl-py"
    write_config(root, api_id=API_ID, api_hash=API_HASH, concurrency=0)
    app = App(root=root, console=recording_console(100))
    script = ScriptedPrompts(monkeypatch, [("select", "doctor"), ("select", BACK), ("select", BACK)])
    await settings_info(app)
    assert not script.answers
    out = app.console.export_text()
    assert "Configuration problem: Invalid concurrency" in out
    assert "problem  config.json" in out and str(API_ID) not in out


def test_the_json_holds_no_half_surrogate_pair(
    tmp_path: Path, captured: Console, binding: FakeBinding
) -> None:
    """A project folder whose name holds half a surrogate pair (Windows takes it; elsewhere it
    is a name that is not UTF-8) was written as "\\udcff" into `--json`, which strict JSON
    parsers refuse: it becomes U+FFFD, as in the hooks' documents."""
    try:
        root = healthy(tmp_path / "tgdl \udcff")
    except (OSError, UnicodeError):
        pytest.skip("this file system takes no such name")
    captured.export_text(clear=True)
    run(root, "--json")
    document = json.loads(captured.export_text())
    assert not has_lone_surrogate(document)
    paths = {c["id"]: c["data"].get("path") for c in document["checks"]}
    assert paths["root"] == str(root.resolve()).replace("\udcff", "\ufffd")


def test_hostile_paths(tmp_path: Path, captured: Console, binding: FakeBinding) -> None:
    root = healthy(tmp_path / "a[bold]b [link=x] [")  # Windows allows no "/" in a name
    assert run(root) == 0
    out = captured.export_text()
    assert "a[bold]b [link=x] [" in "".join(line.strip() for line in out.splitlines())
    _, found = checks(root, captured)
    assert found["root"]["data"]["path"] == str(root.resolve())
