[tgdl](../README.md) › [Documentation](README.md)

# Indexes, search and the offline copy

Every download updates a SQLite catalog of the channel (full-text search over text, captions,
file names and folders). On request tgdl also writes indexes of a channel — `INDEX.md`,
`index.json`, `index.csv` — and a copy of its posts as web pages to read offline: in the menu,
*Export the index* on the channel page; on the command line, `tgdl export`. From then on tgdl
keeps them up to date after its downloads (see [Exports kept up to date](#exports-kept-up-to-date)).

```powershell
uv run tgdl export "My channel" --format all         # INDEX.md, index.json, index.csv, catalog, CHANNEL.html
uv run tgdl search "lemon tart"                      # every downloaded channel's catalog
```

`tgdl search` looks in every downloaded channel's catalog (offline; accents and case ignored);
`--chat` limits it to one channel. The options of both commands are in the
[command-line reference](commands.md#commands).

## Reading a channel offline

`tgdl export CHAT --format html` (or *Export the index* on the channel page, choice `CHANNEL.html`)
writes a copy of the channel that a browser reads straight from the disk — text, formatting,
files, replies, hashtags — without Telegram and without the internet. Open
`export/<chat id>/CHANNEL.html`:

- **The posts in order**, a separator per day, each with its date and time, its text with its
  formatting (bold, italic, code, quotes, spoilers, links, mentions, hashtags), "forwarded from",
  "pinned", "edited", the post it answers (a link to it), its buttons and, in a forum, its topic.
  An album is one post. Text in right-to-left scripts reads correctly.
- **The files where they are**: a picture is shown, a video or a sound has the browser's own
  player, and the other files a browser only shows or hands to another program — PDF, text,
  `zip`/`gz`/`tar` archives, `doc(x)`/`xls(x)`/`ppt(x)` files, EPUB books — are links with their
  name, type and size; every one of them says in which folder it was saved. **Any other file is
  not linked** — a web page, an SVG drawing, an XML file, a file without an extension, a `.rar`,
  an `.mkv`…: a browser would open it as a page and run what it holds, or guess its type from its
  content, which is whatever its sender made it. Its post shows its name and size and the folder
  it is in, as text you can select and copy (`Saved in the folder Docs/Extras: open it from
  there; …`); open it from that folder with the program you choose. A file that is not
  downloaded is named as such, never shown as a broken picture. Pictures and players load only
  when they are needed.
- **Ways in**: posts by month (pages of at most 200 posts, previous / next on each), the table of
  contents tgdl found or the folders, every file folder by folder with a link back to its post,
  the hashtags with their posts, the topics of a forum, and a search page (words; accents, case
  and the marks of scripts such as Hebrew, Arabic or Hindi are ignored exactly as `tgdl search`
  and the tree's search ignore them: the German `straße` finds `STRASSE`, `ﬁ` finds `fi`).
- **Self-contained**: the pages make no network request of any kind — no fonts, scripts or
  pictures from anywhere — and only the search page has a script; everything else works with
  scripts turned off. Links to the web are marked ↗ and open only when you click them; a link
  whose text shows another address than where it goes shows the real one, and links that are
  not web, Telegram or e-mail links are shown as text. The pages follow the light or dark setting
  of the system and print cleanly. Times are UTC.
- **Next to the files, not among them**: `CHANNEL.html` is the only file added to the channel
  folder; the other pages are in `.tgdl/html/`. Exporting again rewrites only the pages that
  changed and removes those that are no longer part of the copy — and when nothing changed it
  writes nothing at all, `CHANNEL.html` included, which keeps saying when the copy was made (at
  its foot, with a sentence saying that files downloaded, moved or arranged after that are shown
  once the copy is made again); downloaded files are never touched. A `CHANNEL.html` that tgdl
  did not write is never replaced (the export stops and says so). The name is tgdl's: a file you
  arrange to the top of the channel folder under that name (like `INDEX.md`, `index.json` or
  `index.csv`) is called `CHANNEL (2).html` instead; one that an earlier version already put
  there stops the export until it is moved. An export that was killed while it wrote leaves a
  temporary file (`.CHANNEL.html.4242.tmp`, `.INDEX.md.4242.tmp`, in `.tgdl/html/`
  `.2024-03.html.4242.tmp`): the next export removes those whose tgdl is no longer running, and
  nothing else.
- **Drive channels**: the files are on Google Drive, not on this computer, so each file is a link
  to its page on drive.google.com, which needs an internet connection and the Google account the
  files were sent with; the first page says so. Pictures are not shown in the pages. Files of the
  channel that are also complete on this computer are shown from the disk.

## Exports kept up to date

Once you have exported `INDEX.md`, `index.json`, `index.csv` or the offline copy of a channel
(`tgdl export`, or *Export the index* on the channel page), tgdl makes that export again
whenever it changes what the export describes: after a download run that got at least one file
(from the channel page, the tree, a batch, `tgdl download`, `tgdl sync`, *Verify*'s new
downloads), and after the downloaded files were moved to another layout — on this computer or
on Google Drive. A run that changed nothing writes nothing. One line says what is being
updated (`Updating the exports of My channel: INDEX.md, CHANNEL.html (the offline copy takes a
while in a big channel)…`).

- **Only your exports, only tgdl's.** An export you never made is never created. tgdl records
  each export it writes in `.tgdl/exports.json`, with the bytes it wrote: a file you deleted is
  not made again, and one you replaced or edited under that name is never touched again (tgdl
  says so once). An export made by a version of tgdl from before this one is not recorded, so it
  is left as it is: export it once more and it is kept up to date from then on.
- **The same options.** An export is made again with the file types it was made with (an
  offline copy of the videos only stays one). Its organization: an export made with the
  channel's own organization follows the channel — move the files to another one and the export
  shows where they are now —, while one made with another organization on purpose (`tgdl export
  "My channel" --strategy by_date`) keeps it.
- **Never in the way.** A problem with an export is one line (`Could not update CHANNEL.html:
  …`) and the download's result is unchanged; Ctrl+C while the exports are updated stops the
  updating (`Updating the exports was stopped (Ctrl+C): …`), not the run, and what was not
  updated is updated by the next run. The exports are updated before the run's `channel`
  [hook](hooks.md), so a hook sees them up to date. Only the tgdl that holds the library
  (`data/tgdl.lock`) updates them.
- **Drive channels**: their exports are in the channel's folder on this computer, next to
  tgdl's records, and describe the files on the drive (links to drive.google.com): they are
  kept up to date the same way, after uploads and after moves on the drive.
- **The cost**, measured on a channel of 50 000 posts and 16 700 files: telling that nothing
  changed takes about 0.15 s; after a download, the index is built again (1.6 s), `INDEX.md`,
  `index.json` and `index.csv` take under half a second each, and the offline copy 8–10 s.
- `"refresh_exports": false` in `config.json` ([Settings](configuration.md#settings)) turns it
  off: the exports stay as you made them.

## What the export folder holds

```
export/
  -1001234567890/                   one folder per channel (its chat id)
    Part 1/
      01. Introduction.mp4
      02. Setup.mp4
      material/slides.pdf
    _extras/                        media no strategy could place
    INDEX.md                        readable tree with status   (export)
    index.json  index.csv           machine-readable index       (export)
    CHANNEL.html                    the posts to read offline    (export --format html)
    .tgdl/
      messages.json                 history cache: messages + channel info + hashtag index
      manifest.json                 per message: path, unique id, size, status, strategy
      arrangement.json              your own folders (only after you arrange the tree)
      sync.json                     what `tgdl sync` goes by: mark, standing filter, paused
      catalog.sqlite                search catalog (updated after every download)
      exports.json                  the exports tgdl keeps up to date, and what they were made with
      html/                         the other pages of CHANNEL.html (archive.json: the pages written)
data/
  tgdl.lock                         held by the tgdl that uses the TDLib session
  tdlib/db/                         TDLib session (log in once)
  tdlib/files/                      TDLib temporary downloads (moved into export/ when complete)
  tdlib/tdlib.log                   TDLib's own log
  logs/session_YYYYmmdd-HHMMSS_PID.log  one log per run (the newest `log_keep` are kept)
  hooks/                            the lists of files of `channel` hooks, while the hook runs
```

Both folders are in the project folder (`tgdl-py/`, or [`--root`](configuration.md#another-project-folder));
`export_dir` in `config.json` moves the channel folders. `messages.json` uses the same format as
`tgdl dump`, so it can be passed to `tgdl analyze`.

## See also

- [Organization strategies](strategies.md) — where the channel's folders come from.
- [The menu and the tree](menu.md#downloading-a-channel) — *Export the index* on the channel page.
- [`tgdl status`](status-and-doctor.md#what-is-downloaded-tgdl-status) — which exports a channel has.
