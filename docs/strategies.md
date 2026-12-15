[tgdl](../README.md) › [Documentation](README.md)

# Organization strategies

tgdl saves the files of a channel in a folder structure that mirrors how the channel is
organized: its sections are detected from tables of contents, hashtags, captions, headings, file
names, replies, forum topics and more. Every indexing strategy analyzes the history, the results
are ranked and you preview the folder tree of any of them before downloading — on the channel
page (**Organization**), or with `tgdl analyze`.

## The strategies

Every strategy turns the message history into folders (and file names and numbers) for the
media messages. `tgdl strategies` prints the live list.

| id | prior | detects |
|---|---|---|
| `caption_sections` | 1.00 | Deduced table of contents: the section lines each file carries in its own caption (`03. Recipes` / `=27. Desserts`). Independent of the channel's hand-written menu |
| `tag_menu` | 0.99 | The menu found through the hashtags it shares with the files, read without assuming a format; works with menus split over several messages, menus nested inside menus, reused hashtags and files that sit under tagged text headers |
| `tag_index` | 0.98 | Telegram's hashtag marks on each message define the sections (server search only verifies the gaps); titles and hierarchy from the TOC message lines and block-header messages; works offline from the hashtag entities of each message |
| `toc_hierarchical` | 0.97 | TOC with `=` (first level) / `==` (second level) lines and `#Tag001` file tags; media matched by the tag in its caption |
| `toc_links` | 0.95 | TOC whose lines link to messages (`t.me/c/<id>/<msg>`, `t.me/<user>/<msg>`, text links); each linked message starts a section |
| `forum_topics` | 0.92 | forum supergroups: one folder per topic |
| `toc_tags_contextual` | 0.90 | text-only messages with `#Tag` set the section for the following media; titles from a TOC when present |
| `intro_posts` | 0.85 | a post that introduces a run of files opens a folder named after its first line: a cover photo with a caption, a plain text, or a request in a bot chat (`/start`). No keyword, number or hashtag needed; blocks are never merged, so two runs of files that both have a "Section 01" stay apart |
| `caption_numbering` | 0.80 | numbering inside each caption: "Season 2 - Episode 3 - X", "M02A03", "S01E02", "[02.03]", "2.3 Title", "Episode 05 …" |
| `headings` | 0.75 | text-only heading messages without tags ("SEASON 2 – Islands", "Episode 4", "📚 Unit 2", "01 - Intro"), up to two levels |
| `file_names` | 0.70 | structure in original file names: numbered patterns, as in captions, and shared prefixes ("Coastal Walks - 01.mp4") |
| `reply_threads` | 0.60 | media replying to a text message: the replied message is the section |
| `hashtag_categories` | 0.50 | word hashtags (`#recipes`, `#travel_notes`) as category folders |
| `albums` | 0.45 | each media album becomes a folder named by its caption |
| `forward_origin` | 0.40 | aggregator channels: one folder per forwarded-from origin |
| `by_date` | 0.20 | `YYYY/YYYY-MM` folders |
| `by_type` | 0.15 | `Videos/`, `Photos/`, `Documents/`, `Audio/`, `Archives/` |
| `linear` | 0.10 (fixed) | everything in `_downloads/`, numbered in message order (`NNNN. caption.ext`) |
| `mirror` | 0.05 (fixed) | everything in `_mirror/` with the original file names |

Text heuristics understand keywords in English, Portuguese and Spanish, with or without accents:
`season`, `episode`, `part`, `chapter`, `unit`, `week`, … and the same words in Portuguese and
Spanish (`temporada`, `episódio`/`episodio`, `parte`, `capítulo`, `unidade`/`unidad`, `semana`, …).

## How auto-detection ranks them

Each strategy that applies returns a result scored with the same rubric:

```
score = prior × coverage × shape
```

- **prior** — how trustworthy the signal is when it fully applies (table above).
- **coverage** — the share of media the strategy placed in a real folder (the rest goes to
  `_extras/`).
- **shape** — penalizes degenerate structures: a single folder (× 0.35) or almost one file per
  folder (fewer than 1.5 files per folder on average, × 0.5).

Results are sorted by score; `linear` and `mirror` are always available as fallbacks, and a
strategy that crashes is skipped (and logged), never fatal. On later runs the strategy recorded
in the channel's manifest is preselected, so the layout stays stable unless you change it.

## Names in the structured layout

In the structured layout, videos are numbered per folder in message order (`01. Introduction.mp4`)
— or with the number the source states, when it states one — documents go to a `material/`
subfolder, and other files keep their original names. Where a folder holds no videos at all
(a channel that posts archives only), `intro_posts` keeps the documents in the folder itself. A
caption that is just the file's name ("Part 3.mp4") is used without its extension, so names
never end in `.mp4.mp4`. Names are made Windows-safe (reserved names, trailing dots, length
limits) and clashes get a `[<message id>]` suffix.

## Switching to another strategy

Downloaded files are reorganized when you switch to another strategy, instead of being
downloaded again — on this computer or, for a channel sent to Google Drive, on the drive itself
(see [the channel page](menu.md#downloading-a-channel) and
[Another layout for files already there](drive.md#another-layout-for-files-already-there)). Your
own arrangement of the folders is kept per strategy: see [the tree](menu.md#arranging).

## See also

- [The menu and the tree](menu.md) — previewing the tree and arranging the folders.
- [Indexes, search and the offline copy](exports.md#what-the-export-folder-holds) — what a channel folder holds.
