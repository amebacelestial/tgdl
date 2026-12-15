[tgdl](../README.md) › [Documentation](README.md)

# Command-line reference

Run every command from the `tgdl-py` folder as `uv run tgdl COMMAND …`;
`uv run tgdl COMMAND --help` prints its options. Without a command tgdl opens the
[interactive menu](menu.md).

## Conventions

- Global options, given before the command: `-v/--verbose` (debug logging on the console),
  `--root PATH` (another [project folder](configuration.md#another-project-folder)), `--version`.
- `CHAT` is a numeric chat id, part of the title (case-insensitive), an `@username` or a `t.me` /
  `tg://` link: see [Naming the source](sources.md).
- `--types` takes categories and/or extensions: see [File types](selection.md#file-types).

## Commands

| command | what it does |
|---|---|
| `tgdl` / `tgdl menu [--no-tag-search \| --verify-all-tags] [--drive \| --local] [--no-hooks]` | interactive menu |
| `tgdl login` | log in (phone, code, 2FA password, e-mail code as needed) or check the session |
| `tgdl drive login\|status\|logout` | authorize Google Drive in the browser, show the account and free space, or forget the login |
| `tgdl chats [--filter TEXT]` | list chats with id, kind, `@username` and title; `--filter` looks in titles and usernames |
| `tgdl dump CHAT -o FILE [--full]` | save the history (+ channel info and hashtag index) as a JSON dump |
| `tgdl analyze SOURCE [--strategy ID] [--tree] [--types ...] [--max-files N] [--no-tag-search \| --verify-all-tags]` | strategy table, details, tree and derived TOC; `SOURCE` = dump file (fully offline) or `CHAT` |
| `tgdl download SOURCE [SOURCE ...] [--from-file FILE] [--strategy ID] [--types ...] [-y/--yes] [--full-refresh] [--no-tag-search \| --verify-all-tags] [--drive \| --local] [--drive-folder PATH] [--since DATE] [--until DATE] [--messages SPEC ...] [--name PATTERN]... [--max-size SIZE] [--topic NAME]... [--tag HASHTAG]... [--pinned] [--no-space-check] [--no-hooks]` | download a channel, several channels, or single posts (see [Naming the source](sources.md)); `--yes` runs without questions (previously used strategy, else the best; everything pending); `--drive` streams the files to Google Drive instead of the export folder; `--drive-folder` chooses the channel's folder there (implies `--drive`); `--since` … `--pinned` download only part of the channel (see [Choosing what to download](selection.md)); `--no-space-check` skips the [free-space check](selection.md#free-space-check) |
| `tgdl sync [CHAT ...] [--dry-run] [--every DURATION] [--types ...] [--no-tag-search \| --verify-all-tags] [--since DATE] [--until DATE] [--messages SPEC ...] [--name PATTERN]... [--max-size SIZE] [--topic NAME]... [--tag HASHTAG]... [--pinned] [--no-space-check] [--no-hooks]` | download what is new in the channels already downloaded (see [Keeping channels up to date](sync.md)); without `CHAT`, every channel that is followed and not paused |
| `tgdl sync --list` / `--pause CHAT` / `--resume CHAT` | the channels sync keeps up to date (title, destination, synced up to, paused or not followed, filter); leave one out of `tgdl sync`, or put it back (or follow it) |
| `tgdl export CHAT [--format md,json,csv,sqlite,html\|all] [--strategy ID] [--types ...] [--refresh]` | write `INDEX.md`, `index.json`, `index.csv`, `.tgdl/catalog.sqlite`, or the offline copy of the posts (`CHANNEL.html`, see [Reading a channel offline](exports.md#reading-a-channel-offline)) (offline when the history cache exists); tgdl keeps them up to date from then on, with the same `--strategy` and `--types` (see [Exports kept up to date](exports.md#exports-kept-up-to-date)) |
| `tgdl search QUERY [--chat ID] [--limit N]` | search every downloaded channel's catalog (offline; accents and case ignored) |
| `tgdl verify CHAT [--strategy ID] [--types ...] [--fix] [--no-hooks]` | compare files on disk with the expected sizes (drive channels: the manifest with the drive, size and MD5); `--fix` deletes partial files and downloads them again; a partial file it cannot remove (a player has it open, the drive refuses to trash it) is named with the reason and not downloaded, and the exit code is 1 |
| `tgdl import-session PATH [--overwrite]` | copy an existing TDLib database into `data/tdlib/db` |
| `tgdl strategies` | list the strategies (id, prior, label, description) |
| `tgdl status [CHAT] [--details] [--sort activity\|name\|size\|files] [--json]` | what is downloaded, read from the disk alone (see [`tgdl status`](status-and-doctor.md#what-is-downloaded-tgdl-status)); `CHAT` shows one channel in depth |
| `tgdl doctor [--online] [--json]` | check this installation and say what to fix (see [`tgdl doctor`](status-and-doctor.md#checking-the-installation-tgdl-doctor)); exit code 1 when a line is a problem |

## Hashtag search

By default only tags from the table of contents without files are checked
with Telegram's search (a few seconds at most). `--verify-all-tags` checks every hashtag: a full
cross-check that takes minutes on channels with hundreds of tags (one rate-limited search per tag)
and, in our measurements, returns exactly what the messages already say. `--no-tag-search` never
searches.

## Exit codes

0 success (also: a selection that matches nothing), 1 error (also: failed downloads,
a download refused for lack of free space, problems found by `verify`, no `search` results, a
source of several that could not be used), 2 usage error, ambiguous chat or a link that names
nothing to download from, 3 another tgdl is already running (nothing was done; see [Only one
tgdl at a time](sync.md#only-one-tgdl-at-a-time)), 130 interrupted.

## Examples

```powershell
uv run tgdl chats --filter recipes
uv run tgdl download "My channel" --types video pdf --yes
uv run tgdl dump -1001234567890 -o channel.json
uv run tgdl analyze channel.json --tree --strategy toc_hierarchical
uv run tgdl export "My channel" --format html        # then open CHANNEL.html in the channel folder
```

More examples: [selection options](selection.md#downloading-part-of-a-channel),
[sources](sources.md), [sync](sync.md), [Google Drive](drive.md#using-it),
[exports and search](exports.md), [status](status-and-doctor.md#what-is-downloaded-tgdl-status).

## See also

- [Configuration](configuration.md) — `config.json` and the environment variables.
- [Troubleshooting](troubleshooting.md) — when a command fails.
