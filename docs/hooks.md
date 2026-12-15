[tgdl](../README.md) › [Documentation](README.md)

# Hooks

A hook is a program of your own that tgdl runs when something has happened. With `tgdl sync` on
a schedule this is how to be told that a channel posted something new, to extract archives as
they arrive, or to add new files to a media library. The program gets the event as JSON on its
input, never on a command line: the documents and variables it receives are in the
[hooks reference](hooks-reference.md).

| event | runs when | for example |
|---|---|---|
| `file` | a file is complete at its place on this computer, or recorded on Google Drive | extract an archive, add the file to a library |
| `channel` | a download run of a channel ended — also with failures, or cancelled | "12 new files in My channel" |
| `sync` | a sync round ended, after its summary, and it downloaded something, gave up on a file or a channel failed | one notification per round |

> **What a hook is.** A hook is a program you choose, and tgdl runs it with your rights: it can
> do whatever you can do. What it receives was written by other people — channel titles,
> captions and file names are whatever the channel's owner typed. Treat every value as data:
> never paste one into a command line, a shell, a script or markup. The examples in
> `examples/hooks/` show how; copy them rather than a one-liner from somewhere.

In this page, **the project folder** is the folder tgdl runs with: `tgdl-py/` by default, or the
one `--root` or `TGDL_ROOT` names.

## Configuration

In `config.json`:

```json
{
  "hooks": {
    "file": [".venv/Scripts/python.exe", "examples/hooks/extract_zip.py"],
    "sync": ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
             "-File", "examples/hooks/notify_windows.ps1"],
    "timeout": {"file": 1800}
  }
}
```

- Each event takes a **list**: the program, then each of its arguments as a separate string.
  There is no single-string form and no shell, and there are no placeholders such as `{}` or
  `%N`: tgdl starts the program directly with exactly these arguments, and nothing that came
  from a channel is ever put on its command line. What happened arrives on standard input.
- **The program.** A path of the project — anything with a `/` or `\` in it, such as
  `examples/hooks/my-hook.cmd`, `./my-hook.cmd` or `.venv/Scripts/python.exe` — is relative to
  the project folder (or absolute). A bare name — `python`, `powershell.exe` — is looked up in
  the folders of `PATH` (on Windows with the extensions `.exe`, `.com`, `.bat`, `.cmd`), never in
  the current folder. Windows does not start scripts by themselves: put the interpreter first
  (`powershell.exe … -File script.ps1`, `python script.py`). tgdl's own Python is
  `.venv/Scripts/python.exe` on Windows and `.venv/bin/python` on Linux and macOS; it needs
  nothing installed and avoids the `python` of the Microsoft Store.
- **Relative paths start at the project folder tgdl runs with**, not at the repository: a
  relative program path is made absolute against it, every hook runs in it (so relative
  arguments, like a script's path, are read from there) and `TGDL_ROOT` names it.
  With `--root` or `TGDL_ROOT` that is the folder they name, so when it is not where tgdl is
  installed, give tgdl's Python (and the examples) by their full path. With tgdl in
  `C:\tgdl\tgdl-py` and the library in `D:\library` (`uv run tgdl --root D:\library …`):

  ```json
  "hooks": {
    "file": ["C:/tgdl/tgdl-py/.venv/Scripts/python.exe", "C:/tgdl/tgdl-py/examples/hooks/log_files.py"]
  }
  ```

  Written as `[".venv/Scripts/python.exe", "examples/hooks/log_files.py"]`, the same hook would
  look for `D:\library\.venv\Scripts\python.exe` and not find it. And `log_files.py` writes its
  log to `D:\library\data\logs\downloaded-files.log`: the hook runs in `D:\library`.
- **`timeout`**: seconds a hook may run before tgdl ends it, one number for every event or one
  per event (`{"file": 60, "sync": 900}`); from 1 to 86400. Default: 300 for `file`, 600 for
  `channel` and `sync`.
- Leave an event out (or set it to `null`) for no hook. `--no-hooks` on `tgdl download`,
  `tgdl sync`, `tgdl verify` and `tgdl menu` runs once without them. *Settings info* in the menu
  lists the hooks (program names only).
- A mistake is reported when tgdl starts, with the key: `Invalid hooks.file in …\config.json:
  expected a list: the program, then each of its arguments, e.g. ["python", "hooks/on_file.py"];
  got the single string "notify.ps1 --all". …`, and nothing runs until it is corrected, so that
  no file is downloaded without its hook; `--no-hooks` does not read the key, so a run without
  hooks still works.

## Examples

`examples/hooks/` holds four small hooks written to be copied:

| file | event | what it does |
|---|---|---|
| `notify_windows.ps1` | `sync` (or `channel`) | a Windows notification, with Windows PowerShell 5.1 only |
| `notify.sh` | `sync` or `channel` | a notification with `notify-send` (Linux) or `osascript` (macOS) |
| `log_files.py` | `file` | one line per file in a log |
| `extract_zip.py` | `file` | extracts each `.zip` into a new folder next to it: refuses names that leave the folder ("zip slip"), links, encrypted members and zip bombs, and never overwrites anything |

To try one, three lines of `config.json` are enough:

```json
"hooks": {
  "file": [".venv/Scripts/python.exe", "examples/hooks/log_files.py"]
}
```

then `uv run tgdl download "My channel" --yes` and look at `data/logs/downloaded-files.log`.

## How hooks are run

- **One at a time, in order.** Events wait in a queue and run one after the other, in the order
  they happened; a hook never runs twice at the same time, and a download never waits for a hook.
  If a `file` hook falls 10 000 files behind, the newest `file` events are dropped (counted in the
  summary and named in the log); `channel` and `sync` events are never dropped, and the `channel`
  event lists every file anyway.
- **In the project folder**, for every event — never in the channel's folder, where files of
  the channel could be picked up as code by an interpreter or by cmd.exe. The channel's folder is
  `channel_dir` (`TGDL_CHANNEL_DIR`).
- **With your rights and tgdl's environment** (without `TGDL_API_ID`, `TGDL_API_HASH`), plus the
  [variables](hooks-reference.md#environment-variables).
- **Out of sight.** On Windows the hook gets a console of its own without a window (nothing
  flashes); on Linux and macOS a session of its own. Its standard input is the document (it does
  not have to read it), and what it writes — standard output and error — goes to the session log
  (`data/logs/session_*.log`): the first 8 KB of each run, 1 MB in all per session, with control
  characters taken out, each of its lines indented (`    | `) under the line that names the run,
  so that nothing a hook prints can pass for a line of the log. Nothing of it reaches the screen
  (unless `--verbose` shows the log's lines there too), and neither does an error of tgdl's own
  hook machinery: its details go to the session log, and the summary line says that a run failed.
- **Exit code 0 is success**; any other code is a failure. A failure never fails a download. When
  tgdl ends (and after every round of `tgdl sync`) one line says how the hooks went:
  `Hooks: 12 runs, all ended without an error.`, or
  `1 of 12 hook runs failed (1 exited with an error) — see …\data\logs\session_20261214-210310.log`.
- **A program that cannot be run** — not found, not allowed to run, not a program this system
  starts — is reported once and its hook is turned off for the rest of the run, instead of
  failing for every file. So is a hook that reached its time limit three times in a row. With
  `tgdl sync --every` the rest of the run is the rest of the round: each round tries such a
  hook again (it may have been installed or fixed meanwhile) and reports it again, once, if it
  still does not work. Any other reason the system did not start it (too many open files, not
  enough memory) fails that one event only: it counts as a failed run (`1 could not be started`
  in the summary line) and the hook stays on.
- **The time limit** ends the hook and the programs it started: on Windows the hook runs in a
  job object of its own and the whole job is ended — the programs a `.cmd` file runs, the real
  interpreter that tgdl's own `.venv` Python starts, what those start in turn —, and so it is on
  Ctrl+C and when tgdl itself is ended or crashes while the hook runs; on Linux and macOS the
  hook's process group gets `SIGTERM`, then `SIGKILL` two seconds later. A program the hook
  starts and leaves running when it ends by itself is left alone, so a hook that has to start
  something that keeps running (a player, a server) starts it and ends; on Windows nothing a
  hook started outlives the hook's time limit, Ctrl+C or tgdl's own end while the hook still
  runs. Where Windows refuses the job (the session log says so once), the hook runs as before:
  its own program is ended, the ones it started are not.
- **The end.** tgdl waits for the hooks still queued (`Waiting for 3 hook runs to finish (Ctrl+C
  stops them)…`). Ctrl+C there stops them: nothing new starts, the hook that is running gets 3
  seconds to finish and is then ended; a second Ctrl+C ends it at once. Ctrl+C during a download
  only stops the download (the first press gently, the second at once): the hooks of the files
  that are complete, and the `channel` event (`"cancelled": true`), still run, and tgdl waits for
  them at the end; so it does after a Ctrl+C that ends one channel of several or goes back to
  the main menu. A Ctrl+C that ends the command itself at once (`Interrupted.`), and one while
  `tgdl sync` waits for the hooks of its round, stops the hooks too.

### When each event fires

- `file`: once for each file that became complete at its place in this run, also when *Verify*
  downloaded it again (`"trigger": "verify"`); never for a file that was already there, nor for
  one that failed. For a drive channel: once for each file recorded on the drive in this run —
  that includes a file tgdl found already in the folder with the same name and size and took as
  the upload. After an interrupted run a file's hook can, rarely, run again in a later run: write
  hooks that do no harm when they see the same file twice.
- `channel`: once for each download run of a channel that started — the channel page, the tree,
  each channel of a batch or of `tgdl download`, each channel of a sync round, a *Verify* that
  downloaded again — also when it ended with failures or was cancelled. Retries of failed files
  from the same page belong to the same run. Nothing fires for a download you declined, one with
  nothing left to download, or one refused for lack of free space.
- `sync`: once per sync round that downloaded a file, gave up on a file, or in which a channel
  failed or was interrupted, after the round's summary. A round in which every channel was up to
  date fires nothing, and neither does `tgdl sync --dry-run`. The menu's *Update downloaded channels* fires
  it when it downloaded (`"started_from": "menu"`).

While tgdl runs — its hooks included — the Telegram session is in use: a hook that starts
another `tgdl` command that needs Telegram gets exit code 3. Offline commands (`tgdl search`,
`tgdl export` of a downloaded channel) work.

## When a hook does not work

- Look in the session log, `data/logs/session_*.log`, for lines with `Hook` or `hook`: each run
  with its exit code and what the program printed, and why a hook was turned off.
- *"… was not found in the folders of PATH"*: write the program as a path (`./my-hook.cmd`,
  `C:\Tools\tool.exe`), or the folder holding it is not in the `PATH` tgdl sees (a scheduled task
  may have a shorter one).
- *"… is not a program Windows starts"*: put its interpreter first (see
  [Configuration](#configuration)).
- PowerShell says *running scripts is disabled on this system*: add `"-ExecutionPolicy",
  "Bypass"` before `"-File"`.
- A hook that works by hand but not from tgdl: it runs in the project folder, without a
  console window and with its input already used for the document; relative paths in it are
  relative to the project folder.
- To see what a hook gets, make a first hook that keeps it:
  `"file": [".venv/Scripts/python.exe", "-c", "import sys; open('event.json', 'ab').write(sys.stdin.buffer.read())"]`
  and then feed a saved line to your script by hand.
- A `sync` hook did not run: the round downloaded nothing, gave up on nothing and no channel
  failed.

`tgdl doctor` checks that the program of each hook can be found.

## See also

- [Hooks reference](hooks-reference.md) — the JSON documents and the environment variables.
- [Keeping channels up to date](sync.md) — the sync rounds that fire `sync`.
- [Troubleshooting](troubleshooting.md) — other symptoms.
