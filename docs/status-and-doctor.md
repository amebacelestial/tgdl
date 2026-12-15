[tgdl](../README.md) › [Documentation](README.md)

# `tgdl status` and `tgdl doctor`

Two commands look without changing anything: `tgdl status` shows what is downloaded, and
`tgdl doctor` checks the installation. Both can print their result as one JSON document.

## What is downloaded: `tgdl status`

`tgdl status` (or **Library status** in the menu) shows the whole library at a glance, read from
the disk alone: nothing is asked from Telegram or Google Drive and the session lock is not taken,
so it works while another tgdl is downloading. It does not read the Telegram credentials either: a
malformed `api_id` does not stop it.

```powershell
uv run tgdl status                     # one line per channel, totals, disk usage
uv run tgdl status --sort size         # activity (default), name, size or files
uv run tgdl status "My channel"        # one channel in depth (id, title, @username or link)
uv run tgdl status --details           # also check every channel's files on this computer
uv run tgdl status --json > library.json
```

- **The table** has one line per channel with something downloaded: title and `@username`,
  destination (`disk`, or `Drive › <folder>`), files downloaded and their size (a `+` when some
  files have no recorded size), files that failed or are partial, the last activity (when tgdl
  last fetched the channel's history, recorded a download or changed its sync state) and where
  the channel stands for `tgdl sync` (`on`, `paused`, `not followed`, `never synced`, `+N retry`,
  `N given up`). Channels that were only looked at are named in one line below it, then come
  the totals.
- **Disk usage**: per disk, the size of the downloads recorded there, tgdl's own metadata
  (history caches, manifests, catalogs) and the free space; for Google Drive the size recorded
  in the manifests (the account's free space needs the network: `tgdl drive status`).
- **Folders that are not readable channels** are listed one per line with what follows from it:
  a manifest that cannot be read, a folder without tgdl's metadata, metadata written by a newer
  tgdl, a folder that is not tgdl's at all, a link to a folder on a drive that is not connected.
- **One channel** (`tgdl status CHAT`, or a channel picked in the menu, from where its channel
  page opens): its folder, destination, organization and whether you arranged its folders by
  hand, files by type, the dates of their posts, failures, what its cached history holds that is
  not downloaded — in all, of the kinds the channel downloads, and what the next `tgdl sync`
  takes — its sync filter, the exports present and a check of its files on this computer
  (missing, another size, unfinished `.part` files). Posts newer than the cached history are not
  counted; `tgdl sync --dry-run` asks Telegram.
- **`--details`** adds that check of the files on this computer for every channel. It looks at
  every file, so it takes longer on a large library (10 s for 190 000 recorded files in our
  measurement, where the overview takes about a second).
- Files on Google Drive are compared with the drive by `tgdl verify CHAT`, which needs the network.

### tgdl status --json

`--json` prints one document and nothing else (warnings and errors go to stderr: a command that
fails leaves stdout empty), ASCII only, sizes in bytes and times in ISO 8601 UTC
(`2026-12-14T21:03:10Z`; null when unknown). Half a surrogate pair (a folder's name can hold one;
strict JSON parsers refuse its `\udXXX` escape) is written as U+FFFD, as in the hooks' documents:

```
{"schema": "tgdl-status/1", "export_dir": "...", "export_dir_exists": true,
 "channels": [{"chat_id": -1001234567890, "title": "...", "usernames": ["..."], "folder": "...",
               "destination": "disk" | "drive", "drive_folder": "..." | null, "drive_folder_created": true,
               "strategy": "..." | null,
               "files": {"downloaded", "bytes", "unknown_sizes", "on_disk", "on_disk_bytes",
                         "on_drive", "on_drive_bytes", "partial", "to_retry", "given_up", "failed"},
               "sync": {"state": "active" | "paused" | "not_followed" | "never_synced"
                                 | "nothing_downloaded" | "no_history" | "unreadable",
                        "mark": 478150656 | null, "mark_date": "..." | null, "filter": {...} | null,
                        "followed": true, "stopped_download_left": 0},
               "last_activity", "history_saved_at", "manifest_updated_at", "sync_updated_at",
               "metadata_bytes",
               "disk": {...}}],                       # with --details only
 "problems": [{"folder": "...", "kind": "broken_manifest" | "broken_history" | "broken_sync_state"
               | "no_metadata" | "newer_version" | "not_a_channel" | "unreadable", "message": "..."}],
 "hidden_folders": 0,
 "volumes": [{"folder", "channels", "files", "bytes", "metadata_bytes", "free_bytes", "problem"}],
 "drive": {"channels", "files", "bytes"},
 "totals": {"channels", "files", "bytes", "failed"}}
```

`disk` is `{"checked", "ok", "missing", "other_size", "examples", "part_files", "part_bytes",
"files_on_disk", "bytes_on_disk", "problem"}`. `tgdl status CHAT --json` prints `{"schema":
"tgdl-status-channel/1", "channel": {...}}`: the same fields plus `arranged_changes`,
`arranged_other_strategies`, `exports`, `history` (`messages`, `files`, `downloaded`,
`not_downloaded`, `not_downloaded_bytes`, `wanted`, `wanted_bytes`, `for_sync`, `for_sync_bytes`,
`filter`, `names_ignored`, `first_date`, `last_date`, `by_type`, `not_in_history`, `given_up`, or
null with `history_problem`) and `disk`. `for_sync` counts what a round of `tgdl sync` takes from
the cached history, by the rule sync itself applies (newer than the mark or owed, not given up
on, of the channel's filter; its name patterns are not applied, see `names_ignored`): for a
paused channel, or one that is not followed (`followed: false`, which `state` shows as
`not_followed` unless the channel is also paused), only a round that names it takes them.
`given_up` (in `files` and `history`) counts the files sync gave up on; `failed` counts them too.
`stopped_download_left` is how many files the last download left when it was stopped and are
still not downloaded (sync does not take them). Exit codes: 0, 1 when the
configuration cannot be read or `CHAT` names a folder that is not a readable channel, 2 for an
unknown or ambiguous `CHAT`.

## Checking the installation: `tgdl doctor`

`uv run tgdl doctor` (or *Settings info › Check this installation* in the menu) checks the
installation offline — nothing is sent, nothing is changed (whether a folder can be
written is tried with an empty file, removed at once), no secret is ever shown (credentials are
"set", "missing" or "still the example value") — and prints one line per check: `ok`,
`warning` (tgdl works, with a limit you should know about) or `problem` (fix it first), each
with the next step. The exit code is 1 when a line is a problem, so a script can use it.
`--online` also connects: it takes the session like any command that uses Telegram (another tgdl
running is reported as *busy*), never asks to log in and never opens the browser. Nothing in the
report names you, so it can be pasted when you ask for help: `--online` says "logged in" without
the account's name, username, phone number or e-mail address (`tgdl login` and `tgdl drive status`
show the account). Paths are shown as they are, so a folder in your home folder shows your Windows
user name: the advice needs them.

| line | what it looks at |
|---|---|
| Python | version and interpreter, and tgdl's version |
| Project folder | where `config.json`, `data/` and `export/` are looked for (`--root`, `TGDL_ROOT`, or tgdl's own folder) |
| config.json | present, readable JSON, valid values; keys tgdl does not know (a typo is silently ignored otherwise) |
| Credentials | where `api_id` / `api_hash` come from (environment, `config.json`, the legacy file); missing, half set, invalid or still the example values |
| Data folder / Export folder | where they are, whether they exist and can be written (an empty file is created in the folder and removed at once; for a folder that does not exist yet, an empty folder in the nearest one that does, where tgdl would create it) |
| Path length | Windows: how much of the 240 characters tgdl allows a path is left for a channel's folders and file names, and whether Windows long paths are on |
| Free space | the volumes of the data and export folders |
| TDLib library | which library (`tdjson_path`, `TGDL_TDJSON` or the `tdjson` package), whether it loads, its version, and whether it has the streaming patch — asked from the library itself, without a connection. In the menu, once a library is loaded no other one is: after you change `tdjson_path`, the line says the new one is used when tgdl is started again, and describes the loaded one |
| Telegram session | whether a session is saved (`--online`: whether it is still logged in) |
| Google Drive | not set up, set up but not logged in, or logged in (`--online`: whether the login still works, and the free space) |
| Session lock | free, or held by which tgdl since when (one that crashed holds nothing) |
| Library | the downloaded channels, and how many folders of the export folder are not readable (`tgdl status` lists them) |
| Hooks | whether the program of each hook of `config.json` can be found (see [Hooks](hooks.md#configuration)) |
| Configuration | settings that contradict each other: destination `drive` without a Drive login or without the streaming library, Drive channels without a login, `parallel_parts` that has no effect, `TGDL_TDJSON` overridden by `tdjson_path` |
| Terminal | encoding, width, colours, whether it is a terminal; characters it cannot show are printed as `?` |

### tgdl doctor --json

`--json` prints the same as one document (`{"schema": "tgdl-doctor/1", "tgdl_version", "online",
"ok", "counts", "checks": [{"id", "title", "level", "summary", "advice", "online", "data"}]}`;
ASCII, with U+FFFD for half a surrogate pair, as `tgdl status --json`).

## See also

- [Troubleshooting](troubleshooting.md) — what to do about what `tgdl doctor` and the other commands report.
- [Keeping channels up to date](sync.md) — what the sync states mean.
- [Configuration](configuration.md) — the settings `tgdl doctor` checks.
