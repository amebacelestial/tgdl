"""Interactive flows: the main menu, the page of one channel and batch mode.

The flows only ask questions and display results; the work is done by `tgdl.app.App`,
which also owns the single TDLib client reused across every channel of the session.

Navigation is the same everywhere:

- every step is a page (`tgdl.ui.screen`): the previous one is erased, a header says where
  the user is, and what the previous step has to report is shown at the top as a note;
- Esc, or the "Back" entry of a menu, goes back one step and keeps what was already
  answered; Ctrl+C leaves the flow and returns to the main menu;
- a channel has one page (`ChannelFlow`) that every action returns to.

The main menu and its actions (download, inspect, batch, search, Google Drive, settings)
are in `menu`. Keeping downloaded channels up to date is in `sync` (one channel, one round),
`sync_cli` (`tgdl sync`) and `sync_menu` (the menu entry).
`ChannelFlow` (in `channel`) is built in layers: `channel_base` holds the
state of the channel and the output helpers, `channel_actions` the actions of the channel
page (the tree, the drive folder, downloading, reorganizing, verifying, exporting) and
`channel` the setup questions, the channel page itself and automatic mode. `render` has the
constants and the pure rendering helpers, several of them also used by the CLI.
"""

from __future__ import annotations

from tgdl.ui.flows.channel import ChannelFlow
from tgdl.ui.flows.menu import (
    MENU,
    batch_flow,
    choose_destination,
    download_flow,
    drive_flow,
    inspect_flow,
    main_menu,
    search_flow,
    settings_info,
)
from tgdl.ui.flows.render import (
    BANNER,
    EXPORT_FORMATS,
    MIN_OUTLINE_ROWS,
    drive_folder_help,
    drive_folder_problem,
    failures_table,
    outcome_text,
    print_drive_account,
    search_table,
    selection_text,
    space_text,
    space_warning,
    strategy_details,
    strategy_table,
)
from tgdl.ui.flows.sync import SyncFlow, SyncReport, SyncStatus, sync_round
from tgdl.ui.flows.sync_cli import SyncOptions, sync_command
from tgdl.ui.flows.sync_menu import sync_flow

__all__ = [
    "BANNER",
    "EXPORT_FORMATS",
    "MENU",
    "MIN_OUTLINE_ROWS",
    "ChannelFlow",
    "SyncFlow",
    "SyncOptions",
    "SyncReport",
    "SyncStatus",
    "batch_flow",
    "choose_destination",
    "download_flow",
    "drive_flow",
    "drive_folder_help",
    "drive_folder_problem",
    "failures_table",
    "inspect_flow",
    "main_menu",
    "outcome_text",
    "print_drive_account",
    "search_flow",
    "search_table",
    "selection_text",
    "settings_info",
    "space_text",
    "space_warning",
    "strategy_details",
    "strategy_table",
    "sync_command",
    "sync_flow",
    "sync_round",
]
