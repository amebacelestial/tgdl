[tgdl](../README.md) › [Documentation](README.md)

# Troubleshooting

**Run `uv run tgdl doctor` first** (or *Settings info › Check this installation* in the menu). It
checks the installation offline, changes nothing, and prints one line per check, each with the next
step: what every line looks at is in
[`tgdl doctor`](status-and-doctor.md#checking-the-installation-tgdl-doctor). Then look for the
symptom below.

## Setup and login

- **"Telegram API credentials not found"** — set `TGDL_API_ID`/`TGDL_API_HASH`, create
  `config.json`, or let the menu ask for them (see [Credentials](configuration.md#credentials)).
- **"TDLib could not be loaded"** — run `uv sync` (it installs the `tdjson` package). If you set
  `tdjson_path` or `TGDL_TDJSON`, check that the file exists and matches your platform.
- **Asked to log in although you imported a session** — run `uv run tgdl login`; an expired or
  logged-out session needs a new login (phone number with country code, the code Telegram sends,
  then the 2FA password if you have one).

## Downloads

- **"Telegram is rate-limiting this account"** (FLOOD_WAIT) — downloads wait automatically; for
  other requests wait the indicated time and try again. Lower `concurrency` if it happens often.
- **Files are downloaded again after changing strategy** — accept the reorganize offer, or use
  *Move downloaded files to this layout* on the channel page.
- **A file is incomplete** — *Verify downloaded files* on the channel page (or
  `tgdl verify CHAT --fix`) deletes partial files and downloads them again. A file that cannot be
  deleted — open in a player, or refused by Google Drive's trash — is named with the reason and
  left as it is; close the program that holds it and run it again (`tgdl verify CHAT --fix` exits
  with 1 until every partial file was replaced). After a cancelled download tgdl asks whether to
  keep the unfinished `.part` files: kept ones are continued by the next run instead of starting
  over.
- **"Not enough free space …"** — the files do not fit where they would be written (see
  [Free-space check](selection.md#free-space-check)). Free some room, download less (`--max-size`,
  `--name`, `--since`, or choose files in the tree), or pass `--no-space-check` if you know
  better — for example when room is being freed while the download runs. `"space_check": false`
  in `config.json` does the same for every run, the menu's batch included.
- **Downloads are slow or only one file advances** — that is TDLib's own downloader (stock
  library, or `"parallel_parts": 0`). Point `tdjson_path` to the patched build (see
  [tdlib-stream](../tdlib-stream/README.md)) to read files in parts, several at the same time.
- **Captions were edited or messages deleted on Telegram** — choose *Full refresh* (or
  `--full-refresh`): incremental runs only add new messages.

## Google Drive

- **"Google Drive is not set up yet" / "Not logged in to Google Drive"** — follow the steps of
  [Google Drive › Setup](drive.md#setup) and run `tgdl drive login`.
- **"The saved drive login no longer works"** — run `tgdl drive login` again. With the consent
  screen in *Testing*, Google expires the login after 7 days; publish the app to avoid that.
- **"…needs a TDLib build with `readFileRemotePart`"** — drive mode needs the patched library
  from [tdlib-stream](../tdlib-stream/README.md); set `tdjson_path` to it. Files that tgdl
  downloaded to this computer do not need it: they are uploaded from the disk.
- **"N files already on the drive are stored under another layout"** — they were sent with
  another strategy, or before you arranged the folders. They are not sent again; *Move the files
  on the drive to this layout* on the channel page moves them.
- **Empty folders on the drive after files were moved** — tgdl never removes a folder: it cannot
  see files it did not send, so a folder that looks empty to it may hold yours. The result of the
  moves names the folders that look empty; delete them on the website if you do not need them.

## Links and chats

- **`tgdl download @name` says "no source given"** — PowerShell treats a bare `@name` as
  something else; quote it: `"@name"`.
- **"That invite link is for …, which this account has not joined"** — tgdl never joins a chat.
  Join it in your Telegram app, then run tgdl again.

## Windows and the terminal

- **The screen does not clear between pages / keys do nothing** — pages and the tree need a
  real terminal (Windows Terminal, PowerShell or cmd window). With redirected output tgdl
  prints everything in sequence; use the non-interactive commands there.
- **Strange characters in the console** — use Windows Terminal, or set `PYTHONIOENCODING=utf-8`
  when redirecting output.
- **Names cut short, or "path too long" on Windows** — tgdl keeps every path under 240 characters
  by shortening file names, so a deep export folder leaves little room. Set `export_dir` in
  `config.json` to a short path (`D:\tgdl`). Deep folder trees can still pass Windows' 260
  characters: enable long paths (as administrator, `New-ItemProperty -Path
  "HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem" -Name LongPathsEnabled -Value 1 -PropertyType
  DWORD -Force`, then sign out and in).

## Hooks

- **A hook does not run, or fails** — see [When a hook does not work](hooks.md#when-a-hook-does-not-work)
  (the session log has each run's exit code and output).

## Something else

Run `tgdl doctor`, then run the command with `--verbose` and look at `data/logs/session_*.log`.

## See also

- [`tgdl status` and `tgdl doctor`](status-and-doctor.md) — what the library holds, and what is wrong with the installation.
- [Configuration](configuration.md) — every setting.
- [Command-line reference](commands.md#exit-codes) — the exit codes.
