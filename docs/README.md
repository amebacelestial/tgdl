[tgdl](../README.md) › Documentation

# tgdl documentation

The [README](../README.md) takes you from nothing to a first download. These pages say the rest,
one subject per page; each can be read on its own. Commands run from the `tgdl-py` folder of the
repository, as `uv run tgdl …`.

## Using tgdl

- [The menu and the tree](menu.md) — when you use the interactive menu: the main menu, the
  channel page, and the tree where you choose files and arrange folders.
- [Naming the source](sources.md) — when a chat is not in your list, or you have a link: ids,
  titles, `@username`, links to chats and posts, several sources at once or from a file.
- [Choosing what to download](selection.md) — when you want only part of a channel: file types,
  dates, messages, names, sizes, forum topics, hashtags, pinned posts; and the free-space check.
- [Keeping channels up to date](sync.md) — when you want new posts downloaded by themselves:
  `tgdl sync`, what it takes, scheduling it, and why one tgdl runs at a time.
- [Indexes, search and the offline copy](exports.md) — when you want to search what you have, read
  a channel without Telegram, or know what each file of the export folder is.

## Advanced

- [Google Drive](drive.md) — when the files should go straight to Google Drive: setup, folders,
  moves, limits.
- [Hooks](hooks.md) — when a program of your own should run as files arrive, a download ends or a
  sync round ends.
- [Organization strategies](strategies.md) — when you want to know where the folders come from,
  or to pick another organization.

## Reference

- [Command-line reference](commands.md) — every command and its options, exit codes, examples.
- [Configuration](configuration.md) — credentials, every key of `config.json`, environment
  variables, another project folder, reusing a TDLib session.
- [Hooks reference](hooks-reference.md) — the JSON documents and the environment variables a hook
  receives.
- [`tgdl status` and `tgdl doctor`](status-and-doctor.md) — what they show, and their `--json`
  documents.

## When something goes wrong

- [Troubleshooting](troubleshooting.md) — `tgdl doctor` first, then the known symptoms and what to
  do about them.

## Development

- [Development](development.md) — the checks, how to document a change, continuous integration,
  and where the design is described.
