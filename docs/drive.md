[tgdl](../README.md) › [Documentation](README.md)

# Google Drive

With `--drive` (or `"destination": "drive"`) the files never touch this computer: each one is read
from Telegram in 1 MiB parts and uploaded to Google Drive while it arrives. Only tgdl's metadata
(`export/<chat id>/.tgdl/`: history cache, manifest, catalog) stays local. Files of the channel
that are already complete on this computer are uploaded from the disk instead (see
[Files already on this computer](#files-already-on-this-computer)).

## Setup

One-time setup:

1. **TDLib with streaming reads.** The stock `tdjson` package cannot read a file without saving
   it. Build the patched library in `../tdlib-stream` (`python build_tdjson.py`; see
   [tdlib-stream/README.md](../tdlib-stream/README.md)) and point tgdl to it:
   `"tdjson_path": "../tdlib-stream/dist/tdjson.dll"` in `config.json`.
2. **An OAuth client of your own.** In the [Google Cloud console](https://console.cloud.google.com/)
   create a project and enable the *Google Drive API*. Under *Google Auth platform* press *Get
   started* (app name, support e-mail, audience *External*, contact e-mail) and, under *Audience*,
   add your own Google account as a test user. Then *Google Auth platform › Clients › Create client*,
   application type *Desktop app*, and save the downloaded JSON as `data/drive/client_secret.json`.
   While the app is in *Testing*, Google expires the login every 7 days (run `tgdl drive login`
   again); *Publish app* avoids that.
3. **Log in:** `uv run tgdl drive login` opens the browser; approve the access. tgdl asks only for
   the `drive.file` scope: it can see and change nothing but the files and folders it creates.

## Using it

```powershell
uv run tgdl drive status                       # account, free space, destination folder
uv run tgdl download "My channel" --drive      # same flow as a local download
uv run tgdl download "My channel" --drive-folder "Archive/Food/Recipes"         # your folder
uv run tgdl verify "My channel"                # compares the manifest with the drive (size + MD5)
```

`tgdl verify CHAT --fix` sends a file whose copy on the drive is incomplete to the drive's trash
and sends it again. One the drive refuses to trash is named with the reason and not sent again,
and the exit code is 1.

## Folders on the drive

- Files go to `<drive_folder>/<channel title>/…` with the same folder tree a local download would
  have. A channel sent to the drive stays a drive channel: later `download`/`verify` runs need no
  option, and only new files are sent.
- **You choose the folder.** Each channel has one folder on the drive, and it can be any path:
  `Archive/Design/My channel`. In the menu tgdl asks for it before the first file of a channel is
  sent (Enter keeps the suggestion) and the channel page has a *Drive folder* entry; on the
  command line it is `--drive-folder PATH`. Folders that do not exist are created. The default
  folder for new channels (`drive_folder`) can be changed in the menu under *Google Drive*.
- Once files were sent, the folder is followed by its id: **move or rename it on the Google Drive
  website** and tgdl keeps sending to it. tgdl itself does not move a folder that already has
  files.
- tgdl only sees the folders it created (that is what the `drive.file` permission means). A
  folder you made by hand on the website cannot be chosen: tgdl would create a second one with
  the same name. Let tgdl create the folder, then move it wherever you like.

## Another layout for files already there

When you pick another strategy or arrange the folders, the files on the drive are moved and
renamed on Google Drive itself; nothing is downloaded or sent again. tgdl shows the planned moves
and asks before it makes them: right after you arranged the folders, before a download once the
strategy changed, and whenever you choose *Move the files on the drive to this layout* on the
channel page. If you answer no, the files stay where they are (the channel page shows how many
are under another layout) and they are still not sent again. Runs without questions (`--yes`)
never move files.

- Folders the moves leave empty **stay on the drive**: tgdl only sees what it sent, so it
  cannot tell whether you keep something of your own in one of them, and a folder in the trash
  takes everything in it along. The result names the folders that look empty to tgdl; remove
  them on the Google Drive website if nothing of yours is in them.
- A file tgdl cannot find on the drive (deleted, in the trash, or no longer visible to this
  login, for example sent with another OAuth client) is reported and counts as not
  downloaded: the next download sends it again. A destination name that another file
  already has is left alone and reported; nothing is overwritten. A file that tgdl's records
  give to two messages (possible with a manifest written by an older version) is not moved
  either; the page before the moves and their result name it.
- The manifest is updated file by file, after each move. A run stopped half-way (Ctrl+C, a
  network failure, a revoked login) leaves it describing exactly where each file is; run the
  move again to finish. Only a second Ctrl+C, which stops at once, can leave the file whose move
  was under way in its new place while tgdl still has it in the old one (tgdl says so); moving
  again finds it where it is.

## Files already on this computer

- **Files that are already on this computer are uploaded from the disk.** When the destination is
  the drive and a file of the channel is complete in its local export folder, tgdl sends that
  copy: the same verified upload and the same record, without any Telegram traffic for that file.
  A local copy is eligible only when tgdl itself downloaded it for that message: the manifest
  records that download (same message, same file on Telegram), the file is where that record says,
  and its size is the one Telegram announces. The page before the upload (and the output of
  `--yes`) says how many files come from this computer and how many are streamed from Telegram.
  The local files are only read: tgdl never moves or deletes them; remove them yourself once you
  no longer want the local copy. Any other local file (another size, put there by hand, or another
  message's file left by an earlier layout) is ignored and the file is streamed.
- **Moving a channel from this computer to the drive** needs nothing special: download it with
  `--drive` (or answer *Google Drive* when the menu asks where the files go, or set
  `"destination": "drive"`). What is on the disk is copied, the rest is streamed, and from the
  first upload on it is a drive channel. With the stock TDLib library this still works for the
  files that are on the disk; only the ones that have to be streamed need the patched build (the
  page before the upload says how many cannot be sent, and they fail with that reason).

## Uploads and limits

- Every upload is verified: Google Drive's MD5 of the stored file must equal the MD5 of the bytes
  tgdl sent (read from Telegram or from the local file), otherwise the copy is discarded and the
  file is sent again.
- A network failure in the middle of a file resumes the upload where the drive stopped; the
  manifest is saved while the run progresses, so an interrupted run loses nothing that finished.
- When Google refuses because of a limit — the account's storage is full, the daily request
  limit of your Google Cloud project, the item limit of a shared drive — the uploads (or the
  moves) stop at once, with one message that names the limit and says how many files were sent.
  A file Google does not let tgdl change fails alone, with Google's reason; the others go on.
  Google's rate limits are waited out.
- `tdjson_path`, `data/drive/client_secret.json` and `data/drive/token.json` are local secrets
  or machine-specific; `data/` is never committed.

Limits: memory use is about 24 MiB per simultaneous file; Google Drive accepts 750 GB of uploads
per day per account; files on the drive are moved one at a time, one request per file.

## See also

- [Free-space check](selection.md#free-space-check) — how a download is compared with the account's free space.
- [Configuration](configuration.md#settings) — `destination`, `drive_folder`, `drive_credentials`, `tdjson_path`.
- [Troubleshooting](troubleshooting.md#google-drive) — when the login or an upload fails.
- [tdlib-stream](../tdlib-stream/README.md) — building the patched TDLib.
