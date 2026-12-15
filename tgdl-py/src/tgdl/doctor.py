"""`tgdl doctor`: whether this installation can work, and what exactly to do when it cannot.

Each check is a small function that looks at one thing and returns a `Check`: a level (ok,
warning, problem), one sentence of what it found and what that means, and the exact next
step. The offline checks (`offline_checks`) never connect, never take the session lock and
never change anything: the only things written are the empty file (or folder) that tells
whether a folder can be written, removed at once. They never raise either: a broken installation —
no config.json, an unreadable one, missing folders, a missing library — is what they are for,
so a check that cannot look says so on its line.

`online_checks` (`tgdl doctor --online`) adds what needs Telegram or Google Drive: whether the
session is still logged in, whether the library streams, whether the Drive login still works.
It takes the session lock like every command that uses Telegram ("busy" is a line, not a
failure), never asks a question and never opens the browser.

No secret is part of a check's text: credentials are "set", "missing" or "still the example
value", and every text goes through `redact` with the secrets found on the disk, as a guard.
Nor is anything that names the person, in a text or in `data`: the report is what people paste
when they ask for help, so the online lines say "logged in", never the account's name,
username, phone number or e-mail address (`tgdl login` and `tgdl drive status` show the
account). Paths are shown as they are, the user's name in a home folder included: the advice
needs them. No terminal here: `tgdl.ui.flows.doctor` shows the checks.
"""

from __future__ import annotations

import contextlib
import ctypes
import importlib.util
import json
import os
import platform
import re
import secrets
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, TextIO

from tgdl import __version__, docref
from tgdl.config import (
    CONFIG_FILE_NAME,
    DEFAULT_PARALLEL_PARTS,
    DESTINATION_DRIVE,
    ENV_API_HASH,
    ENV_API_ID,
    ENV_ROOT,
    ConfigError,
    Settings,
    default_root,
    load_settings,
)
from tgdl.ops import space

if TYPE_CHECKING:
    from rich.console import Console

    from tgdl.app import App
    from tgdl.library import Library

SCHEMA = "tgdl-doctor/1"
#: Placeholder credentials of `config.example.json` (also read from the file itself).
EXAMPLE_API_ID = 1234567
EXAMPLE_API_HASH = "0123456789abcdef0123456789abcdef"
#: Free space below which a volume is a problem / a warning.
LOW_SPACE = 500 * 1024**2
LITTLE_SPACE = 5 * 1024**3
#: Characters a channel folder adds to the export folder's path (`\-1001234567890`).
CHANNEL_FOLDER_UNITS = 16
#: Room left for folders and file names below which names get shortened a lot / at all.
CRAMPED_PATHS = 40
SHORT_PATHS = 120
#: The TDLib database file of a session (`data/tdlib/db/td.binlog`).
SESSION_FILE = "td.binlog"
#: Part requests TDLib serves at a time: more `parallel_parts` bring nothing.
TDLIB_PARTS = 16
#: Replaces a secret that would have been shown.
HIDDEN = "(hidden)"

WINDOWS = sys.platform == "win32"


class Level(StrEnum):
    OK = "ok"
    WARNING = "warning"
    PROBLEM = "problem"


@dataclass(frozen=True, slots=True)
class Check:
    """One line of the checklist."""

    id: str  # stable key for scripts: "python", "config", "tdjson", ...
    title: str
    level: Level
    #: What was found and what it means, in one sentence.
    summary: str
    #: The exact next step ("" when there is nothing to do).
    advice: str = ""
    #: Facts for `--json` (paths, versions, sizes): never a secret.
    data: Mapping[str, Any] = field(default_factory=dict)
    online: bool = False


def _check(id_: str, title: str, level: Level, summary: str, advice: str = "", /, **data: Any) -> Check:
    return Check(id_, title, level, summary, advice, data)


# ─── What the checks look at ──────────────────────────────────


@dataclass
class Facts:
    """The installation as found on the disk, read once for every check."""

    root: Path
    #: How the root was chosen: "--root", "TGDL_ROOT" or "auto-detected".
    root_origin: str
    config_path: Path
    #: The object stored in config.json (None: no file, or `config_error`).
    config: dict[str, Any] | None
    #: Why config.json cannot be used ("" when it can, or there is none).
    config_error: str
    #: The settings of config.json, or the defaults when it cannot be used.
    settings: Settings
    secrets: tuple[str, ...] = ()
    #: What `probe_library` found (filled by `tdjson_check`).
    library: LibraryProbe | None = None
    #: The downloaded channels (filled by `library_check`).
    channels: Library | None = None
    #: Run inside a tgdl session (the menu's page): no second TDLib library (`probe_library`).
    session: bool = False


def _json_object(path: Path) -> tuple[dict[str, Any] | None, str]:
    """The JSON object in `path` and "", or None and why not ("" when there is no file)."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None, ""
    except OSError as exc:
        return None, f"{path} cannot be read ({exc.strerror or type(exc).__name__})."
    except ValueError:
        return None, f"{path} is not UTF-8 text."
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        return None, f"{path} is not valid JSON (line {exc.lineno}, column {exc.colno}: {exc.msg})."
    if not isinstance(data, dict):
        return None, f"{path} must hold a JSON object, not {type(data).__name__}."
    return data, ""


def _strings(value: Any) -> Iterable[str]:
    """Every value in `value` as a text could show it: an error message quotes a value of the
    wrong type as it is (`got [1234567]`, `got 1234567.0`)."""
    if isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, float) and value.is_integer():
        yield from (repr(value), str(int(value)))
    elif isinstance(value, str | int | float) and not isinstance(value, bool):
        yield str(value)


def _secrets(root: Path, config: Mapping[str, Any] | None, settings: Settings) -> tuple[str, ...]:
    """Every credential and token value on the disk or in the environment, to keep out of
    the texts (`redact`)."""
    found: set[str] = set()
    for key in (ENV_API_ID, ENV_API_HASH):
        found.add(os.environ.get(key, "").strip())
    legacy = _json_object(root.parent / CONFIG_FILE_NAME)[0] or {}
    for source, keys in ((config or {}, ("api_id", "api_hash")), (legacy, ("apiId", "apiHash"))):
        for key in keys:
            found.update(_strings(source.get(key)))
    for path in (settings.drive_client_path, settings.drive_token_path):
        found.update(_strings(_json_object(path)[0] or {}))
    examples = {str(EXAMPLE_API_ID), EXAMPLE_API_HASH}
    return tuple(sorted((s for s in found if len(s) >= 4 and s not in examples), key=len, reverse=True))


def redact(text: str, secrets: Sequence[str]) -> str:
    for secret in secrets:
        text = text.replace(secret, HIDDEN)
    return text


def gather(root: Path | None = None) -> Facts:
    """Read the installation: the root, config.json and the settings it gives. Never raises
    for a broken configuration: the defaults stand in and `config_error` says why."""
    if root is not None:
        origin = "--root"
    elif os.environ.get(ENV_ROOT, "").strip():
        origin = ENV_ROOT
    else:
        origin = "auto-detected"
    try:
        resolved = (Path(root).expanduser() if root is not None else default_root()).resolve()
    except OSError:
        resolved = Path(root or ".").absolute()
    config_path = resolved / CONFIG_FILE_NAME
    config, error = _json_object(config_path)
    try:
        settings = load_settings(resolved, require_credentials=False, read_credentials=False)
    except (ConfigError, OSError, ValueError) as exc:
        error = error or str(exc)
        settings = Settings(
            api_id=0, api_hash="", root=resolved, data_dir=resolved / "data", export_dir=resolved / "export"
        )
    facts = Facts(resolved, origin, config_path, config, error, settings)
    facts.secrets = _secrets(resolved, config, settings)
    return facts


# ─── Small probes (module functions: tests replace them) ──────


def _probe_names(folder: Path) -> Iterable[Path]:
    """A few names for the probes of `writable` and `can_create_folder`, one at a time: only
    a name that is taken is tried again. `tempfile` cannot be used: on Windows it takes the
    refusal of a folder the user may not write in for a taken name and tries again, up to
    two billion times."""
    for _ in range(3):
        yield folder / f".tgdl-doctor-{os.getpid()}-{secrets.token_hex(4)}"


def writable(folder: Path) -> tuple[bool, str]:
    """Whether a file can be created in `folder` (an existing one): an empty temporary file
    is created and removed at once (on Windows the system removes it when it is closed).
    `os.access` cannot tell on Windows, where access rules are not file attributes."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_TEMPORARY", 0)
    for path in _probe_names(folder):
        try:
            handle = os.open(path, flags, 0o600)
        except FileExistsError:
            continue
        except OSError as exc:
            return False, exc.strerror or type(exc).__name__
        os.close(handle)
        with contextlib.suppress(OSError):
            os.unlink(path)
        return True, ""
    return False, "no temporary file could be named"


def can_create_folder(parent: Path) -> tuple[bool, str]:
    """Whether a folder can be created in `parent` (an existing one), as tgdl creates a data or
    export folder that does not exist yet: an empty folder is made and removed at once. (The
    root of a Windows system drive lets users create folders, not files.)"""
    for path in _probe_names(parent):
        try:
            os.mkdir(path)
        except FileExistsError:
            continue
        except OSError as exc:
            return False, exc.strerror or type(exc).__name__
        with contextlib.suppress(OSError):
            os.rmdir(path)
        return True, ""
    return False, "no temporary folder could be named"


def long_paths_enabled() -> bool | None:
    """Windows' `LongPathsEnabled` switch (None elsewhere, or when it cannot be read)."""
    if not WINDOWS:
        return None
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            value, _ = winreg.QueryValueEx(key, "LongPathsEnabled")
    except OSError:
        return False
    return bool(value)


def process_alive(pid: int) -> bool | None:
    """Whether a process with this id is running; None when that cannot be told. Never
    signals the process (on Windows `os.kill` would end it)."""
    if not 0 < pid < 2**31:  # no process has such an id: the line is damaged
        return None
    if sys.platform == "win32":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            error = ctypes.get_last_error()
            return True if error == 5 else False if error == 87 else None  # access denied / no such process
        try:
            code = ctypes.c_ulong()
            if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
                return None
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return None
    return True


def lock_taken(path: Path) -> bool | None:
    """Whether a process holds the lock of `path` (`tgdl.store.lock`) now; None when that
    cannot be told. The lock is tried without waiting on a handle that only reads, and given
    back at once: nothing is written. (A tgdl that tried to take it in that very instant
    would find it busy, which is why it is only tried when the line about the holder names a
    process that is running.)"""
    from tgdl.store.lock import _BUSY_ERRNOS, _lock, _unlock

    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        return None
    try:
        try:
            _lock(fd)
        except OSError as exc:
            return True if exc.errno in _BUSY_ERRNOS else None
        with contextlib.suppress(OSError):
            _unlock(fd)
        return False
    finally:
        os.close(fd)


def load_library(path: Path | None) -> Any:
    """The TDLib JSON binding, as the client loads it (`tgdl.tdlib.tdjson.load_binding`)."""
    from tgdl.tdlib.tdjson import load_binding

    return load_binding(path)


# ─── The TDLib library ────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class LibraryProbe:
    """What the TDLib library says about itself, without a client or a connection."""

    #: Where it is, and who said so ("tdjson_path in config.json", "TGDL_TDJSON", "the tdjson package").
    path: str
    origin: str
    loaded: bool = False
    #: Why it could not be loaded.
    error: str = ""
    #: What failed: "missing", "folder", "package", "load"; "restart": another one is loaded.
    failure: str = ""
    version: str = ""
    commit: str = ""
    #: Whether it has `readFileRemotePart` (the tdlib-stream patch); None: could not tell.
    streaming: bool | None = None
    #: In a session (failure "restart"): the library it loaded, which is asked instead.
    in_use: LibraryProbe | None = None


#: How `loaded_libraries` names the tdjson package.
PACKAGE = "the tdjson package"


def loaded_libraries() -> dict[str, Any]:
    """The TDLib libraries this process has loaded, and their bindings: the files
    `load_binding` loaded (its cache, by resolved path) and the tdjson package once it is
    imported (`PACKAGE`). Nothing is loaded to find out."""
    from tgdl.tdlib import tdjson

    with tdjson._cache_lock:
        found: dict[str, Any] = dict(tdjson._cache)
    package = sys.modules.get("tdjson")
    if package is not None:
        found[PACKAGE] = package
    return found


def _execute(binding: Any, request: Mapping[str, Any]) -> dict[str, Any]:
    raw = binding.td_execute(json.dumps(request).encode("utf-8"))
    value = json.loads(raw) if raw else {}
    return value if isinstance(value, dict) else {}


def _package_folder() -> str:
    """The folder of the tdjson package ("" when it is not installed). Nothing is imported."""
    location = getattr(sys.modules.get("tdjson"), "__file__", None)
    if not location:
        try:
            spec = importlib.util.find_spec("tdjson")
        except (ImportError, ValueError):  # ValueError: a module that says nothing of itself
            spec = None
        location = spec.origin if spec is not None else None
    return str(Path(location).parent) if location else ""


def probe_library(settings: Settings, *, session: bool = False) -> LibraryProbe:
    """Load the library the client would use and ask it, through TDLib's synchronous
    `td_execute` (no client, no database, no network), for its version and whether it knows
    `readFileRemotePart`: TDLib reads the request's type before anything else, so a build
    without the patch answers "Unknown class" and a patched one "can't be executed
    synchronously". TDLib's log is silenced while it is asked, then set back.

    `session`: run inside a tgdl session (the menu), which has a library loaded for good once
    it has one. Another one is never loaded beside it: when the settings name another library,
    that is all the probe says of it (failure "restart"), and the loaded one is asked
    (`in_use`)."""
    env_path = os.environ.get("TGDL_TDJSON", "").strip()
    explicit: Path | None = None
    if settings.tdjson_path is not None:
        explicit, path, origin = settings.tdjson_path, str(settings.tdjson_path), "tdjson_path in config.json"
    elif env_path:
        explicit, path, origin = Path(env_path), env_path, "the TGDL_TDJSON environment variable"
    else:
        path, origin = _package_folder() or "(not installed)", PACKAGE
    if explicit is not None and explicit.expanduser().is_dir():
        return LibraryProbe(path, origin, error="a folder", failure="folder")
    if session and (loaded := loaded_libraries()):
        try:
            key = str(explicit.expanduser().resolve()) if explicit is not None else PACKAGE
            there = explicit.expanduser().is_file() if explicit is not None else bool(_package_folder())
        except (OSError, RuntimeError):
            key, there = path, False  # what cannot be looked at is not loaded either
        if key not in loaded and there:
            name, binding = next(iter(loaded.items()))
            where, by = (_package_folder(), PACKAGE) if name == PACKAGE else (name, "")
            return LibraryProbe(path, origin, failure="restart", in_use=_ask(binding, where, by))
    try:
        binding = load_library(settings.tdjson_path)
    except FileNotFoundError as exc:
        return LibraryProbe(path, origin, error=str(exc), failure="missing")
    except ImportError as exc:
        return LibraryProbe(path, origin, error=str(exc), failure="package")
    except Exception as exc:  # a library of another system, or not a TDLib library at all
        return LibraryProbe(path, origin, error=f"{type(exc).__name__}: {exc}", failure="load")
    return _ask(binding, path, origin)


def _ask(binding: Any, path: str, origin: str) -> LibraryProbe:
    """What a loaded library says of itself (`probe_library`)."""
    try:
        level = _execute(binding, {"@type": "getLogVerbosityLevel"}).get("verbosity_level")
        _execute(binding, {"@type": "setLogVerbosityLevel", "new_verbosity_level": 0})
        try:
            version = str(_execute(binding, {"@type": "getOption", "name": "version"}).get("value") or "")
            commit = str(_execute(binding, {"@type": "getOption", "name": "commit_hash"}).get("value") or "")
            answer = _execute(
                binding, {"@type": "readFileRemotePart", "file_id": 0, "offset": 0, "count": 4096}
            )
        finally:
            if isinstance(level, int):
                _execute(binding, {"@type": "setLogVerbosityLevel", "new_verbosity_level": level})
    except Exception as exc:
        return LibraryProbe(path, origin, loaded=True, error=f"{type(exc).__name__}: {exc}")
    message = str(answer.get("message") or "").lower()
    streaming: bool | None = None
    if "unknown class" in message:
        streaming = False
    elif answer.get("@type") == "error" and "synchronously" in message:
        streaming = True
    return LibraryProbe(path, origin, loaded=True, version=version, commit=commit, streaming=streaming)


# ─── The checks ───────────────────────────────────────────────


def python_check(facts: Facts) -> Check:
    info = sys.version_info
    version = f"{info.major}.{info.minor}.{info.micro}"
    bits = 64 if sys.maxsize > 2**32 else 32
    summary = f"Python {version} ({bits}-bit) at {sys.executable}; tgdl {__version__}."
    data = {"version": version, "bits": bits, "executable": sys.executable, "tgdl": __version__}
    if info < (3, 12):
        return _check(
            "python",
            "Python",
            Level.PROBLEM,
            summary + " tgdl needs Python 3.12 or newer.",
            f"Install Python 3.12 or newer and run `uv sync` in {facts.root} ({docref.REQUIREMENTS}).",
            **data,
        )
    return _check("python", "Python", Level.OK, summary, **data)


def root_check(facts: Facts) -> Check:
    root = facts.root
    data = {"path": str(root), "origin": facts.root_origin}
    how = {
        "--root": "given with --root",
        ENV_ROOT: f"from the {ENV_ROOT} environment variable",
        "auto-detected": "auto-detected: the folder of tgdl's pyproject.toml",
    }[facts.root_origin]
    if not root.is_dir():
        return _check(
            "root",
            "Project folder",
            Level.PROBLEM,
            f"{root} ({how}) does not exist: config.json, data and export are looked for there.",
            "Give --root the folder that holds config.json, data and export"
            + (f", or unset {ENV_ROOT}." if facts.root_origin == ENV_ROOT else "."),
            **data,
        )
    return _check("root", "Project folder", Level.OK, f"{root} ({how}).", **data)


def _example_credentials(facts: Facts) -> tuple[set[int], set[str]]:
    """The placeholder values of config.example.json (next to config.json, and in tgdl's own
    folder), and the ones tgdl ships."""
    ids, hashes = {EXAMPLE_API_ID}, {EXAMPLE_API_HASH}
    for folder in (facts.root, Path(__file__).resolve().parents[2]):
        data, _ = _json_object(folder / "config.example.json")
        if data:
            if isinstance(data.get("api_id"), int):
                ids.add(data["api_id"])
            if isinstance(data.get("api_hash"), str):
                hashes.add(data["api_hash"].strip())
    return ids, hashes


def config_check(facts: Facts) -> Check:
    from tgdl.config import _KNOWN_KEYS

    path = facts.config_path
    data = {"path": str(path), "exists": path.is_file()}
    fix = f"Fix {path}: {docref.SETTINGS} lists every key and its values."
    if facts.config_error:
        return _check("config", "config.json", Level.PROBLEM, facts.config_error, fix, **data)
    if facts.config is None:
        from_env = bool(os.environ.get(ENV_API_ID, "").strip() and os.environ.get(ENV_API_HASH, "").strip())
        if from_env:
            return _check(
                "config",
                "config.json",
                Level.OK,
                f"none at {path}: every setting has its default, and the credentials come from the "
                "environment.",
                **data,
            )
        return _check(
            "config",
            "config.json",
            Level.WARNING,
            f"none at {path}: every setting has its default.",
            f"Copy config.example.json to {path} and put your api_id and api_hash in it "
            f"({docref.CREDENTIALS}).",
            **data,
        )
    unknown = sorted(k for k in facts.config if k not in _KNOWN_KEYS and not k.startswith("_"))
    if unknown:
        return _check(
            "config",
            "config.json",
            Level.WARNING,
            f"{path} has keys tgdl does not know, which are ignored: {', '.join(unknown)}.",
            f"Check their spelling against {docref.SETTINGS}.",
            unknown_keys=unknown,
            **data,
        )
    return _check("config", "config.json", Level.OK, f"{path} is read without a problem.", **data)


def credentials_check(facts: Facts) -> Check:
    """Where the API id and hash come from, and whether they can be the real ones. Their
    values are never shown."""
    title = "Credentials"
    where = f"{docref.CREDENTIALS}"
    get = f"Put your api_id and api_hash from https://my.telegram.org/apps in {facts.config_path} ({where})"
    try:
        settings = load_settings(facts.root, require_credentials=False)
    except (ConfigError, OSError, ValueError) as exc:
        if facts.config_error:
            return _check(
                "credentials",
                title,
                Level.PROBLEM,
                "not known: config.json cannot be used (see above).",
                get + ".",
            )
        return _check("credentials", title, Level.PROBLEM, f"cannot be used: {exc}", get + ".")
    if not settings.has_credentials:
        return _check(
            "credentials",
            title,
            Level.PROBLEM,
            "missing: neither the environment (TGDL_API_ID, TGDL_API_HASH) nor config.json has them.",
            get + ", or set TGDL_API_ID and TGDL_API_HASH.",
            source=None,
        )
    source = (
        "the environment" if settings.credentials_source == "environment" else settings.credentials_source
    )
    ids, hashes = _example_credentials(facts)
    data = {"source": source}
    if settings.api_id in ids or settings.api_hash in hashes:
        return _check(
            "credentials",
            title,
            Level.PROBLEM,
            f"still the example values of config.example.json (in {source}): Telegram refuses them.",
            get + ".",
            **data,
        )
    in_config = bool(facts.config and (facts.config.get("api_id") or facts.config.get("api_hash")))
    if settings.credentials_source == "environment" and in_config:
        return _check(
            "credentials",
            title,
            Level.WARNING,
            "set in the environment, which comes first: the api_id and api_hash of config.json are not used.",
            "Remove TGDL_API_ID and TGDL_API_HASH from the environment if config.json has the right ones.",
            **data,
        )
    if not re.fullmatch(r"[0-9a-fA-F]{32}", settings.api_hash):
        return _check(
            "credentials",
            title,
            Level.WARNING,
            f"set (in {source}), but the api_hash does not look like one: it has 32 hexadecimal characters.",
            "Copy it again from https://my.telegram.org/apps.",
            **data,
        )
    return _check("credentials", title, Level.OK, f"set (in {source}).", **data)


def folder_check(facts: Facts, key: str, title: str, folder: Path, setting: str) -> Check:
    data = {"path": str(folder), "exists": folder.is_dir()}
    if folder.exists() and not folder.is_dir():
        return _check(
            key,
            title,
            Level.PROBLEM,
            f"{folder} is a file, not a folder.",
            f"Move that file away, or {setting}.",
            **data,
        )
    if folder.is_dir():
        ok, why = writable(folder)
        if ok:
            return _check(key, title, Level.OK, f"{folder} (can be written).", **data)
        return _check(
            key,
            title,
            Level.PROBLEM,
            f"{folder} cannot be written ({why}): tgdl cannot save anything there.",
            f"Give your user the right to write in it, or {setting}.",
            **data,
        )
    parent = space.existing_ancestor(folder)
    ok, why = can_create_folder(parent) if parent.is_dir() else (False, "no such drive or folder")
    if ok:
        return _check(
            key, title, Level.OK, f"{folder} does not exist yet: tgdl creates it when it needs it.", **data
        )
    return _check(
        key,
        title,
        Level.PROBLEM,
        f"{folder} does not exist and cannot be created ({why}).",
        f"Create it yourself, or {setting}.",
        **data,
    )


def _units(text: str) -> int:
    """Length in UTF-16 code units, as Windows counts a path."""
    return len(text.encode("utf-16-le")) // 2


def path_length_check(facts: Facts) -> Check | None:
    """Windows: room left for a channel's folders and file names under the export folder."""
    if not WINDOWS:
        return None
    from tgdl.indexer.paths import MAX_PATH

    export = facts.settings.export_dir
    length = _units(os.path.abspath(export))
    room = MAX_PATH - length - CHANNEL_FOLDER_UNITS
    enabled = long_paths_enabled()
    data = {"export_dir_length": length, "room": room, "long_paths_enabled": enabled}
    switch = "on" if enabled else "off" if enabled is False else "unknown"
    what = (
        f"the export folder's path is {length} characters long; tgdl keeps paths under {MAX_PATH} by "
        f"shortening file names, which leaves {max(room, 0)} for a channel's folders and file names "
        f"(Windows long paths: {switch})."
    )
    shorter = "Set export_dir in config.json to a folder with a shorter path, e.g. D:\\tgdl"
    if room < CRAMPED_PATHS:
        return _check(
            "paths",
            "Path length",
            Level.PROBLEM,
            what + " File names will be cut to a few characters, and deep folders cannot be created.",
            shorter + ".",
            **data,
        )
    if room < SHORT_PATHS:
        advice = shorter + ("." if enabled else f", or enable Windows long paths ({docref.LONG_PATHS}).")
        return _check(
            "paths", "Path length", Level.WARNING, what + " Long names will be shortened.", advice, **data
        )
    if enabled is False:
        what += " A channel with very deep folders could still pass Windows' 260-character limit."
    return _check("paths", "Path length", Level.OK, what, **data)


def space_check(facts: Facts) -> Check:
    from tgdl.ui import fmt_size

    places = [("export folder", facts.settings.export_dir), ("data folder", facts.settings.data_dir)]
    seen: dict[object, list[str]] = {}
    free: dict[object, int | None] = {}
    problems: list[str] = []
    for label, folder in places:
        try:
            volume = space.disk_volume(folder)
        except OSError as exc:
            problems.append(f"{label}: free space unknown ({exc.strerror or exc})")
            continue
        seen.setdefault(volume.key, []).append(label)
        free[volume.key] = volume.free
    parts = [f"{' and '.join(labels)}: {fmt_size(free[key] or 0)} free" for key, labels in seen.items()]
    summary = "; ".join(parts + problems) + "."
    least = min((f for f in free.values() if f is not None), default=None)
    data = {"free_bytes": {" and ".join(labels): free[key] for key, labels in seen.items()}}
    advice = "Free some room, or set export_dir in config.json to a folder on another disk."
    if least is not None and least < LOW_SPACE:
        return _check(
            "space",
            "Free space",
            Level.PROBLEM,
            summary + " Downloads will stop for lack of room.",
            advice,
            **data,
        )
    if least is not None and least < LITTLE_SPACE:
        return _check(
            "space", "Free space", Level.WARNING, summary + " Little room for videos.", advice, **data
        )
    if problems:
        return _check(
            "space",
            "Free space",
            Level.WARNING,
            summary + " Downloads there are not checked against the free space.",
            **data,
        )
    return _check("space", "Free space", Level.OK, summary, **data)


def _library_text(probe: LibraryProbe) -> str:
    """`TDLib 1.8.72 (commit 13dc0eb122) from the tdjson package (C:\\...)`."""
    what = f"TDLib {probe.version or '(version unknown)'}"
    if probe.commit:
        what += f" (commit {probe.commit[:10]})"
    return what + (f" from {probe.origin} ({probe.path})" if probe.origin else f" from {probe.path}")


def tdjson_check(facts: Facts) -> Check:
    probe = facts.library = probe_library(facts.settings, session=facts.session)
    title = "TDLib library"
    data = {
        "path": probe.path,
        "origin": probe.origin,
        "loaded": probe.loaded,
        "version": probe.version or None,
        "commit": probe.commit or None,
        "streaming": probe.streaming,
    }
    build = (
        "Build the patched library in tdlib-stream (`python build_tdjson.py`) and set tdjson_path in "
        f"config.json to it ({docref.DRIVE_LIBRARY})."
    )
    if probe.failure == "restart" and probe.in_use is not None:
        in_use = probe.in_use
        patch = {
            True: ", with the streaming patch",
            False: ": the stock build, without the streaming patch",
            None: "; whether it has the streaming patch could not be told",
        }[in_use.streaming]
        data["session_library"] = {
            "path": in_use.path,
            "version": in_use.version or None,
            "commit": in_use.commit or None,
            "streaming": in_use.streaming,
        }
        return _check(
            "tdjson",
            title,
            Level.WARNING,
            f"{probe.path} ({probe.origin}) is used when tgdl is started again; this session has loaded "
            f"{_library_text(in_use)}{patch}.",
            "Start tgdl again to use it (`tgdl doctor` in another window checks it now).",
            **data,
        )
    if not probe.loaded:
        if probe.failure == "missing":
            return _check(
                "tdjson",
                title,
                Level.PROBLEM,
                f"not found at {probe.path} ({probe.origin}).",
                "Fix tdjson_path in config.json (or TGDL_TDJSON), or remove it to use the tdjson package.",
                **data,
            )
        if probe.failure == "folder":
            name = (
                "tdjson.dll" if WINDOWS else "libtdjson.dylib" if sys.platform == "darwin" else "libtdjson.so"
            )
            return _check(
                "tdjson",
                title,
                Level.PROBLEM,
                f"{probe.path} ({probe.origin}) is a folder: the setting names the library file itself.",
                f"Add the file's name ({name} in that folder), or remove it to use the tdjson package.",
                **data,
            )
        if probe.failure == "package":
            return _check(
                "tdjson",
                title,
                Level.PROBLEM,
                "the tdjson package is not installed, so nothing can reach Telegram.",
                f"Run `uv sync` in {facts.root}.",
                **data,
            )
        system = f"{platform.system()} {platform.machine()}, {64 if sys.maxsize > 2**32 else 32}-bit"
        return _check(
            "tdjson",
            title,
            Level.PROBLEM,
            f"{probe.path} ({probe.origin}) cannot be loaded ({probe.error}).",
            f"It must be a TDLib JSON library built for this system ({system}): build it again, or remove "
            "tdjson_path to use the tdjson package.",
            **data,
        )
    what = _library_text(probe)
    if probe.streaming:
        return _check(
            "tdjson",
            title,
            Level.OK,
            what + ", with the streaming patch: files are read in parts, several at a time, and can go "
            "straight to Google Drive.",
            **data,
        )
    if probe.streaming is False:
        return _check(
            "tdjson",
            title,
            Level.WARNING,
            what + ": the stock build, without the streaming patch. Large files download one after "
            "another, and Google Drive mode can only send files that are already on this computer.",
            build,
            **data,
        )
    return _check(
        "tdjson",
        title,
        Level.WARNING,
        what
        + f"; whether it has the streaming patch could not be told ({probe.error or 'unexpected answer'}).",
        "`tgdl doctor --online` asks it through a Telegram connection.",
        **data,
    )


def session_check(facts: Facts) -> Check:
    folder = facts.settings.tdlib_db_dir
    path = folder / SESSION_FILE
    try:
        present = path.is_file() and path.stat().st_size > 0
    except OSError:
        present = False
    data = {"folder": str(folder), "present": present}
    if present:
        return _check(
            "session",
            "Telegram session",
            Level.OK,
            f"saved in {folder}; whether it is still logged in is only known online "
            "(`tgdl doctor --online`).",
            **data,
        )
    return _check(
        "session",
        "Telegram session",
        Level.WARNING,
        f"none in {folder}: tgdl has not logged in yet.",
        "Run `tgdl login` (or `tgdl import-session PATH` to reuse a session you have).",
        **data,
    )


def drive_check(facts: Facts) -> Check:
    from tgdl.remote.base import RemoteAuthError
    from tgdl.remote.oauth import ClientSecrets, TokenStore

    settings = facts.settings
    client, token = settings.drive_client_path, settings.drive_token_path
    data: dict[str, Any] = {
        "client_file": str(client),
        "client_file_present": client.is_file(),
        "logged_in": False,
    }
    steps = f"{docref.DRIVE_SETUP}"
    if not client.is_file():
        return _check(
            "drive",
            "Google Drive",
            Level.OK,
            f"not set up (no OAuth client file at {client}): only needed to send files straight to "
            "Google Drive.",
            **data,
        )
    try:
        ClientSecrets.load(client)
    except RemoteAuthError as exc:
        return _check(
            "drive",
            "Google Drive",
            Level.PROBLEM,
            f"the OAuth client file cannot be used: {exc}",
            f"Download the JSON of a 'Desktop app' OAuth client again ({steps}, step 2).",
            **data,
        )
    if TokenStore(token).load() is None:
        return _check(
            "drive",
            "Google Drive",
            Level.WARNING,
            "set up (OAuth client file present), but not logged in.",
            "Run `tgdl drive login` (it opens the browser).",
            **data,
        )
    data["logged_in"] = True
    return _check(
        "drive",
        "Google Drive",
        Level.OK,
        "set up and logged in; whether the saved login still works is only known online "
        "(`tgdl doctor --online`).",
        **data,
    )


def lock_check(facts: Facts) -> Check:
    from tgdl.app.errors import AlreadyRunningError
    from tgdl.store.lock import LOCK_FILE_NAME, read_holder

    path = facts.settings.data_dir / LOCK_FILE_NAME
    holder = read_holder(path)
    pid = holder.get("pid")
    who = AlreadyRunningError(holder).who
    data: dict[str, Any] = {
        "path": str(path),
        "holder": {k: holder.get(k) for k in ("pid", "command", "started")},
    }
    if not isinstance(pid, int) or isinstance(pid, bool):
        data["holder"] = None
        return _check(
            "lock", "Session lock", Level.OK, "free: no other tgdl is using the Telegram session.", **data
        )
    if pid == os.getpid():
        return _check("lock", "Session lock", Level.OK, f"held by this tgdl ({who}).", **data)
    alive = process_alive(pid)
    if alive is not False and lock_taken(path) is False:
        alive = False  # the line of a tgdl that was killed, and its process id is another program's now
    if alive is False:
        data["holder"] = None
        return _check(
            "lock",
            "Session lock",
            Level.OK,
            f"free (process {pid}, which held it, has ended).",
            **data,
        )
    return _check(
        "lock",
        "Session lock",
        Level.WARNING,
        f"held by another tgdl ({who}): commands that use Telegram stop at once with exit code 3 until "
        "it ends.",
        "Wait for it to finish, or close it; `tgdl status` and `tgdl doctor` work meanwhile.",
        **data,
    )


def library_check(facts: Facts) -> Check:
    from tgdl.library import read_library
    from tgdl.ui import fmt_size, plural

    library = facts.channels = read_library(facts.settings.export_dir)
    drive = library.on_drive
    data = {
        "channels": len(library.channels),
        "on_drive": len(drive),
        "files": library.files,
        "bytes": library.bytes,
        "unreadable_folders": len(library.problems),
    }
    if not library.channels and not library.problems:
        return _check("library", "Library", Level.OK, "nothing downloaded yet.", **data)
    summary = (
        f"{plural(len(library.channels), 'channel')} ({len(drive)} on Google Drive), "
        f"{plural(library.files, 'file')}, {fmt_size(library.bytes)}."
    )
    if library.problems:
        return _check(
            "library",
            "Library",
            Level.WARNING,
            summary + f" {plural(len(library.problems), 'folder')} of the export folder could not be read "
            "as channels.",
            "`tgdl status` lists them, one line each, with what to do.",
            **data,
        )
    return _check("library", "Library", Level.OK, summary, **data)


def hooks_check(facts: Facts) -> Check:
    """The hooks of config.json (`tgdl.hooks`): whether each program can be found. Only the
    program names are shown, never the arguments."""
    from tgdl.hooks.config import EVENTS
    from tgdl.hooks.process import find_program, program_problem

    hooks = facts.settings.hooks
    data: dict[str, Any] = {"hooks": {event: None for event in EVENTS}}
    if not hooks.events:
        return _check("hooks", "Hooks", Level.OK, "none configured.", **data)
    missing = []
    for event in hooks.events:
        hook = hooks.command(event)
        assert hook is not None
        program = hook.program
        where = find_program(program)  # as the hook runner looks: PATH only, programs only
        found = where is not None and not program_problem(where)
        data["hooks"][event] = {"program": hook.name, "found": found}
        if not found:
            missing.append(f"{event} ({hook.name})")
    if missing:
        return _check(
            "hooks",
            "Hooks",
            Level.PROBLEM,
            f"the program of these hooks cannot be found: {', '.join(missing)}; they fail every time.",
            f'Fix "hooks" in {facts.config_path}: a full path, a path inside the project folder, or a '
            f"program on PATH ({docref.HOOKS}).",
            **data,
        )
    return _check("hooks", "Hooks", Level.OK, f"{hooks.describe()}: the programs are there.", **data)


def configuration_checks(facts: Facts) -> list[Check]:
    """Settings that contradict each other or the installation."""
    settings = facts.settings
    probe = facts.library
    streaming = probe.streaming if probe is not None else None
    stored = facts.config or {}
    found: list[Check] = []

    def add(level: Level, summary: str, advice: str) -> None:
        found.append(_check(f"configuration.{len(found) + 1}", "Configuration", level, summary, advice))

    from tgdl.remote.oauth import TokenStore
    from tgdl.ui import plural

    login = settings.drive_client_path.is_file() and TokenStore(settings.drive_token_path).load() is not None
    drive_channels = len(facts.channels.on_drive) if facts.channels is not None else 0
    if settings.destination == DESTINATION_DRIVE and not login:
        add(
            Level.PROBLEM,
            'destination is "drive", but Google Drive is not set up and logged in: downloads have '
            "nowhere to go.",
            f"Run `tgdl drive login` (after the setup steps of {docref.DRIVE_SETUP}), "
            'or set "destination": "local".',
        )
    elif drive_channels and not login:
        add(
            Level.PROBLEM,
            f"{plural(drive_channels, 'channel')} send their files to Google Drive, but there is no Drive "
            "login: their downloads and `tgdl sync` fail.",
            "Run `tgdl drive login`.",
        )
    if streaming is False and (settings.destination == DESTINATION_DRIVE or drive_channels):
        add(
            Level.PROBLEM,
            "files go to Google Drive, but the TDLib library cannot stream: only files already on this "
            "computer can be sent, the others fail.",
            f"Build the patched library ({docref.DRIVE_LIBRARY}) and set tdjson_path in config.json to it.",
        )
    if streaming and settings.parallel_parts == 0:
        add(
            Level.WARNING,
            "parallel_parts is 0: the streaming library is not used for downloads to this computer, so large "
            "files download one after another.",
            f"Remove parallel_parts from config.json (default {DEFAULT_PARALLEL_PARTS}).",
        )
    elif streaming and settings.parallel_parts > TDLIB_PARTS:
        add(
            Level.WARNING,
            f"parallel_parts is {settings.parallel_parts}: TDLib serves {TDLIB_PARTS} part requests at a "
            "time, so more bring nothing.",
            f"Set parallel_parts to {TDLIB_PARTS} or less in config.json.",
        )
    elif (
        streaming is False
        and "parallel_parts" in stored
        and settings.parallel_parts not in (0, DEFAULT_PARALLEL_PARTS)
    ):
        add(
            Level.WARNING,
            f"parallel_parts is {settings.parallel_parts}, but the TDLib library cannot read files in parts: "
            "it has no effect.",
            "Remove parallel_parts from config.json, or use the patched library.",
        )
    if settings.tdjson_path is not None and os.environ.get("TGDL_TDJSON", "").strip():
        add(
            Level.WARNING,
            "TGDL_TDJSON is set, but tdjson_path in config.json comes first: the variable is ignored.",
            "Remove one of the two.",
        )
    if not found:
        found.append(_check("configuration", "Configuration", Level.OK, "no setting contradicts another."))
    return found


def terminal_check(console: Console, stdout: TextIO | None = None, stdin: TextIO | None = None) -> Check:
    """What the CLI's stdio setup gives: `cli._configure_stdio` makes characters the console
    cannot encode print as "?" instead of failing."""
    stdout = stdout if stdout is not None else sys.stdout
    stdin = stdin if stdin is not None else sys.stdin
    # A stream without an encoding (a StringIO) takes any text.
    encoding = str(getattr(stdout, "encoding", "") or "utf-8")
    errors = str(getattr(stdout, "errors", "") or "strict")

    def tty(stream: Any) -> bool:
        try:
            return bool(stream.isatty())
        except (AttributeError, ValueError):
            return False

    interactive = tty(stdin) and tty(stdout)
    try:
        "╔✔›📥é".encode(encoding)
        unicode = True
    except (LookupError, UnicodeEncodeError):
        unicode = False
    colors = console.color_system or "none"
    data = {
        "encoding": encoding,
        "errors": errors,
        "interactive": interactive,
        "width": console.width,
        "colors": colors,
        "unicode": unicode,
        "legacy_windows": console.legacy_windows,
    }
    parts = [
        f"{'a terminal' if interactive else 'not a terminal (output redirected or no keyboard)'}",
        f"{console.width} columns",
        f"encoding {encoding}",
        f"colours: {colors}",
    ]
    summary = ", ".join(parts) + "."
    if not unicode:
        what = "replaced by ?" if errors == "replace" else "an error"
        return _check(
            "terminal",
            "Terminal",
            Level.WARNING,
            summary + f" Characters outside {encoding} (box lines, emoji, many titles) are {what}.",
            "Use Windows Terminal, or set PYTHONIOENCODING=utf-8 when the output is redirected.",
            **data,
        )
    if interactive and console.legacy_windows:
        return _check(
            "terminal",
            "Terminal",
            Level.WARNING,
            summary + " This is the old Windows console: few colours, and pages are cleared with cls.",
            "Use Windows Terminal (or PowerShell / cmd inside it).",
            **data,
        )
    if interactive and console.width < 80:
        return _check(
            "terminal",
            "Terminal",
            Level.WARNING,
            summary + " Tables wrap a lot below 80 columns.",
            "Make the window wider.",
            **data,
        )
    if not interactive:
        summary += " Commands work; the menu and the tree need a terminal."
    return _check("terminal", "Terminal", Level.OK, summary, **data)


def offline_checks(facts: Facts, console: Console) -> list[Check]:
    """Every check that needs no network, in the order they are shown."""
    settings = facts.settings
    steps: list[tuple[str, str, Callable[[], Check | list[Check] | None]]] = [
        ("python", "Python", lambda: python_check(facts)),
        ("root", "Project folder", lambda: root_check(facts)),
        ("config", "config.json", lambda: config_check(facts)),
        ("credentials", "Credentials", lambda: credentials_check(facts)),
        (
            "data",
            "Data folder",
            lambda: folder_check(
                facts,
                "data",
                "Data folder",
                settings.data_dir,
                "run tgdl with --root on a folder you can write",
            ),
        ),
        (
            "export",
            "Export folder",
            lambda: folder_check(
                facts,
                "export",
                "Export folder",
                settings.export_dir,
                "set export_dir in config.json to a folder you can write",
            ),
        ),
        ("paths", "Path length", lambda: path_length_check(facts)),
        ("space", "Free space", lambda: space_check(facts)),
        ("tdjson", "TDLib library", lambda: tdjson_check(facts)),
        ("session", "Telegram session", lambda: session_check(facts)),
        ("drive", "Google Drive", lambda: drive_check(facts)),
        ("lock", "Session lock", lambda: lock_check(facts)),
        ("library", "Library", lambda: library_check(facts)),
        ("hooks", "Hooks", lambda: hooks_check(facts)),
        ("configuration", "Configuration", lambda: configuration_checks(facts)),
        ("terminal", "Terminal", lambda: terminal_check(console)),
    ]
    checks: list[Check] = []
    for id_, title, step in steps:
        try:
            found = step()
        except Exception as exc:  # a defect of one check must not hide the others' results
            # No traceback in the log: its text is not redacted, and it may quote a secret.
            found = _check(
                id_,
                title,
                Level.PROBLEM,
                f"could not be checked ({type(exc).__name__}: {exc}).",
                "This is a defect of tgdl doctor: please report this line.",
            )
        checks.extend(found if isinstance(found, list) else [found] if found is not None else [])
    return [_safe(c, facts) for c in checks]


def _safe(check: Check, facts: Facts) -> Check:
    secrets = facts.secrets
    return replace(check, summary=redact(check.summary, secrets), advice=redact(check.advice, secrets))


def run_offline(root: Path | None, console: Console, *, session: bool = False) -> tuple[Facts, list[Check]]:
    """Gather the facts and run every offline check; a check that crashes becomes its line.
    `session`: inside a running tgdl (the menu), whose TDLib library stays the one it loaded."""
    facts = gather(root)
    facts.session = session
    return facts, offline_checks(facts, console)


# ─── Online ───────────────────────────────────────────────────


class _Refused(Exception):
    """The session asked for a login: doctor reports it, never answers it."""


class _ReportingAuth:
    """The `AuthHandler` of `--online`: a login question ends the check."""

    async def phone_number(self) -> str:
        raise _Refused

    async def code(self) -> str:
        raise _Refused

    async def password(self, hint: str) -> str:
        raise _Refused

    async def email_address(self) -> str:
        raise _Refused

    async def email_code(self) -> str:
        raise _Refused

    def notify(self, message: str) -> None:
        return None


async def telegram_checks(app: App, facts: Facts) -> list[Check]:
    from tgdl.app import AlreadyRunningError, AppError
    from tgdl.tdlib.client import TdError

    title = "Telegram (online)"

    def line(level: Level, summary: str, advice: str = "", **data: Any) -> Check:
        return replace(_check("telegram", title, level, summary, advice, **data), online=True)

    if facts.config_error:
        return [line(Level.WARNING, "not checked: config.json cannot be used (see above).")]
    try:
        settings = load_settings(facts.root, require_credentials=False)
    except (ConfigError, OSError, ValueError):
        settings = None
    if settings is None or not settings.has_credentials:
        return [line(Level.WARNING, "not checked: there are no usable credentials (see above).")]
    previous = app._auth_handler()
    app.use_auth(_ReportingAuth())
    try:
        await app.account_name()  # a request answered by Telegram: the login works (not shown)
        streaming = bool(await (await app.api()).supports_remote_read())
    except AlreadyRunningError as busy:
        return [
            line(
                Level.WARNING,
                f"busy: another tgdl is using the session ({busy.who or 'unknown'}), so it was not checked.",
                "Run `tgdl doctor --online` again when it has finished.",
                busy=True,
            )
        ]
    except _Refused:
        return [
            line(
                Level.PROBLEM,
                "the session is not logged in (or the login expired): commands that use Telegram will "
                "ask for it.",
                "Run `tgdl login`.",
                logged_in=False,
            )
        ]
    except (AppError, TdError) as exc:
        return [
            line(Level.PROBLEM, f"could not connect: {exc}", "Fix what the message says, then run it again.")
        ]
    except Exception as exc:
        return [
            line(
                Level.PROBLEM,
                f"could not connect: {type(exc).__name__}: {exc}",
                "Run with --verbose for details.",
            )
        ]
    finally:
        app.use_auth(previous)
    checks = [line(Level.OK, "logged in.", logged_in=True)]
    stream = replace(
        _check(
            "tdjson-online",
            "TDLib library (online)",
            Level.OK,
            "readFileRemotePart answers through the connection: the library streams.",
        ),
        online=True,
        data={"streaming": streaming},
    )
    if not streaming:
        stream = replace(
            stream,
            level=Level.WARNING,
            summary="readFileRemotePart is unknown to the library: the stock build, without the "
            "streaming patch.",
        )
    return [*checks, stream]


async def drive_online_check(app: App, facts: Facts) -> Check | None:
    from tgdl.app import AppError
    from tgdl.remote.base import RemoteAuthError, RemoteError
    from tgdl.remote.oauth import TokenStore
    from tgdl.ui import fmt_size

    settings = facts.settings
    if not settings.drive_client_path.is_file() or TokenStore(settings.drive_token_path).load() is None:
        return None

    def line(level: Level, summary: str, advice: str = "", **data: Any) -> Check:
        return replace(
            _check("drive-online", "Google Drive (online)", level, summary, advice, **data), online=True
        )

    try:
        account = await (await app.remote_store()).account()
    except RemoteAuthError as exc:
        # A refresh that fails says "no longer works ... Run `tgdl drive login` again" around
        # its reason: the line says the first, its advice the second.
        reason = exc.__cause__ if isinstance(exc.__cause__, RemoteAuthError) else exc
        return line(
            Level.PROBLEM,
            f"the saved login no longer works: {str(reason).rstrip('.')}.",
            "Run `tgdl drive login` again; with the app in Testing, Google ends a login after 7 days "
            f"({docref.DRIVE_SETUP}).",
            logged_in=False,
        )
    except (AppError, RemoteError) as exc:
        return line(Level.WARNING, f"could not be reached: {exc}", "Check the connection and run it again.")
    except Exception as exc:
        return line(
            Level.WARNING,
            f"could not be reached: {type(exc).__name__}: {exc}",
            "Run with --verbose for details.",
        )
    room = "no storage limit reported" if account.free is None else f"{fmt_size(account.free)} free"
    return line(Level.OK, f"logged in; {room}.", logged_in=True, free_bytes=account.free)


async def online_checks(app: App, facts: Facts) -> list[Check]:
    """The checks that need Telegram and Google Drive (`--online`)."""
    checks = await telegram_checks(app, facts)
    drive = await drive_online_check(app, facts)
    if drive is not None:
        checks.append(drive)
    return [_safe(c, facts) for c in checks]


# ─── Results ──────────────────────────────────────────────────


def counts(checks: Sequence[Check]) -> dict[str, int]:
    return {level.value: sum(1 for c in checks if c.level is level) for level in Level}


def exit_code(checks: Sequence[Check]) -> int:
    """0 when no check found a problem, 1 otherwise."""
    return 1 if any(c.level is Level.PROBLEM for c in checks) else 0


def doctor_json(checks: Sequence[Check], *, online: bool) -> dict[str, Any]:
    """The document of `tgdl doctor --json` (`SCHEMA`)."""
    found = counts(checks)
    return {
        "schema": SCHEMA,
        "tgdl_version": __version__,
        "online": online,
        "ok": found[Level.PROBLEM.value] == 0,
        "counts": found,
        "checks": [
            {
                "id": c.id,
                "title": c.title,
                "level": c.level.value,
                "summary": c.summary,
                "advice": c.advice or None,
                "online": c.online,
                "data": dict(c.data),
            }
            for c in checks
        ],
    }


__all__ = [
    "SCHEMA",
    "Check",
    "Facts",
    "Level",
    "LibraryProbe",
    "counts",
    "doctor_json",
    "exit_code",
    "gather",
    "offline_checks",
    "online_checks",
    "probe_library",
    "redact",
    "run_offline",
]
