"""Settings: Telegram API credentials, directories and download tuning.

Credential precedence (first source that provides them wins):

1. environment variables ``TGDL_API_ID`` / ``TGDL_API_HASH``;
2. ``<root>/config.json`` (``api_id``, ``api_hash``);
3. the legacy Node config ``<root>/../config.json`` (``apiId``, ``apiHash``).

Optional settings (``export_dir``, ``tdjson_path``, ``concurrency``, ``retries``,
``parallel_parts``, ``destination``, ``drive_folder``, ``drive_credentials``,
``space_check``, ``log_keep``, ``refresh_exports``, ``hooks``) are read from
``<root>/config.json`` only; relative paths are resolved against the project root.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tgdl.hooks.config import HookConfigError, HooksConfig, json_text, parse_hooks
from tgdl.safetext import has_lone_surrogate

log = logging.getLogger(__name__)

CONFIG_FILE_NAME = "config.json"
ENV_API_ID = "TGDL_API_ID"
ENV_API_HASH = "TGDL_API_HASH"
ENV_ROOT = "TGDL_ROOT"

DEFAULT_CONCURRENCY = 4
#: 1 MiB part requests in flight over all local downloads (0 = TDLib's own downloader).
DEFAULT_PARALLEL_PARTS = 16
MAX_PARALLEL_PARTS = 64
DEFAULT_RETRIES = 3
MAX_CONCURRENCY = 64
MAX_RETRIES = 100
#: Session logs kept in data/logs (the newest ones); 0 keeps them all.
DEFAULT_LOG_KEEP = 100
MAX_LOG_KEEP = 1_000_000

#: Where downloads go: the local export folder, or straight to the cloud drive.
DESTINATION_LOCAL = "local"
DESTINATION_DRIVE = "drive"
DESTINATIONS = (DESTINATION_LOCAL, DESTINATION_DRIVE)
#: Folder created at the top of the drive; every channel gets a folder inside it.
DEFAULT_DRIVE_FOLDER = "tgdl"
DRIVE_CLIENT_FILE_NAME = "client_secret.json"
DRIVE_TOKEN_FILE_NAME = "token.json"

_KNOWN_KEYS = frozenset(
    {
        "api_id",
        "api_hash",
        "export_dir",
        "tdjson_path",
        "concurrency",
        "retries",
        "parallel_parts",
        "destination",
        "drive_folder",
        "drive_credentials",
        "space_check",
        "log_keep",
        "refresh_exports",
        "hooks",
    }
)
_CREDENTIALS_HELP = "Get your API id and hash at https://my.telegram.org/apps."


class ConfigError(Exception):
    """The configuration is missing or invalid. The message is meant for the user."""


class MissingCredentialsError(ConfigError):
    """No source provided Telegram API credentials (a setup step can offer to create them)."""


@dataclass
class Settings:
    api_id: int
    api_hash: str
    root: Path  # project root (tgdl-py/)
    data_dir: Path  # root/data
    export_dir: Path  # default root/export
    tdjson_path: Path | None = None  # explicit override with a self-built TDLib library
    concurrency: int = DEFAULT_CONCURRENCY
    retries: int = DEFAULT_RETRIES
    parallel_parts: int = DEFAULT_PARALLEL_PARTS  # part requests in flight; 0 = TDLib downloads
    credentials_source: str = ""  # human-readable origin of the credentials (for diagnostics)
    destination: str = DESTINATION_LOCAL  # default destination: "local" or "drive"
    drive_folder: str = DEFAULT_DRIVE_FOLDER  # top folder on the drive
    drive_credentials: Path | None = None  # OAuth client file (default: data/drive/client_secret.json)
    space_check: bool = True  # compare a download with the free space of its destination first
    log_keep: int = DEFAULT_LOG_KEEP  # session logs kept in data/logs; 0 = every one
    refresh_exports: bool = True  # exports already made are made again when tgdl changes the files
    hooks: HooksConfig = field(default_factory=HooksConfig)  # programs run on events (`tgdl.hooks`)

    @property
    def config_path(self) -> Path:
        return self.root / CONFIG_FILE_NAME

    @property
    def tdlib_dir(self) -> Path:
        return self.data_dir / "tdlib"

    @property
    def tdlib_db_dir(self) -> Path:
        return self.tdlib_dir / "db"

    @property
    def tdlib_files_dir(self) -> Path:
        return self.tdlib_dir / "files"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def drive_dir(self) -> Path:
        """Drive login files (secrets: the OAuth client and the saved tokens)."""
        return self.data_dir / "drive"

    @property
    def drive_client_path(self) -> Path:
        return self.drive_credentials or self.drive_dir / DRIVE_CLIENT_FILE_NAME

    @property
    def drive_token_path(self) -> Path:
        return self.drive_dir / DRIVE_TOKEN_FILE_NAME

    # Short aliases.
    @property
    def db_dir(self) -> Path:
        return self.tdlib_db_dir

    @property
    def files_dir(self) -> Path:
        return self.tdlib_files_dir

    @property
    def has_credentials(self) -> bool:
        return self.api_id > 0 and bool(self.api_hash)

    def ensure_dirs(self) -> None:
        """Create the data, TDLib, log and export directories."""
        for d in (self.data_dir, self.tdlib_db_dir, self.tdlib_files_dir, self.logs_dir, self.export_dir):
            d.mkdir(parents=True, exist_ok=True)


# ─── Root discovery ───────────────────────────────────────────


def default_root() -> Path:
    """Project root: env ``TGDL_ROOT``, else the nearest ancestor of this file holding a
    ``pyproject.toml`` (``tgdl-py/``), else the current directory."""
    env = os.environ.get(ENV_ROOT, "").strip()
    if env:
        return Path(env).expanduser().resolve()
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return Path.cwd().resolve()


# ─── Validation helpers ───────────────────────────────────────


def _read_json_object(path: Path) -> dict[str, Any] | None:
    """Return the JSON object stored at `path`, or None if the file does not exist."""
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"Cannot read {path}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path} is not UTF-8 text ({exc.reason} at byte {exc.start}).") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"{path} is not valid JSON (line {exc.lineno}, column {exc.colno}: {exc.msg})."
        ) from exc
    except RecursionError as exc:
        raise ConfigError(f"{path} is not valid JSON (nested too deep).") from exc
    if has_lone_surrogate(data):
        raise ConfigError(f"{path} holds half a surrogate pair (a \\udXXX escape), which is not text.")
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a JSON object, got {type(data).__name__}.")
    return data


def _parse_api_id(value: Any, where: str) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"Invalid api_id in {where}: expected a positive integer, got {json_text(value)}.")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
    else:
        raise ConfigError(f"Invalid api_id in {where}: expected a positive integer, got {json_text(value)}.")
    if parsed <= 0:
        raise ConfigError(f"Invalid api_id in {where}: expected a positive integer, got {json_text(value)}.")
    return parsed


def _parse_api_hash(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Invalid api_hash in {where}: expected a non-empty string.")
    return value.strip()


def _parse_int(value: Any, key: str, where: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"Invalid {key} in {where}: expected an integer, got {json_text(value)}.")
    if not lo <= value <= hi:
        raise ConfigError(f"Invalid {key} in {where}: must be between {lo} and {hi}, got {value}.")
    return value


def _parse_bool(value: Any, key: str, where: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"Invalid {key} in {where}: expected true or false, got {json_text(value)}.")
    return value


def _parse_path(value: Any, key: str, where: str, root: Path) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Invalid {key} in {where}: expected a non-empty path string.")
    if "\x00" in value:  # no file system takes it: every use of the path would fail
        raise ConfigError(f"Invalid {key} in {where}: a path cannot hold the character NUL (\\u0000).")
    p = Path(value.strip()).expanduser()
    if not p.is_absolute():
        p = root / p
    return p.resolve()


def _parse_destination(value: Any, where: str) -> str:
    if not isinstance(value, str) or value.strip().lower() not in DESTINATIONS:
        raise ConfigError(
            f"Invalid destination in {where}: expected one of {', '.join(DESTINATIONS)}, "
            f"got {json_text(value)}."
        )
    return value.strip().lower()


def _parse_drive_folder(value: Any, where: str) -> str:
    """Folder path on the drive, e.g. ``"tgdl"`` or ``"Archive/Telegram"`` (no empty parts)."""
    if not isinstance(value, str):
        raise ConfigError(f"Invalid drive_folder in {where}: expected a folder name, got {json_text(value)}.")
    parts = [part.strip() for part in value.replace("\\", "/").split("/")]
    if not parts or any(not part or part in (".", "..") for part in parts):
        raise ConfigError(f"Invalid drive_folder in {where}: expected a folder name, got {json_text(value)}.")
    return "/".join(parts)


def _credentials_pair(
    id_value: Any, hash_value: Any, id_key: str, hash_key: str, where: str
) -> tuple[int, str] | None:
    """Validate a credentials pair from one source; None when the source has neither."""
    has_id = id_value not in (None, "")
    has_hash = hash_value not in (None, "")
    if not has_id and not has_hash:
        return None
    if not has_id:
        raise ConfigError(f"{where} sets {hash_key} but not {id_key}. Provide both or neither.")
    if not has_hash:
        raise ConfigError(f"{where} sets {id_key} but not {hash_key}. Provide both or neither.")
    return _parse_api_id(id_value, where), _parse_api_hash(hash_value, where)


# ─── Public API ───────────────────────────────────────────────


def load_settings(
    root: Path | None = None,
    *,
    require_credentials: bool = True,
    read_credentials: bool = True,
    hooks: bool = True,
) -> Settings:
    """Load the settings for the project at `root` (default: :func:`default_root`).

    Raises :class:`MissingCredentialsError` when no credentials are found (unless
    ``require_credentials=False``, which yields ``api_id=0`` / ``api_hash=""`` — enough for
    offline commands such as ``analyze`` on a dump or ``search``) and :class:`ConfigError`
    for invalid values. ``read_credentials=False`` does not look for the credentials at all
    (``api_id=0``), so the other settings load whatever state they are in (`tgdl doctor`
    examines them on its own). ``hooks=False`` (`--no-hooks`) leaves the ``hooks`` key
    unread: a run without hooks is not stopped by a mistake in them.
    """
    root = (Path(root).expanduser() if root is not None else default_root()).resolve()
    local_path = root / CONFIG_FILE_NAME
    legacy_path = root.parent / CONFIG_FILE_NAME
    local = _read_json_object(local_path) or {}

    unknown = sorted(k for k in local if k not in _KNOWN_KEYS and not k.startswith("_"))
    if unknown:
        log.debug("Ignoring unknown keys in %s: %s", local_path, ", ".join(unknown))

    # Credentials.
    creds: tuple[int, str] | None = None
    if read_credentials:
        creds = _credentials_pair(
            os.environ.get(ENV_API_ID, "").strip(),
            os.environ.get(ENV_API_HASH, "").strip(),
            ENV_API_ID,
            ENV_API_HASH,
            "the environment",
        )
    source = "environment" if creds else ""
    if creds is None and read_credentials:
        creds = _credentials_pair(
            local.get("api_id"), local.get("api_hash"), "api_id", "api_hash", str(local_path)
        )
        source = str(local_path) if creds else ""
    if creds is None and read_credentials and legacy_path != local_path:
        legacy = _read_json_object(legacy_path) or {}
        creds = _credentials_pair(
            legacy.get("apiId"), legacy.get("apiHash"), "apiId", "apiHash", str(legacy_path)
        )
        source = f"{legacy_path} (legacy)" if creds else ""
    if creds is None:
        if require_credentials and read_credentials:
            raise MissingCredentialsError(
                "Telegram API credentials not found. Set the environment variables "
                f'{ENV_API_ID} and {ENV_API_HASH}, or create {local_path} with "api_id" and '
                f'"api_hash" (see config.example.json). {_CREDENTIALS_HELP}'
            )
        creds = (0, "")
    api_id, api_hash = creds

    # Optional settings.
    where = str(local_path)
    export_dir = (
        _parse_path(local["export_dir"], "export_dir", where, root)
        if local.get("export_dir") is not None
        else root / "export"
    )
    tdjson_path = (
        _parse_path(local["tdjson_path"], "tdjson_path", where, root)
        if local.get("tdjson_path") is not None
        else None
    )
    concurrency = (
        _parse_int(local["concurrency"], "concurrency", where, 1, MAX_CONCURRENCY)
        if local.get("concurrency") is not None
        else DEFAULT_CONCURRENCY
    )
    retries = (
        _parse_int(local["retries"], "retries", where, 0, MAX_RETRIES)
        if local.get("retries") is not None
        else DEFAULT_RETRIES
    )
    parallel_parts = (
        _parse_int(local["parallel_parts"], "parallel_parts", where, 0, MAX_PARALLEL_PARTS)
        if local.get("parallel_parts") is not None
        else DEFAULT_PARALLEL_PARTS
    )
    destination = (
        _parse_destination(local["destination"], where)
        if local.get("destination") is not None
        else DESTINATION_LOCAL
    )
    drive_folder = (
        _parse_drive_folder(local["drive_folder"], where)
        if local.get("drive_folder") is not None
        else DEFAULT_DRIVE_FOLDER
    )
    drive_credentials = (
        _parse_path(local["drive_credentials"], "drive_credentials", where, root)
        if local.get("drive_credentials") is not None
        else None
    )
    space_check = (
        _parse_bool(local["space_check"], "space_check", where)
        if local.get("space_check") is not None
        else True
    )
    log_keep = (
        _parse_int(local["log_keep"], "log_keep", where, 0, MAX_LOG_KEEP)
        if local.get("log_keep") is not None
        else DEFAULT_LOG_KEEP
    )
    refresh_exports = (
        _parse_bool(local["refresh_exports"], "refresh_exports", where)
        if local.get("refresh_exports") is not None
        else True
    )
    try:
        hooks_config = parse_hooks(local.get("hooks") if hooks else None, root)
    except HookConfigError as exc:
        raise ConfigError(f"Invalid {exc.key} in {where}: {exc}") from None

    return Settings(
        api_id=api_id,
        api_hash=api_hash,
        root=root,
        data_dir=root / "data",
        export_dir=export_dir,
        tdjson_path=tdjson_path,
        concurrency=concurrency,
        retries=retries,
        parallel_parts=parallel_parts,
        credentials_source=source,
        destination=destination,
        drive_folder=drive_folder,
        drive_credentials=drive_credentials,
        space_check=space_check,
        log_keep=log_keep,
        refresh_exports=refresh_exports,
        hooks=hooks_config,
    )


def _relative_to_root(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return str(path)


def save_config(
    root: Path | None = None,
    *,
    api_id: int,
    api_hash: str,
    export_dir: Path | str | None = None,
    tdjson_path: Path | str | None = None,
    concurrency: int | None = None,
    retries: int | None = None,
) -> Path:
    """Write ``<root>/config.json`` (used by a setup command) and return its path.

    Keys already present in the file (including unknown ones) are kept unless overridden.
    Paths inside the project root are stored relative to it. Values are validated with the
    same rules as :func:`load_settings`; the file is replaced atomically.
    """
    root = (Path(root).expanduser() if root is not None else default_root()).resolve()
    path = root / CONFIG_FILE_NAME
    where = "the new configuration"
    data: dict[str, Any] = dict(_read_json_object(path) or {})
    data["api_id"] = _parse_api_id(api_id, where)
    data["api_hash"] = _parse_api_hash(api_hash, where)
    if export_dir is not None:
        data["export_dir"] = _relative_to_root(_parse_path(str(export_dir), "export_dir", where, root), root)
    if tdjson_path is not None:
        data["tdjson_path"] = _relative_to_root(
            _parse_path(str(tdjson_path), "tdjson_path", where, root), root
        )
    if concurrency is not None:
        data["concurrency"] = _parse_int(concurrency, "concurrency", where, 1, MAX_CONCURRENCY)
    if retries is not None:
        data["retries"] = _parse_int(retries, "retries", where, 0, MAX_RETRIES)

    _write_config(path, data)
    return path


def _write_config(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    log.info("Configuration saved to %s", path)


def parse_drive_folder(value: Any, where: str = "the folder") -> str:
    """A folder path on the drive as tgdl stores it (``A/B``, no empty parts); raises
    :class:`ConfigError` for anything else."""
    return _parse_drive_folder(value, where)


def save_drive_folder(root: Path, folder: str) -> str:
    """Set ``drive_folder`` in ``<root>/config.json`` and leave every other key as it is
    (credentials found elsewhere are not copied into the file). Returns the stored value."""
    path = Path(root) / CONFIG_FILE_NAME
    value = _parse_drive_folder(folder, "the new drive folder")
    data: dict[str, Any] = dict(_read_json_object(path) or {})
    data["drive_folder"] = value
    _write_config(path, data)
    return value


def save_settings(settings: Settings) -> Path:
    """Persist `settings` to ``<settings.root>/config.json`` (see :func:`save_config`)."""
    return save_config(
        settings.root,
        api_id=settings.api_id,
        api_hash=settings.api_hash,
        export_dir=settings.export_dir,
        tdjson_path=settings.tdjson_path,
        concurrency=settings.concurrency,
        retries=settings.retries,
    )


def settings_summary(settings: Settings) -> Mapping[str, str]:
    """Key/value view of the settings for diagnostics (the API hash is masked)."""
    masked = settings.api_hash[:4] + "…" if settings.api_hash else "(none)"
    return {
        "api_id": str(settings.api_id or "(none)"),
        "api_hash": masked,
        "credentials": settings.credentials_source or "(none)",
        "root": str(settings.root),
        "export_dir": str(settings.export_dir),
        "data_dir": str(settings.data_dir),
        "tdjson_path": str(settings.tdjson_path) if settings.tdjson_path else "(tdjson package)",
        "concurrency": str(settings.concurrency),
        "retries": str(settings.retries),
        "parallel_parts": str(settings.parallel_parts) if settings.parallel_parts else "0 (TDLib downloader)",
        "destination": settings.destination,
        "drive_folder": settings.drive_folder,
        "drive_login": "saved" if settings.drive_token_path.is_file() else "(not logged in)",
        "space_check": "on" if settings.space_check else "off",
        "log_keep": str(settings.log_keep) if settings.log_keep else "0 (keep every session log)",
        "refresh_exports": "on" if settings.refresh_exports else "off",
        "hooks": settings.hooks.describe(),
    }
