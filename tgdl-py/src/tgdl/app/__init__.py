"""Application object shared by the interactive menu and the CLI.

`App` owns the settings, the single TDLib client (created lazily, started once, reused for
the whole session — batch mode included — and closed on exit), session logging and the
Ctrl+C routing. Its async methods are the building blocks of every flow: load a channel's
history (incrementally, through the message cache), analyze, build the index, download with
a live progress display, record the manifest and the SQLite catalog, verify, export and
reorganize.

Heavy modules are imported inside methods so `tgdl --help` works even if one of them is broken.

`App` (in `core`) is built in layers, each a class deriving from the one below: `base`
(the session state, settings and logging, the TDLib client, the chats), `store` (the
manifest, the catalog and the files on the disk), `drive` (drive mode), `history` (the
message history and the hashtag index), `indexing` (analysis, the index, the arrangement),
`downloads` (downloading), `drive_moves` (a new layout for files already on the drive) and
`core` (running a session). `errors` has the exit codes and the user-facing errors, `chats`
the chat resolution, `sources` the resolution of @usernames and links (and of several sources
at once), `interrupts` the Ctrl+C routing and `types` the results and the constants the layers
share.
"""

from __future__ import annotations

from tgdl.app.chats import match_chats, parse_chat_id, pick_chat
from tgdl.app.core import App
from tgdl.app.errors import (
    EXIT_BUSY,
    EXIT_ERROR,
    EXIT_INTERRUPTED,
    EXIT_OK,
    EXIT_USAGE,
    PATCHED_TDLIB_HELP,
    TDJSON_HELP,
    AlreadyRunningError,
    AmbiguousChatError,
    AppError,
    ChatNotFoundError,
    DriveFolderGoneError,
    LibraryBusyError,
    NotEnoughSpaceError,
    drive_setup_help,
    friendly_error,
)
from tgdl.app.interrupts import Interrupts
from tgdl.app.sources import ResolvedSource, SourceError, SourceUsageError
from tgdl.app.types import (
    CANCELLED_ERROR,
    MANIFEST_SAVE_INTERVAL,
    MAX_VERIFIED_TAGS,
    TAG_SEARCH_ALL,
    TAG_SEARCH_AUTO,
    TAG_SEARCH_OFF,
    ChannelData,
    DownloadOutcome,
    HistoryMode,
)

__all__ = [
    "CANCELLED_ERROR",
    "EXIT_BUSY",
    "EXIT_ERROR",
    "EXIT_INTERRUPTED",
    "EXIT_OK",
    "EXIT_USAGE",
    "MANIFEST_SAVE_INTERVAL",
    "MAX_VERIFIED_TAGS",
    "PATCHED_TDLIB_HELP",
    "TAG_SEARCH_ALL",
    "TAG_SEARCH_AUTO",
    "TAG_SEARCH_OFF",
    "TDJSON_HELP",
    "AlreadyRunningError",
    "AmbiguousChatError",
    "App",
    "AppError",
    "ChannelData",
    "ChatNotFoundError",
    "DownloadOutcome",
    "DriveFolderGoneError",
    "HistoryMode",
    "Interrupts",
    "LibraryBusyError",
    "NotEnoughSpaceError",
    "ResolvedSource",
    "SourceError",
    "SourceUsageError",
    "drive_setup_help",
    "friendly_error",
    "match_chats",
    "parse_chat_id",
    "pick_chat",
]
