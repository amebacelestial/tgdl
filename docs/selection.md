[tgdl](../README.md) › [Documentation](README.md)

# Choosing what to download

A channel is always indexed and laid out as a whole; what you choose decides which of its files
are downloaded now. In the menu you choose in [the tree](menu.md#the-tree); on the command line,
with the options below. Before anything is downloaded, tgdl checks that it fits.

## File types

The categories are image, video, audio, pdf, archive (all archive formats and split parts),
document (any document), other (stickers, voice notes, animations), custom extensions, or all.

On the command line `--types` takes categories (`image video audio pdf archive document other
all`) and/or extensions (`epub`, `.srt`), space- or comma-separated. Every word after `--types`
is read as a file type, so name the sources before it: a word that cannot be one (an
`@username`, a link, a chat id, a word with spaces, dots inside, letters other than A-Z or in
mixed case like `Recipes`, longer than 12 characters) is a usage error.

## Downloading part of a channel

`tgdl download` takes options that say which files to download. The whole channel is still
indexed and laid out exactly as without them — folders, numbering, manifest and exports do not
change — and the files left out simply stay pending for a later run.

| option | downloads only |
|---|---|
| `--since DATE` | files of messages sent on or after `DATE` |
| `--until DATE` | files of messages sent up to `DATE` |
| `--messages SPEC [SPEC ...]` | files of these messages: numbers and ranges, `--messages 120-180 250`; `id:N` for a TDLib message id |
| `--name PATTERN` (repeatable) | files whose path inside the channel folder matches `PATTERN` |
| `--max-size SIZE` | files no larger than `SIZE` |
| `--topic NAME` (repeatable) | files of messages in that topic of a forum |
| `--tag HASHTAG` (repeatable) | files of messages that carry that hashtag |
| `--pinned` | files of pinned posts |

- **Every option given must hold** for a file, and `--types` with them. The values of one option
  are alternatives: any of the message ranges, any of the name patterns.
- **Dates** are `YYYY-MM-DD` or a date and time (`2026-01-31T18:30`, `"2026-01-31 18:30"`), in
  this computer's local time unless the value carries an offset (`2026-01-31T18:30+02:00`). A
  date without a time stands for the whole day: `--since 2026-01-01 --until 2026-01-31` is all
  of January, both days included. A date and time is that exact moment, included. The *By date*
  organization names its folders after the month in UTC, so a file sent around midnight at the
  turn of a month can be selected by its local date and still be stored in the other month's
  folder.
- **Message numbers** are the ones a message link shows: `https://t.me/c/1234567890/456` is
  message 456. A range includes both of its ends; several values are separated by spaces or
  commas (`--messages 120-180 250` or `--messages 120-180,250`), and the option can be given
  more than once. Each message of an album has its own number. A number is always a message
  number, however large: in a channel of millions of messages `--messages 1048576` is message
  1048576.
- **TDLib message ids** are what tgdl keeps internally: that number × 1 048 576. They are the
  `msg_id` of `.tgdl/manifest.json` and the number in brackets a file name gets when it clashes
  with another one (`name [478150656].ext`). To name a message by such an id, write it with
  `id:` — `--messages id:478150656` is message 456. One id per `id:`, no ranges; numbers, ranges
  and ids mix freely (`--messages 120-180 id:478150656`).
- **A file posted more than once** is listed once, under the first message that posted it.
  Naming a later message that posted it again selects that file all the same, and tgdl says so:
  `Message 300 repeats the file of message 200, so that file is selected.`
- **Names** are compared with the path the file gets inside the channel folder, folders
  included (`Extras/material/slides.pdf`), ignoring case and accents as the search of the tree
  does: `--name cafe` finds `Café`. A pattern without wildcards matches
  when the path contains it: `--name intro`, `--name "Extras/"`. With `*` (any text) or `?` (one
  character) it is a glob that has to match the whole file name — `--name "*.pdf"` — or, when
  the pattern has a `/`, the path from a folder on to its end: `--name "material/*.pdf"` takes
  `material/x.pdf` and `S1/material/x.pdf`, `--name "Extras/*"` everything in any folder called
  `Extras`. A `/` in front anchors the pattern at the channel folder: `--name "/Extras/"` is only
  the `Extras` folder at the top. Nothing else is special, so the brackets of `[1080p]` need no
  escaping. Quote patterns so that the shell does not expand them.
- **Sizes** are bytes or a number with a unit: `500MB`, `2GB`, `1.5g`, `300k` — binary
  multiples, like the sizes tgdl shows (1 MB = 1 048 576 bytes). A file whose size Telegram does
  not report is never skipped by `--max-size`.
- **Topics** of a forum are named as they are called — `--topic News`, ignoring case and accents
  like `--name` — or by part of the name (`--topic letter` for `Newsletter`), or by their id
  (`--topic 12`). A topic called exactly what you typed wins over the others that contain it
  (`--topic news` is `News`, not `Newsletter`). When a part fits several topics, or none, or the
  chat is no forum, tgdl says so and lists the topics with their ids; with several sources only
  that chat fails, the others go on. Messages outside any topic are in `General`.
- **Hashtags** are written with or without `#` (`--tag recipes`, `--tag "#recipes"`), one per
  `--tag`, case and accents ignored (`--tag cafe` finds `#Café`). A file carries a
  hashtag when the text of its post has it — what tapping the hashtag in Telegram shows: the
  other files of an album that has it in its caption count too, but a file that a menu or a
  header post only lists under the hashtag does not (to take a folder the indexer made from a
  hashtag, use `--name`). When no post of the channel has the hashtag at all, tgdl says so.
- **Pinned posts** are the ones pinned now or when tgdl first fetched them; an album counts
  when any of its messages is pinned.

With `--yes`, tgdl says what was selected and downloads the pending files that match:

```
Selection: since 2026-01-01 · name "*.pdf" · up to 2.0 GB — 12 of 340 pending files match
```

When nothing matches it says so — `no file matches it (0 of 340 pending)`, or that the files it
matches are already downloaded — and the exit code is 0.

Without `--yes` the channel page opens with the matching files already chosen. **Download the N
chosen files** downloads them; *Choose files in the tree* opens the tree with them ticked, where
the choice can be changed or cleared (`n` drops everything, Esc returns to the page). Leaving
the tree without changing a tick, or after undoing every change, keeps the choice exactly as
it was. A split archive of which only some parts match (`--max-size` cuts through it) shows a
`[-]` box; `Space` takes the whole archive.
*Download all pending* still downloads the whole channel. Names are matched on the folders in
use: as long as you have not changed the choice yourself, picking another organization or other
file types on the page, or arranging the folders in the tree, selects again.

Examples:

```powershell
uv run tgdl download "My channel" --since 2026-01-01 --until 2026-01-31 --yes
uv run tgdl download "My channel" --messages 120-180 250 --name "*.pdf" --max-size 500MB --yes
uv run tgdl download "My forum" --topic News --tag recipes --yes
uv run tgdl download "My channel" --pinned --yes
```

## Free-space check

Before a download starts, tgdl compares the size of the files with the free space where their
bytes are written:

- **Local download** — the volume of the channel folder. With the patched TDLib the files are
  written in place, and an unfinished `.part` file counts for what it already holds. With
  TDLib's own downloader (the stock library, or `"parallel_parts": 0`) a file is first written
  to `data/tdlib/files` and moved when complete: when that folder is on another volume, that
  volume needs room for the files in flight (the `concurrency` largest ones).
- **Drive mode** — the free space of the Google Drive account. The drive is only asked when the
  files go there. With the stock TDLib library only the files uploaded from this computer count:
  the others cannot be sent in that run.

The confirmation page shows a *Free space* line. When the files do not fit, tgdl says where and
by how much, and the confirmation defaults to *no*:

```
Not enough free space in <channel folder>: 52.3 GB needed, 19.4 GB free, 32.9 GB missing.
```

With `--yes`, and in automatic batch runs, a download that does not fit is not started: the same
explanation is printed as an error and the exit code is 1 (a batch goes on with the next
channel). `--no-space-check` skips the check for one run of `tgdl download`; `"space_check":
false` in `config.json` skips it in every run, the menu's downloads and batches included.

Files whose size is unknown count as 0, and tgdl says how many there are. Free space that cannot
be read — a disk that does not answer, a volume that reports a size of 0 (some network shares
and virtual drives), an account without a storage limit, a quota request that fails — never
blocks a download: the line says `could not be checked` or `no limit reported`.

### Known limits

- For a local download tgdl must know which downloader will run, so opening the confirmation
  page can start the Telegram connection, also in a session that so far used the cached history
  only (not with `"parallel_parts": 0`, nor with the check turned off).
- With TDLib's own downloader (the stock library), the bytes of an interrupted download that
  TDLib already holds are not credited: a large download that is resumed can be refused although
  it fits. `--no-space-check` (or `"space_check": false`) gets it through.
- For Google Drive the figure is the account's own quota. Files that are already on the drive
  but not yet recorded by tgdl are counted again, and a folder inside a shared drive is still
  compared with your own quota, not the shared drive's.

## See also

- [Naming the source](sources.md) — which chats, posts and lists of sources `tgdl download` takes.
- [Keeping channels up to date](sync.md) — which of these choices `tgdl sync` keeps.
- [The menu and the tree](menu.md) — choosing in the tree.
