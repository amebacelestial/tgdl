"""Hooks in a session of `App` (`tgdl.hooks`): where the events come from, and the end.

- `begin_channel(app, data, trigger)` opens the hooks of one download run of a channel; from
  then on `App.download` hands every file of that chat that becomes complete to it (``file``
  events). `end_channel(app, hooks, data, outcome, entries)` closes it with the ``channel``
  event. `ChannelFlowActions._download_flow` (every way a download starts: the channel page,
  the tree, a batch, `tgdl download`, sync) and the re-downloads of *Verify* call the pair.
- `sync_finished(app, reports, started_from=...)` queues the ``sync`` event of a round;
  `round_finished` is what `tgdl sync` calls after its summary: the event, then it waits for
  the hooks and prints their summary, so every round's output is complete.
- `finish_hooks(app, stop=...)` ends a session (`App.run`): it waits for the hooks that are
  still queued (Ctrl+C stops them), or stops them when the session itself was stopped, and
  prints one summary line.

Hooks are off for a session with ``--no-hooks`` (`App.hooks_enabled`), and when
``config.json`` has none. The runner is made on first use.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from rich.text import Text

from tgdl.ui import plural

if TYPE_CHECKING:
    from tgdl.app.base import AppBase
    from tgdl.app.types import ChannelData, DownloadOutcome
    from tgdl.hooks.runner import ChannelHooks, HookRunner
    from tgdl.models import Entry

log = logging.getLogger("tgdl.app")

#: `sync_finished`: a sync round run by `tgdl sync`, or by the menu's *Update downloaded channels*.
FROM_COMMAND = "command"
FROM_MENU = "menu"


def hook_runner(app: AppBase) -> HookRunner | None:
    """The session's hook runner; None when hooks are off or none is configured."""
    if not app.hooks_enabled:
        return None
    if app.hook_runner is None:
        config = app.settings.hooks
        if not config.events:
            return None
        from tgdl.hooks.runner import LISTS_DIR_NAME, HookRunner

        app.hook_runner = HookRunner(
            config, root=app.settings.root, lists=app.settings.data_dir / LISTS_DIR_NAME
        )
    return app.hook_runner


def begin_channel(app: AppBase, data: ChannelData, trigger: str) -> ChannelHooks | None:
    """A download run of `data` starts: `App.download` reports its files from now on.
    None when no ``file`` or ``channel`` hook would run."""
    app.channel_hooks.pop(data.chat.id, None)
    runner = hook_runner(app)
    if runner is None or not (runner.wants("file") or runner.wants("channel")):
        return None
    from tgdl.hooks.events import ChannelRef
    from tgdl.hooks.runner import ChannelHooks

    channel = ChannelRef(
        chat_id=data.chat.id,
        title=data.title,
        out_dir=data.out_dir,
        usernames=tuple(data.info.usernames or data.chat.usernames),
        drive=data.drive,
        trigger=trigger,
    )
    hooks = ChannelHooks(runner, channel)
    app.channel_hooks[data.chat.id] = hooks
    return hooks


def end_channel(
    app: AppBase,
    hooks: ChannelHooks | None,
    data: ChannelData,
    outcome: DownloadOutcome | None,
    entries: Sequence[Entry],
) -> None:
    """The run of `begin_channel` ended with `outcome` (of the files `entries`): the
    ``channel`` event. Nothing when the run did not start (`outcome` None) or had nothing to
    download (`entries` empty: `verify --fix` that could delete no partial file)."""
    if hooks is None:
        return
    if app.channel_hooks.get(data.chat.id) is hooks:
        del app.channel_hooks[data.chat.id]
    if outcome is None or not entries:
        return
    try:
        by_id = {e.msg.id: e for e in entries}
        failed = [(by_id[key], error) for key, error in outcome.failed.items() if key in by_id]
        drive = app.manifest(data.out_dir).remote if data.drive else None
    except Exception:
        from tgdl.hooks.runner import log_failure

        log_failure(log, "The channel event of %s could not be made", data.chat.id)
        return
    hooks.finish(
        downloaded=outcome.done,
        failed=failed,
        not_started=outcome.not_started,
        cancelled=outcome.cancelled,
        elapsed=outcome.elapsed,
        stopped=outcome.stopped,
        drive_folder=drive,
    )


def begin_round(app: AppBase) -> None:
    """A round of `tgdl sync` starts: a hook turned off in an earlier round of the same
    session (`--every`) is tried again (`HookRunner.new_round`)."""
    if app.hook_runner is not None:
        app.hook_runner.new_round()


def sync_finished(app: AppBase, reports: Sequence[Any], *, started_from: str) -> None:
    """A sync round over `reports` (`tgdl.ui.flows.sync.SyncReport`) ended: queue the
    ``sync`` event — when the round downloaded something, gave up on a file, or a channel
    failed or was interrupted. A round in which every channel was up to date fires nothing."""
    runner = hook_runner(app)
    if runner is None or not runner.wants("sync") or not reports:
        return
    if not any(
        r.downloaded or getattr(r, "given_up", 0) or str(r.status) in ("failed", "interrupted")
        for r in reports
    ):
        return
    try:
        from tgdl.hooks.events import sync_document

        document = sync_document(reports, started_from=started_from)
    except Exception:
        from tgdl.hooks.runner import log_failure

        log_failure(log, "The sync event could not be made")
        return
    runner.submit("sync", document, label=f"sync round ({started_from})")


async def round_finished(app: AppBase, reports: Sequence[Any], *, dry_run: bool) -> None:
    """`tgdl sync`, after the summary of a round: the ``sync`` event (never for a dry run),
    then wait for the hooks and say how they went. Ctrl+C while waiting stops the hooks and
    interrupts the round, as anywhere else in it."""
    if not dry_run:
        sync_finished(app, reports, started_from=FROM_COMMAND)
    runner = app.hook_runner
    if runner is None:
        return
    _say_waiting(app, runner)
    await runner.drain()
    print_summary(app)


def _say_waiting(app: AppBase, runner: HookRunner) -> None:
    if runner.pending:
        app.console.print(
            Text(
                f"Waiting for {plural(runner.pending, 'hook run')} to finish (Ctrl+C stops them)…",
                style="grey62",
            )
        )


async def finish_hooks(app: AppBase, *, stop: bool = False) -> None:
    """The session ends: wait for the queued hooks, or — `stop`, the session was stopped
    with Ctrl+C — drop them and end the running one after its grace period. Ctrl+C while
    waiting does the same; a second Ctrl+C ends the running hook at once. Then one summary
    line. Never raises an error."""
    runner = app.hook_runner
    if runner is None:
        return
    from tgdl.hooks.process import CANCEL_GRACE

    presses = 0

    def on_interrupt() -> bool:
        nonlocal presses
        presses += 1
        runner.stop_soon(CANCEL_GRACE if presses == 1 else 0)
        if presses == 1:
            app.console.print(
                Text("Stopping the hooks… (press Ctrl+C again to end the running one now)", style="yellow")
            )
        return True

    try:
        with app.interrupts.handler(on_interrupt):
            if stop:
                if runner.pending:
                    app.console.print(Text("Stopping the hooks…", style="yellow"))
                await runner.stop()
            else:
                _say_waiting(app, runner)
                await runner.drain()
        print_summary(app)
    except Exception:
        from tgdl.hooks.runner import log_failure

        log_failure(log, "Ending the hooks failed")


def print_summary(app: AppBase) -> None:
    """One line about the hooks since the last summary (and one per hook turned off)."""
    runner = app.hook_runner
    if runner is None:
        return
    stats = runner.take_stats()
    console = app.console
    for event, why in stats.turned_off.items():
        console.print(
            Text(f"The {event} hook was turned off for the rest of this run: {why}.", style="yellow")
        )
    if not stats.runs and not stats.skipped:
        return
    if not stats.problems and not stats.skipped:
        console.print(
            Text(f"Hooks: {plural(stats.runs, 'run')}, all ended without an error.", style="grey62")
        )
        return
    where = f"see {app.log_path}" if app.log_path else "run with --verbose to see why"
    parts: list[str] = []
    if stats.problems:
        details = [
            f"{stats.failed} exited with an error" if stats.failed else "",
            f"{stats.start_failed} could not be started" if stats.start_failed else "",
            f"{stats.timed_out} reached the time limit" if stats.timed_out else "",
            f"{stats.stopped} stopped by Ctrl+C" if stats.stopped else "",
        ]
        listed = ", ".join(d for d in details if d)
        parts.append(f"{stats.problems} of {plural(stats.runs, 'hook run')} failed ({listed})")
    if stats.skipped:
        parts.append(f"{plural(stats.skipped, 'event')} did not reach a hook")
    console.print(Text(f"{'; '.join(parts)} — {where}", style="yellow"))


__all__ = [
    "FROM_COMMAND",
    "FROM_MENU",
    "begin_channel",
    "begin_round",
    "end_channel",
    "finish_hooks",
    "hook_runner",
    "print_summary",
    "round_finished",
    "sync_finished",
]
