[tgdl](../README.md) › [Documentation](README.md)

# The menu and the tree

Without a command, tgdl opens the interactive menu. Start it from the `tgdl-py` folder:

```powershell
uv run tgdl                     # same as: uv run tgdl menu   (or: uv run python -m tgdl)
```

## The main menu

**Download channel** · **Update downloaded channels** (what is new since the last download, see
[Keeping channels up to date](sync.md)) · **Library status** (what is downloaded, per channel;
see [`tgdl status`](status-and-doctor.md#what-is-downloaded-tgdl-status)) · **Batch** (several
channels) · **Inspect channel** (strategies, tree and exports, no download) · **Search catalog** ·
**Google Drive** · **Settings info** (with *Check this installation*: `tgdl doctor`) · **Exit**.

Chat pickers filter as you type, which helps with hundreds of chats. Their first entry, **Paste a
link or @username**, takes any of the forms of [Naming the source](sources.md): the chat it names
continues as if it had been picked in the list, and a link to a post opens the channel with that
post chosen. What cannot be used is explained on the same page and asked again; Esc (or Enter on
an empty line) returns to the list.

## Getting around

- **Every step is a page.** The previous page is erased, a header says where you are
  (`tgdl › Download › My channel`), and what the previous step has to report — a finished
  download, a warning, an error — is shown at the top of the page you land on.
- **Esc goes back one step**, everywhere, and keeps what you already answered. Menus also have
  a *Back* entry. Esc at the first question of a flow leaves the flow.
- **Ctrl+C** leaves the whole flow and returns to the main menu (at the main menu it exits).
  During a download the first press cancels gracefully (in-flight downloads are cancelled;
  finished files stay valid and are recorded) and a second press stops immediately.

## Downloading a channel

1. **File types** — which files count: the categories, custom extensions, or all (see
   [File types](selection.md#file-types)).
2. **History** — the first run fetches the whole history; later runs fetch only new messages
   (choose *Full refresh* to pick up edited captions and deleted messages, or *cached only* to
   work offline). The hashtag index is built on the way, from the hashtag marks Telegram
   attaches to every message; Telegram's search is only asked about tags the messages cannot
   explain.
3. **The channel page.** tgdl organizes the channel with the best-ranked strategy (or the one
   its files were downloaded with) and shows a summary: history, organization, file types,
   destination, how much is downloaded and pending, and the top-level folders. Everything else
   starts here and comes back here:

   | Entry | What it does |
   |---|---|
   | **Download the N chosen files** | shown while files are chosen — in the tree, or by the selection options of `tgdl download`; confirms and downloads them |
   | **Download all pending** | confirms (files, size, destination, free space) and downloads |
   | **Choose files in the tree** | opens the tree to download only part of the channel |
   | **Arrange folders** | opens the tree to create groups, rename and move |
   | **Show the whole tree** / **table of contents** | read-only views |
   | **Organization** | the ranked [strategies](strategies.md) (score, sections, coverage, notes); pick another one or see every statistic of the current one |
   | **File types** | change which files count, without loading the channel again |
   | **Drive folder** | ([drive mode](drive.md)) the channel's folder on Google Drive; any path, until the first file is sent |
   | **Verify downloaded files** | partial files can be deleted and downloaded again |
   | **Export the index** | `INDEX.md`, `index.json`, `index.csv`, or the posts as web pages to read offline (`CHANNEL.html`, see [Reading a channel offline](exports.md#reading-a-channel-offline)); tgdl keeps them up to date from then on (see [Exports kept up to date](exports.md#exports-kept-up-to-date)) |
   | **Move downloaded files to this layout** | after switching strategy. For a drive channel the entry is **Move the files on the drive to this layout**: the files are moved and renamed on Google Drive, nothing is sent again |

   The confirmation page lists the files, their size, the destination and the free space there.
   When the files do not fit it says how much is needed, free and missing, and the answer
   defaults to *no* (see [Free-space check](selection.md#free-space-check)).

   Progress shows an overall row (files, bytes, speed, ETA) and one row per active download;
   failed files can be retried right away. The manifest and the SQLite catalog are updated
   automatically, and so are the exports you made of the channel (see
   [Exports kept up to date](exports.md#exports-kept-up-to-date)).

If the folder was downloaded earlier with another strategy, tgdl shows the planned moves and
offers to reorganize the existing files before downloading anything (for a drive channel: the
files on the drive).

## The tree

One full-screen tree serves both for choosing what to download and for arranging the folders —
new groups, renames, moves. Split archives are one "📦 name (N parts)" line; files already
downloaded are shown with ✔ and cannot be chosen. Trees with many lines start with their folders
closed. The line you are on starts with `»` and is drawn as a bar in reverse colors; the status
line below the tree says which line it is and in which folder (`line 17 of 33 · in Part 2 ›
material`).

### Choosing

The header shows how many files and how much is chosen.

| Key | Action |
|---|---|
| `↑` `↓` `PgUp` `PgDn` `Home` `End` | move |
| `→` / `←` | open / close a folder (`←` on a file goes to its folder) |
| `Space` | choose or drop the file; on a folder, **everything below it**. The box shows `[x]` all, `[-]` some, `[ ]` none |
| `a` / `n` / `i` | choose all / none / invert — with a search active, only what is shown |
| `/` | search by name, accents ignored (Esc clears it) |
| `e` / `c` | open / close every folder |
| `u` / `y` | undo / redo, for every change |
| `Tab` | switch to arranging |
| `Enter` | download what is chosen (you confirm on the next page; answering no brings you back to the tree as you left it) |
| `Esc` | back to the channel page; the choice is kept while the channel is open, and the page offers to download it |
| `?` | the keys |

### Arranging

`Tab`, or *Arrange folders* on the channel page:

| Key | Action |
|---|---|
| `Space` | mark a file or a folder |
| `g` | new group (folder) where the cursor is; the marked lines go into it |
| `m` | move the marked lines into the folder under the cursor (the first line is the top level) |
| `r` | rename the file or folder under the cursor (a file keeps its extension) |
| `R` | back to the folders the strategy made |
| `u` / `y` | undo / redo |

Your arrangement is stored per channel and per strategy (`.tgdl/arrangement.json`) and applied
on top of the strategy's folders from then on: new files of a renamed or moved folder follow
it, and `tgdl download --yes`, exports and verification see the same folders. When files are
already downloaded, tgdl shows the planned moves and offers to move them (on Google Drive, for a
drive channel). A channel you never arranged is not affected in any way.

## See also

- [Choosing what to download](selection.md) — the same choices from the command line, and the free-space check.
- [Organization strategies](strategies.md) — where the folders come from.
- [Command-line reference](commands.md) — every command and option.
