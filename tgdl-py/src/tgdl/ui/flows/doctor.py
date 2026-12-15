"""`tgdl doctor` and the *Check this installation* page of the menu's Settings.

The checks are in `tgdl.doctor`; this module shows them: one line per check (ok, warning,
problem), its sentence and its next step, then a summary. Paths and messages are text from
elsewhere: they go into the table as `Text`.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from rich.console import Group, RenderableType
from rich.table import Table
from rich.text import Text

from tgdl import doctor
from tgdl.app import App
from tgdl.doctor import Check, Level
from tgdl.log import SafeConsole
from tgdl.ui import plural, prompts
from tgdl.ui.flows.status import logs_to_stderr, print_json
from tgdl.ui.prompts import BACK, BACK_LABEL, Choice, PromptBack

LEVEL_STYLE = {Level.OK: "green", Level.WARNING: "yellow", Level.PROBLEM: "bold red"}
#: Width of the titles, so that the offline and the online lines line up.
TITLE_WIDTH = len("TDLib library (online)")

OFFLINE_INTRO = (
    "tgdl doctor — offline checks: nothing is sent and nothing is changed. "
    "`tgdl doctor --online` also checks the Telegram session and the Google Drive login."
)
ONLINE_INTRO = (
    "Online checks: connecting to Telegram, and to Google Drive when a login is saved. The session is "
    "taken like any command that uses Telegram; no login is asked and no browser is opened."
)


@dataclass(frozen=True, slots=True)
class DoctorOptions:
    """The command line of `tgdl doctor`."""

    online: bool = False
    json: bool = False


def checks_table(checks: Sequence[Check]) -> Table:
    """level · what · what was found, then → the next step."""
    table = Table.grid(padding=(0, 2))
    table.add_column(no_wrap=True, min_width=len(Level.WARNING.value))
    table.add_column(no_wrap=True, style="bold", min_width=TITLE_WIDTH)
    table.add_column(overflow="fold")
    for check in checks:
        text = Text(check.summary)
        if check.advice:
            text.append("\n→ ", style="cyan")
            text.append(check.advice)
        table.add_row(Text(check.level.value, style=LEVEL_STYLE[check.level]), Text(check.title), text)
    return table


def summary_text(checks: Sequence[Check]) -> Text:
    found = doctor.counts(checks)
    problems, warnings = found[Level.PROBLEM.value], found[Level.WARNING.value]
    if problems:
        text = Text(f"{plural(problems, 'problem')}", style="bold red")
        if warnings:
            text.append(f", {plural(warnings, 'warning')}", style="yellow")
        return text.append(": fix the problems first, then run `tgdl doctor` again.", style="")
    if warnings:
        return Text(
            f"No problem; {plural(warnings, 'warning')}: tgdl works, see the lines above.", style="yellow"
        )
    return Text("No problem found: this installation can work.", style="green")


def checks_view(checks: Sequence[Check], *, online: bool = False) -> RenderableType:
    """The whole checklist: the offline lines, then the online ones under their heading."""
    offline = [c for c in checks if not c.online]
    parts: list[RenderableType] = [Text(OFFLINE_INTRO, style="grey62"), checks_table(offline)]
    if online:
        parts.extend(
            [Text(), Text(ONLINE_INTRO, style="bold"), checks_table([c for c in checks if c.online])]
        )
    parts.extend([Text(), summary_text(checks)])
    return Group(*parts)


@contextlib.contextmanager
def _console_on_stderr(app: App) -> Iterator[None]:
    """While the online checks run for `--json`, what the App prints goes to stderr."""
    saved = app.console
    app.console = SafeConsole(stderr=True)
    try:
        yield
    finally:
        app.console = saved


async def doctor_command(app: App, options: DoctorOptions) -> int:
    """`tgdl doctor [--online] [--json]`: 0 without a problem, 1 with one."""
    console = app.console
    with logs_to_stderr() if options.json else contextlib.nullcontext():
        facts, checks = doctor.run_offline(app.root, console)
        if options.json:
            if options.online:
                with _console_on_stderr(app):
                    checks += await doctor.online_checks(app, facts)
            print_json(console, doctor.doctor_json(checks, online=options.online))
            return doctor.exit_code(checks)
    console.print(Text(OFFLINE_INTRO, style="grey62"))
    console.print(checks_table(checks))
    if options.online:
        console.print()
        console.print(Text(ONLINE_INTRO, style="bold"))
        online = await doctor.online_checks(app, facts)
        console.print(checks_table(online))
        checks += online
    console.print()
    console.print(summary_text(checks))
    return doctor.exit_code(checks)


async def doctor_page(app: App) -> None:
    """The menu's page: the offline checks; the online ones on demand. Back: Settings."""
    online = False
    while True:
        facts, checks = doctor.run_offline(app.root, app.console, session=True)
        if online:
            app.screen.page("Settings", "Doctor")  # what connecting prints lands on this page
            checks += await doctor.online_checks(app, facts)
        app.screen.page("Settings", "Doctor", body=checks_view(checks, online=online))
        try:
            answer = await prompts.select(
                "Doctor",
                [
                    Choice(BACK_LABEL, value=BACK),
                    Choice("Check again", value="again"),
                    Choice("Run the online checks too (Telegram and Google Drive)", value="online"),
                ],
                default=BACK,
            )
        except PromptBack:
            return
        if answer == BACK:
            return
        online = answer == "online"


__all__ = ["DoctorOptions", "checks_table", "checks_view", "doctor_command", "doctor_page", "summary_text"]
