# tgdl — architecture and module contracts

Python rewrite of an older Node tool. That Node source was the behavioural spec for everything
that was ported; it is not part of this repository, so paths such as `../indexer/toc.js` below
name its files for reference only. Everything new is specified here.

## Principles

- **100% Python project**: no JavaScript/Node files, scripts or runtime/test dependencies inside
  `tgdl-py/`. The only native code is TDLib itself, shipped inside the `tdjson` wheel.
- **Everything in English**: code, comments, docstrings, docs and the user interface.
  Channel *content* comes in any language, so text heuristics understand English, Portuguese
  and Spanish keywords — but every string we show is English.
- **Python 3.12+**, fully type-annotated, `dataclasses`, `asyncio`. Run tools with `uv run`.
- **Allowed dependencies**: stdlib, `rich`, `questionary`, `tdjson` (PyPI: TDLib binaries +
  native bindings, currently TDLib 1.8.72) (+ dev: pytest, pytest-asyncio, ruff, mypy). Do **not** add dependencies or edit `pyproject.toml`; if you truly need one,
  say so in your final report.
- **Library modules never print.** They use `logging.getLogger(__name__)`. Only `tgdl.ui`,
  `tgdl.app` and `tgdl.cli` talk to the terminal (through the shared rich console in `tgdl.log`).
- **Indexing is pure**: `tgdl.indexer` does no network and no filesystem writes (reading
  file existence/size to compute status is the only I/O, done in `pipeline.py`).
- **Names from the channel are never dropped.** Any name the channel gives a section or file —
  text next to a tag in a TOC line, a block-header line, the caption, the original file name —
  must survive into the folder or the file name. Strategies build `Context.caption` with
  `tgdl.indexer.text.compose_title(lesson, caption)` ("Desert Crossing - Part 2") and use
  `is_meaningful_title` to tell real names from "Episode 03"/"#F001". Non-video files keep
  their original name and get the caption prefixed when it adds information
  ("Desert Crossing - map01.pdf").
- **One TDLib client** per process with N concurrent downloads (asyncio). No worker processes,
  no session copies.
- Windows is the primary platform (paths, long names, reserved names), but keep it portable.
- `ruff check` and `ruff format` clean; tests with `uv run pytest`.

## Layout and ownership

```
tgdl-py/
  pyproject.toml  ARCHITECTURE.md  README.md  .gitignore
  src/tgdl/
    __init__.py  models.py            SHARED CONTRACT (lead)
    __main__.py  cli.py               [ui-app]
    selection.py                      [selection]  what to download (pure)
    sources.py                        [sources]    where to download from, as typed (pure)
    sync.py                           [sync]  keeping channels up to date: the rules, no App
    library.py  doctor.py             [status]  the library read from the disk; installation checks
    docref.py                         (lead)  pointers to docs/ the program prints (tests/meta/test_docs.py)
    hooks/      __init__.py config.py events.py process.py runner.py   [hooks]
    app/        __init__.py (re-exports) errors.py chats.py interrupts.py types.py
                base.py store.py drive.py history.py indexing.py downloads.py
                drive_moves.py core.py                                  [ui-app]
                sources.py                                              [sources]
                hooks.py                                                [hooks]
    config.py  log.py                 [store-ops]
    tdlib/      tdjson.py client.py api.py normalize.py session.py     [tdlib]
    downloader/ manager.py                                              [tdlib]
                stream.py remote.py local.py                            [drive]
    remote/     base.py http.py oauth.py gdrive.py                      [drive]
    indexer/    text.py (lead, shared)  enrich.py [meta]  tags.py [tag-index]
                archive.py toc.py filters.py paths.py pipeline.py       [indexer-core]
                strategies/__init__.py base.py (lead, shared)
                strategies/toc_hierarchical.py toc_tags_contextual.py fallback.py   [indexer-core]
                strategies/toc_links.py headings.py caption_numbering.py
                           file_names.py reply_threads.py intro_posts.py          [text-strategies]
                strategies/forum_topics.py hashtag_categories.py forward_origin.py
                           albums.py by_date.py by_type.py                        [meta]
                strategies/tag_index.py                                           [tag-index]
    store/      cache.py manifest.py catalog.py layout.py arrangement.py   [store-ops]
                lock.py                                                 [sync]
                html_archive/  markup.py text.py build.py files.py assets.py  (offline copy)
    ops/        integrity.py reorganize.py                              [store-ops]
                reorganize_remote.py                                    [drive]
                space.py                                                [selection]
    ui/         prompts.py screen.py tree.py progress.py auth.py        [ui-app]
                treepick/  model.py render.py picker.py
                flows/     render.py channel_base.py channel_actions.py channel.py menu.py
                           download.py sources.py                                    [sources]
                           sync.py sync_cli.py sync_menu.py             [sync]
                           status.py doctor.py                          [status]
  tests/        conftest.py factories.py (lead, shared)
                tdlib/ indexer_core/ text_strategies/ meta/ tag_index/ store_ops/ ui_app/ drive/
                selection/ sources/ sync/ hooks/ one folder per owner
                hook_fakes.py (hooks: `FakeSpawn`, used by ui_app/ and drive/ too)
  examples/hooks/                     [hooks]  example hooks of docs/hooks.md
                fixtures/<owner>_*.json   golden/ (indexer-core)
```

Only edit files you own. Shared files (`models.py`, `indexer/text.py`, `strategies/base.py`,
`strategies/__init__.py`, `tests/factories.py`, `tests/conftest.py`) belong to the lead: if
you need a change there, put a helper in your own module and mention it in your report.

## Shared models — `tgdl.models`

Read `src/tgdl/models.py`; it is the source of truth. Key types: `Message`, `Media`,
`MediaKind`, `TextEntity`, `Chat`, `ChatKind`, `ChannelInfo`, `Context`, `Layout`,
`StrategyResult`, `Entry`, `EntryStatus`, `IndexResult`, plus `dump_channel` / `load_channel`
(the JSON channel-dump format used by fixtures and `tgdl dump`).

## Indexer

### Strategies — `tgdl.indexer.strategies`

A strategy turns the message history into `Context`s (folder hierarchy + caption + optional
`seq_hint`) for media messages. Interface and scoring in `strategies/base.py`:

- Implement the `Strategy` protocol (`id`, `label`, `description`, `prior`, `analyze()`).
- Export `STRATEGIES = [...]` or `STRATEGY = ...` from your module — discovery is automatic.
- Always build the result with `make_result()` (shared rubric: `prior x coverage x shape`).
- Return `None` quickly when the signal is absent.
- Give unplaced media a `Context()` with empty `folders` (they land in `_extras`).
- `excluded_ids`: messages that are structure, not content (e.g. TOC messages).
- `Context.folders` holds raw names; `paths.py` sanitizes them. Hierarchy depth is free
  (topic → season → episode is fine).
- `Context.caption`: the title used to name video files. `Context.seq_hint`: the real
  file number when the source states it ("Episode 07" → 7).
- Notes (`notes=`) are short English diagnostics shown in the UI.

Strategy catalog (id → prior, owner):

| id | prior | owner | detects |
|---|---|---|---|
| `caption_sections` | 1.00 | lead | the table of contents DEDUCED from the files' own captions: lines below the title that repeat across captions are section lines (compared by position, so single-file sections count; general-to-specific order checked against the data). Never reads the menu message for structure; uses it only to place files without a section line and to report agreement |
| `tag_menu` | 0.99 | lead | the channel's menu found by hashtag RELATIONS (a message whose hashtags also appear on the files; any number of messages, anywhere) and read without a format: heading depth = number of repeated marker characters; text next to a tag is its title. Also: menus nested in menus (a menu message that repeats a section tag of an earlier menu expands it), reused tags (a tag means its listing in the closest menu before the message), files under tagged text headers (headers the menu forgot included), tiny header sections folded into their parent (>= 80% with <= 3 files), unnumbered sibling folders numbered in channel order. For channels whose captions carry no section lines |
| `tag_index` | 0.98 | tag-index | Telegram's own hashtag index: for every hashtag the server returns the messages that carry it (what clicking the tag shows) — that membership defines the sections; titles/hierarchy from the TOC message lines and block-header messages; works offline from the hashtag entities Telegram attached to each message |
| `toc_hierarchical` | 0.97 | indexer-core | TOC with `=` (first level) / `==` (second level) lines and `#Tag001` file tags; media matched by the tag in its caption (Node "hierarchical") |
| `toc_links` | 0.95 | text-strategies | TOC whose lines link to messages (`t.me/c/<id>/<msg>`, `t.me/<user>/<msg>`, `textUrl` entities); each linked message starts a section |
| `forum_topics` | 0.92 | meta | forum supergroups: one folder per topic (`ChannelInfo.topics`, `Message.topic_id`) |
| `toc_tags_contextual` | 0.90 | indexer-core | text-only messages with `#Tag` set the section for the following media; titles from a blocklist/simple TOC when present (Node "contextual") |
| `intro_posts` | 0.85 | text-strategies | a post that introduces a run of files opens a folder named after its first line: a cover photo with a caption, a plain text, or a request in a bot chat (`/start`). No keyword, number or hashtag needed; blocks are never merged, so two runs of files that both have a "Section 01" stay apart |
| `caption_numbering` | 0.80 | text-strategies | numbering inside each caption: "Season 2 - Episode 3 - X", "M02A03", "S01E02", "[02.03]", "2.3 Title", "Episode 05 …" |
| `headings` | 0.75 | text-strategies | text-only heading messages without tags ("SEASON 2 – Islands", "Episode 4", "📚 Unit 2", "01 - Intro"), up to two levels |
| `file_names` | 0.70 | text-strategies | structure in original file names: numbered patterns and shared prefixes ("Coastal Walks - 01.mp4") |
| `reply_threads` | 0.60 | text-strategies | media replying to a text message: the replied message is the section |
| `hashtag_categories` | 0.50 | meta | word hashtags (`#recipes`, `#travel_notes`) as category folders |
| `albums` | 0.45 | meta | each media album becomes a folder named by its caption |
| `forward_origin` | 0.40 | meta | aggregator channels: folder per forwarded-from origin |
| `by_date` | 0.20 | meta | `YYYY/YYYY-MM` folders |
| `by_type` | 0.15 | meta | `Videos/`, `Photos/`, `Documents/`, `Audio/`, `Archives/` |
| `linear` | fixed 0.10 | indexer-core | Layout.LINEAR — always available fallback |
| `mirror` | fixed 0.05 | indexer-core | Layout.MIRROR — always available fallback |

Text heuristics must accept en/pt-BR/es keywords and their accent-less / upper-case forms:
season/temporada, episode/episódio/episodio, part/parte, chapter/capítulo, unit/unidade/unidad,
week/semana, section/seção/sección, block/bloco/bloque, topic/tema, day/dia/día, module/módulo,
lesson/class/aula/clase.

### Telegram tag index — `tgdl.indexer.tags`, `strategies/tag_index.py` (tag-index)

Tag membership comes from Telegram's own data, not from regexes: every message arrives with the
hashtag entities Telegram attached to it, and its search index is built on those same entities.

- `tags.py` (pure): `collect_hashtags(messages)`, `entity_hashtags(msg)` (UTF-16-correct slices of
  `hashtag` entities, regex fallback when a message has no entities), `local_tag_index(messages)`.
- `tag_index` strategy (pure): membership from the entities, overridden per tag by
  `info.tag_index` where a server search was made; structure/titles from the TOC message lines
  (reuses `tgdl.indexer.toc`) and from text-only block headers; untagged media follow the latest
  block header; fills `StrategyResult.toc`. `tags_to_verify(messages, info, limit)` lists the tags a
  server search could still change: TOC tags for which no media was found.
- Server search (`TdApi.build_tag_index`, one `searchChatMessages(query="#tag")` per tag, rate
  limited by Telegram) is a verification tool, not the source. Measured on a real channel: 432 tags
  took 284 s and matched the entities exactly (770 of 770 references); the history itself took 3 s.
  `App.tag_search` modes: `auto` (default) searches only `tags_to_verify` (at most 25), `all`
  (`--verify-all-tags`) searches every tag, `off` (`--no-tag-search`) never searches. Results are
  cached in `ChannelInfo.tag_index` with the message cache.

### Enrichment — `tgdl.indexer.enrich` (meta)

`enrich(messages, info) -> list[Message]` runs before the strategies (unless disabled).
Album caption propagation: album members without text inherit the caption of the member
that has one (Telegram puts the caption on a single item).

### Core modules (indexer-core)

- `archive.py` — port of `../indexer/archive.js` (split-part detection and grouping).
- `toc.py` — port of `../indexer/toc.js`: `find_toc(messages, pinned_ids=frozenset()) -> TocMatch | None`
  (pinned messages get preference), `parse_toc(text) -> ParsedToc` with formats
  hierarchical / blocklist / simple. Reusable by other strategies.
- `filters.py` — `MediaFilter`:
  ```python
  CATEGORIES = ("image", "video", "audio", "pdf", "archive", "document", "other")


  @dataclass(frozen=True)
  class MediaFilter:
      categories: frozenset[str]  # subset of CATEGORIES, or {"all"}
      extensions: frozenset[str] = frozenset()  # extra extensions, lowercase, no dot

      @classmethod
      def all(cls) -> MediaFilter: ...
      @classmethod
      def from_choices(cls, categories: Iterable[str], extensions: Iterable[str] = ()) -> MediaFilter: ...
      def accepts(self, msg: Message) -> bool: ...
  ```
  Semantics follow Node `canDownload` + `downloadOptionInput` ("archive" expands to all archive
  extensions incl. split parts; "document" = any document; "other" = stickers/voice/animations).
- `paths.py` — `build_path(msg, ctx, layout, out_dir) -> Path` (pure, no mkdir) following
  `../indexer/path-builder.js`: STRUCTURED → `folders.../[material/]NN. caption.ext` for videos
  and original names for the rest; LINEAR → `_downloads/NNNN. caption.ext`; MIRROR →
  `_mirror/<original>`. On top of Node: Windows-safe components (reserved names like `CON`,
  trailing dots/spaces, component length cap ~120 chars, total path length guard) and
  deterministic collision resolution (`name [<msg_id>].ext`) — counted in `IndexResult.collisions`.
  `Context.in_place` (set by a strategy) keeps documents in the folder itself instead of
  `material/`; a caption that is the file's own name loses its extension before it names the
  file (`without_own_extension`).
- `pipeline.py`:
  ```python
  def analyze(messages, info, *, enrich_messages=True) -> list[StrategyResult]   # ranked, best first; linear+mirror always present
  def build_entries(messages, result, out_dir, media_filter) -> IndexResult        # filter, dedupe (unique_id, fallback file_id), sequence, paths, status
  def index_channel(messages, info, out_dir, media_filter, strategy_id=None, *, enrich_messages=True) -> IndexResult
  def resolve_status(entry) -> EntryStatus     # PENDING / DONE (exists, size matches or unknown) / PARTIAL
  ```
  Sequencing: in STRUCTURED, videos are numbered per leaf folder in message order; `seq_hint`
  wins when present. Strategies run inside try/except: a crashing strategy is skipped and
  logged, never fatal.
- Parity: `tests/golden/*.json` are frozen snapshots of what the OLD Node indexer produced for
  the JSON fixtures, captured once by a throwaway script kept OUTSIDE the project (scratchpad).
  Python tests only read JSON and assert identical relative paths for the ported
  strategies/layouts (with enrichment disabled). `tests/golden/README.md` documents provenance.

## TDLib layer — `tgdl.tdlib` (tdlib)

TDLib comes from the `tdjson` PyPI package (bundled binaries, TDLib 1.8.72; upgrade with
`uv lock --upgrade-package tdjson`). Its API mirrors the C JSON interface with bytes in/out:
`td_create_client_id() -> int`, `td_send(client_id: int, request: bytes) -> None`,
`td_receive(timeout: float) -> bytes | None` (releases the GIL; one thread only),
`td_execute(request: bytes) -> bytes | None`.

TDLib JSON uses `"@type"` (the Node `tdl` library rewrote it to `_`). int64 fields arrive as
strings. Field-name reference: the official schema `td/generate/scheme/td_api.tl` in
github.com/tdlib/td (e.g. `message.topic_id: MessageTopic`, `messageTopicForum.forum_topic_id`,
`media_album_id`); when in doubt, introspect at runtime.

- `tdjson.py` — `TdJson` binding protocol (the 4 functions above, bytes in/out) and
  `load_binding(explicit: Path | None = None)`: default = the `tdjson` package; only when a path is
  given explicitly (Settings.tdjson_path or env `TGDL_TDJSON`, e.g. a self-built newer TDLib) load
  that library via ctypes behind the same protocol. No `node_modules` / `lib/` lookups.
- `client.py`:
  ```python
  class TdError(Exception): code: int; message: str
  class AuthHandler(Protocol):
      async def phone_number(self) -> str: ...
      async def code(self) -> str: ...
      async def password(self, hint: str) -> str: ...
      async def email_address(self) -> str: ...
      async def email_code(self) -> str: ...
      def notify(self, message: str) -> None: ...
  class TdClient:
      def __init__(self, api_id: int, api_hash: str, db_dir: Path, files_dir: Path,
                   tdjson_path: Path | None = None, verbosity: int = 1,
                   binding: TdJson | None = None): ...   # binding injectable for tests
      async def start(self, auth: AuthHandler) -> None      # returns at authorizationStateReady
      async def invoke(self, request: dict, timeout: float | None = 60) -> dict   # raises TdError
      def on_update(self, type_: str, handler: Callable[[dict], None]) -> Callable[[], None]  # returns unsubscribe
      async def close(self) -> None
      async def __aenter__/__aexit__
  ```
  `setTdlibParameters` must match the old `tdl` defaults so an imported Node session keeps
  working: `database_encryption_key=""`, `use_file_database/use_chat_info_database/
  use_message_database=True`, `use_secret_chats=False`, `system_language_code="en"`,
  `device_model="Unknown device"`, `application_version="1.0"`. TDLib's own log goes to a file
  in the data dir (`setLogStream`), never to the console.
- `normalize.py` — `normalize_message(raw: dict) -> Message`, `normalize_chat(raw) -> Chat`
  (port of `../core/messages.js` plus entities, album, reply, topic, forward origin,
  `remote.unique_id`, original file names of documents/videos/audios/animations); for links
  `normalize_link_type -> LinkType(kind, value)` (`kind` is TDLib's type in words; `value` is
  the `url`, `chat_username` or `invite_link` the next request takes),
  `normalize_message_link -> MessageLink(chat_id, message | None, for_album)` (fields
  `chat_id`, `message`, `for_album` of `messageLinkInfo`; an empty message = not accessible) and
  `normalize_invite_link -> InviteLink(chat_id, title, accessible_for)`.
- `api.py`:
  ```python
  class TdApi:
      def __init__(self, client: TdClient): ...
      async def list_chats(self) -> list[Chat]                 # main + archive lists, all chats (loadChats until exhausted)
      async def get_chat(self, chat_id: int) -> Chat
      async def channel_info(self, chat_id: int) -> ChannelInfo   # title, forum flag + topics, pinned ids
      async def fetch_history(self, chat_id: int, *, newer_than: int | None = None,
                              on_progress: Callable[[int], None] | None = None) -> list[Message]  # oldest first
      async def get_message(self, chat_id: int, message_id: int) -> Message | None
      async def download_file(self, file_id: int, *, priority: int = 16,
                              on_progress: Callable[[int, int], None] | None = None) -> Path
      async def cancel_download(self, file_id: int) -> None
      async def search_chat_messages(self, chat_id: int, query: str, *,
                                     filter: str | None = None) -> list[Message]   # all pages, oldest first
      async def build_tag_index(self, chat_id: int, tags: Iterable[str], *, concurrency: int = 3,
                                on_progress: Callable[[int, int], None] | None = None
                                ) -> dict[str, tuple[int, ...]]   # tag (lowercase, no "#") -> sorted message ids
      # usernames and links (see "Sources"); nothing in TdApi joins or leaves a chat
      async def search_public_chat(self, username: str) -> Chat    # searchPublicChat
      async def link_type(self, link: str) -> LinkType             # getInternalLinkType (offline)
      async def message_link_info(self, url: str) -> MessageLink   # getMessageLinkInfo
      async def check_invite_link(self, invite_link: str) -> InviteLink   # checkChatInviteLink
  ```
  `Chat.usernames` (active public usernames, lowercase) cost no request: `updateSupergroup` and
  `updateUser`, which TDLib sends before any chat that refers to them, are remembered
  (`_learn_usernames`); a group's `getSupergroup` (asked anyway for the forum flag) also has them.
  `AppBase.api()` builds the `TdApi` before the client starts, so the updates of the login are
  heard too; a channel whose supergroup was never announced all the same is asked once with
  `getSupergroup` (TDLib answers from its own cache), and the answer is remembered.
- `session.py` — `import_session(src: Path, dst: Path) -> list[str]`: copy a TDLib database
  (e.g. `../export/_td_db`) skipping `worker_*` folders; refuse to overwrite a non-empty dst
  unless `overwrite=True`.

## Downloader — `tgdl.downloader.manager` (tdlib)

```python
@dataclass(frozen=True)
class DownloadJob:
    key: int            # message id
    chat_id: int
    message_id: int
    dest: Path
    expected_size: int = 0

class DownloadEventKind(StrEnum): STARTED, PROGRESS, DONE, FAILED, RETRY

@dataclass(frozen=True)
class DownloadEvent:
    kind: DownloadEventKind
    key: int
    downloaded: int = 0
    total: int = 0
    error: str | None = None
    attempt: int = 1

@dataclass
class DownloadReport:
    done: list[int]; failed: dict[int, str]; bytes: int; elapsed: float

class DownloadManager:
    def __init__(self, api: TdApi, *, concurrency: int = 4, retries: int = 3): ...
    async def run(self, jobs: Sequence[DownloadJob],
                  on_event: Callable[[DownloadEvent], None] | None = None) -> DownloadReport
    def cancel(self) -> None
```
Per job: refresh the file id with `get_message` (ids from a cache may be stale), download,
move into `dest.name + ".part"` next to `dest`, then `os.replace` to `dest` — a file at `dest`
is always complete. Retries with backoff; FLOOD_WAIT (`TdError` 429 / "retry after N") waits N s.
Cancellation cancels in-flight TDLib downloads.

TDLib's downloader keeps about 2 MB of requests in flight per data center and gives them to one
large file at a time, so with it "4 concurrent downloads" of large files are a queue. With a
TDLib build that has `readFileRemotePart`, `App._local_manager` therefore picks
`downloader/local.py::StreamDownloadManager(api, concurrency, retries, parallel_parts=16)`: the
same manager, but an attempt reads the file with `stream.read_file` and appends it to
`dest.part` itself. `PartBudget` splits the `parallel_parts` requests among the files being read
(`read_file(window=budget.share)`), so all of them advance and a lone file gets the whole budget.
`dest.part` is always a prefix of the file: the next attempt or run continues from its whole
1 MiB parts after comparing the last of them with what Telegram serves (`_resume_offset`). Files
the reader refuses (CDN redirect, unknown size, any 400) go through TDLib's downloader instead.
`download_file`'s stall clock only runs while no download of the client receives data: waiting
in TDLib's queue is not a stall.

## Drive mode — `tgdl.remote`, `downloader/stream.py`, `downloader/remote.py` (drive)

Files go from Telegram to a cloud drive without touching the local disk. Three pieces:

- **Source** — `TdApi.read_remote_part(file_id, offset, count)` wraps `readFileRemotePart`, a
  request added by the `tdlib-stream` patch (the stock library answers "Unknown class":
  `TdApi.supports_remote_read()`). `downloader/stream.py::read_file(api, file_id, size, window=8)`
  is an async generator that keeps `window` 1 MiB part requests in flight and yields the bytes
  strictly in file order; flood waits are waited out and transient errors retried per part.
- **Sink** — `remote/base.py::RemoteStore` (protocol): `account`, `listing(folder_id)`,
  `ensure_folder` / `ensure_path`, `folder_exists`, `upload(folder_id, name, size, source, …)`,
  `trash` (files only) and `move(file_id, folder_id, *, name=None, parent_id=None)` (see "A new
  layout on the drive" below).
  `remote/gdrive.py::GoogleDrive` implements it on Drive API v3 with resumable uploads
  (8 MiB chunks; after a failed chunk the session is asked how much it holds and only the rest is
  sent again) and checks Drive's MD5 against the MD5 of the bytes sent. Folder listings are cached
  per folder and names are matched ignoring case; a listing keeps every file of a name (Drive
  allows several, and files that trade places pass through that state) and
  `RemoteListing.file(name, prefer=id)` returns the recorded one when it is there, which is
  how `verify_entries` and the moves look a file up; `verify_entries` never takes for a record
  a file of that name that another record names (it counts the record's file as missing). `remote/oauth.py` is the installed-app OAuth flow
  (loopback redirect, PKCE, `drive.file` scope) plus `Credentials` (token refresh);
  `remote/http.py` is a small blocking client on `http.client` used from worker threads.
- **Glue** — `downloader/remote.py::RemoteDownloadManager(api, RemoteTarget(store, folder_id,
  base_dir))` subclasses `DownloadManager` and replaces only what one attempt does. A job's `dest`
  is still the local path from the indexer; its position relative to `base_dir` is the position
  inside the channel's remote folder. Same-name, same-size files already there are not sent again;
  a same-name file of another size is replaced — except the file the manifest records for another
  message (`recorded`, left there under another layout): it is neither taken nor replaced, and
  the new file goes next to it. An error with `retryable = False` (storage full, a daily
  limit, access revoked) ends the run: the job that met it fails with it, no other job
  starts (the ones under way finish as they can), the jobs not started are neither done nor
  failed, and `manager.stopped` holds the text; `App.download` turns it into one line,
  `DownloadOutcome.stopped` ("The uploads were stopped: … N of M files were sent; the other
  K were not."), printed once and shown by `outcome_text`, and the flows offer no retry. A
  `RemoteRefusedError` (one file refused) fails its job at once, without retries.

  How `gdrive._error` reads Drive's answers, after the "Resolve errors" guide of the Drive
  API (developers.google.com/workspace/drive/api/guides/handle-errors): `storageQuotaExceeded`,
  `teamDriveFileLimitExceeded`, `activeItemCreationLimitExceeded`, `dailyLimitExceeded` (and
  Google's generic `quotaExceeded`) are limits of the account, the shared drive or the Cloud
  project → `RemoteQuotaError`, whose text names the limit and says it is Google's;
  `insufficientFilePermissions`, `appNotAuthorizedToFile`, `numChildrenInNonRootLimitExceeded`,
  `myDriveHierarchyDepthLimitExceeded`, `teamDriveHierarchyTooDeep` concern one file or folder
  → `RemoteRefusedError` (`retryable` stays True: the run goes on); 401 and `authError`,
  `accessNotConfigured`, `insufficientPermissions`, `forbidden` → `RemoteAuthError`;
  `rateLimitExceeded`, `userRateLimitExceeded` (403 or 429) and 5xx are backed off and retried.
  `tests/drive/drive_fakes.py` answers any of them (`fail_next(..., "403:<reason>")`).
- **Local source** — the bytes of an upload are an `AsyncIterator[bytes]`; where they come from
  is the only thing that differs for a file that is already on this computer.
  `downloader/remote.py::local_sources(entries, manifest, channel_dir)` finds the entries that
  tgdl itself downloaded: the manifest holds a local record of that message (no `remote_id`,
  status done, the message's `unique_id` and size when the record has them), no record of
  another message names the same path (compared ignoring case), and that path holds a regular
  file of exactly `entry.size` bytes. A file that merely lies at the entry's path is never
  taken: it may be another message's file left by an older layout. A channel keeps one record
  per message, so an upload replaces that message's local record; the local records of the
  files not sent yet stay, which is what a channel half-way to the drive sends from the disk.
  The manager gets them as `local={job key: LocalSource(path, size, mime_type, modified)}`. For such a job `_attempt`
  checks the file again, skips `get_message` and feeds `store.upload` from
  `read_local_file(path, size)` (1 MiB reads in a thread) instead of `read_file`: same resumable
  session, same MD5 check, same record, no Telegram request. A copy that is no longer complete,
  or cannot be read, is dropped from `local` and the file is streamed; the file itself is only
  ever opened for reading. `streaming=False` (stock TDLib) lets a run send the local copies and
  fail the other jobs with a reason; `App._remote_manager` raises `PATCHED_TDLIB_HELP` only when
  the library cannot stream and nothing is local. `App.local_sources(data, entries)` and
  `await App.streams_from_telegram()` are what the download page and `download --yes` use to say
  how many files come from this computer, and how many are streamed or cannot be sent.

State: the manifest is the only local trace of an upload (`ManifestRecord.remote_id`, `md5`,
top-level `remote = {provider, folder_id, folder}`), so in drive mode `App` derives entry statuses
from it (`_apply_remote_status`), records each upload as it finishes (`_record_upload`, saved at
most every 15 s and at the end) and verifies against the drive's listing (`verify_entries`).
`ChannelData.drive` is true when the session asked for the drive (`--drive`, `destination`) or the
channel's manifest already has a remote `folder_id` or `provider`. Secrets live in `data/drive/`
(`client_secret.json`, `token.json`).

The channel's folder: `App.drive_folder(data)` is the created folder's path, else the path the
user chose (`remote.wanted`, set by `App.set_drive_folder` — the *Drive folder* page of the
channel flow, asked once before the first upload, or `--drive-folder`), else
`default_drive_folder` = `drive_folder`/<channel title>. `_remote_target` creates it with
`ensure_path` on the first upload and stores `folder_id`; from then on the id is what counts, so
the folder can be moved or renamed on the drive and `set_drive_folder` refuses another path.
`wanted` survives `Manifest.forget_remote` (folder deleted on the drive: created again at the
chosen path), and so do `provider` and the old path as `lost`: a channel whose folder is gone is
still a drive channel (`_with_destination`, `read_channel`), whatever the interactive flows do
after it (`set_drive_folder` keeps both), until `_remote_target` makes a new folder. Interactive
runs and `download --yes` forget and send again (`_check_remote_folder`); sync never does:
`load_channel(keep_drive_folder=True)` makes `_check_remote_folder` raise `DriveFolderGoneError`
(the folder is gone, or was forgotten and not made again) without changing anything, and
`_DriveState.keep_folder` makes `_remote_target` raise it rather than make a folder. The channel
fails that round; restoring the folder from the trash is enough for the next one.
Two channels never share a folder (`drive_folders_in_use`, `_remote_folder_taken`).
`App.set_default_drive_folder` writes only `drive_folder` to `config.json` (`save_drive_folder`).

**A new layout on the drive** (`ops/reorganize_remote.py`, `app/drive_moves.py`). The drive
counterpart of `ops/reorganize.py`, for the files of a drive channel after the strategy or the
arrangement changed:

- `plan_remote_moves(entries, manifest, channel_dir) -> list[RemoteMove]` — one
  `RemoteMove(msg_id, remote_id, src, dst)` (POSIX paths inside the channel's folder) per entry
  whose record, by message id, has a `remote_id`, the entry's size and another path. Paths that
  would leave the channel's folder (absolute, `..`, the `.tgdl` folder) are refused. A
  `remote_id` that more than one record claims (a manifest damaged by an older version) is
  never planned: `recorded_twice(...)` (`App.drive_recorded_twice`) returns those moves, and
  the confirmation page and the result (`RemoteMoveReport.recorded_twice`) say "N files are
  recorded twice and … left where they are". Verify does not separate such records when they
  also share the path (both pass), which is what the older version wrote. Nothing is asked
  from the drive.
- `await apply_remote_moves(store, folder_id, moves, manifest, *, strategy, on_progress,
  should_stop, save_interval) -> RemoteMoveReport(moved, missing, failed, not_tried,
  empty_folders, error)` — one file after the other, ordered so that a file leaves a name
  before another one takes it (files that trade places are fine: Drive allows two files of one
  name). Per file: the destination folders are created (`ensure_folder`), the fresh listing of the
  destination is consulted (the file already there → only the record is updated; the name held by
  a file that is not about to leave → `failed`, nothing overwritten), `store.move` is called, and
  only then the record gets its new `path` and `strategy`. `RemoteNotFoundError` → the record is
  dropped and the move reported in `missing`; any other `RemoteError` → `failed`, record untouched.
  A `RemoteRefusedError` fails that file only.
  The run ends early (`error`, `not_tried`) on an error with `retryable = False`, or after three
  files in a row ended in `RemoteUnavailableError`. The manifest is saved every `save_interval`
  seconds and in a `finally`, so it matches the drive after any interruption but a cancellation
  (second Ctrl+C): the request under way then finishes in its worker thread after the save, so
  that one file may already be at its destination (`apply_drive_moves` notes it; the next run
  finds the file there and only updates the record). It never raises `RemoteError`.
- Emptied folders are **never removed**, not even to the trash: with the `drive.file` scope a
  listing shows only what tgdl created, so a folder that looks empty may hold files or folders
  the user put there, and a folder in the trash takes everything in it along (Drive deletes
  the trash after 30 days). After the moves, each folder a moved file was in — then its
  parents, deepest first, never the channel's folder — is listed afresh; one with no file and
  only such folders in it looks empty, and the topmost of those are named in `empty_folders`
  for the user. No code of tgdl can put a folder in the trash: the store has no method for it,
  `GoogleDrive.trash` reads the item's type first and refuses a folder, and the fake server
  fails every test of `tests/drive` in which a request trashes one (`FakeDrive.folders_trashed`).
- `GoogleDrive.move` is one `PATCH /drive/v3/files/{id}?addParents=<new>&removeParents=<old>` with
  body `{"name": …}` (query and body parts only when they change something). `parent_id` is the
  folder the caller saw the file in; without it, after a refusal, a lost answer or a transient
  failure the client reads the file (`GET …?fields=…,parents,trashed`) and decides from what is
  really there, so a move is never repeated blindly; the answer of an accepted request carries the
  file's parents and is checked against the destination as well. 404 or `trashed` →
  `RemoteNotFoundError`.
- `App.plan_drive_moves(data, index)`, `await App.apply_drive_moves(data, index, moves)` (progress
  bar; Ctrl+C once stops after the current file, twice cancels; entry statuses refreshed) and
  `App.drive_misplaced(data)` (files under another layout, shown on the channel page) live in the
  top layer `AppDriveMoves`. The local `plan_reorganize` / `apply_reorganize` are unchanged and
  the channel flow picks by `data.drive`.

Tests (`tests/drive/`) run the real HTTP client against `drive_fakes.FakeDrive`, an in-memory
Drive + token endpoint behind a local HTTP server with scripted failures. Its `files.update`
handles `addParents` / `removeParents` (a file keeps exactly one parent unless
`strict_parents` is off, the folder it enters must exist), renames and the trash, answers
`parents` / `trashed` only when `fields` asks, and `FakeDrive.calls(method, prefix)` returns the
query and JSON body of each request. Like Drive, an item is trashed explicitly or through a
trashed parent folder (`is_trashed`), and items added with `by_user=True` model what the user put
there on the website: with `drive.file` they are missing from listings and answer 404. A request
that puts a folder in the trash is recorded in `folders_trashed` and fails the test when the fake
is closed.

## Store and ops (store-ops)

- `config.py`:
  ```python
  @dataclass
  class Settings:
      api_id: int; api_hash: str
      root: Path                  # project root (tgdl-py/)
      data_dir: Path              # root/data  (tdlib db: data/tdlib/db, files: data/tdlib/files, logs: data/logs)
      export_dir: Path            # default root/export
      tdjson_path: Path | None = None
      concurrency: int = 4
      retries: int = 3
  def load_settings(root: Path | None = None) -> Settings
  ```
  Credentials: env `TGDL_API_ID`/`TGDL_API_HASH` → `root/config.json` (`api_id`, `api_hash`,
  optional `export_dir`, `tdjson_path`, `concurrency`) → legacy `../config.json` (`apiId`,
  `apiHash`). Missing → `ConfigError` with a clear English message.
- `log.py` — `console` (shared; a `SafeConsole`, a `rich.console.Console` that takes control
  characters out of the text it prints), `setup_logging(log_file: Path | None, verbose=False)`,
  `session_log_path` (`data/logs/session_<YYYYmmdd-HHMMSS>_<pid>.log`: sorted by time, one per
  process) and `prune_session_logs(logs_dir, keep, current)`, which `App.start_logging` runs with
  the `log_keep` setting (default 100, 0 keeps all): only names of `SESSION_LOG_NAME` are ever
  deleted, never the current log.
- `safetext.py` — `printable(text)` and `one_line(text)`: text from outside without what would
  drive a terminal (see the UI rules below). `has_lone_surrogate(value)`: JSON read back that
  holds half a surrogate pair (`"\ud83d"`), which no file, path or terminal can take; the
  loaders of `config.json` and of the `.tgdl/` files treat it as damage.
- `store/layout.py` — `channel_dir(settings, chat_id) -> Path` (= `export_dir/<chat_id>`, same as
  Node), `meta_dir(channel_dir) -> Path` (= `channel_dir/.tgdl`). `short_name_of(path)`: on a
  Windows volume with 8.3 names, `ANNUAL~1.PDF` opens `Annual report.pdf`; such a path is
  another file, so `disk_status` counts it as missing and the downloaders never write it
  (`downloader.manager.refuse_short_name`). Code that writes or deletes a file by its
  indexed path must do the same.
- `store/cache.py` — `MessageCache(meta_dir)`: `load() -> tuple[ChannelInfo | None, list[Message]]`,
  `save(info, messages)`, `max_id`, `merge(old, new) -> list[Message]` (by id, newer wins). Lets
  re-runs fetch only new messages.
- `store/manifest.py` — `Manifest` (JSON at `meta_dir/manifest.json`): records per message id
  `{path (relative to channel dir), unique_id, size, status, strategy, updated_at}`;
  `load(meta_dir)`, `save()`, `record(entry)`, `get(msg_id)`, `strategy`.
- `store/catalog.py` — exports of an `IndexResult` (+ all messages): `export_markdown`
  (`INDEX.md` tree with status), `export_json`, `export_csv`, `export_sqlite` (SQLite with an
  FTS5 table over text, captions, file names and folders), `search(export_dir, query, chat_id=None)
  -> list[SearchHit]` across channel catalogs. `export_all(..., formats)` runs them; format
  `html` is the offline copy below. A downloaded file where `INDEX.md`, `index.json` or
  `index.csv` would go (an index entry, or a manifest record from an earlier version) stops that
  export before it writes (`ExportError`, an `AppError` for the app). `ExportStopped`: an
  export asked to stop (the offline copy checks `should_stop` before every page).
- `store/exports.py` + `app/exports.py` — exports kept up to date. `AppStore.export(data, index,
  formats, media_filter)` records, in `.tgdl/exports.json` (`ExportRecords`), each of `INDEX.md`,
  `index.json`, `index.csv`, `CHANNEL.html` it wrote (`remember_exports`): the file's SHA-256
  as written, the strategy, `follows_channel` (it was the channel's own: `manifest.strategy`,
  else the best ranked), the `MediaFilter`, and `manifest_digest` (every record's path, file,
  size, status and drive id, the channel's strategy and drive folder; not the times).
  `AppIndexing.record` overrides `AppStore.record` (so every caller, no flow changed):
  after the manifest and the catalog, `refresh_exports` makes again each recorded export whose
  `manifest` differs from the manifest's digest now — after downloads, uploads, moves (local
  or on the drive), never when nothing changed —, with its own types and strategy (the
  channel's own when it `follows_channel`), on an index made by `build_index(…, quiet=True)`
  (no session state touched: a drive channel's `_DriveState.strategy` stays). A file that is
  gone is not made again; one whose bytes are not the recorded ones is the user's (one line,
  record dropped); an export without a record (an earlier version) is never touched. Only a
  process that holds the library lock refreshes (`store.lock.holding`); errors are one line
  (`screen.note`), the run goes on. Ctrl+C: the refresh is synchronous (the event loop does not
  run), so `Interrupts.at_once` takes the press in the signal handler and sets a flag looked at
  between exports and between pages; the press goes no further, and what was not made is made
  by the next `record` (its record still has the old digest). The refresh runs inside
  `record`, before `end_channel`: a `channel` hook sees current exports. Setting
  `refresh_exports` (default true). Cost on 50 000 posts: 0.15 s to see nothing changed;
  index 1.6 s, md/json/csv < 0.5 s each, offline copy 8–10 s.
- `store/html_archive/` — the browsable offline copy of a channel (see "Offline copy").
- `ops/integrity.py` — `verify(entries) -> IntegrityReport` (ok / partial / missing; updates statuses).
- `ops/reorganize.py` — `plan_moves(entries, manifest, channel_dir) -> list[Move]`,
  `apply_moves(moves) -> MoveReport` (creates dirs, removes emptied dirs). Used when the user
  switches strategy after downloading.
- `ops/reorganize_remote.py` — the same for files on a cloud drive: `plan_remote_moves`,
  `apply_remote_moves` (see "A new layout on the drive").

### Offline copy — `tgdl.store.html_archive`

Static HTML pages that show the channel's posts as they were, readable from the disk in any
browser: export format `html` (`tgdl export CHAT --format html`, part of `all`, and a choice of
the channel page's export). Once made, it is kept up to date like `INDEX.md` / `index.json` /
`index.csv` (`store/exports.py`, above).

- `export_html(result, channel_dir, messages, info, title, *, generated_at=None) -> Path` (the
  entry page) = `locate_files` + `stream_archive` + `write_archive`. `stream_archive` gives an
  `ArchiveStream`: every page name first (all planned in `_Builder.__init__`, the parts of long
  hashtag and topic lists included), then the pages built one at a time (`iter_pages`), then the
  entry page; `write_archive` writes each as it comes, so the copy is never all in memory
  (`build_archive` collects the same pages into an `Archive`, for tests and small uses). The
  largest page is the search page: its JSON is made one post at a time (`search_data`) and its
  fold table is written with ASCII escapes (rare marks of every script would make the whole
  page a string of 4-byte characters). Measured on 50 000 synthetic posts (Windows, Python
  3.14; 16 700 files, 300 hashtags, 75 MB of pages): peak private memory 145 MB above the
  loaded data (208 MB when every page was held until written), 10.8 s for the first export
  and 8.5 s for one with nothing changed.
- `files.locate_files(index, channel_dir, manifest) -> {msg id: FileLocation}` (I/O): complete at
  the entry's path → `LOCAL`; complete where a local download recorded it (an earlier layout) →
  `LOCAL` there; a manifest record with `remote_id` and the entry's size → `DRIVE`; incomplete →
  `PARTIAL`; else `MISSING`. Paths that are not plain components inside the channel folder are
  never used. A message without an entry of its own whose file has the unique id of an entry
  (posted again) shows that entry's file. A message the index leaves out (a type or selection
  not asked for) whose file the manifest records is `LOCAL` where it was recorded (complete) or
  `DRIVE`, so that its post does not call a downloaded file "not downloaded".
- `build.build_archive(info, messages, index, locations, *, title, remote, generated) -> Archive`
  is pure and deterministic: same input, same text. Dates are UTC with English names; the
  `generated` line of the entry page is the only thing that depends on when it ran. Messages
  come from the history (an entry's copy may carry an album's caption); an album (consecutive
  messages with one `album_id`) is one post.
- `files.write_archive(channel_dir, archive)` writes each page atomically (`atomic_write_bytes`)
  and only when its bytes changed (the SHA-256 of every page is kept in `archive.json`, so an
  unchanged run reads nothing back). When no page changed, the entry page keeps the `generated`
  line it has (`_same_but_when`: the bytes but that line are the same), so a run with nothing
  changed writes no file, `archive.json` included: the list is written before the first page
  that changes (`list_first`: pages not yet found unchanged without a digest), or at once when a
  page is new, and at the end only when its bytes differ. `CHANNEL.html` is replaced only when it carries the
  archive's `generator` meta (`tgdl html archive <version>`, any version); a downloaded file
  at `CHANNEL.html` or inside `.tgdl/html` stops the export (`ArchiveError`, an `AppError` for
  the app) before anything is written. Stale pages
  are removed only when `archive.json` of the previous run lists them (when it is missing or
  unreadable: the pages the folder holds), the name is a page name (no folder, `.html`), the
  path is a regular file directly in `.tgdl/html` and it carries the `generator` meta (a list
  edited by hand cannot name a file tgdl did not write); the list is
  written with the new names before the pages, so an interrupted run leaves nothing unlisted.
  Before writing, the temporary files a killed run left (`atomic_write_bytes`'s
  `.<name>.<pid>.tmp`: `.CHANNEL.html.<pid>.tmp` in the channel folder, `.<page>.<pid>.tmp` and
  `.archive.json.<pid>.tmp` in the pages folder; `INDEX.md`, `index.json` and `index.csv` do the
  same for theirs) are removed by `store/leftovers.py::sweep`: whole names of those patterns, in
  those folders only, regular files, of a process that is not this one and is gone.

Layout on disk:

```
<channel>/CHANNEL.html                 entry page: summary, where the files are, pinned posts,
                                       posts by month, sections, topics, hashtags
<channel>/.tgdl/html/YYYY-MM[-N].html  posts: whole months packed up to POSTS_PER_PAGE (200),
                                       a longer month split in parts; previous / next
                    contents.html      the strategy's table of contents (when it has one)
                    folders[-N].html   the folder tree, ROWS_PER_PAGE (500) files a page, each
                                       file linked to the file and back to its post (#f<msg id>)
                    tags.html, tag-<sha1 of the tag>[-pN].html   hashtags and their posts
                    topics.html, topic-<id>[-pN].html            forum topics and their posts
                    search.html        the only page with a script; its data is a JSON block
                    archive.json       the pages written and their SHA-256
```

Pages live in tgdl's own folder: no strategy or arrangement folder can take the name, the
channel folder keeps showing the downloaded tree, and cleanup never runs where the user keeps
files. Post anchors are `m<message id>` (every message of an album has one); a link to a post of
this channel (`t.me/<username>/<n>`, `t.me/c/<id>/<n>`, read with `tgdl.sources.parse_source`)
that is in the copy becomes a link to that anchor.

Escaping (`markup.py`; every value reaches a page through it):

- text content: `esc` / children of `tag(...)`, which escapes whatever is not `Markup`;
  `clean` first replaces C0/C1 controls (but tab and line feed), lone surrogates and U+FFFE/FFFF
  with U+FFFD; post text is shown with `white-space: pre-wrap` and `dir="auto"`;
- attribute values: keyword arguments of `tag` / `void`, double-quoted and escaped; `on…`,
  `style`, `srcdoc`, `srcset`, `formaction`… are refused, and a `Markup` value is a `TypeError`;
- URLs: `href` / `src` take only a `SafeUrl`, made by `external_url` (schemes `http`, `https`,
  `tg`, `mailto`, read like a browser: tabs and line breaks dropped, controls and spaces around
  stripped, case ignored; `http(s)` needs `//` and a host; the result is percent-encoded ASCII),
  `file_url` (each path component percent-encoded with `quote(safe="")`; `..`, `.`, separators
  and controls refused), `page_url` / `anchor_url` (generated names and ids only) and the
  Telegram / Drive builders (username / file-id characters only). A target that is not allowed
  is shown as text ("link not kept: …"); a link text that looks like another address than the
  target is followed by the real target; external links have `class="ext"` (↗) and
  `rel="noopener noreferrer"`;
- downloaded files: linked, and shown as a picture or with a player, only when the real
  extension of the file on the disk is in `build.DIRECT_TYPES`, an allow-list (pictures, the
  players' formats, PDF, plain text, `zip`/`gz`/`tgz`/`tar`, Office's `doc(x)`/`xls(x)`/
  `ppt(x)`, `epub`): types every browser in use maps by its own tables, without the content,
  and shows or hands to the system without running anything. Its comment says why it is an
  allow-list and what an extension must meet to be added. Any other downloaded file is its
  name, size and folder (`_FileView.folder`, `open_from_folder`: the path inside the channel
  folder in a `<code>`, and a fixed sentence); checked in Edge and Firefox (the report of the
  final follow-ups has the measurements);
- file and folder names: `name_text` also turns direction and line marks into U+FFFD, names are
  in `<bdi>`, and the type badge comes from the real extension;
- the search data: `json_block`, a `<script type="application/json">` block (never executed)
  with `<`, `>`, `&`, U+2028 and U+2029 written as `\uXXXX`; the script reads it with
  `JSON.parse` and builds results with the DOM (`textContent`, no `innerHTML`), checking the
  page names it links to. Folding (`html_archive/fold.py`): every post is shipped with its text
  folded by `tgdl.indexer.text.fold` itself (`[page, id, date, text, folded]`), and the block's
  `fold` table, made from that same function (`fold_table`: each character whose fold is not
  itself; `search_table` keeps the characters of the folded texts and those whose fold uses
  only them), is all the script folds the query with: one lookup per code point, then the words
  between spaces (`foldText`; the browser's `normalize` / `toLowerCase` are never used). The
  fold is the same character by character, which `tests/store_ops/test_html_search_fold.py`
  checks on random text over the whole table, with `js_fold`, a transcription of `foldText`
  whose source the test finds verbatim in `SCRIPT`. Highlighting folds the shown excerpt with
  the same table.

No channel text is written into CSS, a script, an element or attribute name, an id, a class or a
page name. Entities (`text.render_text`) are applied on UTF-16 offsets, clamped and widened to
whole characters; overlapping entities are closed and reopened so the result is always well
formed, a link is never opened inside a link, and kinds it does not know are plain text.

Content-Security-Policy (a `<meta>` on every page, right after the charset):

```
default-src 'none'; img-src 'self' file:; media-src 'self' file:; style-src 'sha256-…';
base-uri 'none'; form-action 'none'                                  (post pages)
default-src 'none'; style-src 'sha256-…'; base-uri 'none'; form-action 'none'   (other pages)
default-src 'none'; style-src 'sha256-…'; script-src 'sha256-…'; base-uri 'none';
form-action 'none'                                                   (search.html)
```

The style and the search script are inline and allowed by the hash of their exact text, which
works from `file://` in every browser (where `'self'` has no reliable meaning); pictures and
players load downloaded files through `file:` (and `'self'` when the folder is served over
HTTP). Nothing else may load: no connection, font, frame, object or worker; navigation by a link
the user clicks is not affected. `<meta name="referrer" content="no-referrer">` on every page.

## Selection — `tgdl.selection` (selection)

What to download, as a value. The module is pure — no terminal, no TDLib, no I/O; it imports
`tgdl.models`, `tgdl.safetext` and three pure helpers of the indexer (`text.fold`,
`tags.entity_hashtags` / `normalize_tag`, `enrich.propagate_album_captions`) — so every command
can share it. `tgdl download` builds a `Selection` from
its options; a command that syncs channels and one that downloads a post by its link are meant
to reuse it, so the names below are a contract: add to them, do not change them.

```python
SERVER_SHIFT = 20
def post_number(message_id: int) -> int      # Message.id -> the number a message link shows

@dataclass(frozen=True, slots=True)
class Selection:
    since: datetime | None = None                # first moment accepted (naive = local time)
    until: datetime | None = None                # last moment accepted, inclusive
    messages: tuple[tuple[int, int], ...] = ()   # inclusive ranges of message numbers
    message_ids: frozenset[int] | None = None    # exact Message.id values; an empty set accepts nothing
    names: tuple[str, ...] = ()                  # patterns on the path inside the channel folder
    max_size: int | None = None                  # bytes; a file of unknown size (0) always passes
    topics: tuple[str, ...] = ()                 # --topic as typed, not looked up yet
    topic_ids: tuple[tuple[int, str], ...] = ()  # forum topics found: (topic id, name)
    tags: tuple[str, ...] = ()                   # hashtags, normalize_tag'ed (no "#", case-folded)
    pinned: bool = False                         # pinned posts only
    within: frozenset[int] | None = None         # Message.ids the four above accept (for_channel)

    @classmethod
    def of_messages(cls, ids: Iterable[int]) -> Selection   # exactly these Message.id values
    is_empty: bool                               # property; bool(selection) is `not is_empty`
    needs_history: bool                          # property: topics, topic_ids, tags or pinned set
    def for_channel(self, messages, info: ChannelInfo) -> Selection   # topics found, `within` made
    def unmatched(self, messages, info: ChannelInfo) -> list[str]     # a tag no post has, no pin
    def accepts(self, entry: Entry, out_dir: Path) -> bool
    def filter(self, entries: Iterable[Entry], out_dir: Path) -> list[Entry]   # order kept
    def describe(self) -> str    # since 2026-01-01 · messages 120-180 · name "*.pdf" · up to 2.0 GB

def parse_since(text: str) -> datetime       # YYYY-MM-DD (start of that day) or an ISO date-time
def parse_until(text: str) -> datetime       # YYYY-MM-DD (end of that day) or an ISO date-time
def parse_messages(text: str) -> tuple[tuple[int, int], ...]   # "250", "120-180", "120-180,250"
def parse_message_spec(text: str) -> tuple[tuple[tuple[int, int], ...], frozenset[int]]
                                             # parse_messages + "id:478150656" -> (ranges, ids)
def parse_name(text: str) -> str
def parse_size(text: str) -> int             # "500MB", "2GB", "1.5g", "1048576" (binary multiples)
def parse_topic(text: str) -> str            # a name, part of one, or a topic id (stripped)
def parse_tag(text: str) -> str              # "#Recipes", "recipes", "#tag@chan" -> "recipes" / "tag"
def find_topic(query: str, info: ChannelInfo) -> tuple[int, str]   # ValueError: none, several, no forum
GENERAL_TOPIC_ID = 1                         # the topic of a forum's messages without topic_id
```

- **Combination.** Every criterion that is set must hold; the values of one criterion are
  alternatives (any range, any name; `messages` and `message_ids` together are one criterion).
  `Selection()` is empty and accepts everything. `since` after `until` raises `ValueError` when
  the selection is built. Variants are made with `dataclasses.replace`.
- **Dates** are compared with `Message.date` as moments: a bound without a time zone is local
  time, one with an offset is honored. `parse_until("2026-01-31")` is 23:59:59.999999 of that
  day, so the whole day is included. `by_date` names its folders after the UTC month, so a file
  sent around midnight at the turn of a month can be selected by a local date and stored under
  the neighbouring month.
- **Message numbers.** `Message.id` is TDLib's id: for a message that exists on the server, the
  server's number shifted left by 20 bits; that server number is what a message link shows
  (`t.me/c/1234/456` is post 456, `Message.id` 456 << 20). A number N in `messages` matches the
  message whose post number is N, whatever N is: `1048576` is post 1048576, never post 1 (whose
  `Message.id` is 1048576). An id that is not a multiple of 2**20 — a message that only exists
  locally, a history written by another tool — has no post number and is matched by the id
  itself. `message_ids` (`of_messages`) holds exact ids and nothing else: it is what a caller
  that already has the messages uses, and what `id:N` on the command line fills
  (`parse_message_spec(text) -> (ranges, ids)`, the type of `--messages`; `parse_messages`
  reads numbers and ranges only). `describe()` writes an exact id as its post number when it
  has one and as `id:N` otherwise.
- **Names** see the entry's path relative to `out_dir` with `/` between its parts, compared
  as the tree picker's search compares names: `fold` (accents, case, Unicode composition and
  runs of spaces do not count) of each part, on the pattern and on the path. Without `*` or `?`
  a pattern matches when the path contains it; with them it is a glob (`*` any text, `?` one
  character other than `/`, nothing else special — names are full of brackets) on the whole
  file name, or, when the pattern has a `/`, on the path from a folder boundary to its end
  (`material/*.pdf` matches `material/x.pdf` and `S1/material/x.pdf`, not
  `S1/xmaterial/x.pdf`). A leading `/` anchors either form at the channel folder.
- **Sizes** are binary multiples, as `fmt_size` shows them; `describe()` writes them the same way.
- **Topics, hashtags, pinned posts** need the channel: `for_channel(messages, info)` returns the
  selection for one channel, and `accepts` raises `RuntimeError` for a selection that names
  them and was not made so (it never guesses). Callers: `ChannelFlowBase._loaded` (after a
  `LinkedPosts` made its selection, so a post link and `--topic` compose: the link's selection
  is `base` with the linked ids, `base` carries the typed topics) and `SyncFlow.check`; their
  `ValueError` becomes a `SourceUsageError` of that channel (`ChannelFlowBase.for_channel`: a
  single source exits 2, one of several fails alone, a sync round goes on).
  `find_topic`: a numeric value that is a topic id is that topic; otherwise names are compared
  with `fold`, an equal name wins, else the one name that contains the value; none, several
  (the error gives the ids, which settle it) or a chat that is no forum (`channel_topics`
  empty; a forum always has `General`, id 1, which holds the messages without `topic_id`) is a
  `ValueError` that lists the topics (names `one_line`d, cut, `repr`ed). A message *carries*
  a hashtag when `entity_hashtags` of its text has it, compared with `fold` — what Telegram's
  search finds when the hashtag is tapped; the album caption is spread as the indexer reads it
  (`propagate_album_captions`: a file without a caption of its own carries its album's), and a
  menu or header post that the indexer placed files under gives them nothing. Pinned: the
  message's `is_pinned` or `ChannelInfo.pinned_ids` (as the offline copy counts them), and an
  album counts when any of its messages is pinned.
- **A selection never changes indexing.** It filters entries that already exist: apply it to
  the result of `App.build_index`, never before. Paths, numbering, statuses, manifest records
  and exports of the files it leaves out are the same as without it.
- The parsers raise `ValueError` with a text for the user. In `cli.py`,
  `add_selection_options(parser)` gives a subcommand the eight options (the parsers become
  argparse types, so a bad value is an ordinary usage error) and `selection_from_args(args)`
  returns the `Selection`, or None when no option was given.
- `describe()` contains what the user typed and topic names from Telegram: print it as `Text`,
  or escaped.

### Free-space check — `tgdl.ops.space`

Measures; decides nothing. `local_space(entries, destination, *, staging=None, concurrency=1,
probe=None) -> SpaceReport` and `remote_space(entries, free, *, label, problem="") ->
SpaceReport` return the places that need room (`SpaceNeed`: `where`, `needed`, `free`,
`missing`, `temporary`, `remote`, `problem`) and how many files have an unknown size (they
count as 0). `SpaceReport.enough` is False only when a place is *known* to lack room; `short`
lists those places.

Where the bytes of a local download land depends on who downloads, and `App.space_report(data,
entries)` makes the same choice as `App._local_manager`:

- the parts reader (`downloader/local.py`, patched TDLib) writes straight to `<dest>.part` in
  the channel folder and continues an unfinished one: `staging=None`, and the folder's volume
  needs what is still missing of every file;
- TDLib's own downloader (`downloader/manager.py`) fills `settings.tdlib_files_dir` and the
  finished file is moved: `staging=` that folder. On the same volume the move is a rename and
  the volume needs every file once (its `.part` leftovers are thrown away, so nothing is
  deducted). On another volume the destination needs every file and the staging volume needs
  the `concurrency` largest ones (a `temporary` need); a destination that cannot be read is
  not known to be the staging volume, so that one is measured all the same;
- a drive channel needs the files' sizes in the account: `RemoteStore.account().free` (None =
  no limit). Only a drive channel asks the drive, and a quota request that fails is a `problem`
  (free space unknown), not an error. When the TDLib build cannot stream
  (`streams_from_telegram()` False) only the files of `local_sources` can be sent, so only
  they are counted.

The disk is read by `disk_volume(path) -> Volume(key, free)` on the nearest existing ancestor
(`key` is the device of the folder: equal keys, same volume); a volume that reports a total
size of 0 raises `OSError` like one that does not answer, so its free space is unknown, not 0.
It is looked up on the module at call time; `tests/conftest.py` replaces it for every test with
one roomy volume, so no test depends on the machine's disk, and the tests of the check install
their own volumes.

`ChannelFlow._download_flow` is the only caller: the summary page gets a *Free space* row and,
without room, a warning and a confirmation that defaults to "no"; in automatic mode it raises
`NotEnoughSpaceError` (an `AppError`: exit code 1, or `error: …` for that channel in a batch)
before anything is downloaded. `App.space_check` False skips all of it: it is the
`space_check` setting (`Settings.space_check`, key `space_check` of `config.json`, default
true) unless the run sets it (`download --no-space-check` sets it to False), so every flow,
the menu's batch included, honours the setting; the refusal text names both. The texts are
`space_text` and `space_warning` in `ui/flows/render.py`. Re-downloads started by *Verify*
(`verify --fix`) are not checked.

Known limits of the design ([docs/selection.md › Known limits](../docs/selection.md#known-limits)
says them to the user):

- `space_report` must know which downloader `_local_manager` will pick, so for a local
  download with `parallel_parts` > 0 it calls `supports_remote_read()`: opening the Download
  confirmation page starts the TDLib client, also in a session that used the cached history
  only.
- With TDLib's own downloader the bytes TDLib already holds of an interrupted download (in its
  files folder) are not credited and `.part` leftovers are not deducted: a resumed large
  download can be refused although it fits; `--no-space-check` / `space_check` is the way
  through.
- A drive channel is compared with `RemoteStore.account().free`, the user's own quota: files
  already on the drive but not yet recorded in the manifest are counted again, and a folder
  inside a shared drive is still compared with the user's quota.

## Sources — `tgdl.sources`, `tgdl.app.sources` (sources)

Where to download from. A source is what the user typed for `CHAT` (every command) or `SOURCE`
(`download`, several): a numeric id or part of a title — a *query*, resolved by
`AppBase.resolve_chat` as it always was — or a *reference*: an `@username`, a link to a chat, to a
post or an invite link. Only a leading `@`, a `t.me` / `telegram.me` / `telegram.dog` host (also
`<name>.t.me`) or the `tg:` scheme make a reference, so a title that looks like a username stays
a title.

Who decides what:

- **TDLib decides** what a link is and what it names. `getInternalLinkType` classifies the link
  (offline); then a public-chat link goes to `searchPublicChat`, a message link to
  `getMessageLinkInfo` (chat, message, `for_album`), an invite link to `checkChatInviteLink`.
  Any other kind is refused with TDLib's name for it (`normalize.link_kind`:
  `internalLinkTypeStickerSet` -> "sticker set"). A public-chat answer counts only for a text
  `tgdl.sources` read as a link to a chat: TDLib takes a username followed by anything it
  cannot read (`t.me/name/0`, `/+15`, full-width digits) for the chat itself, and a link that
  was meant for one post must not download the whole channel.
- **`tgdl.sources` (pure) decides** only what must be known without TDLib, or what TDLib's answer
  loses: that a text is a reference, its cleaned form (`Source.link`: blanks and `<>` dropped,
  `https://` added, host lower-cased, `telegram.me` / `/s/` / trailing `/` normalized); the
  username or private-chat number, for the offline commands; the post number, so that
  `--messages` contradicting the post link that is the only source is a usage error before
  anything starts (`messages_conflict`); `?comment=` on a link of any kind (TDLib resolves it to a message of the
  discussion group, silently another chat); `t.me/c/<number>` without a post (no TDLib link type;
  the number is the chat id). Options are read as TDLib's `HttpUrlQuery` reads them: a key as it
  is written, the first of a repeated one; a key it reads written in other letters (`?SINGLE`)
  makes the link one that only TDLib reads (`SourceKind.OTHER`). Hostile text: a reference is one word without control characters; more than
  `MAX_SOURCE_LENGTH` characters is refused; `shown()` makes typed or foreign text safe to quote
  in a message (control and direction characters replaced, and the invisible ones — a zero-width
  space, a word joiner, a byte-order mark inside the text, a joiner between ASCII characters —
  so that a text never looks like another one; what names need stays: joiners in emoji and other
  scripts, variation selectors, flag tags; cut at 80 characters) and the result
  is still printed as `Text` or escaped. It is the one place for that: the console's `printable`
  makes output safe for the terminal and leaves how names look alone; `shown_source()` (the lists of unusable sources, the
  errors that quote a link) also cuts the code of an invitation to its first four characters,
  since the code is a key to its chat.
- **`tgdl.app.sources` decides** the rules: `resolve_source(app, text, prefer_local=False) ->
  ResolvedSource(source, chat, post, listed)` raises `SourceUsageError` (exit 2: not something to
  download from), `SourceError` (exit 1: understood but not usable now) or `ChatNotFoundError` /
  `AmbiguousChatError`, each with one line. A user or bot found by username is refused unless the
  account has a conversation with it (as before, a private chat of the list is a valid source). A
  public chat outside the chat list is read without joining and `listed=False` makes the callers
  say so; a private link (`t.me/c/…`) to a chat outside the list without a username is a chat
  the account is not in (TDLib still knows one it has left) and says so, also when the message
  is missing. An invite link names its chat only when that chat is in the chat list:
  `chatInviteLinkInfo.chat_id` is also set for a chat the account can read without being in it
  (a public chat, or a private one for `accessible_for` seconds). Otherwise the message names
  the chat (its title) and says to join it in the Telegram app. **Nothing ever
  joins a chat**: `TdClient` sends only the requests of `tgdl.tdlib.client.REQUESTS` (the
  session, reading, files) and refuses any other before it reaches TDLib, whoever builds it (a
  `TdApi` method, a raw `invoke`, a name made at run time). `tests/tdlib/test_td_links.py`
  checks that none of them joins, leaves, sends or marks as read, sends such requests through
  the client to see them refused, and calls every public `TdApi` method.
- With `prefer_local` (`export`, `verify`, and `search --chat` through `downloaded_chat_id`) the
  channels on the disk answer first: `ChannelInfo.usernames` of the history cache for an
  `@username` or a public link, the number of a private link as the chat id. Otherwise they
  connect as for an unknown title.

`AppBase.resolve_chat(query, prefer_local=)` keeps its signature and meaning; for a reference it
goes through `AppBase.resolve_source` and prints its notes as dim lines (not in the chat list; "the
link is to post N; this command works on its whole chat").

Several sources: `resolve_sources(app, texts, base) -> SourcePlan(targets, unresolved)` resolves
all of them first and `merge_sources` makes one `Target` per chat (sources, linked posts, `whole`
when named as a whole: then the posts add nothing). A link whose post `--messages` leaves out,
now that Telegram said which posts are albums, is one unusable source of the plan, judged after
that union (a chat also named whole contradicts nothing); `Target.conflict(base)` is the same
judgement for the one source of a single-source download, where it is a usage error.

A linked post becomes `LinkedPosts(posts, base)` (`tgdl.sources`), which `ChannelFlow(only=...)`
takes besides a `Selection`: called with the history (`ChannelFlowBase._loaded`) it returns
`Selection` with `message_ids` = the posts plus the other messages of the albums the links stand
for (`Post.album_id`, from `Message.album_id`), within `base` (the command's selection options,
every one of which must hold). When it takes no file, `why_nothing` adds one line to the
selection's own (`_selected`): no file, not in the history, file type not chosen, `--messages` or
the other options, or no entry of its own in the index.

`ui/flows/download.py::download_sources(app, sources, DownloadOptions)` is `tgdl download`: one
source is one `ChannelFlow` as before (its errors are the command's); several are resolved, the
plan is shown (`ui/flows/sources.py`: `targets_table`, `unresolved_table`), and then with `--yes`
every chat runs in turn (`_download_each`: errors reported, summary table, exit 1 when anything
failed, 130 after Ctrl+C), without it the user confirms going on without the unusable ones and the
chats go through `batch_flow(app, chats, only={chat id: selection}, flow=...)`. `--drive-folder`
with several chats is a usage error. `sources_from_args` (in `cli.main`, before the App exists)
adds `--from-file` (`read_source_file`: `-` = stdin, needs `--yes` and a pipe — a terminal
(`stdin_is_terminal`) is a usage error; BOM, CRLF and UTF-16 with a BOM accepted; at most
`MAX_SOURCE_FILE_SIZE` bytes are read, and a larger file, one that is not text or that holds more
than `MAX_FILE_SOURCES` sources is refused) and drops repeated texts (`Source.key`).

The menu's chat choosers (`ui/flows/sources.py::choose_chat`, `choose_chats`) add *Paste a link
or @username*: a page (`ask_source` / `ask_sources`) that resolves what is typed, explains what
cannot be used and asks again; Esc or an empty answer goes back to the list.

## Keeping channels up to date — `tgdl.sync`, `ui/flows/sync*.py` (sync)

`tgdl sync` and the menu's *Update downloaded channels* fetch the new messages of the channels
already downloaded and download what came in, asking nothing.

- `tgdl/sync.py` — the rules as values and small functions over a channel's `.tgdl` folder, no
  App and no terminal: `StandingFilter`, `SyncState` (`load_state`/`save_state`/`set_paused`),
  `Mark`, `current_mark`/`default_mark`, `remember_choice`/`remember_outcome`/
  `remember_one_off`, `adopt`, `mark_after_round`, `finish_round` (`GIVE_UP_AFTER`),
  `unfinished_left`, `RunFilter`/`run_filter`/`new_files` (what one run takes), `SyncChannel`/
  `read_channel`/`sync_channels` (the channels, read offline), `without_history` (folders with a
  `sync.json` and no history cache: `--list` and every round name them, and a round fails while
  one is not paused), `parse_duration`/`format_duration`.
- `ui/flows/sync.py` — `SyncFlow(ChannelFlow)`, one channel in automatic mode: `check()` loads
  the channel (`HistoryMode.INCREMENTAL`, at the destination its files already have), builds the
  index with the channel's strategy and arrangement and says what is new; `download()` sends the
  new files through `ChannelFlowActions._download_flow` (free-space check, progress, manifest,
  catalog — the one download path), moves the mark and settles what is owed (`finish_round`,
  with the attempts `_own_failures` counts). It loads a drive channel with
  `keep_drive_folder=True` (a folder that is gone fails it, `DriveFolderGoneError`). `sync_round`
  runs channels one after the other; a failing channel never stops the round. `UnattendedAuth`
  refuses to log in.
- `ui/flows/sync_cli.py` — `tgdl sync` (`sync_command`): channels named offline among the
  downloaded ones (`tgdl.app.sources.downloaded_chat_id`: id, title, @username or link),
  `--list`/`--pause`/`--resume` (offline), one round, or `--every` (one round
  per interval until Ctrl+C; `sleep`/`clock`/`now` are injectable; the session is closed between
  rounds; a round that fails or finds tgdl busy is reported and the loop goes on).
  `cli.py` only registers the options and calls it (`cmd_sync`).
- `ui/flows/sync_menu.py` — the menu entry: `check()` of every channel that is followed and not
  paused, one page (`overview`), then `download()` of the channels left ticked.

**Where things live.** Per channel, `.tgdl/sync.json` (written atomically, unknown keys kept):

```json
{"version": 1, "paused": false, "mark": 478150656, "mark_date": 1765400000, "origin": "download",
 "filter": {"types": ["video", "pdf"], "names": ["*.pdf"], "max_size": 2147483648},
 "retry": [477102080], "attempts": {"477102080": 2}, "given_up": [476053504],
 "unfinished": [479199232, 480247808], "updated_at": "2026-12-14T21:03:10Z"}
```

- `mark` — the `Message.id` up to which the channel's content was offered; `origin` says who set
  it (`download`, `sync`, `history`). Sync takes the files of messages above it, plus `retry`.
- `filter` — the standing filter: the media types (`types`, `extensions`: a `MediaFilter`) and
  the standing selection options (`names`, `max_size`, `topics` as `[{"id": 12, "name":
  "News"}]` — the topics the download found, kept by id so a renamed topic stays chosen —
  and `tags`, both written only when set) of the channel's last download; `inferred: true` when
  deduced from the files already downloaded. Nothing else stores the media filter of a
  channel, so it lives here; the one-off options (`since`, `until`, `messages`, `pinned`) are
  never stored. A file without `topics`/`tags` reads as before; malformed ones make the state
  unusable (`problem`) rather than widen the filter.
- `retry` — files a download or a sync round chose and could not get: they are owed, so sync
  takes them although they are not above the mark. A download merges its failures into it
  (`remember_outcome`: owed before + failed now − downloaded now − gone from the history); the
  files a download's new standing filter does not take leave it when that download starts
  (`remember_choice(leaving=...)`, said by `_remember_choice`), since sync could never take them
  and they would be listed as owed for ever.
- `attempts` — per retry entry (`{"<message id>": n}`, absent = 0): the sync rounds in which
  its own download was tried and failed. `SyncFlow._own_failures` decides what counts: not a
  cancelled run, not one a drive limit stopped (`outcome.stopped`), not a file whose message
  Telegram could not be asked about (`_gone` tells `gone` from `there`; a connection or session
  error is neither), not — on the drive without a streaming TDLib — a file that is not on this
  computer; a refusal for lack of space never reaches the download. A round with options of its
  own counts nothing.
- `given_up` — files that reached `GIVE_UP_AFTER` (5) attempts (`finish_round`): `RunFilter`
  never takes them, the round says so once (a line of its block; `SyncReport.given_up`) and
  does not fail the channel for them; `--list` shows the count. A download that gets one takes
  it off (any download: `remember_outcome(one_off=True)` settles owed and given-up files
  without adding its own); one that fails it makes it owed again with no attempts.
- `followed: false` — only one-off downloads were made from the channel (rule 8): written by
  `remember_one_off` when a one-off starts on a channel with no `sync.json` and nothing
  downloaded (a channel downloaded before sync existed keeps rule 3); `pick_channels` and the
  menu leave it out as they leave a paused one, `--list` says "not followed" with the reason
  (`NOT_FOLLOWED`). `remember_choice` (a download that is not one-off) and `set_paused(False)`
  (`--resume`, which also writes down the rule 3 mark and says it) follow it again. Absent means
  followed.
- `unfinished` — the files the last ordinary download chose and did not get to: written as all
  of its files by `remember_choice`, replaced at its end by `outcome.not_started` when it was
  cancelled and by nothing when it was not (a kill or a crash leaves them all). Not owed (a
  stop is the user's decision); `unfinished_left` counts those still not downloaded, which
  `SyncFlow.check` (a notice, `stopped_text`) and `--list` (`list_notes`) say. One-off
  downloads leave it alone.
- Not repeated here: the strategy (`manifest.json` `strategy`, chosen by `choose_strategy`), the
  arrangement (`arrangement.json`), the destination (`manifest.json` `remote`: a channel with a
  `provider` — kept when its folder was found gone — or a
  `folder_id` syncs to the drive, whatever the session's default).

**Who writes them.**

- `ChannelFlowBase._remember_choice`, called by `_download_flow` once the choice is final —
  after the confirmation (and the free-space check), right before `App.download` — for every
  download (channel page, tree, batch, several sources, `download --yes`; not when declined,
  nothing pending, or a selection that matched nothing) → `sync.remember_choice`: mark = newest
  message of the history the run works from (never backwards), filter = the flow's
  `media_filter` plus `only.names`/`only.max_size`/`only.topic_ids`/`only.tags` when the
  download is `only` (auto mode, or the page's preselection untouched), `unfinished` = the
  run's files. Written before the first file, so a crash, a kill or a failing manifest save
  cannot leave the old mark (the next sync would take what the user had just left out).
  `ChannelFlowBase._remember_download`, at the end of `_download_flow` (finished, with
  failures or cancelled after it started) → `sync.remember_outcome`: what is only known at
  the end — the run's `outcome.failed`, merged into the retry list, and the files a cancelled
  run did not start (`unfinished`). A download that is a one-off `only` (`is_one_off`: dates,
  `--messages`, a linked post's `message_ids`, `--pinned`) writes no mark and no filter: only
  `remember_one_off` (rule 8) and the settling of owed and given-up files. *Verify*
  re-downloads do not go through them.
- `SyncFlow`: `adopt` (first sync of a channel without `sync.json`, before anything is fetched:
  rule 3's mark — the newest message of the cached history, never below the newest downloaded
  file — and the kinds of files already downloaded; a dry run writes nothing) and
  `finish_round` (rule 4: after a run with the channel's own filter the mark moves to the newest
  message of the round's history, failures or not, and the files the round selected and did not
  get become the retry list; a run with options of its own moves nothing and adds nothing; retry
  ids that are downloaded or gone are dropped). The history cache keeps deleted messages, so after a failure
  `SyncFlow._gone` asks Telegram (`get_message`) which failed files no longer exist or have no
  file: those count as gone, not as left to download. `SyncFlow._remember_choice` and `_remember_download` are no-ops.
- `sync_cli`: `set_paused`, and `adopt` when `--resume` follows a channel that was not followed.

A dry run also puts back `messages.json` and `manifest.json` as they were before the load.

A `sync.json` that is there but cannot be used (`SyncState.problem`: not JSON, a mark that is
not a message id, a filter with a file type this version does not know, a later format) is not
a channel that never synced: sync fails the channel with the reason and never writes over the
file (`--pause`/`--resume` refuse too); a download from the channel page writes it anew.

**One tgdl at a time** — `store/lock.py`. TDLib's database serves one process. `AppBase.api()`
calls `lock_session()` before it creates the client (and `close()` gives it back); `sync_once`
and `import-session` call it first thing. The lock is `data/tgdl.lock`: an OS lock
(`msvcrt.locking` on one byte far past the end of the file on Windows, `flock` elsewhere) on an
open file, so it ends with the process however the process ends and cannot go stale; the file
carries one line of JSON about the holder (`pid`, `command`, `started`) for the message of
`AlreadyRunningError` (`EXIT_BUSY` = 3). Within one process `hold`/`drop` count, so the process
never blocks itself. Where no lock can be taken at all the answer is "free": the lock is a
courtesy on top of TDLib's own guard.

The same lock keeps the writers that need no Telegram away from a running sync (a scheduled
`tgdl sync` downloading into a channel folder while the menu, opened offline from the cached
history, rewrites it): `App.library_lock()` (a context manager; nothing when the session holds
the lock already; `hold`/`drop` count, so a session started inside keeps it) and
`App.claim_library()` (`lock_session` kept until `close()`, for a command). Both raise
`LibraryBusyError` (an `AlreadyRunningError`: exit code 3, "Another tgdl is working in this
library right now (…): try again when it ends."). Users: `writes_channel`, the decorator of
`ChannelFlowActions._download_flow`, `_tree` (choosing and arranging), `_post_action` (verify
with its delete-and-download, export, moving to a layout) and `_drive_folder_page` — it does
nothing and says so when the lock is taken; `cli._load_index` (`export`, `verify`);
`sync_cli.manage` for `--pause`/`--resume` (so a pause never loses a write against a round that
is finishing). Readers (`search`, `sync --list`, the read-only views) take nothing.

## Library status and doctor — `tgdl.library`, `tgdl.doctor`, `ui/flows/status.py`, `ui/flows/doctor.py` (status)

`tgdl status` says what is downloaded, `tgdl doctor` whether the installation can work. Both
read the disk only: no network (`doctor --online` aside), no session lock, nothing written.

- `tgdl/library.py` (no App, no terminal): `read_library(export_dir) -> Library(channels,
  problems, hidden)`; `read_channel(folder) -> (ChannelStatus | None, [FolderProblem])`.
  Per channel it lists `.tgdl` once (sizes and times), reads the manifest with
  `Manifest.read`, the sync state with `sync.load_state` (both open their file through
  `store.layout.open_settled`, which tries again for a moment when Windows refuses it: it does
  while another tgdl replaces the file) and the history cache with
  `MessageCache.head` — the format, `saved_at` and the channel info, which `save` writes before
  the messages, so only the beginning of the file is parsed (the whole file only when the
  members come in another order, and never more than `HEAD_LIMIT`, 32 MB: past it the head is
  not known). A folder that is not a readable channel is a `FolderProblem`
  (`ProblemKind`: not a channel, no metadata, broken manifest, broken history, newer version,
  unreadable), never an exception and never skipped. `ChannelStatus.sync` mirrors `tgdl.sync`
  (`SyncMode`: active, paused, not followed, never synced, nothing downloaded, no history,
  unreadable), with `retry`, `given_up`, `followed` and `unfinished` (`sync.unfinished_left`
  against the manifest); downloaded means `sync.downloaded_ids`. `volume_usage` groups the channel folders by `space.disk_volume`
  (looked up at call time, as the tests replace it). `channel_details` adds what needs the whole
  history (`summarize_history`: not downloaded, of the standing filter's kinds — its size limit,
  topics and hashtags applied, the topics and hashtags through `Selection.for_channel` as sync
  applies them; its name patterns need the index and are not — what a round takes, decided by
  sync's own `run_filter` and `RunFilter.takes_message` (mark, owed, given up), and how many
  wanted files sync gave up on; types, dates) and `disk_check` (the recorded local
  files through `disk_status`, `.part` files, bytes on disk). `library_json` / `details_json`
  are the `--json` documents (`tgdl-status/1`, `tgdl-status-channel/1`).
  Measured on Windows, warm file cache: 300 channels (30 of 20 000 messages), 285 000
  manifest records, 475 MB of metadata: the overview 1.1–1.3 s, of which the manifests are most;
  `--details` 10.5 s; one channel 1.2–1.4 s. Reading every history whole instead took 8.7 s.
  `Manifest.read` and `MessageCache.load` look for half a surrogate pair (`has_lone_surrogate`,
  on every record or the whole history) only when the text holds an escape that can make one
  (`safetext.may_hold_lone_surrogate`; strict UTF-8 cannot): on a synthetic library of 300
  channels and 285 000 records that took the overview from 1.9 s to 1.2 s.
- `MessageCache.head` / `peek_info` (store/cache.py) are the cheap reads; `AppBase.local_channels`
  (the offline resolver of `downloaded_chat_id`, used by `status CHAT`, `sync CHAT`, `export`,
  `verify`, `search --chat`) uses `peek_info`. `Manifest.read` is `load` without its side
  effect: a broken file raises instead of being copied aside, and `version` is what the file
  says. `load_settings(read_credentials=False)` loads every other setting whatever state the
  credentials are in: the settings of a session with `App.read_credentials = False` (`cli.main`
  sets it for `NO_CREDENTIALS_COMMANDS` and sync's `--list` / `--pause` / `--resume`;
  `require_credentials` reads them when such a command connects after all) and of the menu's
  *Library status* page.
- `tgdl/doctor.py` (no terminal): `gather(root) -> Facts` (root, raw config.json, settings or
  the defaults with `config_error`, the secrets to keep out), then one function per check
  returning `Check(id, title, level, summary, advice, data, online)`; `offline_checks` runs them
  in order and never raises: a check that raises becomes its own problem line (no traceback is
  logged: its text is not redacted). The TDLib library is probed without a client: `td_execute` answers
  `getOption` (version, commit hash) synchronously, and a request of an unknown type with
  "Unknown class" before anything else, so `readFileRemotePart` tells a patched build ("can't be
  executed synchronously") from the stock one offline; the log level is lowered for it and set
  back. On the menu's page (`run_offline(session=True)`) no library is loaded beside one the
  process has (`loaded_libraries`: `load_binding`'s cache, the tdjson package in `sys.modules`):
  when the settings name another, the line says it is used when tgdl starts again and the
  loaded one is asked instead. `hooks_check` looks for each hook's program (a path, or
  `shutil.which`). The lock is
  read with `read_holder` and the holder's process asked for (`process_alive`:
  `OpenProcess` on Windows, never `os.kill`); when that process is running, the lock itself is
  tried (`lock_taken`: a read-only handle, given back at once), since a killed tgdl leaves its
  line and Windows soon gives its process id to another program. A folder is writable when an empty file can be
  created in it (`writable`), and a missing one can be created when an empty folder can be
  made in the nearest existing folder (`can_create_folder`); both are removed at once, and
  neither uses `tempfile`, which on Windows retries a refused name two billion times.
  `online_checks(app, facts)` uses the App: an
  `AuthHandler` that refuses every login question, `account_name`, `supports_remote_read`, and
  `remote_store().account()` (answers that prove the logins work: no line or `data` names the
  account); `AlreadyRunningError` is a *busy* line. Every text goes through
  `redact` with the credentials and Drive tokens found on the disk (strings, numbers and the
  values of lists, as a message quotes them). `load_library`, `writable`, `can_create_folder`,
  `long_paths_enabled`, `process_alive`, `lock_taken` and `WINDOWS` are module attributes the
  tests replace.
- `ui/flows/status.py` and `ui/flows/doctor.py` render them (`Text` for every name and path,
  on one line through `one_line`; `--json` through `print_json`: ASCII, with log records sent
  to a `SafeConsole` on stderr meanwhile) and hold the
  menu pages: *Library status* (overview → a channel's details → its `ChannelFlow`) and
  *Settings › Check this installation*. `cli.py` only registers the options (`cmd_status`,
  `cmd_doctor`).

## Hooks — `tgdl.hooks`, `tgdl.app.hooks` (hooks)

Programs of the user's own that tgdl runs on three events: `file` (a file is complete at its
place, or recorded on the drive), `channel` (a download run of a channel ended, also with
failures or cancelled), `sync` (a sync round ended, after its summary). [docs/hooks.md](../docs/hooks.md)
and [docs/hooks-reference.md](../docs/hooks-reference.md) are the user's contract: configuration,
the JSON schema (version 1), the variables, the rules.

- `hooks/config.py` — `parse_hooks(value, root) -> HooksConfig` (`file`, `channel`, `sync`:
  `HookCommand(argv, timeout)` or None) from the `hooks` key of `config.json`; `HookConfigError`
  (a `ValueError` with the `key`, `hooks.file`), which `load_settings` turns into a
  `ConfigError` naming the key (every command stops, like any wrong key; with `hooks=False`,
  `--no-hooks`, the key is not read). A hook is a list of strings, never one string; a program with a
  path separator is made absolute against the root, a bare name stays a name. Imports nothing of
  tgdl, so `tgdl.config` can use it. `Settings.hooks`; `settings_summary` shows program names.
- `hooks/events.py` (pure) — `ChannelRef` (what file/channel events say about the channel:
  chat, folder, drive or not, `trigger` = `download` | `sync` | `verify`), `file_document`,
  `channel_document` + `channel_records` (one record per file of the run; `stopped` =
  `DownloadOutcome.stopped`, the drive run ended by a Google limit), `sync_document` (reads
  `SyncReport`s by duck typing: the summary table's numbers and its Result column, `result`, and
  `given_up`, the files the round gave up on); `encode_document` (one line of ASCII-only JSON:
  `ensure_ascii` on purpose, so a hook's language reads it right whatever encoding it assumes for stdin;
  `allow_nan=False`); `clean` (half surrogates -> U+FFFD everywhere); `event_variables` (the
  `TGDL_*` variables made of the document; values through `env_value`: `safetext.one_line`, and
  a value over `ENV_VALUE_LIMIT` = 8192 characters is left out rather than cut; captions are
  never in the environment); `hook_environment` (tgdl's environment without `WITHHELD` =
  `TGDL_API_ID`, `TGDL_API_HASH` and without inherited values of `EVENT_VARIABLES`).
- `hooks/process.py` — the only place a process is started. `run_process(ProcessRequest, Stop)
  -> ProcessResult` runs `run_blocking` in a worker thread: `subprocess.Popen(argv)` with no
  shell, `stdin` a pipe fed by a thread then closed (a program that never reads it blocks
  nothing), `stdout` + `stderr` one pipe read by a thread to its end (the first `OUTPUT_KEPT` =
  8 KB kept, the rest counted), `close_fds=True`, `cwd` the project root; Windows:
  `CREATE_NO_WINDOW` (own hidden console: no window, the console's Ctrl+C does not reach it)
  and a job object (`hooks/winjob.py`, kernel32 through `ctypes`: `make_job` creates it with
  `KILL_ON_JOB_CLOSE`, the program starts `CREATE_SUSPENDED`, is assigned to the job before it
  runs an instruction, then resumed by its threads from a Toolhelp32 snapshot; no breakaway is
  allowed; a job inside the job tgdl may already run in is nested, Windows 8+); elsewhere
  `start_new_session` (own process group). The waiting thread polls every 50 ms: at the time
  limit, or when `Stop` is due (Ctrl+C: `stop(grace)`), the program is ended — Windows
  `TerminateJobObject` (the hook and every process of its job; `TerminateProcess` without a
  job), elsewhere `SIGTERM` to the group and `SIGKILL` 2 s later — and waited for (no zombie).
  The job's handle is tgdl's alone, so when tgdl dies the system closes it and the job ends its
  processes; when the hook ended by itself, `Job.release` clears the limit before closing it,
  so a program the hook left running on purpose keeps running. A job that cannot be created or
  assigned is logged once per process and the hook runs without it; one that cannot be resumed
  is ended and reported as `start_failed`. `tests/hooks/test_hooks_winjob.py` proves it with a
  child that starts a grandchild: the time limit, Ctrl+C and tgdl dying (`os._exit` in a helper)
  end both; a hook in a job tgdl already runs in; without a job; no handle left open. After it ended its output is read for at most 2 s more (a program it started may
  hold the pipe; `lingering`). `find_program` looks a bare name up in the absolute folders of
  `PATH` (with `PATHEXT` limited to `.com .exe .bat .cmd` on Windows), never in the current
  folder; `program_problem` refuses a Windows file that is not one of those (a `.ps1`).
- `hooks/runner.py` — `HookRunner(config, root, spawn=run_process)`: `submit(event, document,
  label, records=None)` queues and returns at once (never blocks, never raises); one worker
  task runs the queue in order, one at a time. `QUEUE_LIMIT` = 10 000 waiting `file` events,
  then file events are dropped (counted in `HookStats.skipped`, logged); `channel` and `sync`
  events never are. A `channel` event's `records` are written to a JSON-lines file in
  `<data>/hooks` (`lists`; `write_records`: `tgdl-hook-<pid>-<random>.jsonl`, `LIST_NAME`) just
  before its hook runs (`document["files"]`, `TGDL_FILES_LIST`) and deleted after it ended. The
  first time the runner runs anything it removes the lists a killed tgdl left there
  (`store/leftovers.py::sweep`: a whole name of `LIST_NAME`, a regular file, a process id that
  is not this one and that `process_alive` says is gone). The session lock alone would not do:
  every session that fires hooks downloads or syncs and so holds `data/tgdl.lock` until its
  hooks are drained, but where no lock can be taken at all the lock answers "free" and two
  tgdl can run.
  The program is looked up once per event; one that cannot be found or run (`find_program`,
  `program_problem`, or a start error that `process.cannot_run` reads as not found, not allowed
  or not a program: `ProcessResult.start_error`) turns its hook off for the session
  (`turned_off`, reported once), as do `TIMEOUTS_IN_A_ROW` = 3 time-outs in a row —
  `new_round()` (`app.hooks.begin_round`, at the start of each `sync_once`, so each round of
  `sync --every`) clears both and looks the programs up again; any other
  error of starting it (`start_failed`: too many open files, out of memory) fails that event
  (`HookStats.start_failed`) and the hook stays on. A variable the system cannot pass
  (`process.passable_environment`: a value `os.fsencode` cannot encode under a POSIX locale that
  is not UTF-8, or a NUL) is left out of the environment (`ProcessResult.left_out`, logged) and
  the hook runs; an event whose data `Popen` still refuses (`data_error`: it raised
  `ValueError`) is skipped and the hook stays on.
  Every run is logged (INFO, `tgdl.hooks.runner`: the session log only) with its exit code
  and output, at most `OUTPUT_LOG_LIMIT` = 1 MB of output per session; every line of the output
  is `indented` (`LOG_INDENT`), so none can start like a record of the log. A failure of the
  hooks layer itself (`log_failure`, in `runner.py` and `app/hooks.py`) is logged at INFO with
  its traceback indented the same way, never through `log.exception`: an ERROR record reaches the
  console, in the middle of a prompt or of the progress display. `drain()` waits for the
  queue; cancelled, it stops the hooks before re-raising. `stop_soon(grace)` / `stop(grace)`:
  nothing new starts (for the rest of the session), the queue is dropped, the running hook is
  ended after `grace` (`CANCEL_GRACE` = 3 s; a second call with 0 ends it at once).
  `take_stats()` hands the counts since the last summary. `ChannelHooks(runner, ChannelRef)`:
  `file_done(entry, remote, provider)` (a drive channel counts only a file with a remote
  record) and `finish(...)` once; neither raises.
- `app/hooks.py` — the session: `App.hooks_enabled` (False with `--no-hooks`), `App.hook_runner`
  (made on first use by `hook_runner(app)`, None without hooks), `App.channel_hooks` (chat id ->
  the open `ChannelHooks`). `begin_channel(app, data, trigger)` / `end_channel(app, hooks, data,
  outcome, entries)` bracket a download run; `sync_finished(app, reports, started_from=)`
  queues the sync event when the round downloaded a file, gave up on one (`given_up`) or a
  channel failed or was interrupted; `round_finished(app, reports, dry_run=)` is that plus waiting for the hooks and
  the summary line; `finish_hooks(app, stop=)` ends a session; `print_summary`.

Where events are fired:

- `App.download` (`app/downloads.py`): on every `DONE` event of the manager, the entry (and in
  drive mode `manager.uploaded[key]`) goes to `app.channel_hooks[chat_id].file_done` — only
  between `begin_channel` and `end_channel`, so only the callers below fire file events.
- `ChannelFlowActions._download_flow` — the one download path of the channel page, the tree,
  the batch, `tgdl download` (one source or several) and `SyncFlow` — calls `begin_channel`
  right before the first `App.download` (after the confirmation, the drive-folder page and the
  free-space check) and `end_channel` after `App.record`, with the outcome merged over the
  retries (also when Ctrl+C at the retry question leaves the flow): one `channel` event per
  run. `trigger` is `ChannelFlowBase.hook_trigger`
  (`"download"`; `SyncFlow`: `"sync"`). Declined, nothing pending or refused for space: neither
  is called. `_verify` and `cli.cmd_verify --fix` bracket their re-downloads the same way with
  `"verify"`.
- `sync_cli.sync_once` calls `round_finished` after printing the round's summary (a dry run
  queues nothing; Ctrl+C while it waits stops the hooks and interrupts the round, as anywhere in
  a round); `sync_menu.sync_flow` calls `sync_finished(..., started_from="menu")` with the reports
  of the channels it downloaded, and does not wait.
- `App.run` (`app/core.py`), in its `finally`, before Ctrl+C routing is uninstalled:
  `finish_hooks(stop=...)` — waits for the queue with a Ctrl+C handler (first press: stop with
  grace; second: end now), or stops at once when the session itself was interrupted
  (`CancelledError`: a Ctrl+C outside a download that reached the session). Then one summary
  line. Ctrl+C during a download (first or second press) only cancels the download —
  `App.download` consumes it —: the hooks of finished files and the `channel` event
  (`cancelled: true`) still run, and the end of the session waits for them.

Tests: `tests/hooks/` (configuration, documents with hostile text, real child processes — only
the current interpreter with a one-line script —, the runner with `tests/hook_fakes.py::FakeSpawn`,
the examples), `tests/ui_app/test_ui_hooks.py` (every way a download starts, sync, the menu's
update page, the end of a session, the command line end to end with real processes),
`tests/drive/test_drive_hooks.py` (drive mode). `examples/hooks/` holds the example hooks of
[docs/hooks.md](../docs/hooks.md#examples) (`.sh` with LF line ends: sh cannot read CRLF).

## UI, app and CLI (ui-app)

Three modules that had grown past 1200 lines are packages; each `__init__.py` re-exports the
public names, so `from tgdl.app import App`, `from tgdl.ui.flows import ChannelFlow` and
`from tgdl.ui import treepick` work as before.

- `tgdl.app` — `App` is one class built in layers, each a class deriving from the one below,
  and a method only uses its own layer or the ones below it:
  `App` (`core.py`: `run`, `print_error`) → `AppDriveMoves` (`drive_moves.py`) →
  `AppDownloads` (`downloads.py`) → `AppIndexing` (`indexing.py`) → `AppHistory` (`history.py`)
  → `AppDrive` (`drive.py`) → `AppStore` (`store.py`) → `AppBase` (`base.py`: all the session
  state, settings, TDLib client, chats).
  Beside them: `errors.py` (exit codes, `AppError`, `friendly_error`), `chats.py` (chat
  resolution), `interrupts.py` (Ctrl+C routing), `types.py` (`ChannelData`, `DownloadOutcome`,
  `HistoryMode`, constants). Every submodule logs as `tgdl.app`.
- `tgdl.ui.flows` — `ChannelFlow` (`channel.py`: setup, channel page, read-only pages) →
  `ChannelFlowActions` (`channel_actions.py`: tree, drive folder, download, reorganize, verify,
  export) → `ChannelFlowBase` (`channel_base.py`: state, `_page`, `_say`, `_rebuild`);
  `menu.py` (main menu and its actions) and `render.py` (tables and texts, also used by the CLI).
- `tgdl.ui.treepick` — `model.py` (`TreeModel`, no terminal), `render.py` (one line of the
  tree), `picker.py` (`TreePicker` and `pick_files`).

Tests replace `prompts.<function>` and `treepick.pick_files` on the module objects, so code in
these packages must keep calling them through the module (`prompts.select(...)`,
`treepick.pick_files(...)`), never import the functions by name.

Text that does not come from the program — channel titles, folder and file names, paths,
error messages, account names, what the user typed — is never printed as rich markup: rich
would read `[subtitled]` as a style and drop it, and fail on `[/]`. Such a value goes into a
table or a tree as `Text(value)` and into a markup string as `escape(value)`
(`rich.markup.escape`); `tests/ui_app/test_ui_markup.py` walks the pages with such names.

The same text never drives the terminal either (escape sequences, other control characters,
the bidirectional overrides that make `exe.pdf` read as `fdp.exe`; `tgdl.safetext`):

- rich: print through `tgdl.log.console` or a console of its class (`SafeConsole`), which
  applies `printable` to all text; never write such text to `console.file` directly.
- prompt_toolkit shows a control character as `^[` and a line break as a new line, so what
  is drawn as one line goes through `one_line`: `ui/prompts.py` does it for every question,
  choice title and suggested answer, the tree picker for its rows, crumbs and status line.
  New prompt_toolkit code must do the same.
- Files meant to be read get the same: the session log (`printable`) and `INDEX.md`
  (`one_line` in `catalog._md`, which also escapes Markdown). `index.csv` keeps the text as
  it is, but a cell that a spreadsheet would run as a formula (`=`, `+`, `-`, `@` first) gets
  an apostrophe in front (`catalog._cell`).

`tests/ui_app/test_ui_hostile.py` walks the pages and the picker with such names.

- Interactive menu (questionary, async `ask_async`): Download channel · Update downloaded
  channels (see "Keeping channels up to date") · Library status (see "Library status and
  doctor") · Batch (several channels) · Inspect channel (strategies + tree + exports, no
  download) · Search catalog · Google Drive · Settings (and its *Check this installation*
  page) · Exit. Chat pickers use the search filter (hundreds of chats).
- **Navigation** is one set of rules, implemented in three places:
  - `ui/screen.py` — `Screen` (owned by the `App` as `app.screen`). `page(*trail, body=)` clears
    the terminal (scroll-back included), prints a header with the trail and then the *notes*
    queued by the previous step; `note(...)` queues a result, `capture()` turns whatever is
    printed inside into a note (errors). Without a terminal there are no pages: output is
    sequential and notes print at once, which is what the tests and redirected output see.
  - `ui/prompts.py` — Esc raises `PromptBack` (a `PromptCancelled`); `select` returns `BACK`
    instead when it has a choice with that value. Ctrl+C raises plain `PromptCancelled`.
    Answered prompts are erased (`erase_when_done`). `pause()` waits for a key,
    `confirm_or_no` treats going back as "no".
  - `ui/flows/` — flows are loops over pages; a `PromptBack` moves one step back (the
    setup questions are a small list of steps walked in both directions).
- Channel flow (`ChannelFlow`): file types → history mode → fetch history (incremental via
  cache) → `channel_info` → targeted hashtag verification (see "Telegram tag index") →
  `analyze()` → **the channel page**: summary + outline of the top-level folders + one menu
  (download the chosen files, download all pending, choose in the tree, arrange folders, whole
  tree, table of contents, organization = ranked strategies and details, file types, verify,
  export, move files — on the disk, or on the drive for a drive channel). Every action
  returns to it; the download result is a note on it. `auto=True` (batch automatic,
  `download --yes`) asks nothing and draws no page; `post_menu=False` leaves after a
  download.
- `ChannelFlow(..., only=Selection)` restricts what is downloaded (see "Selection"); an empty
  selection is None. `only=LinkedPosts` (a link to a post, see "Sources") becomes a
  `Selection` once the history is loaded. The index is built as ever and `_selected` says what the selection is and
  how many pending files it takes. The index lists a file once (`build_entries` drops a later
  message whose file has the unique id, else file id, of an earlier one), so `_repeats` maps a
  message the selection names by number or id that has no entry for that reason to the entry
  of the earlier message, when the selection accepts it at that entry's path, and says so in
  one line (`repeats_text`); the indexer is not involved. With `auto=True` those files are
  downloaded; when there is none, the flow says so, records the index and returns None (not an
  error). Otherwise the selection becomes the choice the channel page opens with —
  `self.selection`, the message ids chosen in the tree — so the page shows it, *Download the N
  chosen files* downloads it, the tree opens with it ticked and can change or clear it. While
  the user has not changed it (`self.selection == self._preselected`), choosing another
  strategy or other file types, or leaving the tree after arranging the folders, makes the
  choice again on the new index (`_choose_selected(..., again=True)`): names are matched on
  the paths in use. A download confirmed in the tree takes what is ticked there. That menu
  entry is there for any choice, also one made in the tree and left with Esc. Leaving the
  tree with no tick changed (every change undone counts as none) changes nothing:
  `TreeModel.result` hands back exactly the ids the tree was given (`choice_changed`),
  although one line of the tree can stand for several files, so the choice is still the
  selection's.
- **Tree picker** (`ui/treepick/`: `model.py`, `render.py`, `picker.py`): `TreeModel` is terminal-free (rows, tri-state folder
  boxes computed over pending files below, cascade, fold, accent-insensitive search that
  limits bulk actions to what is shown, undo/redo by snapshots, marks, new group / move /
  rename / reset; a split archive of which the choice it was given holds only some pending
  parts is partly chosen, `[-]`, until it is touched: Space completes it) and `TreePicker` is
  the prompt_toolkit full-screen view (`render_row` draws one line, exactly as wide as the
  terminal: indentation stops growing in very deep trees and a long name takes the room of
  the figures beside it; in a terminal under 14 lines the lines around the tree give way to
  the tree, see `picker._chrome`). Flows call `treepick.pick_files(...)` through the module
  so tests script it; it returns a `PickResult` (chosen entries + the arrangement).
- **Arrangement** (`store/arrangement.py`): the user's folders are an ordered list of
  operations (`rename_dir`, `move_dir`, `move`, `rename`; `new_dir` only lives inside the
  picker) replayed by `apply_ops` on the strategy's layout (message id → folders + name).
  Folder operations match by path, so later files follow; file operations match by message
  id; `resolve_clashes` numbers files that land on the same name, or at the top of the channel
  folder on a name the exports write (`_OWN_FILES`: `INDEX.md`, `index.json`, `index.csv`,
  `CHANNEL.html`, compared ignoring case). Stored per strategy in
  `.tgdl/arrangement.json`; `App.build_index` applies it after `build_entries` (and keeps the
  strategy's own layout in `IndexResult.base_layout` for the picker), so every command sees the
  same paths. No file, no effect. After a change the flow offers `plan_moves` for files
  already downloaded and takes `.part` files along; for a drive channel it offers
  `plan_drive_moves` instead.
- Download: `DownloadManager` with rich progress (overall + per active file, speed, ETA) →
  retry failed → manifest + catalog.
- `ui/auth.py` implements `AuthHandler` with questionary prompts.
- `cli.py` (argparse) subcommands: `menu` (default), `login`, `chats` (with `@username`),
  `dump CHAT -o FILE`, `analyze SOURCE [--strategy ID] [--tree]` (SOURCE = dump file → works
  offline, or CHAT), `download SOURCE [SOURCE ...] [--from-file FILE] [--strategy ID] [--types ...] [--yes] [--since DATE] [--until DATE]
  [--messages SPEC ...] [--name PATTERN] [--max-size SIZE] [--no-space-check]` (the selection
  options come from `add_selection_options`), `export CHAT --format md,json,csv,sqlite,html`,
  `sync [CHAT ...] [--dry-run] [--every DURATION] [--list] [--pause CHAT] [--resume CHAT]
  [--types ...] [selection options] [--no-space-check]` (see "Keeping channels up to date"),
  `search QUERY [--chat ID]`, `verify CHAT`, `import-session PATH`, `strategies` (list them),
  `status [CHAT] [--details] [--sort KEY] [--json]` and `doctor [--online] [--json]` (see
  "Library status and doctor").
  `--no-hooks` (`menu`, `download`, `sync`, `verify`) sets `App.hooks_enabled = False`, before
  the settings are loaded (`load_settings(hooks=False)` does not read the `hooks` key).
  Exit codes (`app/errors.py`): 0 ok, 1 error, 2 usage, 3 `EXIT_BUSY` (another tgdl holds the
  data folder), 130 interrupted.
- Ctrl+C during a download cancels cleanly; files already moved stay valid.
