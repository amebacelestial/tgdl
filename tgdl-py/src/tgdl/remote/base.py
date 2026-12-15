"""Contract of a cloud destination ("drive mode"): files go straight from Telegram to the
remote storage, nothing is written to the local disk except tgdl's own metadata.

A store only needs folders, a listing, a streaming upload and moving a file it already holds
(for a new layout); `tgdl.remote.gdrive` is the Google Drive implementation. Ids are opaque
strings owned by the store.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol


class RemoteError(Exception):
    """The remote storage refused or failed an operation. The message is meant for the user."""

    #: False when no operation can succeed any more, this one or another (no space left, a
    #: daily limit reached, access revoked): a run ends at once instead of trying the others.
    retryable = True


class RemoteAuthError(RemoteError):
    """Not logged in, or the saved authorization no longer works."""

    retryable = False


class RemoteQuotaError(RemoteError):
    """A limit of the storage was reached: the account is full, or a limit of the account,
    of a shared drive or of the API project. The message says which."""

    retryable = False


class RemoteRefusedError(RemoteError):
    """The storage refused this operation on one file or folder (tgdl may not change it, or
    a limit of that folder): asking again cannot help, but the other files are not
    concerned, so the caller fails this one and goes on."""


class RemoteNotFoundError(RemoteError):
    """The file or folder was not found on the storage: deleted, in its trash, or not visible
    to this login (with Google Drive's ``drive.file`` scope a file of another OAuth client,
    or one whose access was removed, answers like a deleted one)."""


class RemoteUnavailableError(RemoteError):
    """The storage could not be reached, or kept answering "try again later", through every
    retry: the next request would most likely end the same way."""


@dataclass(frozen=True, slots=True)
class RemoteFile:
    id: str
    name: str
    size: int = 0
    md5: str = ""  # lowercase hex; "" when the store does not report one


@dataclass(slots=True)
class RemoteListing:
    """Direct children of a folder. Names are matched ignoring case, like Windows and macOS
    do, so a tree uploaded here looks the same when the drive is mounted as a local disk."""

    _folders: dict[str, str] = field(default_factory=dict)  # folded name -> id
    _files: dict[str, RemoteFile] = field(default_factory=dict)  # folded name -> file
    _folder_ids: list[str] = field(default_factory=list)  # every folder, also a second of a name
    _by_id: dict[str, RemoteFile] = field(default_factory=dict)  # every file, also a second of a name

    def folder(self, name: str) -> str | None:
        return self._folders.get(name.casefold())

    def file(self, name: str, prefer: str = "") -> RemoteFile | None:
        """The file called `name`. A folder may hold several files of one name (the storage
        allows it, and files that trade places pass through it): `prefer` is the id of the
        one wanted, returned when it is there under that name."""
        if prefer:
            wanted = self._by_id.get(prefer)
            if wanted is not None and wanted.name.casefold() == name.casefold():
                return wanted
        return self._files.get(name.casefold())

    def add_folder(self, name: str, folder_id: str) -> None:
        """Remember a folder; the first one seen under a name wins."""
        self._folders.setdefault(name.casefold(), folder_id)
        if folder_id not in self._folder_ids:
            self._folder_ids.append(folder_id)

    def add_file(self, file: RemoteFile, *, replace: bool = False) -> None:
        """Remember a file; the first one seen under a name wins unless `replace`."""
        if replace:
            self._files[file.name.casefold()] = file
        else:
            self._files.setdefault(file.name.casefold(), file)
        self._by_id[file.id] = file

    def remove_file(self, file_id: str) -> None:
        self._by_id.pop(file_id, None)
        for key in [k for k, f in self._files.items() if f.id == file_id]:
            del self._files[key]
            # Another file of that name, if any, is the one the name finds now.
            other = next((f for f in self._by_id.values() if f.name.casefold() == key), None)
            if other is not None:
                self._files[key] = other

    @property
    def empty(self) -> bool:
        """True when the folder holds no file and no folder (that the store can see)."""
        return not self._files and not self._folders

    @property
    def files(self) -> list[RemoteFile]:
        return list(self._files.values())

    @property
    def folder_ids(self) -> list[str]:
        """Ids of every folder in it (several folders may share a name)."""
        return list(self._folder_ids)

    @property
    def folder_count(self) -> int:
        return len(self._folders)


@dataclass(frozen=True, slots=True)
class RemoteAccount:
    name: str = ""
    email: str = ""
    limit: int = 0  # bytes; 0 = unlimited/unknown
    usage: int = 0  # bytes

    @property
    def free(self) -> int | None:
        """Bytes left, or None when the account has no known limit."""
        return max(0, self.limit - self.usage) if self.limit else None


class RemoteStore(Protocol):
    #: Short identifier stored in the manifest ("gdrive").
    provider: str
    #: Human-readable name for messages ("Google Drive").
    label: str
    #: Id of the storage's top folder.
    root_id: str

    async def account(self) -> RemoteAccount: ...

    async def listing(self, folder_id: str, *, refresh: bool = False) -> RemoteListing:
        """Children of a folder (cached per folder until `refresh`)."""
        ...

    async def ensure_folder(self, parent_id: str, name: str) -> str:
        """Id of the folder `name` inside `parent_id`, created when missing."""
        ...

    async def ensure_path(self, parent_id: str, parts: Sequence[str]) -> str:
        """`ensure_folder` along a path; returns the id of the last folder."""
        ...

    async def folder_exists(self, folder_id: str) -> bool: ...

    async def upload(
        self,
        folder_id: str,
        name: str,
        size: int,
        source: AsyncIterator[bytes],
        *,
        mime_type: str | None = None,
        modified: int | None = None,
        on_progress: Callable[[int], None] | None = None,
    ) -> RemoteFile:
        """Stream `source` (exactly `size` bytes, in order) into a new file and verify it.

        `on_progress(bytes)` reports bytes the storage has confirmed. Raises `RemoteError`.
        """
        ...

    async def trash(self, file_id: str) -> None:
        """Move a file to the storage's trash (recoverable). Never a folder: a store raises
        `RemoteError` for one. With Google Drive's ``drive.file`` scope a listing only shows
        what tgdl created, so a folder may hold files of the user's, and it would go to the
        trash with everything in it."""
        ...

    async def move(
        self, file_id: str, folder_id: str, *, name: str | None = None, parent_id: str | None = None
    ) -> RemoteFile:
        """Put an existing file into `folder_id`, under `name` when given, without sending
        its content again (the file keeps its id). Moving a file to where it already is
        changes nothing.

        `parent_id` is the folder the caller knows the file to be in (it saw it in a fresh
        listing); without it the store looks up where the file is. Raises
        `RemoteNotFoundError` when the file is gone (deleted, or in the trash).
        """
        ...

    async def close(self) -> None: ...


__all__ = [
    "RemoteAccount",
    "RemoteAuthError",
    "RemoteError",
    "RemoteFile",
    "RemoteListing",
    "RemoteNotFoundError",
    "RemoteQuotaError",
    "RemoteRefusedError",
    "RemoteStore",
    "RemoteUnavailableError",
]
