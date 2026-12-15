[tgdl](../README.md) › [Documentation](README.md)

# Hooks reference

What a [hook](hooks.md) receives: one JSON document on its standard input, and the same facts in
environment variables. Version 1 of the document is described here. **The project folder** is
the folder tgdl runs with: `tgdl-py/` by default, or the one `--root` or `TGDL_ROOT` names.

## The document on standard input

One JSON document on one line, then the end of the input. Every character
outside ASCII is written as an escape (`"A\u00e7\u00e3o"`), so the document reads the same
whatever text encoding the hook's language assumes; any JSON parser restores the text. Text is
passed as the channel wrote it (captions keep their line breaks), except half a surrogate pair,
which becomes U+FFFD.

- Python: `event = json.loads(sys.stdin.buffer.read())`
- PowerShell: `$data = [Console]::In.ReadToEnd() | ConvertFrom-Json` (not `$event`: PowerShell
  uses that name itself)
- POSIX sh: `jq`, or the [environment variables](#environment-variables) below

Every document has `version` (1 — a hook should ignore a version it does not know), `event`,
`time` (when it happened, UTC; the hook may run later) and `tgdl` (its version). Shown here
indented; numbers are numbers, and a missing value is `null`.

**What version 1 promises.** Within version 1, keys may be added — to the document, to its
objects and to the lines of `files` — and new environment variables may appear; the meaning
and the type of a key that is there never change without a new `version`. So a hook should
ignore the keys it does not know, and stop (or ignore the event) when `version` is not one it
knows.

### The file event

```json
{
  "version": 1, "event": "file", "time": "2026-12-14T21:03:10Z", "tgdl": "3.0.0",
  "trigger": "download",
  "chat": {"id": -1001234567890, "title": "My channel", "username": "mychannel"},
  "destination": "local",
  "channel_dir": "C:\\tgdl\\tgdl-py\\export\\-1001234567890",
  "message": {
    "id": 478150656, "post": 456, "date": "2026-12-14T21:00:00Z",
    "link": "https://t.me/mychannel/456",
    "caption": "Episode 1 - Pilot\nSeason 1",
    "album_id": null
  },
  "file": {
    "path": "C:\\tgdl\\tgdl-py\\export\\-1001234567890\\Season 1\\01. Episode 1 - Pilot.mp4",
    "relative_path": "Season 1/01. Episode 1 - Pilot.mp4",
    "name": "01. Episode 1 - Pilot.mp4",
    "size": 52428800, "type": "video", "kind": "video", "mime_type": "video/mp4",
    "original_name": "intro.mp4",
    "drive": null
  }
}
```

- `trigger`: `download` (the channel page, the tree, a batch, `tgdl download`), `sync` (`tgdl
  sync`, *Update downloaded channels*) or `verify` (a file *Verify* / `verify --fix` downloaded
  again).
- `chat.username`: the public username, or `null`. `message.post` is the number a message link
  shows (`null` for a message that only exists on this computer); `message.link` opens it
  (`https://t.me/c/…` for a channel without a username, for members only); `message.date` is
  when it was posted, or `null` when the history holds a date no calendar takes (before 1970,
  after the year 3000: an imported or damaged history) — the event fires all the same; `time`,
  in every document, follows the same rule; `album_id` is a string.
- `file.path`: the absolute path of the complete file. `file.type` is the `--types` category
  (`image`, `video`, `audio`, `pdf`, `archive`, `document`, `other`), `file.kind` Telegram's
  (`photo`, `video`, `video_note`, `animation`, `audio`, `voice`, `document`, `sticker`);
  `original_name` is the file's name on Telegram, when it has one.
- For a channel sent to **Google Drive** (`"destination": "drive"`) nothing is on this computer:
  `file.path` is `null`, `channel_dir` holds only tgdl's own records, and `file.drive` says where
  the file is:

  ```json
  "drive": {"provider": "gdrive", "file_id": "1a2B3c4D5e6F7g8H9i0J",
            "url": "https://drive.google.com/file/d/1a2B3c4D5e6F7g8H9i0J/view",
            "md5": "9e107d9d372bb6826bd81d3542a419d6"}
  ```

### The channel event

```json
{
  "version": 1, "event": "channel", "time": "2026-12-14T21:03:10Z", "tgdl": "3.0.0",
  "trigger": "download",
  "chat": {"id": -1001234567890, "title": "My channel", "username": "mychannel"},
  "destination": "local",
  "channel_dir": "C:\\tgdl\\tgdl-py\\export\\-1001234567890",
  "drive": null,
  "cancelled": false,
  "stopped": null,
  "downloaded": {"count": 12, "bytes": 734003200},
  "failed": {"count": 1, "bytes": 1048576},
  "not_started": {"count": 0, "bytes": 0},
  "elapsed": 61.234,
  "files": "C:\\tgdl\\tgdl-py\\data\\hooks\\tgdl-hook-4242-k2j4h1.jsonl"
}
```

- `cancelled`: the run was stopped with Ctrl+C; `not_started` counts the files it did not get
  to. `bytes` are the files' sizes as Telegram reports them.
- `stopped` (drive channels): why the uploads stopped before every file was tried — a limit of
  Google, the drive login revoked — in the words tgdl printed (`"The uploads were stopped: …
  2 of 6 files were sent; the other 4 were not."`); `null` otherwise. The files that were not
  sent fire no `file` event and are counted in `failed` and `not_started`.
- `drive` (drive channels): `{"provider": "gdrive", "folder_id": "…", "folder": "tgdl/My
  channel", "url": "https://drive.google.com/drive/folders/…"}`.
- `files` is a temporary file in `data/hooks/` (named after tgdl's process id) with one JSON
  object per line, one line per file of the run — however many thousands there are, the
  document stays small. tgdl deletes it when the hook has ended; copy it if you want to keep it.
  A list left behind by a tgdl that was killed is deleted by the next tgdl that runs hooks with
  the same data folder (only files named like these lists, and only when the tgdl that wrote
  one is no longer running). Each line:

  ```json
  {"status": "downloaded", "message_id": 478150656, "post": 456,
   "relative_path": "Season 1/01. Episode 1 - Pilot.mp4",
   "path": "C:\\tgdl\\tgdl-py\\export\\-1001234567890\\Season 1\\01. Episode 1 - Pilot.mp4",
   "size": 52428800, "type": "video", "drive_file_id": null, "error": null}
  ```

  `status` is `downloaded`, `failed` (with the `error`) or `not_started`; `path` is `null` on the
  drive, where `drive_file_id` names a downloaded file. Python: `for line in
  open(event["files"], encoding="ascii"): record = json.loads(line)`; PowerShell:
  `Get-Content $data.files | ConvertFrom-Json`.

### The sync event

```json
{
  "version": 1, "event": "sync", "time": "2026-12-14T21:03:10Z", "tgdl": "3.0.0",
  "started_from": "command",
  "interrupted": false,
  "channels": [
    {"chat": {"id": -1001234567890, "title": "My channel"}, "destination": "local",
     "channel_dir": "C:\\tgdl\\tgdl-py\\export\\-1001234567890", "drive_folder": null,
     "status": "updated", "new_messages": 5, "new_files": 2, "downloaded": 2, "failed": 0,
     "given_up": 0, "error": null, "result": "updated"},
    {"chat": {"id": -1009876543210, "title": "Another channel"}, "destination": "drive",
     "channel_dir": "C:\\tgdl\\tgdl-py\\export\\-1009876543210",
     "drive_folder": "tgdl/Another channel",
     "status": "failed", "new_messages": 3, "new_files": 1, "downloaded": 0, "failed": 1,
     "given_up": 0, "error": "1 of 1 file not downloaded",
     "result": "failed: 1 of 1 file not downloaded"}
  ],
  "totals": {"channels": 2, "updated": 1, "up_to_date": 0, "failed": 1, "interrupted": 0,
             "new_files": 3, "downloaded": 2, "failed_files": 1, "given_up": 0}
}
```

- `started_from`: `command` (`tgdl sync`: every channel of the round) or `menu` (*Update
  downloaded channels*: the channels it downloaded). `status`: `updated`, `up_to_date`, `failed`
  or `interrupted`; `failed` counts files, `totals.failed` channels. `given_up` (per channel and
  in `totals`) counts the files sync stopped trying in this round, after they failed in five
  rounds; they are not in `failed`, and the channel is not failed for them (sync says so once).
- The numbers and `result` are those of the round's summary table (`result` is its *Result*
  column, `error` the full text printed above it). So a channel whose `.tgdl/sync.json` cannot be
  read is `failed` with `"result": "failed: cannot read .tgdl/sync.json (see above)"`, and a file
  whose post was deleted before it could be downloaded counts in neither `downloaded` nor
  `failed` (sync says it is gone and stops looking for it; the `channel` event of that run, which
  describes the download itself, lists it as failed).

## Environment variables

For scripts that need no more (a POSIX sh script, say). They are
added to tgdl's own environment, from which `TGDL_API_ID` and `TGDL_API_HASH` (your Telegram
credentials) are removed:

| variable | events | value |
|---|---|---|
| `TGDL_EVENT` | all | `file`, `channel` or `sync` |
| `TGDL_HOOK_VERSION` | all | `1` |
| `TGDL_ROOT` | all | the project folder |
| `TGDL_TRIGGER` | file, channel | `download`, `sync` or `verify` |
| `TGDL_CHAT_ID`, `TGDL_CHAT_TITLE`, `TGDL_CHAT_USERNAME` | file, channel | the channel (no username: not set) |
| `TGDL_DESTINATION`, `TGDL_CHANNEL_DIR` | file, channel | `local` or `drive`; the channel's folder |
| `TGDL_MESSAGE_ID`, `TGDL_POST` | file | as in the document |
| `TGDL_FILE`, `TGDL_FILE_RELATIVE` | file | the absolute path (not set on the drive); the path inside the channel's folder |
| `TGDL_FILE_SIZE`, `TGDL_FILE_TYPE` | file | bytes; the `--types` category |
| `TGDL_DRIVE_FILE_ID`, `TGDL_DRIVE_URL` | file | on Google Drive only |
| `TGDL_DOWNLOADED`, `TGDL_FAILED`, `TGDL_NOT_STARTED` | channel | numbers of files |
| `TGDL_CANCELLED` | channel | `1` or `0` |
| `TGDL_FILES_LIST` | channel | the JSON-lines file of `files` |
| `TGDL_CHANNELS`, `TGDL_DOWNLOADED`, `TGDL_FAILED`, `TGDL_FAILED_CHANNELS`, `TGDL_GIVEN_UP` | sync | channels; files downloaded; files failed; channels failed; files given up on in this round |
| `TGDL_INTERRUPTED` | sync | `1` or `0` |

Every value is put on one line, without control characters or the invisible characters that
reorder text, and a value longer than 8192 characters is left out (the document has it). On Linux
and macOS a value the system's locale cannot encode (a title in Chinese where the locale is
Latin-1) is left out too, and the session log names the variable: the hook still runs, and the
document has the value. Captions are in the document only. A title or a file name can still
hold any other character — `&`, `|`, `^`, `%`, `!`, quotes, `$( )`, `<b>` — so read the values as
data:

- **PowerShell**: `$env:TGDL_CHAT_TITLE` is a value and stays one: pass it as an argument
  (`Write-Output $env:TGDL_CHAT_TITLE`), never through `Invoke-Expression`, `cmd /c` or a command
  line built as a string.
- **Python**: `os.environ.get("TGDL_CHAT_TITLE", "")`; pass lists to `subprocess.run`, never
  `shell=True`.
- **POSIX sh**: always inside double quotes, `"$TGDL_CHAT_TITLE"`: unquoted, a value is split
  into words and its `*` and `?` expand. Never `eval`.
- **Windows batch (`.cmd`, `.bat`) — better not.** cmd.exe pastes `%TGDL_CHAT_TITLE%` into the
  line before it reads it, so a title such as `x & calc` runs `calc`; quotes do not help, since a
  title can hold a quote too. If a batch file it must be, read the values only with delayed
  expansion, which inserts them after the line was read:

  ```bat
  @echo off
  setlocal EnableDelayedExpansion
  rem !VAR! is inserted after cmd.exe parsed the line: & | < > ^ " in it are plain text.
  echo(!TGDL_CHAT_TITLE!>> "%~dp0titles.log"
  ```

  and never `%TGDL_…%`, `call` or `for /f` with a value. Anything more is easier and safer in
  PowerShell or Python.

On Windows a `.cmd` / `.bat` hook is run by cmd.exe, which also reads its command line again
(the "BatBadBut" problem of 2024): that line holds only the program's path and the arguments you
wrote in `config.json`, so it is safe as long as those are — avoid `&`, `|`, `<`, `>`, `^` and `%`
in them, and in the folder names of the path (a `.cmd` in a folder named `R&D` may not even start).

## See also

- [Hooks](hooks.md) — configuration, how hooks are run, examples, and what to do when one does not work.
- `examples/hooks/` in the `tgdl-py` folder — hooks that read these documents safely.
