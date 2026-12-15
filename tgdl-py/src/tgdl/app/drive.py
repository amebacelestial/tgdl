"""The third layer of `App`: drive mode.

The channel's folder on the cloud drive, the drive login, the upload manager and the checks
of what the drive holds.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from rich.markup import escape

from tgdl.app.errors import PATCHED_TDLIB_HELP, AppError, drive_setup_help
from tgdl.app.store import AppStore
from tgdl.app.types import MANIFEST_SAVE_INTERVAL, ChannelData, _DriveState
from tgdl.models import Entry, EntryStatus
from tgdl.ui import plural

if TYPE_CHECKING:
    from tgdl.config import Settings
    from tgdl.downloader.remote import LocalSource
    from tgdl.models import IndexResult
    from tgdl.ops.integrity import IntegrityReport
    from tgdl.remote.base import RemoteAccount, RemoteFile, RemoteListing, RemoteStore
    from tgdl.store.manifest import Manifest
    from tgdl.tdlib.api import TdApi

log = logging.getLogger("tgdl.app")


class AppDrive(AppStore):
    """The third layer of `App`: drive mode, where new downloads go to the cloud drive."""

    # ─── drive mode ───────────────────────────────────────────

    @property
    def drive_requested(self) -> bool:
        """Whether new downloads of this session go to the cloud drive."""
        if self.drive is not None:
            return self.drive
        from tgdl.config import DESTINATION_DRIVE

        return self.settings.destination == DESTINATION_DRIVE

    @property
    def drive_logged_in(self) -> bool:
        """True when a drive login is saved (it may still have expired)."""
        settings = self.settings
        return settings.drive_client_path.is_file() and settings.drive_token_path.is_file()

    def _with_destination(self, data: ChannelData) -> ChannelData:
        """Mark the channel as a drive channel when asked for, or when it already lives there
        (a folder that was only chosen, and does not exist yet, does not decide that). A
        channel whose folder was found gone still lives there: it waits for a new folder."""
        info = self.manifest(data.out_dir).remote
        on_drive = bool(info.get("folder_id") or info.get("provider"))
        data.drive = self.drive_requested or on_drive
        if data.drive:
            self._drive[data.chat.id] = _DriveState(data)
        else:
            self._drive.pop(data.chat.id, None)
        return data

    def _apply_folder_choice(self, data: ChannelData) -> ChannelData:
        """`--drive-folder`: the folder asked for on the command line becomes the channel's."""
        if data.drive and self.drive_folder_choice:
            self.set_drive_folder(data, self.drive_folder_choice)
        return data

    # The channel's folder on the drive. By default `drive_folder`/<channel title>; the user
    # can choose any other path before the first file is sent. Once the folder exists it is
    # followed by its id, so it can be moved or renamed on the drive's own website.

    def default_drive_folder(self, data: ChannelData) -> str:
        """Where the channel goes on the drive when nobody chose a folder."""
        return "/".join([self.settings.drive_folder, self._remote_folder_name(data)])

    def drive_folder(self, data: ChannelData) -> str:
        """The channel's folder path on the drive: where its files are, else the path the
        user chose, else the default."""
        from tgdl.store.manifest import REMOTE_WANTED

        info = self.manifest(data.out_dir).remote
        if info.get("folder_id") and info.get("folder"):
            return str(info["folder"])
        return str(info.get(REMOTE_WANTED) or "") or self.default_drive_folder(data)

    def drive_folder_created(self, data: ChannelData) -> bool:
        """True when files of the channel were already sent to a folder on the drive."""
        return bool(self.manifest(data.out_dir).remote.get("folder_id"))

    def drive_folder_chosen(self, data: ChannelData) -> bool:
        """True when the channel's folder is settled: it exists, or the user chose its path."""
        from tgdl.store.manifest import REMOTE_WANTED

        info = self.manifest(data.out_dir).remote
        return bool(info.get("folder_id") or info.get(REMOTE_WANTED))

    def drive_folders_in_use(self, *, skip: int | None = None) -> list[tuple[str, str]]:
        """`(folder path, channel id)` of the channels of this export folder that have a
        folder on the drive, created or only chosen (`skip`: a chat id to leave out)."""
        from tgdl.store.layout import META_DIR_NAME
        from tgdl.store.manifest import REMOTE_WANTED, Manifest

        found: list[tuple[str, str]] = []
        for meta in sorted(self.settings.export_dir.glob(f"*/{META_DIR_NAME}")):
            if skip is not None and meta.parent.name == str(skip):
                continue
            info = Manifest.load(meta).remote
            created = str(info.get("folder") or "") if info.get("folder_id") else ""
            path = created or str(info.get(REMOTE_WANTED) or "")
            if path:
                found.append((path, meta.parent.name))
        return found

    def set_drive_folder(self, data: ChannelData, folder: str) -> str:
        """Choose the channel's folder on the drive (`A/B/C`; created when the first file is
        sent). Returns the path as stored. Refused once files were sent, and for the folder
        of another channel."""
        from tgdl.config import ConfigError, parse_drive_folder
        from tgdl.store.manifest import REMOTE_LOST, REMOTE_WANTED

        try:
            path = parse_drive_folder(folder)
        except ConfigError:
            raise AppError(
                f"{folder!r} is not a folder path. Use folder names separated by /, "
                "for example Archive/Design."
            ) from None
        manifest = self.manifest(data.out_dir)
        info = manifest.remote
        if info.get("folder_id"):
            current = str(info.get("folder") or "")
            if current.casefold() == path.casefold():
                return current
            raise AppError(
                f"The files of this channel are already on the drive, in {current}. To have them "
                "somewhere else, move or rename that folder on the Google Drive website: tgdl "
                "keeps sending to it wherever it is."
            )
        for used, channel in self.drive_folders_in_use(skip=data.chat.id):
            if used.casefold() == path.casefold():
                raise AppError(
                    f"{used} is already the drive folder of another channel ({channel}). "
                    "Choose another folder."
                )
        # A channel whose folder was found gone stays a drive channel whatever is chosen.
        kept = {key: info[key] for key in ("provider", REMOTE_LOST) if info.get(key)}
        manifest.remote = {**kept, REMOTE_WANTED: path}
        manifest.save()
        log.info("Channel %s: drive folder chosen: %s", data.chat.id, path)
        return path

    def set_default_drive_folder(self, folder: str) -> str:
        """Change `drive_folder` (the folder new channels go into by default) in config.json."""
        from tgdl.config import ConfigError, save_drive_folder

        try:
            value = save_drive_folder(self.settings.root, folder)
        except ConfigError:
            raise AppError(
                f"{folder!r} is not a folder path. Use folder names separated by /, "
                "for example Archive/Telegram."
            ) from None
        self.settings.drive_folder = value
        return value

    def _new_store(self, settings: Settings) -> RemoteStore:
        from tgdl.remote.base import RemoteAuthError
        from tgdl.remote.gdrive import GoogleDrive
        from tgdl.remote.oauth import ClientSecrets, Credentials, TokenStore

        if not settings.drive_client_path.is_file():
            raise AppError(drive_setup_help(settings.drive_client_path))
        try:
            secrets = ClientSecrets.load(settings.drive_client_path)
        except RemoteAuthError as exc:
            raise AppError(str(exc)) from exc
        credentials = Credentials(secrets, TokenStore(settings.drive_token_path))
        if not credentials.logged_in:
            raise AppError("Not logged in to Google Drive. Run `tgdl drive login` first.")
        return GoogleDrive(credentials)

    async def remote_store(self) -> RemoteStore:
        """The session's cloud drive client (created on first use)."""
        if self._store is None:
            self._store = self._new_store(self.settings)
        return self._store

    async def drive_login(self) -> RemoteAccount:
        """Authorize tgdl in the browser, save the login and return the account."""
        from tgdl.remote.base import RemoteAuthError
        from tgdl.remote.oauth import ClientSecrets, TokenStore, authorize

        settings = self.settings
        if not settings.drive_client_path.is_file():
            raise AppError(drive_setup_help(settings.drive_client_path))
        try:
            secrets = ClientSecrets.load(settings.drive_client_path)
        except RemoteAuthError as exc:
            raise AppError(str(exc)) from exc
        cancelled = threading.Event()

        def show(url: str) -> None:
            self.console.print("Approve the access in your browser. If it did not open, visit:")
            self.console.print(url, soft_wrap=True, highlight=False, markup=False)

        def on_interrupt() -> bool:
            cancelled.set()
            return True

        with self.interrupts.handler(on_interrupt):
            try:
                token = await asyncio.to_thread(authorize, secrets, on_url=show, cancelled=cancelled)
            except RemoteAuthError as exc:
                raise AppError(f"Google Drive login failed: {exc}") from exc
        TokenStore(settings.drive_token_path).save(token)
        self._store = None
        log.info("Drive login saved")
        return await (await self.remote_store()).account()

    def drive_logout(self) -> bool:
        """Forget the saved drive login; True if there was one."""
        from tgdl.remote.oauth import TokenStore

        self._store = None
        return TokenStore(self.settings.drive_token_path).delete()

    async def _check_remote_folder(self, data: ChannelData, *, keep: bool = False) -> None:
        """If the channel's folder was deleted on the drive, forget what was uploaded to it.

        `keep` (sync): forget nothing and raise `DriveFolderGoneError` instead, also for a
        channel whose folder an earlier session forgot and nobody made again; the channel
        fails that round and stays as it is, so restoring the folder from the trash is
        enough."""
        from tgdl.app.errors import DriveFolderGoneError
        from tgdl.remote.base import RemoteError
        from tgdl.store.manifest import REMOTE_LOST

        manifest = self.manifest(data.out_dir)
        info = manifest.remote
        folder_id = str(info.get("folder_id") or "")
        if not folder_id:
            if keep and info.get("provider"):
                raise DriveFolderGoneError(
                    str(info.get(REMOTE_LOST) or self.drive_folder(data)), forgotten=True
                )
            return
        try:
            store = await self.remote_store()
            exists = await store.folder_exists(folder_id)
        except AppError:
            return  # not logged in: reported when a download is attempted
        except RemoteError as exc:
            self.console.print(
                f"[yellow]Could not check the channel's folder on the drive: {escape(str(exc))}[/yellow]"
            )
            return
        if exists:
            return
        if keep:
            raise DriveFolderGoneError(str(info.get("folder") or self.drive_folder(data)))
        forgotten = manifest.forget_remote()
        manifest.save()
        log.warning("Remote folder %s of %s is gone; %d records dropped", folder_id, data.chat.id, forgotten)
        self.console.print(
            f"[yellow]The channel's folder no longer exists on {store.label}: "
            f"{plural(forgotten, 'uploaded file')} will be sent again.[/yellow]"
        )

    def _apply_remote_status(self, data: ChannelData, index: IndexResult) -> None:
        """Drive mode: an entry is done when the manifest says its file was uploaded; the
        session remembers the index's strategy (what uploads are recorded with)."""
        state = self._drive.setdefault(data.chat.id, _DriveState(data))
        state.strategy = index.strategy.strategy
        elsewhere = self.remote_statuses(data, index)
        if elsewhere and elsewhere != state.elsewhere:
            one = elsewhere == 1
            self.console.print(
                f"[yellow]{plural(elsewhere, 'file')} already on the drive {'is' if one else 'are'} "
                f"stored under another layout; {'it is' if one else 'they are'} not sent again. "
                "“Move the files on the drive to this layout”, on the channel's page, moves "
                f"{'it' if one else 'them'}.[/yellow]"
            )
        state.elsewhere = elsewhere

    def remote_statuses(self, data: ChannelData, index: IndexResult) -> int:
        """Drive mode, nothing else: an entry is done when the manifest says its file was
        uploaded. Returns how many of those are stored under another layout."""
        from tgdl.store.manifest import relative_posix

        manifest = self.manifest(data.out_dir)
        elsewhere = 0
        for entry in index.entries:
            record = manifest.get(entry.msg.id)
            uploaded = (
                record is not None
                and bool(record.remote_id)
                and (not entry.size or record.size == entry.size)
            )
            entry.status = EntryStatus.DONE if uploaded else EntryStatus.PENDING
            if uploaded and record is not None and record.path != relative_posix(entry.path, data.out_dir):
                elsewhere += 1
        return elsewhere

    def destination_label(self, data: ChannelData) -> str:
        """Where the channel's files go, for messages."""
        if not data.drive:
            return str(data.out_dir)
        return f"Google Drive › {self.drive_folder(data)}"

    @staticmethod
    def _remote_folder_name(data: ChannelData) -> str:
        from tgdl.indexer.paths import safe_component
        from tgdl.indexer.text import sanitize

        return safe_component(sanitize(data.title)) or str(data.chat.id)

    def _remote_folder_taken(self, folder_id: str, chat_id: int) -> bool:
        """True when another channel of this export folder already uploads into `folder_id`."""
        from tgdl.store.layout import META_DIR_NAME
        from tgdl.store.manifest import Manifest

        for meta in self.settings.export_dir.glob(f"*/{META_DIR_NAME}"):
            if meta.parent.name == str(chat_id):
                continue
            if Manifest.load(meta).remote.get("folder_id") == folder_id:
                return True
        return False

    async def _remote_target(self, state: _DriveState) -> Any:
        """The channel's folder on the drive (created, and remembered in the manifest, once)."""
        from tgdl.downloader.remote import RemoteTarget

        if state.target is not None:
            return state.target
        data = state.data
        store = await self.remote_store()
        manifest = self.manifest(data.out_dir)
        info = manifest.remote
        folder_id = str(info.get("folder_id") or "") if info.get("provider") == store.provider else ""
        label = str(info.get("folder") or "")
        if folder_id and not await store.folder_exists(folder_id):
            if state.keep_folder:  # sync: never a new folder behind the user's back
                from tgdl.app.errors import DriveFolderGoneError

                raise DriveFolderGoneError(label or self.drive_folder(data))
            folder_id = ""
        if not folder_id:
            if state.keep_folder and info.get("provider"):
                from tgdl.app.errors import DriveFolderGoneError

                raise DriveFolderGoneError(self.drive_folder(data), forgotten=True)
            from tgdl.store.manifest import REMOTE_WANTED

            wanted = str(info.get(REMOTE_WANTED) or "")  # the path the user chose, if any
            parts = (wanted or self.default_drive_folder(data)).split("/")
            folder_id = await store.ensure_path(store.root_id, parts)
            if self._remote_folder_taken(folder_id, data.chat.id):
                # Another channel already sends to that folder: keep the two apart.
                parts = [*parts[:-1], f"{parts[-1]} [{data.chat.id}]"]
                folder_id = await store.ensure_path(store.root_id, parts)
            label = "/".join(parts)
            remote = {"provider": store.provider, "folder_id": folder_id, "folder": label}
            if wanted:
                remote[REMOTE_WANTED] = wanted
            manifest.remote = remote
            manifest.save()
            log.info(
                "Channel %s uploads to %s folder %s (%s)", data.chat.id, store.provider, label, folder_id
            )
        state.target = RemoteTarget(store, folder_id, data.out_dir, label)
        self.console.print(f"[dim]Destination: {store.label} › {escape(label)}[/dim]")
        return state.target

    def local_sources(self, data: ChannelData, entries: Sequence[Entry]) -> dict[int, LocalSource]:
        """Drive mode: the entries whose file tgdl downloaded to this computer (the manifest
        records it) and that is still complete there (message id -> the copy). Those are
        uploaded from the disk instead of being read from Telegram; the local files are left
        as they are."""
        from tgdl.downloader.remote import local_sources

        return local_sources(entries, self.manifest(data.out_dir), data.out_dir) if data.drive else {}

    async def streams_from_telegram(self) -> bool:
        """Whether the TDLib build can read files from Telegram in parts: drive mode needs it
        for every file that is not complete on this computer."""
        return bool(await (await self.api()).supports_remote_read())

    def _new_remote_manager(
        self,
        api: TdApi,
        target: Any,
        local: Mapping[int, LocalSource] | None = None,
        streaming: bool = True,
        recorded: Mapping[str, int] | None = None,
    ) -> Any:
        from tgdl.downloader.remote import RemoteDownloadManager

        return RemoteDownloadManager(
            api,
            target,
            concurrency=self.settings.concurrency,
            retries=self.settings.retries,
            local=local,
            streaming=streaming,
            recorded=recorded,
        )

    async def _remote_manager(
        self, api: TdApi, state: _DriveState, local: Mapping[int, LocalSource] | None = None
    ) -> Any:
        """The upload manager. Files in `local` come from this computer; the others are read
        from Telegram in parts, which needs the patched TDLib build."""
        streaming = await api.supports_remote_read()
        if not streaming and not local:
            raise AppError(PATCHED_TDLIB_HELP)
        target = await self._remote_target(state)
        # Files of the channel already on the drive, maybe under another layout: never replaced.
        manifest = self.manifest(state.data.out_dir)
        recorded = {r.remote_id: r.msg_id for r in manifest.remote_records}
        return self._new_remote_manager(api, target, local, streaming, recorded)

    def _record_upload(
        self, state: _DriveState, manifest: Manifest, entry: Entry, remote: RemoteFile
    ) -> None:
        """Remember one finished upload right away: the manifest is its only local trace."""
        entry.status = EntryStatus.DONE
        manifest.record(entry, state.data.out_dir, state.strategy or None, remote=remote)
        now = time.monotonic()
        if now - state.saved_at >= MANIFEST_SAVE_INTERVAL:
            manifest.save()
            state.saved_at = now

    async def verify_entries(self, data: ChannelData, entries: Sequence[Entry]) -> IntegrityReport:
        """Integrity check against the disk, or against the drive for drive channels."""
        if not data.drive:
            return self.verify(entries)
        return await self._verify_remote(data, entries)

    async def _verify_remote(self, data: ChannelData, entries: Sequence[Entry]) -> IntegrityReport:
        """Compare the manifest's uploads with what the drive holds now (name, size, MD5).

        Files that are gone are forgotten (they become pending again); files that differ are
        reported as partial.
        """
        from pathlib import PurePosixPath

        from tgdl.ops.integrity import IntegrityReport

        report = IntegrityReport()
        manifest = self.manifest(data.out_dir)
        root_id = str(manifest.remote.get("folder_id") or "")
        store = await self.remote_store() if root_id else None
        listings: dict[str, RemoteListing] = {}
        folders: dict[tuple[str, ...], str | None] = {(): root_id or None}

        async def listing(folder_id: str) -> RemoteListing:
            assert store is not None
            if folder_id not in listings:
                listings[folder_id] = await store.listing(folder_id, refresh=True)
            return listings[folder_id]

        async def folder(parts: tuple[str, ...]) -> str | None:
            if parts not in folders:
                parent = await folder(parts[:-1])
                folders[parts] = (await listing(parent)).folder(parts[-1]) if parent else None
            return folders[parts]

        changed = False
        # Files recorded for a message: another record never takes one of them for its own.
        claimed = {r.remote_id: r.msg_id for r in manifest.remote_records}
        with self.console.status("Checking the files on the drive…"):
            for entry in entries:
                report.checked += 1
                record = manifest.get(entry.msg.id)
                if record is None or not record.remote_id or store is None:
                    entry.status = EntryStatus.PENDING
                    report.missing.append(entry)
                    continue
                parts = PurePosixPath(record.path).parts
                folder_id = await folder(parts[:-1])
                # The recorded file first: another file may have the same name there.
                found = (await listing(folder_id)).file(parts[-1], record.remote_id) if folder_id else None
                if (
                    found is not None
                    and found.id != record.remote_id
                    and claimed.setdefault(found.id, entry.msg.id) != entry.msg.id
                ):
                    found = None  # the file of another message left at this name: not this one's
                if found is None:
                    manifest.forget(entry.msg.id)
                    changed = True
                    entry.status = EntryStatus.PENDING
                    report.missing.append(entry)
                elif found.size == record.size and (
                    not record.md5 or not found.md5 or found.md5 == record.md5
                ):
                    if found.id != record.remote_id:
                        record.remote_id = found.id
                        changed = True
                    entry.status = EntryStatus.DONE
                    report.ok.append(entry)
                else:
                    if found.id != record.remote_id:
                        record.remote_id = found.id
                        changed = True
                    entry.status = EntryStatus.PARTIAL
                    report.partial.append(entry)
                    report.actual_sizes[entry.msg.id] = found.size
        if changed:
            manifest.save()
        log.info(
            "Drive integrity of %s: %d checked, %d ok, %d different, %d missing",
            data.chat.id,
            report.checked,
            len(report.ok),
            len(report.partial),
            len(report.missing),
        )
        return report

    async def reset_partial(
        self, data: ChannelData, entries: Sequence[Entry], failed: dict[int, str] | None = None
    ) -> list[Entry]:
        """Make partial files downloadable again: delete them locally, or move the differing
        copies on the drive to its trash. Returns the entries that are pending again; those
        that could not be removed keep their status and, when `failed` is given, are put
        there with the reason (message id -> why)."""
        if not data.drive:
            return self.delete_partial(entries, failed)
        from tgdl.remote.base import RemoteError

        store = await self.remote_store()
        manifest = self.manifest(data.out_dir)
        reset: list[Entry] = []
        for entry in entries:
            if entry.status is not EntryStatus.PARTIAL:
                continue
            record = manifest.get(entry.msg.id)
            if record is not None and record.remote_id:
                try:
                    await store.trash(record.remote_id)
                except RemoteError as exc:
                    log.warning("Could not trash %s on the drive: %s", record.path, exc)
                    if failed is not None:
                        failed[entry.msg.id] = str(exc)
                    continue
                manifest.forget(entry.msg.id)
            entry.status = EntryStatus.PENDING
            reset.append(entry)
        manifest.save()
        return reset
