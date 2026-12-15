"""The main menu and its actions: download, inspect, batch, search, Google Drive, settings."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from rich.console import Group
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from tgdl.app import EXIT_OK, App, HistoryMode
from tgdl.models import Chat
from tgdl.ui import plural, prompts
from tgdl.ui.flows import sources as source_pages
from tgdl.ui.flows.channel import ChannelFlow
from tgdl.ui.flows.render import BANNER, drive_folder_problem, print_drive_account, search_table
from tgdl.ui.flows.status import status_flow
from tgdl.ui.flows.sync_menu import sync_flow
from tgdl.ui.prompts import BACK, BACK_LABEL, Choice, PromptBack, PromptCancelled

if TYPE_CHECKING:
    from rich.console import RenderableType

    from tgdl.indexer.filters import MediaFilter
    from tgdl.selection import Selection
    from tgdl.sources import LinkedPosts


# ─── Menu actions ─────────────────────────────────────────────


async def choose_destination(app: App) -> bool:
    """Ask where new downloads go when a drive login exists (no question otherwise, nor when
    the command line already decided). Channels already on the drive stay there either way.
    Returns False when the user went back instead of answering."""
    if app.drive is not None or not app.drive_logged_in:
        return True
    default = "drive" if app.drive_requested else "local"
    choice = await prompts.select(
        "Where should the files go?",
        [
            Choice(f"This computer ({app.settings.export_dir})", value="local"),
            Choice(
                "Google Drive — streamed, nothing saved here "
                f"(folder: {app.settings.drive_folder}/<channel>, or one you choose)",
                value="drive",
            ),
            Choice(BACK_LABEL, value=BACK),
        ],
        default=default,
    )
    if choice == BACK:
        return False
    app.drive = choice == "drive"
    return True


async def download_flow(app: App) -> None:
    while True:
        app.screen.page("Download")
        picked = await source_pages.choose_chat(app, "Channel to download:", "Download")
        if picked is None:
            return
        chat, only = picked  # `only`: the post of a pasted link
        if not await choose_destination(app):
            continue
        await ChannelFlow(app, chat, trail=("Download",), only=only).run()


async def inspect_flow(app: App) -> None:
    while True:
        app.screen.page("Inspect")
        picked = await source_pages.choose_chat(app, "Channel to inspect:", "Inspect")
        if picked is None:
            return
        await ChannelFlow(app, picked[0], inspect=True, trail=("Inspect",)).run()


async def _batch_setup(
    app: App,
    chats: Sequence[Chat] | None,
    auto: bool | None,
    media_filter: MediaFilter | None,
    only: dict[int, Selection | LinkedPosts],
) -> tuple[Sequence[Chat], bool, MediaFilter] | None:
    """The questions of batch mode, one page each; Esc walks back, and out at the first.
    The posts of pasted links are put in `only`, by chat id."""
    steps = [
        name
        for name, needed in (
            ("chats", chats is None),
            ("mode", auto is None),
            ("types", media_filter is None),
            ("destination", app.interactive),
        )
        if needed
    ]
    step = 0
    while step < len(steps):
        if steps[step] != "destination" or (app.drive is None and app.drive_logged_in):
            lines = []
            if chats:
                lines.append(Text.assemble(("Channels    ", "grey62"), plural(len(chats), "channel")))
            if auto is not None:
                mode = "automatic" if auto else "interactive"
                lines.append(Text.assemble(("Mode        ", "grey62"), mode))
            if media_filter is not None:
                kinds = prompts.describe_media_filter(media_filter)
                lines.append(Text.assemble(("File types  ", "grey62"), kinds))
            app.screen.page("Batch", body=Group(*lines) if lines else None)
        try:
            if steps[step] == "chats":
                chats = await source_pages.choose_chats(app, "Channels for the batch:", only, "Batch")
                if not chats:
                    break
            elif steps[step] == "mode":
                answer = await prompts.select(
                    "Batch mode:",
                    [
                        Choice(
                            "Automatic — best (or previously used) strategy, download everything pending",
                            value="auto",
                        ),
                        Choice(
                            "Interactive — the page of each channel, one after the other",
                            value="interactive",
                        ),
                        Choice(BACK_LABEL, value=BACK),
                    ],
                    default="auto" if auto is None or auto else "interactive",
                )
                if answer == BACK:
                    raise PromptBack
                auto = answer == "auto"
            elif steps[step] == "types":
                media_filter = await prompts.choose_media_filter(current=media_filter)
            elif not await choose_destination(app):
                raise PromptBack
        except PromptBack:
            if step == 0:
                return None
            step -= 1
            continue
        step += 1
    if not chats:
        app.screen.note("[yellow]No channel selected.[/yellow]")
        return None
    assert auto is not None and media_filter is not None
    return chats, auto, media_filter


async def batch_flow(
    app: App,
    chats: Sequence[Chat] | None = None,
    *,
    auto: bool | None = None,
    media_filter: MediaFilter | None = None,
    only: Mapping[int, Selection | LinkedPosts] | None = None,
    flow: Callable[..., ChannelFlow] = ChannelFlow,
) -> list[tuple[Chat, str]]:
    """Several channels in a row with the SAME client. Returns (chat, result text) per channel.

    `only` restricts what is downloaded from a chat, by chat id (see `ChannelFlow`); `flow`
    makes the flow of each chat (`ChannelFlow`'s arguments, `only` included)."""
    console = app.console
    selections = dict(only or {})
    setup = await _batch_setup(app, chats, auto, media_filter, selections)
    if setup is None:
        return []
    chats, auto, media_filter = setup
    if auto:
        app.screen.page("Batch")  # one page for the whole run: its output flows below

    results: list[tuple[Chat, str]] = []
    for i, chat in enumerate(chats, 1):
        if auto:
            console.print(f"\n[bold cyan][{i}/{len(chats)}][/bold cyan]")
        channel = flow(
            app,
            chat,
            media_filter=media_filter,
            history_mode=HistoryMode.INCREMENTAL,
            auto=auto,
            post_menu=False,
            trail=("Batch", f"{i}/{len(chats)}"),
            only=selections.get(chat.id),
        )
        try:
            outcome = await channel.run()
        except PromptCancelled:
            results.append((chat, "skipped"))
            if i < len(chats) and not await prompts.confirm_or_no(
                "Continue with the remaining channels?", default=True
            ):
                break
            continue
        except asyncio.CancelledError:
            if not app.interrupts.consume():
                raise
            results.append((chat, "interrupted"))
            break
        except Exception as exc:
            with app.screen.capture():
                app.print_error(exc)
            results.append((chat, f"error: {exc}"))
            continue
        if outcome is None:
            results.append((chat, "nothing downloaded"))
            continue
        text = f"{len(outcome.done)} downloaded"
        if outcome.failed:
            text += f", {len(outcome.failed)} failed"
        if outcome.cancelled:
            text += " (cancelled)"
        results.append((chat, text))
        if outcome.cancelled:
            app.screen.note("[yellow]Batch stopped (downloads were cancelled).[/yellow]")
            break

    table = Table(title="Batch summary", title_justify="left", header_style="bold")
    table.add_column("Channel")
    table.add_column("Result")
    for chat, text in results:
        table.add_row(Text(chat.title or str(chat.id)), Text(text))
    app.screen.note(table)
    return results


async def search_flow(app: App) -> None:
    from tgdl.store.catalog import search

    results: RenderableType | None = None
    while True:
        app.screen.page("Search", body=results)
        try:
            query = await prompts.text(
                "Search the downloaded catalogs:", instruction="(empty or Esc to go back)"
            )
        except PromptBack:
            return
        query = query.strip()
        if not query:
            return
        results = search_table(search(app.settings.export_dir, query), query)


async def settings_info(app: App) -> None:
    """The settings, and *Check this installation* (`tgdl doctor`). It still opens when the
    settings cannot be loaded: that is when the check is needed."""
    from tgdl.config import ConfigError, settings_summary
    from tgdl.ui.flows.doctor import doctor_page

    while True:
        try:
            settings = app.settings
        except ConfigError as exc:
            body: RenderableType = Text(f"Configuration problem: {exc}", style="red")
        else:
            table = Table.grid(padding=(0, 2))
            table.add_column(style="grey62")
            table.add_column()
            for key, value in settings_summary(settings).items():
                table.add_row(key, Text(value))
            table.add_row("session log", Text(str(app.log_path or "(none)")))
            table.add_row("telegram", "connected" if app.connected else "not connected yet")
            config = escape(str(settings.config_path))
            hint = f"[dim]Edit {config} or use TGDL_* environment variables to change them.[/dim]"
            body = Group(Panel(table, title="Settings", title_align="left", expand=False), hint)
        app.screen.page("Settings", body=body)
        doctor = Choice("Check this installation (tgdl doctor)", value="doctor")
        choices = [Choice(BACK_LABEL, value=BACK), doctor]
        try:
            action = await prompts.select("Settings", choices, default=BACK)
        except PromptBack:
            return
        if action != "doctor":
            return
        await doctor_page(app)


async def _default_drive_folder_page(app: App) -> None:
    """Change the folder new channels go into by default (`drive_folder` in config.json)."""
    app.screen.page("Google Drive", "Default folder")
    app.console.print(
        "A channel sent to Google Drive gets a folder named after it, inside this folder.\n"
        "Use / for folders inside folders, for example [bold]Archive/Telegram[/bold]; they are "
        "created when needed.\n\n"
        "[grey62]Channels that are already on the drive stay where they are. Any channel can also "
        'get a folder of its own: "Drive folder" on the channel\'s page.[/grey62]\n',
        highlight=False,
    )
    try:
        answer = await prompts.text(
            "Default folder on Google Drive:",
            default=app.settings.drive_folder,
            validate=drive_folder_problem,
            instruction="(Enter confirms · Esc back)",
        )
    except PromptBack:
        return
    value = app.set_default_drive_folder(answer)
    app.screen.note(
        f"[green]✔[/green] New channels go to [bold]{escape(value)}/<channel>[/bold] on Google Drive."
    )


async def drive_flow(app: App) -> None:
    """Google Drive destination: setup instructions, login, account, default folder, logout."""
    from tgdl.app import drive_setup_help

    console = app.console
    settings = app.settings
    while True:
        app.screen.page("Google Drive")
        if not settings.drive_client_path.is_file():
            console.print(drive_setup_help(settings.drive_client_path), highlight=False, markup=False)
            await prompts.pause()
            return
        if not app.drive_logged_in:
            if not await prompts.confirm_or_no(
                "Log in to Google Drive now (opens the browser)?", default=True
            ):
                return
            await app.drive_login()
            continue  # the page now shows the account
        print_drive_account(console, await (await app.remote_store()).account(), settings.drive_folder)
        console.print()
        action = await prompts.select(
            "Google Drive",
            [
                Choice(BACK_LABEL, value=BACK),
                Choice(f"Default folder for new channels: {settings.drive_folder} (change)", value="folder"),
                Choice("Log in again (another account, or an expired login)", value="login"),
                Choice("Log out (forget the saved login)", value="logout"),
            ],
            default=BACK,
        )
        if action == "folder":
            await _default_drive_folder_page(app)
        elif action == "login":
            await app.drive_login()
        elif action == "logout":
            app.drive_logout()
            app.screen.note("[green]✔ Drive login removed.[/green]")
            return
        else:
            return


MENU: tuple[tuple[str, str], ...] = (
    ("download", "📥 Download channel"),
    ("sync", "🔄 Update downloaded channels (new messages)"),
    ("status", "📊 Library status (what is downloaded, per channel)"),
    ("batch", "📚 Batch (several channels)"),
    ("inspect", "🔍 Inspect channel (strategies, tree, exports)"),
    ("search", "🔎 Search catalog"),
    ("drive", "☁  Google Drive (login, account, folder)"),
    ("settings", "⚙  Settings info"),
    ("exit", "🚪 Exit"),
)


async def main_menu(app: App) -> int:
    """The interactive main loop. Returns the process exit code."""
    console = app.console
    screen = app.screen
    actions: dict[str, Callable[[App], Awaitable[Any]]] = {
        "download": download_flow,
        "sync": sync_flow,
        "status": status_flow,
        "batch": batch_flow,
        "inspect": inspect_flow,
        "search": search_flow,
        "drive": drive_flow,
        "settings": settings_info,
    }
    if not screen.enabled:
        console.print(BANNER)
    last: str | None = None
    while True:
        if screen.enabled:
            screen.page(body=BANNER)
        try:
            action = await prompts.select(
                "Main menu",
                [Choice(label, value=key) for key, label in MENU],
                default=last,
                instruction="(↑↓ move · Enter choose · Ctrl+C exit)",
            )
        except PromptBack:
            continue  # this is the first page: there is nowhere to go back to
        except PromptCancelled:
            action = "exit"
        if action == "exit" or action == BACK:
            screen.flush()
            console.print("[dim]Bye.[/dim]")
            return EXIT_OK
        last = str(action)
        try:
            await actions[last](app)
        except PromptBack:
            pass  # backed out of the first step of a flow
        except PromptCancelled:
            screen.note("[dim]Cancelled — back to the main menu.[/dim]")
        except asyncio.CancelledError:
            if not app.interrupts.consume():
                raise
            screen.note("[yellow]Interrupted — back to the main menu.[/yellow]")
        except Exception as exc:
            with screen.capture():
                app.print_error(exc)
