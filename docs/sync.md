[tgdl](../README.md) › [Documentation](README.md)

# Keeping channels up to date

`tgdl sync` goes through the channels you have downloaded from, fetches only their new messages
and downloads the files that came in — with each channel's own organization, folder arrangement,
file types and destination (a channel on Google Drive syncs to Google Drive, and only there: when
its folder is gone from the drive — deleted, or in the trash — the channel fails with that
reason and nothing is sent, made or written for it until you restore the folder or choose
another one from the channel page in the menu). It never asks a question, so it can run from
Task Scheduler or cron, or keep running with `--every`.

```powershell
uv run tgdl sync                        # every downloaded channel that is followed, not paused
uv run tgdl sync "My channel" "@another"  # only these (paused or not): id, title, @username
                                          # or link, matched offline among the downloaded channels
uv run tgdl sync --dry-run              # what would be downloaded, per channel; nothing changes
uv run tgdl sync --every 2h             # a round every 2 hours until Ctrl+C
uv run tgdl sync --list                 # the channels, their destination, how far they are synced
uv run tgdl sync --pause "My channel"   # leave it out of `tgdl sync` (--resume puts it back)
```

In the menu, **Update downloaded channels** fetches the new messages of every channel that is
followed and not paused and shows one page: what is new per channel (files and size; the
channels with nothing new in one line). Download it all, untick channels (*Choose the channels
to update*), or go back.

## What sync downloads

- **Only what is new since you last downloaded from the channel.** When you confirm a download
  from the channel page, a batch or `tgdl download` (`--yes`: when it starts), tgdl notes the
  newest message the channel has then — before the first file starts, so a download that is
  killed or crashes changes nothing here. Sync takes only the files of messages after that one:
  the files that were already there were either chosen or left out by you, and what you left
  out stays out.
- **Plus the files that failed.** Files a download chose but could not get are owed: every sync
  takes them until they come in. A later download adds its own failures and never makes sync
  forget the earlier ones — except files of a kind the channel's new filter leaves out, which
  sync could not take: that download names how many when it starts. A file sync itself fails to
  get is owed the same way (the channel counts as failed until then), and an interrupted sync is
  simply continued by the next one. A file whose post was deleted from the channel (or lost its
  file) can never be had: sync says so and stops looking for it.
- **Not the files of a download you stopped.** Files a download did not get to because you
  stopped it with Ctrl+C are not owed: stopping was your decision. Sync says how many there are,
  in its block and in `--list` ("The last download of this channel was stopped with 2 files to
  go; sync does not take them: continue from the channel page or with `tgdl download`."), until
  a download that is not stopped (and not a one-off, below) comes after it. A download that was
  killed or crashed counts the same, with every file it had not got.
- **A file that keeps failing is given up on.** When a file's own download has failed in 5 sync
  rounds (run without options of their own), sync stops trying it and says so once ("Gave up on
  1 file after 5 attempts: Intro/a.mp4. Download it from the channel page if you still want
  it."); the channel no longer counts as failed because of it, and `tgdl sync --list` shows how
  many files sync gave up on. A round that could not really try the file does not count: no
  connection, no room, a limit of Google Drive that ended the run, Ctrl+C. A download that gets
  the file later — from the channel page, `tgdl download`, or a link to its post — takes it off
  that list; one that fails again makes it owed again, for five more rounds.
- **The same kind of files as that download**: its file types, and its `--name` / `--max-size` /
  `--topic` / `--tag` if it had them (a topic is kept by its id: renaming it changes nothing).
  `--since`, `--until`, `--messages` and `--pinned` are for one run and are not kept.
- **A download of only some dates, some messages or the pinned posts** (a link to a post,
  `--messages`, `--since`, `--until` or `--pinned`) is a one-off: it changes nothing for sync, which
  goes on from where it was — the posts that came in meanwhile are still new. (Posts are pinned
  after they came in, when sync has already looked at them: it could not follow `--pinned`.)
  Only the files it gets are no longer owed or given up, and a given-up file it fails to get
  again is owed again.
- **One post does not make sync follow a channel.** Such a download of a channel nothing was
  downloaded from before leaves it *not followed*: `tgdl sync` without `CHAT` leaves it out, as
  it does a paused one, and `--list` says so and why. `tgdl sync --resume CHAT` follows it (and
  says from which message on), and so does any download from it that is not one of those; named
  on the command line it is synced for that run only.
- **After a sync**, the channel counts as synced up to its newest message, whether files failed
  or not: the files that sync selected and could not get are owed, and the next sync takes them.
  Options on the `tgdl sync` command line (`--types`, `--name`, `--max-size`, `--topic`,
  `--tag`, `--since`, `--until`, `--messages`, `--pinned`) apply to that run only (a channel
  that has no such topic fails, the others go on) and leave the channel where it was, so the
  next plain `tgdl sync` still takes what the channel's own filter takes.
- **A channel downloaded before sync existed** starts after the newest message tgdl had seen in
  it (the history it was last opened with) and takes the kinds of files already downloaded from
  it. Its first sync says so, and how many older files of those kinds stay pending. The next
  download from the channel page replaces both.
- A channel from which nothing was ever downloaded is not synced.
- A channel folder that has `.tgdl/sync.json` but lost its history cache (`.tgdl/messages.json`)
  cannot be read: `tgdl sync` and `--list` name it, and a round ends with exit code 1 while it
  is not paused. Opening the channel once (the menu, or `tgdl download`) fetches its history
  again.
- **Files whose place in the folders changes** because of new messages are treated as by
  `tgdl download --yes`, which never moves files: on this computer they stay where they are and
  count as not downloaded at their new place (sync says how many; *Move downloaded files to this
  layout* on the channel page moves them; one that sync takes anyway — a new or a failed file —
  is downloaded again at its new place and the old copy is left); on Google Drive they are not
  sent again (*Move the files on the drive to this layout* moves them there).

## Free space, output and exit codes

Before a channel is downloaded its new files are compared with the free space of its destination,
as with `tgdl download --yes`: a channel that does not fit is reported as failed and the others go
on (`--no-space-check` skips the check, `"space_check": false` in `config.json` for every run).

The output is one short block per channel and a summary table — readable in a log file: without a
terminal there are no progress bars, only the final line of each download. The exit code is 0
when every channel is up to date or was updated, 1 when one failed, 3 when another tgdl was
running, 130 after Ctrl+C.

## Scheduling it

Windows (Task Scheduler): save this as `tgdl-sync.cmd` (change the folder), then create the task.

```bat
@echo off
rem One sync round; the output is appended to data\logs\sync.log
set PYTHONIOENCODING=utf-8
cd /d "C:\tgdl\tgdl-py"
uv run tgdl sync >> "data\logs\sync.log" 2>&1
```

```powershell
schtasks /Create /TN "tgdl sync" /TR "C:\tgdl\tgdl-sync.cmd" /SC HOURLY /MO 2
schtasks /Run /TN "tgdl sync"           # try it once now; see data\logs\sync.log
```

(`/SC DAILY /ST 03:00` runs it every night instead.) The task runs while you are logged on; the
*Last Run Result* column of Task Scheduler shows the exit code (`0x3`: tgdl was already running).

Linux / macOS (cron, every 2 hours):

```
0 */2 * * * cd "$HOME/tgdl/tgdl-py" && "$HOME/.local/bin/uv" run tgdl sync >> data/logs/sync.log 2>&1
```

Add `--root PATH` (before `sync`) when your data lives in another project folder, and send the
log there too (`>> "PATH\data\logs\sync.log"`): the shell opens the log file before tgdl starts,
so its folder must exist (tgdl creates `data\logs` under the root it uses, at the first login).

Keep the scheduled command plain: a run with `--types`, `--name`, `--max-size`, `--since`,
`--until` or `--messages` never moves the channels' marks, so every scheduled run would look at
the same messages again. To change for good what a channel takes, download from it once with
the file types, `--name` or `--max-size` you want (the channel page, or `tgdl download`): that
becomes its filter. `--since`, `--until` and `--messages` are only ever for one run.

## Only one tgdl at a time

TDLib's session can be used by one process only. A tgdl that needs it while another one has it
open stops at once and says who is there: `tgdl sync` prints one line,

```
Not synced: another tgdl is running (tgdl menu, process 4242, since 2026-12-14 21:03:10).
```

and exits with code 3; other commands print the same as an error. The running tgdl is not
disturbed. The lock is `data/tgdl.lock`, held by the operating system for the running process: a
run that crashed or was killed never blocks the next one. The menu takes the session the first
time it needs Telegram and keeps it until you exit; `tgdl sync --every` gives it back between
rounds, so the menu can be used while it waits (a round that finds the menu open is skipped).

What changes a channel's folder without Telegram takes the same lock for as long as it works,
so that it never writes a folder a scheduled sync is downloading into: on the channel page
(also when it was opened from the cached history, offline) downloading, choosing files in the
tree, arranging the folders, moving the files to a new layout, verifying and exporting;
`tgdl export`, `tgdl verify` and `tgdl sync --pause` / `--resume`. When another tgdl holds it,
they do nothing and say so (`another tgdl is working in this library right now (tgdl sync,
process 4242, since 2026-12-14 21:03:10): try again when it ends.`); the commands exit with code
3. Commands that only read — `tgdl search`, `tgdl status`, `tgdl sync --list`, the views of the
channel page — never take it.

## See also

- [Choosing what to download](selection.md) — the options a channel's filter keeps.
- [Hooks](hooks.md) — be told what a sync round brought.
- [`tgdl status`](status-and-doctor.md#what-is-downloaded-tgdl-status) — where each channel stands for sync.
