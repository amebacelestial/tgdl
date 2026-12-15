"""Pages and tables about sources: the entry of the chat choosers that takes a link or an
@username, and what a command shows about the sources it was given.

`choose_chat` and `choose_chats` are the choosers of the menu with one more entry, *Paste a
link or @username*. What is pasted is resolved by `App.resolve_source` and the flow goes on
exactly as if the chat had been picked in the list; a link to a post also hands back the
selection that chooses that post. Esc on the link page returns to the list.
"""

from __future__ import annotations

from collections.abc import MutableMapping, Sequence
from typing import TYPE_CHECKING, Any

from rich.console import Group
from rich.table import Table
from rich.text import Text

from tgdl.app import App, AppError, friendly_error
from tgdl.app.sources import (
    NEVER_JOINS,
    ResolvedSource,
    SourcePlan,
    Target,
    Unresolved,
    merge_sources,
    shown_title,
    unlisted_note,
)
from tgdl.models import Chat
from tgdl.sources import shown_source, unique_sources
from tgdl.ui import plural, prompts
from tgdl.ui.prompts import Choice, PromptBack

if TYPE_CHECKING:
    from rich.console import RenderableType

    from tgdl.sources import LinkedPosts

#: Value of the chooser entry that opens the link page.
PASTE = "__paste__"
PASTE_LABEL = "🔗 Paste a link or @username"


def paste_choice() -> Choice:
    return Choice(PASTE_LABEL, value=PASTE)


# ─── Tables ───────────────────────────────────────────────────


def unresolved_table(unresolved: Sequence[Unresolved]) -> Table:
    """The sources that name nothing usable, each with its reason."""
    table = Table(
        title=f"{plural(len(unresolved), 'source')} cannot be used",
        title_justify="left",
        header_style="bold yellow",
    )
    table.add_column("Source", overflow="fold", max_width=48)
    table.add_column("Why", overflow="fold")
    for item in unresolved:
        table.add_row(Text(item.source), Text(item.error))
    return table


def targets_table(targets: Sequence[Target]) -> Table:
    """The chats a command will download from, and what of each."""
    table = Table(title=f"{plural(len(targets), 'chat')} to download from", title_justify="left")
    table.add_column("Chat", overflow="fold")
    table.add_column("What")
    table.add_column("Note", overflow="fold")
    for target in targets:
        notes = []
        if len(target.sources) > 1:
            notes.append(f"named by {len(target.sources)} sources")
        if not target.listed:
            notes.append("not in your chat list: read without joining")
        table.add_row(Text(shown_title(target.chat)), target.describe(), Text("; ".join(notes)))
    return table


def plan_tables(plan: SourcePlan) -> RenderableType:
    tables: list[RenderableType] = []
    if plan.targets:
        tables.append(targets_table(plan.targets))
    if plan.unresolved:
        tables.append(unresolved_table(plan.unresolved))
    return Group(*tables)


# ─── The link page ────────────────────────────────────────────


def _link_help(several: bool, problems: Sequence[Unresolved]) -> RenderableType:
    lines: list[RenderableType] = [
        Text("Name " + ("chats" if several else "a chat") + " by @username or by link:"),
        Text("  @username   https://t.me/username", style="grey62"),
        Text(
            "  https://t.me/username/123   https://t.me/c/1234567890/123"
            "      one post (with its album; add ?single for the post alone)",
            style="grey62",
        ),
        Text("  an invite link, when you are already in that chat", style="grey62"),
        Text(f"A public chat is read without joining it, and {NEVER_JOINS}.", style="grey62"),
    ]
    for problem in problems:
        line = Text("✖ ", style="red")
        if several:
            line.append(problem.source + "  ", style="bold")
        line.append(problem.error)
        lines.append(line)
    return Group(*lines)


async def _resolve(app: App, typed: str) -> ResolvedSource | Unresolved:
    from tgdl.tdlib.client import TdAuthError, TdError

    try:
        return await app.resolve_source(typed)
    except (AppError, TdError) as exc:
        if isinstance(exc, TdAuthError):
            raise
        return Unresolved(shown_source(typed), friendly_error(exc) or str(exc))


def _say_notes(app: App, resolved: Sequence[ResolvedSource]) -> None:
    for chat in {item.chat.id: item.chat for item in resolved if not item.listed}.values():
        app.screen.note(Text(unlisted_note(chat), style="dim"))


async def ask_source(app: App, *trail: str) -> ResolvedSource | None:
    """The page that takes one link or @username and resolves it. What cannot be used is
    explained on the page and asked again; None when the user goes back (Esc, or nothing
    typed)."""
    problems: list[Unresolved] = []
    typed = ""
    while True:
        app.screen.page(*trail, "Link", body=_link_help(False, problems))
        try:
            typed = await prompts.text(
                "Link or @username:", default=typed, instruction="(Enter confirms · empty or Esc goes back)"
            )
        except PromptBack:
            return None
        if not typed.strip():
            return None
        result = await _resolve(app, typed)
        if isinstance(result, ResolvedSource):
            _say_notes(app, [result])
            return result
        problems = [result]


async def ask_sources(app: App, *trail: str) -> list[Target] | None:
    """The same page for several chats: links and @usernames separated by spaces or commas.
    Every one has to resolve; None when the user goes back."""
    problems: list[Unresolved] = []
    typed = ""
    while True:
        app.screen.page(*trail, "Links", body=_link_help(True, problems))
        try:
            typed = await prompts.text(
                "Links or @usernames, separated by spaces:",
                default=typed,
                instruction="(Enter confirms · empty or Esc goes back)",
            )
        except PromptBack:
            return None
        words = unique_sources(typed.replace(",", " ").split())
        if not words:
            return None
        results = [await _resolve(app, word) for word in words]
        problems = [item for item in results if isinstance(item, Unresolved)]
        if not problems:
            resolved = [item for item in results if isinstance(item, ResolvedSource)]
            _say_notes(app, resolved)
            return merge_sources(resolved)


# ─── The choosers ─────────────────────────────────────────────


async def choose_chat(app: App, message: str, *trail: str) -> tuple[Chat, LinkedPosts | None] | None:
    """Pick one chat in the list, or paste a link or an @username. Returns the chat and,
    for a link to a post, the selection that chooses that post (for `ChannelFlow(only=)`);
    None when the user goes back."""
    while True:
        answer: Any = await prompts.choose_chat(await app.chats(), message, extra=[paste_choice()])
        if answer is None:
            return None
        if answer != PASTE:
            return answer, None
        resolved = await ask_source(app, *trail)
        if resolved is not None:
            return resolved.chat, resolved.only
        app.screen.page(*trail)  # back from the link page: the list again


async def choose_chats(app: App, message: str, only: MutableMapping[int, Any], *trail: str) -> list[Chat]:
    """Pick several chats in the list; the paste entry adds chats by link or @username.
    The selections of linked posts are put in `only`, by chat id."""
    while True:
        answer: list[Any] = await prompts.choose_chats(await app.chats(), message, extra=[paste_choice()])
        chats: list[Chat] = [item for item in answer if item != PASTE]
        for chat in chats:  # picked in the list: the whole chat, whatever was pasted before
            only.pop(chat.id, None)
        if len(chats) == len(answer):
            return chats
        targets = await ask_sources(app, *trail)
        if targets is None:
            app.screen.page(*trail)  # back from the link page: the list again
            continue
        for target in targets:
            if all(chat.id != target.chat.id for chat in chats):
                chats.append(target.chat)
                selection = target.only()
                if selection is not None:
                    only[target.chat.id] = selection
                else:
                    only.pop(target.chat.id, None)
        return chats


__all__ = [
    "PASTE",
    "PASTE_LABEL",
    "ask_source",
    "ask_sources",
    "choose_chat",
    "choose_chats",
    "paste_choice",
    "plan_tables",
    "targets_table",
    "unresolved_table",
]
