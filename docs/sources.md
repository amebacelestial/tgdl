[tgdl](../README.md) › [Documentation](README.md)

# Naming the source

Wherever a command takes `CHAT` (and `download`, which takes several `SOURCE`s), a chat can be
named in any of these ways. The same forms work in the menu's **Paste a link or @username**.

| form | example | names |
|---|---|---|
| numeric id | `-1001234567890` | that chat |
| part of a title | `"My channel"` | the one chat of your list whose title contains it |
| `@username` | `"@somechannel"` | the public chat (or a bot you talk to) with that username |
| link to a chat | `https://t.me/somechannel`, `t.me/somechannel`, `https://telegram.me/somechannel`, `https://t.me/s/somechannel`, `tg://resolve?domain=somechannel`, `https://t.me/c/1234567890` | that chat |
| link to a post | `https://t.me/somechannel/123`, `https://t.me/c/1234567890/123`, `…/123?single`, `https://t.me/somechannel/45/123` (in a topic), `tg://resolve?domain=somechannel&post=123`, `tg://privatepost?channel=1234567890&post=123` | that post: `download` gets only its files, the others name its chat |
| invite link | `https://t.me/+AbCdEf…`, `https://t.me/joinchat/AbCdEf…`, `tg://join?invite=AbCdEf…` | its chat, when you are already in it |

When several chats match a title, they are listed and the exit code is 2. `uv run tgdl chats
--filter TEXT` lists your chats with their id, kind, `@username` and title.

## Usernames and links

- Only a leading `@`, a `t.me` / `telegram.me` / `telegram.dog` host or the `tg:` scheme make a
  text a username or a link: `somechannel` without `@` is part of a title, as always. Links may
  come without `https://`, with upper-case letters, a trailing `/`, surrounding `<>` or blanks,
  and their options (`?single`, `?t=30`) in any order. In PowerShell put an `@username` in
  quotes (`"@name"`): a bare `@name` means something else to PowerShell.
- **tgdl never joins a chat**, and has no option to. A public chat you have not joined is read
  without joining (Telegram allows it), and tgdl says that it is not in your chat list. For an
  invite link to a chat you are not in, tgdl names the chat and stops: join it in your Telegram
  app first. A private link (`t.me/c/…`) works only for chats you are in.
- **A link to a post** downloads that post: the channel is indexed as a whole, so the file lands
  in the folder a full download gives it, and only the post's files are chosen. A post that is
  part of an album brings the rest of the album (Telegram's links stand for the whole album)
  unless the link ends in `?single`. With `--yes` the files are downloaded; without it the channel
  page opens with them chosen. The [selection options](selection.md#downloading-part-of-a-channel)
  still apply — every one must hold — and a combination that cannot match anything
  (`https://t.me/somechannel/123 --messages 500-600`) is a usage error before anything starts.
  Among several sources such a link is one source that cannot be used, listed with the others,
  and the rest go on; when its chat is also named whole, the link adds nothing and contradicts
  nothing. When a post has nothing to download, tgdl says why: no file, a file type not chosen,
  the other options. On the command line a link to a post names its chat there, and a dim line
  says so.
- Telegram decides what a link is: tgdl hands it to TDLib's own link parser and resolver. Links
  of other kinds (sticker sets, proxies, bot start links, stories, comments with `?comment=`) are
  refused with their kind named, and so is a link that says more than a chat without a post
  number Telegram can read (`https://t.me/somechannel/0`): it is never taken for the whole
  chat. The commands that work offline (`export`, `verify`, `search
  --chat`) find a channel already downloaded by its `@username` or link without connecting.

```powershell
uv run tgdl download "@somechannel" --yes
uv run tgdl download https://t.me/somechannel/123 --yes
```

## Several sources

`tgdl download` takes several sources, and `--from-file FILE` adds those of
a file: one per line, blank lines and lines starting with `#` skipped, UTF-8 (a byte-order mark
and Windows line ends are fine); `--from-file -` reads standard input — a list piped in, as in
`cat sources.txt | tgdl download --from-file - --yes` — and needs `--yes`. A file that is no list
of sources is refused before anything starts: larger than 1 MB, not text, or more than 1000
sources. Typed
sources come first, then the file's, in their order; a chat named more than once — in any form —
is downloaded once, and several links to posts of one chat are one run of that chat (a chat also
named as a whole is downloaded whole). Every source is resolved before anything is downloaded,
and all those that cannot be used are listed together. Then:

- with `--yes`, tgdl goes on with the chats that can be used, one after the other; a chat that
  fails (not accessible, failed downloads, not enough free space) is reported and the next one
  goes on. A summary table ends the run (chat, files downloaded, failed, note), and the exit
  code is 1 when any source or chat failed (130 after Ctrl+C);
- without `--yes`, tgdl asks whether to go on without the sources that cannot be used, and the
  chats go through the menu's **Batch** with these chats already picked.

`--drive-folder` names the folder of one chat, so it cannot be used with sources that name
several chats.

```powershell
uv run tgdl download "@first" https://t.me/c/1234567890 "My channel" --yes
uv run tgdl download --from-file channels.txt --yes
```

## See also

- [Choosing what to download](selection.md) — the options that take only part of a channel.
- [Command-line reference](commands.md) — every command that takes `CHAT`.
- [Troubleshooting](troubleshooting.md#links-and-chats) — when a link or an `@username` is refused.
