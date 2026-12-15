"""The first layer of `App`: the session state, settings and logging, the TDLib client and the chats."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from rich.markup import escape

from tgdl.app.chats import match_chats, parse_chat_id, pick_chat
from tgdl.app.errors import TDJSON_HELP, AmbiguousChatError, AppError, ChatNotFoundError
from tgdl.app.interrupts import Interrupts
from tgdl.app.types import TAG_SEARCH_AUTO, _DriveState, _terminal_is_interactive
from tgdl.models import Chat, ChatKind
from tgdl.ui.screen import Screen

if TYPE_CHECKING:
    from rich.console import Console

    from tgdl.app.sources import ResolvedSource
    from tgdl.config import Settings
    from tgdl.hooks.runner import ChannelHooks, HookRunner
    from tgdl.remote.base import RemoteStore
    from tgdl.store.manifest import Manifest
    from tgdl.tdlib.api import TdApi
    from tgdl.tdlib.client import AuthHandler, TdClient

log = logging.getLogger("tgdl.app")


class AppBase:
    """The first layer of `App`: the whole session state (every attribute is set up in
    `__init__`), the settings and logging, the TDLib client, the chat list, and where a
    channel's files and manifest are."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        root: Path | None = None,
        verbose: bool = False,
        auth: AuthHandler | None = None,
        console: Console | None = None,
    ) -> None:
        self._settings = settings
        self._root = root
        self.verbose = verbose
        self._auth = auth
        if console is None:
            from tgdl.log import console as shared_console

            console = shared_console
        self.console = console
        self.interrupts = Interrupts()
        self.log_path: Path | None = None
        self._client: TdClient | None = None
        self._api: TdApi | None = None
        self._api_lock = asyncio.Lock()
        self._chats: list[Chat] | None = None
        #: How Telegram's hashtag search is used: one of the TAG_SEARCH_* modes.
        self.tag_search = TAG_SEARCH_AUTO
        #: Whether prompts may be shown (False for `--yes` runs and without a terminal).
        self.interactive = _terminal_is_interactive()
        self.api_starts = 0  # how many times a TDLib client was started (1 per session)
        #: Destination of new downloads: True = cloud drive, False = local folder,
        #: None = the `destination` setting. Channels already on the drive stay there.
        self.drive: bool | None = None
        #: `--drive-folder`: the folder on the drive for the channel of this run.
        self.drive_folder_choice: str | None = None
        #: Whether the last local download wrote `.part` files a later run continues from
        #: (the manager that reads files in parts) instead of throwaway ones.
        self.resumable_parts = False
        #: `space_check` of this run (`--no-space-check`); None = the `space_check` setting.
        self._space_check: bool | None = None
        #: False: the settings are loaded without the credentials (`require_credentials` reads them).
        self.read_credentials = True
        #: Pages of the interactive session (plain sequential output without a terminal).
        self.screen = Screen(console, enabled=lambda: self.interactive and self.console.is_terminal)
        self._store: RemoteStore | None = None
        self._drive: dict[int, _DriveState] = {}
        #: What this session is, for the tgdl that finds the data folder taken (`lock_session`).
        self.session_name = "tgdl"
        self._session_lock: Path | None = None
        #: Hooks (`tgdl.app.hooks`): False with `--no-hooks`; the runner is made on first use;
        #: the open download run of a chat, to which `download` reports finished files.
        self.hooks_enabled = True
        self.hook_runner: HookRunner | None = None
        self.channel_hooks: dict[int, ChannelHooks] = {}
        #: The formats the last `export` recorded to keep up to date (`tgdl.app.exports`).
        self.kept_up_to_date: list[str] = []

    # ─── settings / logging ───────────────────────────────────

    @property
    def settings(self) -> Settings:
        """Settings, loaded lazily. Credentials are only enforced when Telegram is needed."""
        if self._settings is None:
            from tgdl.config import load_settings

            self._settings = load_settings(
                self._root,
                require_credentials=False,
                read_credentials=self.read_credentials,
                hooks=self.hooks_enabled,
            )
        return self._settings

    @property
    def root(self) -> Path | None:
        """The project folder of the session, without loading the settings: theirs when they
        are loaded, else what `--root` named (None: `config.default_root`). `tgdl doctor`
        needs it when the settings cannot be loaded."""
        return self._settings.root if self._settings is not None else self._root

    @property
    def space_check(self) -> bool:
        """Whether a download is checked against the free space first: the `space_check`
        setting of config.json, unless this run said otherwise (`--no-space-check`)."""
        return self.settings.space_check if self._space_check is None else self._space_check

    @space_check.setter
    def space_check(self, value: bool) -> None:
        self._space_check = value

    async def ensure_credentials(self) -> Settings:
        """Settings with API credentials; when missing, offer to enter and save them (interactive)."""
        from tgdl.config import MissingCredentialsError, load_settings, save_config

        try:
            return self.require_credentials()
        except MissingCredentialsError as exc:
            if not self.interactive:
                raise
            from tgdl.ui import prompts

            self.console.print(f"[yellow]{escape(str(exc))}[/yellow]")
            try:
                wanted = await prompts.confirm("Enter your api_id and api_hash now (saved to config.json)?")
            except prompts.PromptUnavailable:
                raise exc from None
            if not wanted:
                raise
            api_id = await prompts.text(
                "api_id:", validate=lambda v: v.strip().isdigit() or "The api_id is a number."
            )
            api_hash = await prompts.text(
                "api_hash:",
                validate=lambda v: (
                    (len(v.strip()) >= 16 and v.strip().isalnum()) or "Paste the 32-character hash."
                ),
            )
            root = self.settings.root
            path = save_config(root, api_id=int(api_id.strip()), api_hash=api_hash.strip())
            self.console.print(f"[green]✔ Saved to {escape(str(path))}[/green]")
            self._settings = load_settings(root, hooks=self.hooks_enabled)
            return self._settings

    def require_credentials(self) -> Settings:
        settings = self.settings
        if not settings.has_credentials:
            from tgdl.config import load_settings

            # Raises MissingCredentialsError with setup instructions (unless they appeared meanwhile).
            self._settings = settings = load_settings(settings.root, hooks=self.hooks_enabled)
        return settings

    def start_logging(self, *, to_file: bool = True) -> None:
        """Console logging (+ a session log file under data/logs when `to_file`; the oldest
        session logs beyond the `log_keep` setting are deleted then)."""
        from tgdl.log import prune_session_logs, session_log_path, setup_logging

        log_file: Path | None = None
        if to_file:
            try:
                log_file = session_log_path(self.settings)
            except Exception as exc:  # config problems are reported later, where they matter
                log.debug("No session log: %s", exc)
        try:
            setup_logging(log_file, verbose=self.verbose)
        except OSError as exc:  # a data folder that cannot hold it: the command runs without one
            if log_file is None:
                raise
            setup_logging(None, verbose=self.verbose)
            log.warning("No session log: %s cannot be written (%s).", log_file.parent, exc.strerror or exc)
            log_file = None
        self.log_path = log_file
        if log_file is not None:
            log.info("tgdl session started")
            try:
                removed = prune_session_logs(log_file.parent, self.settings.log_keep, log_file)
            except OSError as exc:  # the logs are a convenience: never stop a run over them
                log.debug("Old session logs not pruned: %s", exc)
            else:
                if removed:
                    log.info(
                        "%d old session log(s) deleted (log_keep %d)", len(removed), self.settings.log_keep
                    )

    # ─── TDLib client ─────────────────────────────────────────

    @property
    def connected(self) -> bool:
        return self._api is not None

    def _auth_handler(self) -> AuthHandler:
        if self._auth is None:
            from tgdl.ui.auth import QuestionaryAuth

            self._auth = QuestionaryAuth(self.console)
        return self._auth

    def use_auth(self, auth: AuthHandler) -> None:
        """Answer TDLib's login questions with `auth` from now on (an unattended command
        installs one that refuses instead of asking)."""
        self._auth = auth

    def lock_session(self) -> None:
        """Claim the data folder for this process: TDLib's database serves one process at a
        time. Raises `AlreadyRunningError`, at once, when another tgdl holds it; `close()`
        gives it back. The lock cannot go stale (`tgdl.store.lock`)."""
        if self._session_lock is not None:
            return
        from tgdl.app.errors import AlreadyRunningError
        from tgdl.store.lock import LOCK_FILE_NAME, LockBusy, hold

        path = self.settings.data_dir / LOCK_FILE_NAME
        try:
            hold(path, self._lock_holder())
        except LockBusy as busy:
            log.info("Data folder in use by %s", busy.holder)
            raise AlreadyRunningError(busy.holder) from None
        self._session_lock = path

    def _lock_holder(self) -> dict[str, object]:
        """What this process writes into the lock file for the tgdl that finds it taken."""
        import os
        from datetime import datetime

        started = datetime.now().isoformat(sep=" ", timespec="seconds")
        return {"pid": os.getpid(), "command": self.session_name, "started": started}

    def claim_library(self) -> None:
        """`lock_session` for a command that rewrites channel folders without Telegram
        (`tgdl export`, `tgdl verify`, `tgdl sync --pause/--resume`): the same lock, kept until
        the session closes, so that a scheduled sync and this command never write the same
        files at once. Raises `LibraryBusyError` when another tgdl holds it."""
        from tgdl.app.errors import AlreadyRunningError, LibraryBusyError

        try:
            self.lock_session()
        except AlreadyRunningError as busy:
            raise LibraryBusyError(busy.holder) from None

    @contextlib.contextmanager
    def library_lock(self) -> Iterator[None]:
        """Hold the data folder's lock while a channel's files, manifest or arrangement are
        rewritten (the menu's channel page, which may be offline and hold no lock yet): a
        scheduled sync downloading into the same folder would otherwise write it at the same
        time. Nothing to do when this session holds the lock already. Raises
        `LibraryBusyError`, before anything is done, when another tgdl holds it."""
        if self._session_lock is not None:
            yield
            return
        from tgdl.app.errors import LibraryBusyError
        from tgdl.store.lock import LOCK_FILE_NAME, LockBusy, drop, hold

        path = self.settings.data_dir / LOCK_FILE_NAME
        try:
            hold(path, self._lock_holder())
        except LockBusy as busy:
            log.info("Data folder in use by %s", busy.holder)
            raise LibraryBusyError(busy.holder) from None
        try:
            yield
        finally:
            drop(path)  # counted: a session that started meanwhile keeps it

    def unlock_session(self) -> None:
        path, self._session_lock = self._session_lock, None
        if path is not None:
            from tgdl.store.lock import drop

            drop(path)

    def _new_client(self, settings: Settings) -> TdClient:
        from tgdl.tdlib.client import TdClient

        return TdClient(
            settings.api_id,
            settings.api_hash,
            settings.tdlib_db_dir,
            settings.tdlib_files_dir,
            tdjson_path=settings.tdjson_path,
        )

    def _new_api(self, client: TdClient) -> TdApi:
        from tgdl.tdlib.api import TdApi

        return TdApi(client)

    async def api(self) -> TdApi:
        """The session's TdApi; the client is created and logged in on first use only."""
        if self._api is not None:
            return self._api
        async with self._api_lock:
            if self._api is not None:
                return self._api
            settings = await self.ensure_credentials()
            settings.ensure_dirs()
            self.lock_session()  # before TDLib opens its database: one tgdl at a time
            client = self._new_client(settings)
            # Before the client starts: the API listens to the updates TDLib sends from the
            # login on (the usernames of the chats come only that way).
            api = self._new_api(client)
            self.console.print("[dim]Connecting to Telegram…[/dim]")
            try:
                await client.start(self._auth_handler())
            except BaseException as exc:
                with contextlib.suppress(Exception):
                    await client.close()
                self.unlock_session()
                if isinstance(exc, ImportError | FileNotFoundError):
                    raise AppError(f"{TDJSON_HELP}\nDetails: {exc}") from exc
                if isinstance(exc, OSError) and not isinstance(exc, PermissionError):
                    raise AppError(f"{TDJSON_HELP}\nDetails: {exc}") from exc
                raise
            self._client = client
            self._api = api
            self.api_starts += 1
            log.info("TDLib client ready")
            return self._api

    async def account_name(self) -> str:
        """Display name of the logged-in account (uses `getMe`)."""
        await self.api()
        assert self._client is not None
        me = await self._client.invoke({"@type": "getMe"})
        name = " ".join(p for p in (me.get("first_name"), me.get("last_name")) if p).strip()
        usernames = (me.get("usernames") or {}).get("active_usernames") or []
        if usernames:
            name += f" (@{usernames[0]})"
        return name or str(me.get("id", "?"))

    async def close(self) -> None:
        client, self._client, self._api = self._client, None, None
        self._chats = None
        store, self._store = self._store, None
        if store is not None:
            with contextlib.suppress(Exception):
                await store.close()
        if client is not None:
            try:
                await client.close()
            except Exception:
                log.warning("Closing the TDLib client failed", exc_info=True)
        self.unlock_session()  # only now is the database free for another tgdl

    # ─── chats ────────────────────────────────────────────────

    async def chats(self, *, refresh: bool = False) -> list[Chat]:
        """Every chat of the account (main + archive lists), cached for the session."""
        if self._chats is None or refresh:
            api = await self.api()
            with self.console.status("Loading chats…"):
                self._chats = await api.list_chats()
        return list(self._chats)

    def local_channels(self) -> list[Chat]:
        """Channels that already have a history cache under the export dir (offline lookup).
        Only the beginning of each cache is read (`MessageCache.peek_info`): the messages are
        not needed to name a channel."""
        from tgdl.store.cache import MessageCache
        from tgdl.store.layout import META_DIR_NAME

        found: list[Chat] = []
        export_dir = self.settings.export_dir
        if not export_dir.is_dir():
            return found
        for meta in sorted(export_dir.glob(f"*/{META_DIR_NAME}")):
            chat_id = parse_chat_id(meta.parent.name)
            if chat_id is None:
                continue
            cache = MessageCache(meta)
            if not cache.exists:
                continue
            info = cache.peek_info()
            title = info.title if info and info.title else meta.parent.name
            usernames = info.usernames if info else ()
            found.append(Chat(id=chat_id, title=title, kind=ChatKind.UNKNOWN, usernames=usernames))
        return found

    async def resolve_chat(self, query: str, *, prefer_local: bool = False) -> Chat:
        """Resolve CHAT: a numeric id or a title substring, or an @username or a Telegram
        link (see `resolve_source`; a link to a post names its chat here, and says so).

        With `prefer_local`, channels with a local cache are tried first so offline commands
        (export, verify) need no login when the cache is there.
        """
        from tgdl.sources import parse_source

        if not parse_source(query).is_query:
            from rich.text import Text

            resolved = await self.resolve_source(query, prefer_local=prefer_local)
            for note in resolved.notes(whole_chat=True):
                self.console.print(Text(note, style="dim"))
            return resolved.chat
        chat_id = parse_chat_id(query)
        if prefer_local:
            local = self.local_channels()
            matches = match_chats(query, local)
            if len(matches) == 1:
                return matches[0]
            if len(matches) > 1:
                raise AmbiguousChatError(query, matches)
            if chat_id is not None:
                return Chat(id=chat_id, title=str(chat_id))
        chats = await self.chats()
        matches = match_chats(query, chats)
        if not matches and chat_id is not None:
            from tgdl.tdlib.client import TdError

            try:
                return await (await self.api()).get_chat(chat_id)
            except TdError as exc:
                raise ChatNotFoundError(f"Chat {chat_id} not found: {exc.message}") from exc
        return pick_chat(query, chats) if matches else pick_chat(query, [])

    async def resolve_source(self, text: str, *, prefer_local: bool = False) -> ResolvedSource:
        """The chat a source names and, for a link to a post, that post.

        A source is what `resolve_chat` takes, an @username, or a `t.me` / `tg://` link to a
        chat, to a post or to an invitation (`tgdl.sources` reads the text, `tgdl.app.sources`
        resolves it). Nothing is ever joined. Raises an `AppError` with one line for the user.
        """
        from tgdl.app.sources import resolve_source

        return await resolve_source(self, text, prefer_local=prefer_local)

    # ─── channel folder ───────────────────────────────────────

    def channel_dir(self, chat_id: int) -> Path:
        from tgdl.store.layout import channel_dir

        return channel_dir(self.settings, chat_id)

    def manifest(self, out_dir: Path) -> Manifest:
        from tgdl.store.layout import meta_dir
        from tgdl.store.manifest import Manifest

        return Manifest.load(meta_dir(out_dir))
