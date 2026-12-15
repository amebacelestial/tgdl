"""Command-line interface (argparse). `tgdl` with no command opens the interactive menu.

Commands that need Telegram start the single TDLib client lazily (and ask for the login the
first time). `analyze` on a dump file, `search` and `strategies` work completely offline;
`export` and `verify` are offline when the channel's history cache exists.

`download --drive` streams the files to Google Drive instead of the local export folder
(`tgdl drive login` authorizes it once); a channel that was sent to the drive stays a drive
channel for `download` and `verify` without the option.

`download` takes the options of `tgdl.selection` (`--since`, `--until`, `--messages`, `--name`,
`--max-size`, `--topic`, `--tag`, `--pinned`): they restrict what is downloaded, never what is
indexed.

A chat is named by its id, part of its title, its @username or a `t.me` / `tg://` link
(`tgdl.sources`); `download` takes several sources, and a link to a post downloads that post
(`tgdl.ui.flows.download`).

`sync` keeps the channels already downloaded up to date without asking anything; its rules are
in `tgdl.sync` and the command itself in `tgdl.ui.flows.sync_cli`.

`status` (what is downloaded: `tgdl.library`) and `doctor` (what is wrong with the installation:
`tgdl.doctor`) read the disk alone and never take the session lock; `doctor --online` connects.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tgdl import __version__

if TYPE_CHECKING:
    from rich.console import Console

    from tgdl.app import App
    from tgdl.indexer.filters import MediaFilter
    from tgdl.selection import Selection

CATEGORY_NAMES = ("image", "video", "audio", "pdf", "archive", "document", "other", "all")
EXPORT_FORMATS = ("md", "json", "csv", "sqlite", "html")
#: The longest word `--types` takes as an extension. tgdl reads extensions of up to 10
#: characters from file names (`tgdl.indexer.archive`); two more are the margin. A longer
#: word is a chat title or a source typed after `--types`, not a file type.
MAX_EXTENSION_LENGTH = 12
TYPES_ADVICE = "every word after --types is read as a file type: name the sources before it"

#: Commands that write a session log under data/logs (the rest are quick offline commands).
FILE_LOG_COMMANDS = frozenset(
    {"menu", "login", "chats", "dump", "download", "sync", "export", "verify", "import-session", "drive"}
)
#: Commands that need no Telegram credentials (export and verify while they use the history cache;
#: sync with --list, --pause or --resume too): their settings are loaded without them, which a
#: malformed one would stop and quote; a command that connects after all reads them then.
NO_CREDENTIALS_COMMANDS = frozenset(
    {"status", "doctor", "search", "strategies", "export", "verify", "import-session", "drive"}
)
DRIVE_ACTIONS = ("login", "status", "logout")
#: `tgdl status --sort` (`tgdl.library.SORT_KEYS`; not imported here so that `--help` needs nothing).
STATUS_SORTS = ("activity", "name", "size", "files")
CHAT_HELP = "chat id, part of the title, @username, or a t.me / tg:// link to the chat or to one of its posts"
SOURCE_HELP = (
    "where to download from: a chat id or part of a title (see `tgdl chats`), an @username, or a "
    "t.me / tg:// link. https://t.me/name is that chat; https://t.me/name/123 and "
    "https://t.me/c/1234567890/123 are one post: only its files are downloaded, with the rest of its "
    "album (add ?single for the post alone); an invite link names its chat when you are already in "
    "it. A public chat is read without joining it: tgdl never joins a chat. Several sources are "
    "downloaded one after the other and a chat named twice is downloaded once. Give the sources "
    'before the options; in PowerShell quote an @username ("@name")'
)


# ─── Argument parsing ─────────────────────────────────────────


def _formats(value: str) -> list[str]:
    formats = [f.strip().lower() for f in value.replace(";", ",").split(",") if f.strip()]
    if "all" in formats:
        return list(EXPORT_FORMATS)
    bad = [f for f in formats if f not in EXPORT_FORMATS]
    if bad or not formats:
        raise argparse.ArgumentTypeError(
            f"invalid format(s): {', '.join(bad) or '(none)'}; choose from {', '.join(EXPORT_FORMATS)}"
        )
    return formats


def _drive_folder(value: str) -> str:
    from tgdl.config import ConfigError, parse_drive_folder

    try:
        return parse_drive_folder(value)
    except ConfigError:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a folder path; use folder names separated by /, e.g. Archive/Design"
        ) from None


def _duration(value: str) -> float:
    from tgdl.sync import parse_duration

    try:
        return parse_duration(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _extension(token: str) -> str:
    """One word of `--types` that is not a category, as an extension (`.SRT`, `ext:srt` ->
    `srt`). An extension is ASCII letters and digits, in one case, at most
    `MAX_EXTENSION_LENGTH` of them: anything else — an @username, a link, a title, a chat id
    — is a source typed after the option, and a usage error says so."""
    word = token[4:] if token[:4].lower() == "ext:" else token
    word = word.lstrip(".")
    mixed = word != word.lower() and word != word.upper()  # "Recipes": a title, not "MKV"
    if not word or not (word.isascii() and word.isalnum()) or len(word) > MAX_EXTENSION_LENGTH or mixed:
        raise argparse.ArgumentTypeError(
            f"invalid file type {token!r}: use {', '.join(CATEGORY_NAMES)} or an extension such as "
            f"epub; {TYPES_ADVICE}"
        )
    return word.lower()


def parse_types(values: Sequence[str] | None) -> tuple[list[str], list[str]] | None:
    """`--types video,pdf epub .srt` -> (categories, extensions). None when not given."""
    if not values:
        return None
    categories: list[str] = []
    extensions: list[str] = []
    for raw in values:
        for token in raw.replace(";", ",").split(","):
            token = token.strip()
            if not token:
                continue
            if token.lower() in CATEGORY_NAMES:
                categories.append(token.lower())
                continue
            extensions.append(_extension(token))
    return categories, extensions


def _types_value(value: str) -> str:
    """The argparse `type` of `--types`: a word that is no file type is a usage error before
    anything starts (`parse_types` reads the values later)."""
    parse_types([value])
    return value


def media_filter_from_args(values: Sequence[str] | None, *, default_all: bool = False) -> MediaFilter | None:
    """MediaFilter for `--types` (None when absent, unless a default is requested)."""
    from tgdl.ui.prompts import DEFAULT_CATEGORIES, media_filter_from_values

    parsed = parse_types(values)
    if parsed is None:
        if default_all:
            return media_filter_from_values(["all"])
        return None
    categories, extensions = parsed
    return (
        media_filter_from_values(categories, extensions)
        if (categories or extensions)
        else (media_filter_from_values(DEFAULT_CATEGORIES))
    )


class _Sources(argparse.Action):
    """`download SOURCE [SOURCE ...]`: `sources` holds them all and `chat` the first one."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        namespace.sources = list(values or ())
        namespace.chat = namespace.sources[0] if namespace.sources else None


def _selection_type(parser_name: str) -> Callable[[str], Any]:
    """An argparse `type` made of a parser of `tgdl.selection`: what its `ValueError` says
    is the error argparse prints."""

    def convert(value: str) -> Any:
        from tgdl import selection

        try:
            return getattr(selection, parser_name)(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    return convert


def add_selection_options(target: argparse.ArgumentParser, intro: str | None = None) -> None:
    """The options that say which files to download; `selection_from_args` reads them.
    `intro` replaces the text above them in the command's help."""
    group = target.add_argument_group(
        "what to download",
        intro
        or "Restrict the download to part of the channel: a file is downloaded when it satisfies every "
        "option given here, and --types. The whole channel is still indexed; the other files simply "
        "stay pending.",
    )
    group.add_argument(
        "--since",
        metavar="DATE",
        type=_selection_type("parse_since"),
        help="only files of messages sent on or after DATE, in local time: YYYY-MM-DD or "
        "YYYY-MM-DDTHH:MM (e.g. --since 2026-01-01)",
    )
    group.add_argument(
        "--until",
        metavar="DATE",
        type=_selection_type("parse_until"),
        help="only files of messages sent up to DATE; a date without a time includes that whole "
        "day (e.g. --until 2026-01-31)",
    )
    group.add_argument(
        "--messages",
        nargs="+",
        action="extend",  # given twice, the numbers add up (as with --name)
        metavar="SPEC",
        type=_selection_type("parse_message_spec"),
        help="only these messages: numbers as a message link shows them (t.me/c/1234/456 is 456) "
        "and ranges of them (e.g. --messages 120-180 250). A number is always such a message "
        "number. A TDLib message id - msg_id in .tgdl/manifest.json, or the number a file name "
        "gets when it clashes with another one, as in 'name [478150656].ext' - is written "
        "id:478150656",
    )
    group.add_argument(
        "--name",
        action="append",
        metavar="PATTERN",
        type=_selection_type("parse_name"),
        help="only files whose path inside the channel folder (folders/file name) contains PATTERN, "
        "ignoring case and accents; with * or ? it is a glob on the file name or, when it has a /, "
        "on the path from any folder to its end (material/*.pdf matches material/x.pdf and "
        "S1/material/x.pdf). "
        "A / in front anchors the pattern at the channel folder. Repeat it for alternatives "
        '(e.g. --name "*.pdf" --name "Extras/")',
    )
    group.add_argument(
        "--max-size",
        metavar="SIZE",
        type=_selection_type("parse_size"),
        help="skip files larger than SIZE: bytes, or a number with a unit such as 500MB, 2GB or 1.5g "
        "(e.g. --max-size 2GB)",
    )
    group.add_argument(
        "--topic",
        action="append",
        metavar="NAME",
        type=_selection_type("parse_topic"),
        help="only files of messages in this topic of a forum: its name or part of it, ignoring case "
        "and accents (a topic with exactly that name wins over the others that contain it), or its id. "
        "Repeat it for alternatives (e.g. --topic News --topic 12)",
    )
    group.add_argument(
        "--tag",
        action="append",
        metavar="HASHTAG",
        type=_selection_type("parse_tag"),
        help="only files of messages that carry HASHTAG (with or without #, ignoring case and accents): "
        "the posts tapping it in Telegram shows, an album with its caption included; a file that a "
        "menu or header post only lists under it is not taken (--name takes a folder). Repeat it for "
        "alternatives (e.g. --tag recipes --tag travel)",
    )
    group.add_argument(
        "--pinned",
        action="store_true",
        help="only files of pinned posts (an album counts when one of its messages is pinned)",
    )


def selection_from_args(args: argparse.Namespace) -> Selection | None:
    """The `Selection` of the options of `add_selection_options`; None when none was given.
    Raises `ValueError` when they cannot hold together (`--since` after `--until`)."""
    from tgdl.selection import Selection

    specs = getattr(args, "messages", None) or ()  # (ranges, ids) of each SPEC
    ids = frozenset(i for _, found in specs for i in found)
    selection = Selection(
        since=getattr(args, "since", None),
        until=getattr(args, "until", None),
        messages=tuple(pair for ranges, _ in specs for pair in ranges),
        message_ids=ids or None,
        names=tuple(getattr(args, "name", None) or ()),
        max_size=getattr(args, "max_size", None),
        topics=tuple(getattr(args, "topic", None) or ()),
        tags=tuple(dict.fromkeys(getattr(args, "tag", None) or ())),
        pinned=bool(getattr(args, "pinned", None)),
    )
    return None if selection.is_empty else selection


def build_parser() -> argparse.ArgumentParser:
    from tgdl import docref

    parser = argparse.ArgumentParser(
        prog="tgdl",
        description="Telegram channel downloader — TDLib + smart indexing. "
        "Without a command, opens the interactive menu.",
    )
    parser.add_argument("--version", action="version", version=f"tgdl {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="show debug logging on the console")
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="project root with config.json, data/ and export/ (auto-detected)",
    )
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    tag_help = "never use Telegram's hashtag search (the hashtags found in the messages are used)"
    verify_help = "check every hashtag with Telegram's search (full cross-check; slow on large channels)"

    def add_tag_options(target: argparse.ArgumentParser) -> None:
        group = target.add_mutually_exclusive_group()
        group.add_argument("--no-tag-search", action="store_true", help=tag_help)
        group.add_argument("--verify-all-tags", action="store_true", help=verify_help)

    def add_destination_options(target: argparse.ArgumentParser) -> None:
        group = target.add_mutually_exclusive_group()
        group.add_argument(
            "--drive",
            dest="drive",
            action="store_true",
            default=None,
            help="send the files straight to Google Drive; nothing is saved on this computer",
        )
        group.add_argument(
            "--local",
            dest="drive",
            action="store_false",
            help='save to the local export folder (overrides "destination": "drive" in config.json)',
        )

    def add_hooks_option(target: argparse.ArgumentParser) -> None:
        target.add_argument(
            "--no-hooks",
            action="store_true",
            help='do not run the programs of "hooks" in config.json during this run',
        )

    p = sub.add_parser("menu", help="interactive menu (default)")
    add_tag_options(p)
    add_destination_options(p)
    add_hooks_option(p)
    sub.add_parser("login", help="log in to Telegram (or check the current session)")

    p = sub.add_parser("drive", help="Google Drive destination: login, status, logout")
    p.add_argument("action", choices=DRIVE_ACTIONS, help="login (opens the browser), status or logout")

    p = sub.add_parser("chats", help="list your chats")
    p.add_argument("--filter", default="", help="only chats whose title or @username contains this text")

    p = sub.add_parser("dump", help="save a channel's history as a JSON dump (for analyze/fixtures)")
    p.add_argument("chat", metavar="CHAT", help=CHAT_HELP)
    p.add_argument("-o", "--output", type=Path, required=True, metavar="FILE", help="dump file to write")
    p.add_argument(
        "--full", action="store_true", help="re-fetch the whole history instead of using the cache"
    )

    types_help = (
        f"file types: {', '.join(CATEGORY_NAMES)} and/or extensions (e.g. --types video pdf epub); "
        f"{TYPES_ADVICE}"
    )
    p = sub.add_parser("analyze", help="rank the indexing strategies for a dump file (offline) or a chat")
    p.add_argument("source", metavar="SOURCE", help=f"channel dump file (offline), or a {CHAT_HELP}")
    p.add_argument("--strategy", metavar="ID", help="strategy to detail / use for --tree")
    p.add_argument(
        "--tree", action="store_true", help="print the folder tree (and derived table of contents)"
    )
    p.add_argument(
        "--types", nargs="+", metavar="TYPE", type=_types_value, help=types_help + " (default: all)"
    )
    p.add_argument("--max-files", type=int, default=15, metavar="N", help="files shown per folder in --tree")
    add_tag_options(p)

    p = sub.add_parser("download", help="download a channel, several channels, or single posts")
    p.add_argument("chat", nargs="*", metavar="SOURCE", action=_Sources, help=SOURCE_HELP)
    p.add_argument(
        "--from-file",
        metavar="FILE",
        help="read sources from FILE too, one per line (blank lines and lines starting with # are "
        "skipped; UTF-8; at most 1000 sources, 1 MB). FILE - is standard input (a list piped in), and "
        "needs --yes",
    )
    p.add_argument("--strategy", metavar="ID", help="indexing strategy (default: previously used, else best)")
    p.add_argument("--types", nargs="+", metavar="TYPE", type=_types_value, help=types_help)
    p.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="no questions: download everything pending (of what the options below select, if any). "
        "With several sources, one that cannot be used or fails is reported and the others still run; "
        "the exit code is then 1",
    )
    p.add_argument("--full-refresh", action="store_true", help="re-fetch the whole history and hashtag index")
    add_tag_options(p)
    add_destination_options(p)
    p.add_argument(
        "--drive-folder",
        metavar="PATH",
        type=_drive_folder,
        help="folder on Google Drive for this channel, e.g. Archive/Food/Recipes (created when "
        "needed; implies --drive). Default: <drive_folder>/<channel title>",
    )
    p.add_argument(
        "--no-space-check",
        action="store_true",
        help="do not compare the download with the free space of its destination first (by default "
        "a download that does not fit is refused with --yes, and asked about otherwise)",
    )
    add_hooks_option(p)
    add_selection_options(p)

    p = sub.add_parser(
        "sync",
        help="download what is new in the channels already downloaded (safe to schedule)",
        description="Keep the downloaded channels up to date: fetch the new messages of each one and "
        "download the files that came in, with the organization, the folders, the destination and "
        "the file types the channel already has. Only files of messages newer than the channel's "
        "last download or sync are taken, and files that failed to download before, so what was "
        "left out on purpose stays out. No question is ever asked.",
        epilog="Exit codes: 0 every channel is up to date or was updated; 1 a channel failed; "
        "2 usage error or unknown channel; 3 another tgdl is running, nothing was done; "
        "130 interrupted.",
    )
    p.add_argument(
        "chats",
        nargs="*",
        metavar="CHAT",
        help="only these downloaded channels, paused or not: numeric id, part of the title, "
        "@username or link, found offline (name them before the options). Default: every "
        "downloaded channel that is followed and not paused",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch the new messages and print what would be downloaded per channel; download "
        "nothing, move no mark, leave every channel folder as it is",
    )
    p.add_argument(
        "--every",
        metavar="DURATION",
        type=_duration,
        help="keep running, one round every DURATION (30m, 2h, 1d, 1h30m; at least 1m, at most 365d), until "
        "Ctrl+C. A round that fails is reported and the next one still runs; between rounds the "
        "Telegram session is closed",
    )
    p.add_argument("--list", action="store_true", help="list the channels sync keeps up to date and exit")
    p.add_argument(
        "--pause",
        action="append",
        metavar="CHAT",
        help="leave this channel out of `tgdl sync` from now on (repeatable; nothing is synced)",
    )
    p.add_argument(
        "--resume",
        action="append",
        metavar="CHAT",
        help="put a paused channel back, or follow one from which only some posts were downloaded "
        "(repeatable; nothing is synced)",
    )
    p.add_argument(
        "--types",
        nargs="+",
        metavar="TYPE",
        type=_types_value,
        help=types_help + ". Default: the types of each channel's last download",
    )
    p.add_argument(
        "--no-space-check",
        action="store_true",
        help="do not compare a channel's new files with the free space of its destination first (by "
        "default a channel that does not fit fails and the others go on)",
    )
    add_hooks_option(p)
    add_tag_options(p)
    add_selection_options(
        p,
        "For this run only, instead of what each channel remembers from its last download: --types, "
        "--name, --max-size, --topic and --tag replace the stored ones, --since, --until, --messages "
        "and --pinned narrow the run further. A run with any of them does not move the channels' "
        "marks: the next plain sync looks at the same messages again.",
    )

    p = sub.add_parser(
        "export",
        help="export a channel index (INDEX.md, index.json, index.csv, catalog.sqlite) or a browsable "
        "offline copy of its posts (CHANNEL.html)",
    )
    p.add_argument("chat", metavar="CHAT", help=CHAT_HELP)
    p.add_argument(
        "--format",
        type=_formats,
        default=["md"],
        metavar="LIST",
        help="comma-separated: md,json,csv,sqlite,html or all (default: md)",
    )
    p.add_argument("--strategy", metavar="ID", help="indexing strategy (default: previously used, else best)")
    p.add_argument(
        "--types", nargs="+", metavar="TYPE", type=_types_value, help=types_help + " (default: all)"
    )
    p.add_argument("--refresh", action="store_true", help="fetch new messages first (needs Telegram)")

    p = sub.add_parser("search", help="search the downloaded catalogs (offline)")
    p.add_argument("query", metavar="QUERY", help='words or "a phrase"')
    p.add_argument(
        "--chat", metavar="ID", help="only this downloaded channel (id, title, @username or t.me link)"
    )
    p.add_argument("--limit", type=int, default=50, help="maximum results (default 50)")

    p = sub.add_parser("verify", help="check downloaded files against the expected sizes")
    p.add_argument("chat", metavar="CHAT", help=CHAT_HELP)
    p.add_argument("--strategy", metavar="ID", help="indexing strategy (default: previously used, else best)")
    p.add_argument(
        "--types", nargs="+", metavar="TYPE", type=_types_value, help=types_help + " (default: all)"
    )
    p.add_argument("--fix", action="store_true", help="delete partial files and download them again")
    add_hooks_option(p)

    p = sub.add_parser("import-session", help="import an existing TDLib session (e.g. ../export/_td_db)")
    p.add_argument("path", type=Path, metavar="PATH", help="TDLib database folder to copy")
    p.add_argument("--overwrite", action="store_true", help="replace the current session")

    sub.add_parser("strategies", help="list the indexing strategies")

    p = sub.add_parser(
        "status",
        help="what is downloaded: channels, files, sizes, failures, sync (offline)",
        description="What is in your library, read from the disk alone: one line per downloaded channel "
        "(destination, files, size, failures, last activity, sync state), the totals, the space it takes "
        "per disk, and the folders of the export folder that are not readable channels. Nothing is "
        "fetched from Telegram or Google Drive and the session lock is not taken: it works while another "
        "tgdl is downloading.",
        epilog="Exit codes: 0 shown; 1 configuration problem (`tgdl doctor`), or CHAT is a folder that "
        "is not a readable channel; 2 unknown or ambiguous CHAT.",
    )
    p.add_argument(
        "chat",
        nargs="?",
        metavar="CHAT",
        help="one downloaded channel in depth, found offline (id, part of the title, @username or link): "
        "its folder, organization, files by type, dates, what its cached history has that is not "
        "downloaded, sync filter, exports, and a check of its files on this computer",
    )
    p.add_argument(
        "--details",
        action="store_true",
        help="also check every channel's files on this computer against its manifest (missing files, "
        "other sizes, unfinished .part files, size on disk); slower: every file is looked at",
    )
    p.add_argument(
        "--sort",
        choices=STATUS_SORTS,
        default="activity",
        help="order of the channels: activity (most recent first; the default), name, size or files",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="print one JSON document with the same data and nothing else (sizes in bytes, times in "
        f"ISO 8601 UTC; schema in {docref.STATUS_JSON})",
    )

    p = sub.add_parser(
        "doctor",
        help="check this installation and say what to fix",
        description="Check whether this installation can work: Python, the project folder, config.json and "
        "the credentials (never shown), the data and export folders, path length, free space, the TDLib "
        "library and its streaming patch, the Telegram session, Google Drive, the session lock, the "
        "downloaded channels, the hooks' programs, settings that contradict each other, and the "
        "terminal. Every line is ok, "
        "warning or problem, with the next step. Offline, and nothing is changed unless --online (whether "
        "a folder can be written is tried with an empty file, removed at once).",
        epilog="Exit codes: 0 no problem (warnings allowed); 1 at least one problem.",
    )
    p.add_argument(
        "--online",
        action="store_true",
        help="also connect: is the Telegram session still logged in, does the library stream, does the "
        "Google Drive login still work. Takes the session lock like any command that uses Telegram (a "
        "running tgdl is reported as busy); never asks to log in, never opens the browser",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help=f"print one JSON document with every check and nothing else (schema in {docref.DOCTOR_JSON})",
    )
    return parser


# ─── Command handlers ─────────────────────────────────────────

Handler = Callable[["App", argparse.Namespace], Awaitable[int | None]]


async def cmd_menu(app: App, args: argparse.Namespace) -> int:
    from tgdl.ui.flows import main_menu

    return await main_menu(app)


async def cmd_login(app: App, args: argparse.Namespace) -> int:
    from rich.markup import escape

    name = await app.account_name()
    app.console.print(f"[green]✔ Logged in as {escape(name)}[/green]")
    return 0


async def cmd_drive(app: App, args: argparse.Namespace) -> int:
    from rich.markup import escape

    from tgdl.app import drive_setup_help
    from tgdl.ui.flows import print_drive_account

    console = app.console
    settings = app.settings
    if args.action == "logout":
        removed = app.drive_logout()
        console.print("[green]✔ Drive login removed.[/green]" if removed else "No drive login was saved.")
        return 0
    if args.action == "login":
        account = await app.drive_login()
        print_drive_account(console, account, settings.drive_folder)
        return 0
    if not settings.drive_client_path.is_file():
        console.print(drive_setup_help(settings.drive_client_path), highlight=False, markup=False)
        return 1
    if not app.drive_logged_in:
        console.print("Not logged in to Google Drive. Run `tgdl drive login`.")
        return 1
    account = await (await app.remote_store()).account()
    print_drive_account(console, account, settings.drive_folder)
    console.print(f"  default destination: {settings.destination}")
    patched = str(settings.tdjson_path) if settings.tdjson_path else "(tdjson package: no drive streaming)"
    console.print(f"  TDLib library: {escape(patched)}")
    return 0


async def cmd_chats(app: App, args: argparse.Namespace) -> int:
    from rich.table import Table
    from rich.text import Text

    chats = await app.chats()
    needle = args.filter.casefold()
    if needle:
        name = needle.lstrip("@")
        chats = [
            c for c in chats if needle in c.title.casefold() or (name and any(name in u for u in c.usernames))
        ]
    table = Table(header_style="bold", title=f"{len(chats)} chat(s)", title_justify="left")
    table.add_column("Id", justify="right", no_wrap=True)
    table.add_column("Kind")
    table.add_column("Username", no_wrap=True)  # what `tgdl download @name` takes
    table.add_column("Title", overflow="fold")
    for chat in chats:
        kind = str(chat.kind) + (", forum" if chat.is_forum else "")
        username = f"@{chat.username}" if chat.username else ""
        table.add_row(str(chat.id), kind, Text(username), Text(chat.title))
    app.console.print(table)
    return 0


async def cmd_dump(app: App, args: argparse.Namespace) -> int:
    from rich.markup import escape

    from tgdl.app import HistoryMode
    from tgdl.models import dump_channel

    chat = await app.resolve_chat(args.chat)
    data = await app.load_channel(chat, HistoryMode.FULL if args.full else HistoryMode.INCREMENTAL)
    dump_channel(args.output, data.info, data.messages)
    app.console.print(
        f"[green]✔ {len(data.messages)} messages of {escape(repr(data.title))} written to "
        f"{escape(str(args.output))}[/green]"
    )
    return 0


def _virtual_out_dir(chat_id: int) -> Path:
    """A folder that is never created: offline analysis shows every file as pending."""
    return Path(tempfile.gettempdir()) / "tgdl-analyze" / str(chat_id or "dump")


def print_analysis(
    console: Console,
    candidates: Sequence[Any],
    *,
    messages: Sequence[Any],
    out_dir: Path,
    strategy_id: str | None,
    tree: bool,
    media_filter: MediaFilter,
    title: str,
    max_files: int = 15,
    recorded: str = "",
) -> None:
    """Strategy table, optional details, tree and derived table of contents."""
    from rich.markup import escape

    from tgdl.app import App
    from tgdl.ui.flows import strategy_details, strategy_table
    from tgdl.ui.tree import print_tree, render_toc

    chosen = App.choose_strategy(candidates, strategy_id, recorded)
    media = sum(1 for m in messages if getattr(m, "media", None) is not None)
    console.print(
        f"[bold]{escape(title)}[/bold]  [grey62]{len(messages)} messages, {media} with media[/grey62]"
    )
    console.print(strategy_table(candidates, selected=chosen.strategy, recorded=recorded))
    if strategy_id:
        console.print(strategy_details(chosen))
    if not tree:
        return
    from tgdl.indexer.pipeline import build_entries

    index = build_entries(messages, chosen, out_dir, media_filter)
    print_tree(
        index.entries,
        out_dir,
        duplicates=index.duplicates,
        collisions=index.collisions,
        title=f"{title}  ({chosen.label})",
        max_files_per_folder=max_files,
        console=console,
    )
    if chosen.toc is not None:
        console.print(render_toc(chosen.toc, title=f"Table of contents — {chosen.label}"))


async def cmd_analyze(app: App, args: argparse.Namespace) -> int:
    from tgdl.app import HistoryMode

    media_filter = media_filter_from_args(args.types, default_all=True)
    assert media_filter is not None
    source = Path(args.source)
    if not source.is_file() and source.suffix.lower() == ".json":
        from tgdl.app import AppError

        raise AppError(f"Dump file not found: {source}")
    if source.is_file():
        from tgdl.indexer.pipeline import analyze
        from tgdl.models import load_channel

        info, messages = load_channel(source)
        with app.console.status("Analyzing…"):
            candidates = analyze(messages, info)
        out_dir = _virtual_out_dir(info.chat_id)
        title = info.title or source.stem
        recorded = ""
    else:
        chat = await app.resolve_chat(args.source)
        data = await app.load_channel(chat, HistoryMode.INCREMENTAL)
        candidates = app.analyze(data)
        messages, out_dir, title = data.messages, data.out_dir, data.title
        recorded = app.manifest(out_dir).strategy
    print_analysis(
        app.console,
        candidates,
        messages=messages,
        out_dir=out_dir,
        strategy_id=args.strategy,
        tree=args.tree,
        media_filter=media_filter,
        title=title,
        max_files=args.max_files,
        recorded=recorded,
    )
    return 0


async def cmd_download(app: App, args: argparse.Namespace) -> int:
    from tgdl.ui.flows.download import DownloadOptions, download_sources
    from tgdl.ui.prompts import DEFAULT_CATEGORIES, media_filter_from_values

    media_filter = media_filter_from_args(args.types)
    if media_filter is None and args.yes:
        media_filter = media_filter_from_values(DEFAULT_CATEGORIES)
    options = DownloadOptions(
        media_filter=media_filter,
        strategy_id=args.strategy,
        full_refresh=args.full_refresh,
        yes=args.yes,
        only=selection_from_args(args),
    )
    return await download_sources(app, args.sources, options)  # `main` put --from-file in them


def _sync_problem(args: argparse.Namespace) -> str | None:
    """What is wrong with the options of `tgdl sync`, if anything (checked before any App)."""
    try:
        media_filter_from_args(args.types)
    except argparse.ArgumentTypeError as exc:
        return f"argument --types: {exc}"
    managing = args.list or args.pause or args.resume
    syncing = args.dry_run or args.every is not None or args.types or selection_from_args(args)
    if managing and (args.chats or syncing):
        return "--list, --pause and --resume do not sync: give them without CHAT and without sync options"
    return None


async def cmd_sync(app: App, args: argparse.Namespace) -> int:
    from tgdl.ui.flows.sync_cli import SyncOptions, sync_command

    options = SyncOptions(
        chats=tuple(args.chats),
        dry_run=args.dry_run,
        every=args.every,
        types=media_filter_from_args(args.types),
        selection=selection_from_args(args),
        pause=tuple(args.pause or ()),
        resume=tuple(args.resume or ()),
        show_list=args.list,
    )
    return await sync_command(app, options)


async def _load_index(app: App, args: argparse.Namespace, *, refresh: bool = False) -> tuple[Any, Any]:
    """Channel data (from the cache when possible) and its index with the recorded strategy."""
    from tgdl.app import HistoryMode

    app.claim_library()  # export and verify rewrite the channel folder: never under a running sync
    chat = await app.resolve_chat(args.chat, prefer_local=True)
    data = await app.load_channel(chat, HistoryMode.INCREMENTAL if refresh else HistoryMode.CACHE)
    candidates = app.analyze(data)
    manifest = app.manifest(data.out_dir)
    result = app.choose_strategy(candidates, getattr(args, "strategy", None), manifest.strategy)
    media_filter = media_filter_from_args(getattr(args, "types", None), default_all=True)
    assert media_filter is not None
    return data, app.build_index(data, result, media_filter, candidates)


async def cmd_export(app: App, args: argparse.Namespace) -> int:
    from rich.markup import escape

    data, index = await _load_index(app, args, refresh=args.refresh)
    media_filter = media_filter_from_args(getattr(args, "types", None), default_all=True)
    paths = app.export(data, index, args.format, media_filter)
    for fmt, path in paths.items():
        app.console.print(f"[green]✔[/green] {fmt}: {escape(str(path))}")
    if app.kept_up_to_date and app.settings.refresh_exports:
        from tgdl.ui.flows.render import kept_up_to_date_text

        app.console.print(kept_up_to_date_text(app.kept_up_to_date))
    return 0


async def cmd_search(app: App, args: argparse.Namespace) -> int:
    from tgdl.app.sources import downloaded_chat_id
    from tgdl.store.catalog import search
    from tgdl.ui.flows import search_table

    chat_id = downloaded_chat_id(app, args.chat) if args.chat else None
    hits = search(app.settings.export_dir, args.query, chat_id, limit=args.limit)
    app.console.print(search_table(hits, args.query))
    return 0 if hits else 1


async def cmd_verify(app: App, args: argparse.Namespace) -> int:
    from rich.markup import escape
    from rich.table import Table
    from rich.text import Text

    from tgdl.models import EntryStatus
    from tgdl.ui import fmt_size

    data, index = await _load_index(app, args)
    manifest = app.manifest(data.out_dir)
    recorded = [e for e in index.entries if e.msg.id in manifest]
    targets = recorded or index.entries
    report = await app.verify_entries(data, targets)
    console = app.console
    where = "on the drive" if data.drive else "on disk"
    console.print(
        f"[bold]{escape(data.title)}[/bold]: {report.checked} checked — [green]{len(report.ok)} ok[/green], "
        f"[yellow]{len(report.partial)} partial[/yellow], {len(report.missing)} not {where}"
        + (" [dim](files recorded in the manifest)[/dim]" if recorded else "")
    )
    if report.partial:
        table = Table(header_style="bold yellow", title="Partial files", title_justify="left")
        table.add_column("File", overflow="fold")
        table.add_column(where.capitalize(), justify="right")
        table.add_column("Expected", justify="right")
        for entry in report.partial[:50]:
            table.add_row(
                Text(str(entry.path)),
                fmt_size(report.actual_sizes.get(entry.msg.id, 0)),
                fmt_size(entry.size),
            )
        console.print(table)
    if args.fix and report.partial:
        from tgdl.app.hooks import begin_channel, end_channel
        from tgdl.hooks.events import TRIGGER_VERIFY

        failed: dict[int, str] = {}
        reset = await app.reset_partial(data, report.partial, failed)
        kept = [e for e in report.partial if e.status is EntryStatus.PARTIAL]
        if kept:
            from tgdl.store.manifest import relative_posix
            from tgdl.ui import plural

            n = len(kept)
            console.print(
                f"[red]{plural(n, 'partial file')} could not be removed, so "
                f"{'it was' if n == 1 else 'they were'} not downloaded again:[/red]"
            )
            for entry in kept:
                why = failed.get(entry.msg.id, "see the log")
                console.print(Text(f"  {relative_posix(entry.path, data.out_dir)}: {why}"))
        if not reset:
            app.record(data, index)
            return 1
        hooks = begin_channel(app, data, TRIGGER_VERIFY)
        outcome = await app.download(data.chat.id, reset)
        app.record(data, index)
        end_channel(app, hooks, data, outcome, reset)
        return 1 if kept or outcome.failed or outcome.cancelled else 0
    app.record(data, index)
    problems = len(report.partial) + (len(report.missing) if recorded else 0)
    if any(e.status is EntryStatus.PARTIAL for e in targets) and not args.fix:
        console.print("[dim]Run again with --fix to delete partial files and download them again.[/dim]")
    return 1 if problems else 0


async def cmd_import_session(app: App, args: argparse.Namespace) -> int:
    from rich.markup import escape

    from tgdl.app import AppError
    from tgdl.tdlib.session import import_session

    dst = app.settings.tdlib_db_dir
    app.lock_session()  # never under a tgdl that has the database open
    try:
        copied = import_session(args.path, dst, overwrite=args.overwrite)
    except FileExistsError as exc:
        raise AppError(f"{exc}. Use --overwrite to replace the current session.") from exc
    except (FileNotFoundError, ValueError) as exc:
        raise AppError(str(exc)) from exc
    app.console.print(f"[green]✔ Imported {len(copied)} file(s) into {escape(str(dst))}[/green]")
    app.console.print("[dim]Run `tgdl login` to check the session.[/dim]")
    return 0


async def cmd_strategies(app: App, args: argparse.Namespace) -> int:
    from rich.table import Table

    from tgdl.indexer.strategies import all_strategies

    table = Table(
        header_style="bold", title="Indexing strategies (highest prior first)", title_justify="left"
    )
    table.add_column("Id", no_wrap=True)
    table.add_column("Prior", justify="right")
    table.add_column("Label")
    table.add_column("Description", overflow="fold")
    for strategy in all_strategies():
        table.add_row(strategy.id, f"{strategy.prior:.2f}", strategy.label, strategy.description)
    app.console.print(table)
    app.console.print(
        "[dim]Ranking: score = prior × coverage × shape; `linear` and `mirror` are always available.[/dim]"
    )
    return 0


async def cmd_status(app: App, args: argparse.Namespace) -> int:
    from tgdl.ui.flows.status import StatusOptions, status_command

    options = StatusOptions(chat=args.chat, details=args.details, sort=args.sort, json=args.json)
    return await status_command(app, options)


async def cmd_doctor(app: App, args: argparse.Namespace) -> int:
    from tgdl.ui.flows.doctor import DoctorOptions, doctor_command

    return await doctor_command(app, DoctorOptions(online=args.online, json=args.json))


HANDLERS: dict[str, Handler] = {
    "menu": cmd_menu,
    "login": cmd_login,
    "drive": cmd_drive,
    "chats": cmd_chats,
    "dump": cmd_dump,
    "analyze": cmd_analyze,
    "download": cmd_download,
    "sync": cmd_sync,
    "export": cmd_export,
    "search": cmd_search,
    "verify": cmd_verify,
    "import-session": cmd_import_session,
    "strategies": cmd_strategies,
    "status": cmd_status,
    "doctor": cmd_doctor,
}


# ─── Entry point ──────────────────────────────────────────────


def _configure_stdio() -> None:
    """Never crash on characters the console code page cannot show (redirected output on Windows)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with contextlib.suppress(ValueError, OSError):
                reconfigure(errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and run the command. Returns the process exit code."""
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    command: str = args.command or "menu"
    folder = getattr(args, "drive_folder", None)
    if folder and getattr(args, "drive", None) is False:
        parser.error("--drive-folder cannot be used with --local")
    try:
        selection = selection_from_args(args)
        if command == "download":
            from tgdl.sources import sources_from_args

            args.sources = sources_from_args(args.sources, args.from_file, selection, yes=args.yes)
    except ValueError as exc:
        parser.error(str(exc))
    if command == "sync" and (problem := _sync_problem(args)):
        parser.error(problem)

    from tgdl.app import EXIT_INTERRUPTED, TAG_SEARCH_ALL, TAG_SEARCH_OFF, App
    from tgdl.log import console, teardown_logging

    app = App(root=args.root, verbose=args.verbose)
    app.session_name = f"tgdl {command}"
    if getattr(args, "no_tag_search", False):
        app.tag_search = TAG_SEARCH_OFF
    elif getattr(args, "verify_all_tags", False):
        app.tag_search = TAG_SEARCH_ALL
    if getattr(args, "yes", False):
        app.interactive = False
    if getattr(args, "no_space_check", False):
        app.space_check = False
    if getattr(args, "no_hooks", False):
        app.hooks_enabled = False
    if command in NO_CREDENTIALS_COMMANDS or (command == "sync" and (args.list or args.pause or args.resume)):
        app.read_credentials = False
    app.drive = getattr(args, "drive", None)
    if folder:
        app.drive, app.drive_folder_choice = True, folder
    offline_analyze = command == "analyze" and Path(args.source).is_file()
    app.start_logging(to_file=command in FILE_LOG_COMMANDS or (command == "analyze" and not offline_analyze))
    handler = HANDLERS[command]
    try:
        return asyncio.run(app.run(lambda a: handler(a, args)))
    except KeyboardInterrupt:
        console.print("[yellow]Interrupted.[/yellow]")
        return EXIT_INTERRUPTED
    finally:
        teardown_logging()


__all__ = [
    "HANDLERS",
    "add_selection_options",
    "build_parser",
    "main",
    "media_filter_from_args",
    "parse_types",
    "print_analysis",
    "selection_from_args",
]
