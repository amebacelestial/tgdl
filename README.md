# tgdl

tgdl downloads the content of the Telegram channels and groups you choose — to your disk or
straight to Google Drive — into folders deduced from how each channel is organized: its sections
are found in tables of contents, hashtags, captions, headings, file names, replies, forum topics
and more.

## What it does

- **Downloads a channel, or part of it**: by file type, date, message number, name, size, forum
  topic, hashtag or pinned posts; one post from its link; several chats in one command.
- **Organizes the files**: several strategies are ranked, you preview the folder tree, choose
  exactly what to download, and arrange the folders your way.
- **Keeps channels up to date**: `tgdl sync` downloads what was posted since the last download,
  without a question — ready for Task Scheduler or cron.
- **Sends the files straight to Google Drive** if you want, without storing them on this computer.
- **Resumes safely**: files are written as `name.part` and renamed when complete, so a file with
  its final name is always whole. Re-runs fetch only new messages, skip finished files and
  continue an interrupted file from its `.part`.
- **Checks the free space first**: a download that does not fit is announced before it starts.
- **Indexes what it downloads**: a searchable catalog, `INDEX.md` / `index.json` / `index.csv`,
  and a copy of the posts as web pages that open without Telegram or the internet.
- **Runs your own programs** (hooks) when a file arrives, a download ends or a sync round ends.

## What it never does

- It never joins or leaves a chat. A public chat is read without joining it; an invite link to
  a chat you are not in stops with the chat's name.
- It never sends anything from your account.
- It never deletes a file it downloaded: files are moved only when you reorganize them into
  another layout, and only incomplete files are ever deleted (the partial files
  `tgdl verify --fix` downloads again, the unfinished `.part` files you choose not to keep).
- On Google Drive it asks only for the `drive.file` permission: it can see and change nothing but
  the files and folders it creates.

## Requirements

- Windows 10+ (primary platform), Linux or macOS.
- Python 3.12+ and [uv](https://docs.astral.sh/uv/).
- A Telegram account and an API id/hash from <https://my.telegram.org/apps>.

TDLib itself comes from the [`tdjson`](https://pypi.org/project/tdjson/) package (prebuilt
TDLib 1.8.72), installed by `uv sync` — there is no DLL to copy.

## Install

Clone or download this repository. The program is in its `tgdl-py` folder:

```powershell
cd tgdl-py
uv sync                         # creates .venv and installs tgdl, rich, questionary and tdjson
uv run tgdl --version
```

Every command below runs from `tgdl-py`.

## Credentials

Put your API id and hash in `tgdl-py/config.json` (copy `config.example.json` and change
`api_id` and `api_hash`), or set `TGDL_API_ID` and `TGDL_API_HASH`. Or skip this step: when no
credentials are found, the menu asks for them and saves `config.json` for you. Every other
setting is optional: [Configuration](docs/configuration.md).

## Log in

```powershell
uv run tgdl login
```

asks for your phone number (with the country code), the code Telegram sends, and your 2FA
password if you have one (or an e-mail code, when Telegram asks for it). The session is saved in
`data/tdlib/db`: you log in once.

## Your first download

```powershell
uv run tgdl
```

opens the menu. Choose **Download channel**, pick the channel (type to filter the list, or paste
its link or `@username`) and the file types; tgdl fetches the history and shows the channel page:
the organization it chose, how much is pending, the top-level folders. Choose **Download all
pending**, or **Choose files in the tree** to take only part of it. Esc goes back one step;
Ctrl+C returns to the main menu. More: [The menu and the tree](docs/menu.md).

The same from the command line:

```powershell
uv run tgdl chats --filter recipes                        # find the chat: id, @username, title
uv run tgdl download "My channel" --types video pdf --yes
```

`--yes` asks nothing: it downloads everything pending with the strategy used before, or else the
best-ranked one. A chat is named by its id, part of its title, its `@username` or a link
([Naming the source](docs/sources.md)).

## Where the files go

Each channel gets a folder named after its chat id in `tgdl-py/export/`, holding the folders tgdl
deduced and, in `.tgdl/`, tgdl's own records (history cache, manifest, search catalog). The
Telegram session and the logs are in `tgdl-py/data/`. `export_dir` in `config.json` puts the
channel folders elsewhere; `--root PATH` (or `TGDL_ROOT`) uses another project folder for
`config.json`, `data/` and `export/` together. Everything in them:
[What the export folder holds](docs/exports.md#what-the-export-folder-holds).

## Keeping a channel up to date

`uv run tgdl sync` downloads what is new in every channel you downloaded from, the same way as
before; [schedule it](docs/sync.md#scheduling-it) to have it done by itself.

## When something fails

- `uv run tgdl doctor` checks the installation, offline, and says what to fix.
- `uv run tgdl COMMAND --help` lists the options of a command.
- [Troubleshooting](docs/troubleshooting.md) lists the known symptoms; each run's log is in
  `data/logs`.

## Documentation

Everything else — the advanced uses and the reference — is in the documentation, the project's
wiki: **[docs/](docs/README.md)**. The pages people look for most:

- [Google Drive](docs/drive.md) — send the files straight to Google Drive.
- [Scheduled sync](docs/sync.md#scheduling-it) — keep channels up to date with Task Scheduler or
  cron.
- [Choosing what to download](docs/selection.md) — by type, date, message, name, size, topic,
  hashtag or pinned posts.
- [Hooks](docs/hooks.md) — run a program of your own when files arrive.
- [Command-line reference](docs/commands.md) — every command and option.

## Repository

- [`tgdl-py/`](tgdl-py/) — the program (Python, TDLib). Its design is in
  [ARCHITECTURE.md](tgdl-py/ARCHITECTURE.md); working on it: [Development](docs/development.md).
- [`tdlib-stream/`](tdlib-stream/) — a patch and build script for a TDLib that hands file parts
  to the caller without writing them to disk. tgdl uses it to send files straight to Google
  Drive and to download several files really in parallel; without it tgdl runs on the stock
  TDLib from the `tdjson` package.

## License

Copyright (C) 2026 amebacelestial. tgdl is free software under the GNU General Public License,
version 3: see [LICENSE](LICENSE). TDLib, which tgdl uses, is under the Boost Software License
1.0.
