[tgdl](../README.md) › [Documentation](README.md)

# Configuration

tgdl reads its settings from `config.json` in the project folder — `tgdl-py/`, or the folder
`--root` or `TGDL_ROOT` names — and from a few environment variables. Only the credentials are
required; every other key has a default.

## Credentials

Credentials are looked up in this order:

1. environment variables `TGDL_API_ID` and `TGDL_API_HASH`;
2. `tgdl-py/config.json` (`api_id`, `api_hash`);
3. a `config.json` one folder above `tgdl-py/` in the format of the original Node version of
   this tool (`apiId`, `apiHash`) — picked up automatically.

The commands that need no Telegram do not read them, so a malformed one stops only what connects:
`status`, `doctor`, `search`, `strategies`, `drive`, `import-session`, `sync --list` / `--pause` /
`--resume`, and `export` and `verify` while they use the history cache.

If none is found, the interactive menu offers to enter them and saves `config.json` for you.

## Settings

Copy `config.example.json` to start by hand:

```json
{
  "api_id": 1234567,
  "api_hash": "0123456789abcdef0123456789abcdef",
  "export_dir": "export",
  "concurrency": 4,
  "retries": 3
}
```

| key | default | meaning |
|---|---|---|
| `export_dir` | `export` | where channel folders are created (a relative path is relative to the project folder) |
| `concurrency` | `4` | files downloaded at the same time |
| `parallel_parts` | `16` | 1 MiB part requests in flight, split among the files being downloaded (patched TDLib only; it serves 16 at a time). `0` = TDLib's own downloader, which feeds large files one after the other |
| `retries` | `3` | retries per file before it counts as failed |
| `tdjson_path` | — | optional override: path to a self-built TDLib JSON library (also env `TGDL_TDJSON`) |
| `destination` | `local` | `local` = the export folder, `drive` = straight to Google Drive (see [Google Drive](drive.md)) |
| `drive_folder` | `tgdl` | default folder on the drive: a channel gets a folder inside it unless you choose another one for that channel (`A/B` allowed; also editable in the menu, *Google Drive*) |
| `drive_credentials` | `data/drive/client_secret.json` | the OAuth client file of your Google Cloud project |
| `space_check` | `true` | compare a download with the free space where it is written before it starts (see [Free-space check](selection.md#free-space-check)). `false` turns the check off in every run, the menu's batch included; `tgdl download --no-space-check` turns it off for one run |
| `refresh_exports` | `true` | the exports you made of a channel (`INDEX.md`, `index.json`, `index.csv`, `CHANNEL.html`) are made again whenever tgdl downloads or moves files of that channel (see [Exports kept up to date](exports.md#exports-kept-up-to-date)). `false` leaves them as you made them |
| `log_keep` | `100` | session logs kept in `data/logs` (`session_<date>-<time>_<process>.log`, one per run): when a run starts, the oldest beyond this number are deleted. `0` keeps every one. Other files there (a scheduled task's `sync.log`) are never touched |
| `hooks` | — | programs of your own run when a file arrives, a channel's download ends or a sync round ends (see [Hooks](hooks.md)); `--no-hooks` turns them off for one run |

How downloads run: one TDLib client per session, several concurrent downloads, retries with
back-off and FLOOD_WAIT handling; batch mode reuses the same client for every channel. With the
patched TDLib downloads are really parallel: files are read in 1 MiB parts and the part requests
are split among the files being downloaded, so every one of them advances. (TDLib's own
downloader, used with the stock library, feeds large files one after the other.)

## Another project folder

`TGDL_ROOT` (or `--root`) points tgdl to another project folder (config, `data/`, `export/`).
Hooks are then read from and run in that folder too: see [Hooks](hooks.md#configuration).

## Environment variables

| variable | meaning |
|---|---|
| `TGDL_API_ID`, `TGDL_API_HASH` | the Telegram credentials; they come before `config.json` (see [Credentials](#credentials)) |
| `TGDL_ROOT` | the project folder, as `--root` |
| `TGDL_TDJSON` | a self-built TDLib JSON library, as `tdjson_path` (`tdjson_path` comes first when both are set) |

## Reusing an existing TDLib session

Copy a TDLib database you already have (for example the `_td_db` folder of the original Node
version of this tool) once so you do not have to log in again:

```powershell
uv run tgdl import-session path/to/_td_db
uv run tgdl login               # checks the session and shows the account name
```

`worker_*` folders are skipped; use `--overwrite` to replace an existing session.

## Upgrading TDLib

TDLib comes from the [`tdjson`](https://pypi.org/project/tdjson/) package. To upgrade it later:
`uv lock --upgrade-package tdjson` followed by `uv sync`.

## See also

- [Google Drive](drive.md) — the drive settings and where the drive login is kept.
- [`tgdl doctor`](status-and-doctor.md#checking-the-installation-tgdl-doctor) — checks `config.json` and the credentials.
- [Troubleshooting](troubleshooting.md#setup-and-login) — when the credentials or the library are not found.
