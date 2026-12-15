"""The pages of the HTML archive, built from the channel's data: pure, no I/O.

`build_archive(...)` returns the entry page (``CHANNEL.html``, written in the channel folder)
and the other pages by name (written in ``.tgdl/html/``). Same input, same text: dates are
UTC and written with English names, nothing depends on the machine, and the only time of
generation is the `generated` line of the entry page.

Page types:

- **Entry page** — the channel: summary, where the files are, pinned posts, posts by month
  (the index of the post pages), the sections (table of contents or top-level folders),
  topics, the most used hashtags.
- **Post pages** (``YYYY-MM.html``) — the posts in order with a separator per day. Whole
  months are packed into a page up to `POSTS_PER_PAGE` posts; a longer month is split into
  parts (``2024-03.html``, ``2024-03-2.html``). Previous / next at the top and the bottom.
- **Contents** (``contents.html``) — the table of contents the indexing strategy derived.
- **Folders** (``folders.html``, ``folders-2.html``…) — the folder tree of the downloaded
  files, every file linked to the file and back to its post; `ROWS_PER_PAGE` files a page.
- **Hashtags** (``tags.html``) and one page per hashtag (``tag-<hash>.html``), **topics**
  (``topics.html``, ``topic-<id>.html``) for a forum: lists of posts.
- **Search** (``search.html``) — the only page with a script; its data is a JSON block.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from tgdl.indexer.tags import normalize_tag, raw_hashtags
from tgdl.models import ChannelInfo, Entry, IndexResult, MediaKind, Message, TocNode
from tgdl.sources import SourceKind, parse_source
from tgdl.store.catalog import human_size
from tgdl.store.html_archive.assets import SCRIPT, STYLE
from tgdl.store.html_archive.fold import fold, table_for
from tgdl.store.html_archive.markup import (
    PAGES_FROM_ROOT,
    ROOT_FROM_PAGES,
    Markup,
    SafeUrl,
    anchor_url,
    clean,
    content_security_policy,
    drive_file_url,
    drive_folder_url,
    external_url,
    file_url,
    join,
    json_block,
    name_text,
    page_url,
    tag,
    telegram_url,
    void,
)
from tgdl.store.html_archive.text import Links, render_text, shows_another_address

ENTRY_FILE_NAME = "CHANNEL.html"
#: The `generator` meta of every page: the name of the archive and its version. A page that
#: carries the name, whatever the version, is one tgdl wrote (`files.write_archive`).
GENERATOR_NAME = "tgdl html archive"
GENERATOR = f"{GENERATOR_NAME} 1"
POSTS_PER_PAGE = 200
ROWS_PER_PAGE = 500
#: Characters of a post kept in the search data (a Telegram message has at most 4096).
SEARCH_TEXT = 4096
#: Images sent as files are shown in the page up to this size; larger ones are a link.
MAX_INLINE_IMAGE = 25 * 1024 * 1024
SERVER_SHIFT = 20
#: Under the line that says when the copy was made: what it does not show (fixed text).
AGE_NOTE = (
    "Files downloaded, moved or arranged after that are not shown until the copy is made again: "
    "tgdl makes it again by itself after it downloads or moves files of this channel (unless "
    '"refresh_exports" is off in its config.json), and '
)
#: Pages whose names do not depend on the channel.
_FIXED_PAGES = ("contents.html", "tags.html", "topics.html", "search.html")

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MAX_TS = 253402300799  # 9999-12-31T23:59:59Z
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")

_IMAGE_EXTS = frozenset({"jpg", "jpeg", "png", "gif", "webp", "avif", "bmp"})
_VIDEO_EXTS = frozenset({"mp4", "m4v", "webm", "ogv"})
_AUDIO_EXTS = frozenset({"mp3", "m4a", "ogg", "oga", "opus", "wav", "flac"})
#: The downloaded files the pages link to, and show as a picture or with a player, by the real
#: extension of the file on the disk. It is an allow-list. A link opens the file in the browser
#: from ``file:``, and a type the browser renders as a document runs that document's scripts —
#: HTML, SVG, XHTML, XML with a stylesheet, a web archive, a feed —; the ``download`` attribute
#: does not stop that between local files. A list of such types can never be complete: a type
#: the browser does not know by the extension it reads from the content, and the content of a
#: downloaded file is whatever its sender made it (measured with Firefox: an extension-less file,
#: a ``.rar``, ``.7z``, ``.heic``, ``.flv``, ``.md`` or ``.srt`` holding HTML runs as a page).
#: To be added, an extension must be one that the browsers in use map to a type by their own
#: tables, without the content, and that type must be shown as a picture, a player, PDF or
#: plain text, or handed to the system as a download — never rendered as a document. Every
#: other downloaded file is named, with its size and its folder, and is opened from there.
DIRECT_TYPES = frozenset(
    {
        # pictures
        *("jpg", "jpeg", "png", "gif", "webp", "avif", "bmp", "ico", "tif", "tiff"),
        # video and sound
        *("mp4", "m4v", "webm", "ogv", "mp3", "m4a", "ogg", "oga", "opus", "wav", "flac"),
        # documents a browser shows itself
        *("pdf", "txt"),
        # archives, office documents and e-books, which a browser hands to the system
        *("zip", "gz", "tgz", "tar", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "epub"),
    }
)
_KIND_WORDS = {
    MediaKind.PHOTO: "Photo",
    MediaKind.VIDEO: "Video",
    MediaKind.VIDEO_NOTE: "Round video",
    MediaKind.ANIMATION: "GIF",
    MediaKind.AUDIO: "Audio",
    MediaKind.VOICE: "Voice message",
    MediaKind.DOCUMENT: "File",
    MediaKind.STICKER: "Sticker",
}
#: Messages without text or file, by TDLib content type.
_CONTENT_WORDS = {
    "messagePoll": "A poll",
    "messageLocation": "A location",
    "messageVenue": "A place",
    "messageContact": "A contact",
    "messageDice": "A dice roll",
    "messageGame": "A game",
    "messageInvoice": "An invoice",
    "messageStory": "A story",
    "messagePinMessage": "A message was pinned",
    "messageChatChangeTitle": "The title was changed",
    "messageChatChangePhoto": "The photo was changed",
    "messageChatDeletePhoto": "The photo was removed",
    "messageSupergroupChatCreate": "The chat was created",
    "messageBasicGroupChatCreate": "The chat was created",
    "messageChatAddMembers": "Members joined",
    "messageChatJoinByLink": "A member joined",
    "messageChatDeleteMember": "A member left",
    "messageVideoChatStarted": "A video chat started",
    "messageVideoChatEnded": "A video chat ended",
    "messageForumTopicCreated": "A topic was created",
}


class FileState(StrEnum):
    LOCAL = "local"  # complete on this computer
    DRIVE = "drive"  # on the cloud drive (recorded in the manifest)
    PARTIAL = "partial"  # on this computer, not complete
    MISSING = "missing"  # not downloaded


@dataclass(frozen=True, slots=True)
class FileLocation:
    """Where the file of one indexed message is (decided by `files.locate_files`)."""

    state: FileState = FileState.MISSING
    #: The file's path in the index (folders and name), inside the channel folder; empty when
    #: the index put it outside the folder.
    layout: tuple[str, ...] = ()
    #: LOCAL / PARTIAL: where the file is, inside the channel folder.
    local: tuple[str, ...] = ()
    #: DRIVE: the file's id on the drive.
    remote_id: str = ""


@dataclass(frozen=True, slots=True)
class RemoteFolder:
    """The channel's folder on a cloud drive (the manifest's ``remote``)."""

    provider: str = ""
    folder: str = ""
    folder_id: str = ""


@dataclass(frozen=True, slots=True)
class Archive:
    entry: str  # the text of ENTRY_FILE_NAME
    pages: dict[str, str]  # page name (in the pages folder) -> text


@dataclass(frozen=True, slots=True)
class ArchiveStream:
    """The archive built one page at a time, so that it never is all in memory at once
    (`files.write_archive` writes each page as it comes): every page name is known first."""

    names: list[str]  # every page of `pages`, before any is built
    pages: Iterator[tuple[str, str]]  # (page name, text), built as they are asked for
    entry: Callable[[], str]  # the entry page, built last


# ─── Small helpers ────────────────────────────────────────────


def _moment(ts: int) -> datetime:
    return _EPOCH + timedelta(seconds=max(0, min(_MAX_TS, int(ts))))


def _iso(d: datetime) -> str:
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def _day_label(d: datetime) -> str:
    return f"{_DAYS[d.weekday()]}, {d.day} {_MONTHS[d.month - 1]} {d.year}"


def _short_date(d: datetime) -> str:
    return f"{d.day} {_MONTHS[d.month - 1][:3]} {d.year}"


def _post_number(msg_id: int) -> int | None:
    return msg_id >> SERVER_SHIFT if msg_id > 0 and msg_id % (1 << SERVER_SHIFT) == 0 else None


def _count(n: int) -> str:
    """A count as the pages write it: with thousands separators (``12,345``)."""
    return f"{n:,}"


def _plural(n: int, word: str, many: str | None = None) -> str:
    return f"{_count(n)} {word if n == 1 else (many or word + 's')}"


def _one_line(text: str, limit: int) -> str:
    s = " ".join(clean(text).split())
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def _content_words(content_type: str) -> str:
    if content_type in _CONTENT_WORDS:
        return _CONTENT_WORDS[content_type]
    words = "".join(f" {c.lower()}" if c.isupper() else c for c in content_type.removeprefix("message"))
    return f"A message ({words.strip()})" if words.strip() else "A message without text"


def _duration(seconds: int) -> str:
    hours, rest = divmod(max(0, seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _ext_of(name: str) -> str:
    _, dot, ext = name.rpartition(".")
    return ext.lower() if dot and ext and len(ext) <= 12 else ""


# ─── The model of the pages ───────────────────────────────────


@dataclass(slots=True)
class _Post:
    messages: list[Message]
    page: int = 0

    @property
    def first(self) -> Message:
        return self.messages[0]

    @property
    def date(self) -> datetime:
        return _moment(self.first.date)


@dataclass(slots=True)
class _Page:
    name: str
    title: str
    posts: list[_Post]


@dataclass(slots=True)
class _Month:
    year: int
    month: int
    posts: list[_Post]


@dataclass(slots=True)
class _Dir:
    name: str
    path: tuple[str, ...]
    dirs: dict[str, _Dir] = field(default_factory=dict)
    files: list[Entry] = field(default_factory=list)
    number: int = 0  # pre-order position: the anchor `d<number>`
    page: str = ""  # the folders page where its section starts

    def totals(self) -> tuple[int, int]:
        count = len(self.files)
        size = sum(e.size for e in self.files)
        for child in self.dirs.values():
            c, s = child.totals()
            count += c
            size += s
        return count, size


@dataclass(slots=True)
class _Tag:
    shown: str
    posts: list[_Post] = field(default_factory=list)
    page: str = ""


_STATUS = {
    FileState.LOCAL: ("downloaded", "st done"),
    FileState.DRIVE: ("on Google Drive", "st drive"),
    FileState.PARTIAL: ("incomplete download", "st partial"),
    FileState.MISSING: ("not downloaded", "st off"),
}


@dataclass(frozen=True, slots=True)
class _FileView:
    state: FileState
    url: SafeUrl | None  # None: not a link (not downloaded, incomplete, no usable path)
    shown: str  # the name as the pages show it
    ext: str  # the real extension, lower case
    layout: tuple[str, ...]
    owner: int | None  # the entry whose row lists the file (a file posted again: the first)
    #: On this computer, of a type the pages do not open (`DIRECT_TYPES`): its folder, inside
    #: the channel folder, to open it from there; None otherwise.
    folder: tuple[str, ...] | None = None

    def name(self) -> Markup:
        label = tag("bdi", self.shown)
        if self.url is None or self.state is FileState.PARTIAL:
            return tag("span", label, cls="name")
        if self.state is FileState.DRIVE:
            return tag("a", label, href=self.url, cls="name ext", rel="noopener noreferrer")
        return tag("a", label, href=self.url, cls="name")

    def open_from_folder(self) -> Markup:
        """Where a file the pages do not open is, as text to select and copy, and what to do."""
        if self.folder is None:
            return Markup("")
        tail = ": open it from there; these pages do not open files of this type."
        if not self.folder:
            return tag("span", "Saved in the channel folder itself" + tail, cls="local")
        where = tag("code", tag("bdi", "/".join(name_text(part) for part in self.folder)))
        return tag("span", "Saved in the folder ", where, tail, cls="local")

    def status(self) -> Markup:
        text, css = _STATUS[self.state]
        return tag("span", text, cls=css)


def _unique(name: str, used: set[str]) -> str:
    """`name` + ``.html``, or with ``-2``, ``-3``… when taken (compared ignoring case)."""
    candidate, n = f"{name}.html", 1
    while candidate.lower() in used:
        n += 1
        candidate = f"{name}-{n}.html"
    used.add(candidate.lower())
    return candidate


# ─── The builder ──────────────────────────────────────────────


class _Builder:
    def __init__(
        self,
        info: ChannelInfo,
        messages: Sequence[Message],
        index: IndexResult,
        locations: Mapping[int, FileLocation],
        title: str,
        remote: RemoteFolder | None,
        generated: str,
    ) -> None:
        self.info = info
        self.index = index
        self.locations = locations
        self.title = clean(title or info.title or str(info.chat_id))
        self.remote = remote or RemoteFolder()
        self.generated = generated
        self.usernames = {u.lower() for u in info.usernames}
        self.username = info.usernames[0] if info.usernames else ""
        by_id: dict[int, Message] = {}
        for e in index.entries:
            by_id.setdefault(e.msg.id, e.msg)
        for m in messages:
            by_id[m.id] = m  # the message as it came (an entry's may carry an album's caption)
        self.messages = [by_id[k] for k in sorted(by_id)]
        self.by_unique: dict[str, int] = {}
        for e in index.entries:
            if e.msg.media and e.msg.media.unique_id:
                self.by_unique.setdefault(e.msg.media.unique_id, e.msg.id)
        self.used: set[str] = {n.lower() for n in (ENTRY_FILE_NAME, *_FIXED_PAGES)}
        self.posts = self._group_posts()
        self.months: list[_Month] = []
        self.pages = self._paginate()
        self.page_of: dict[int, int] = {}
        for i, page in enumerate(self.pages):
            for post in page.posts:
                post.page = i
                for m in post.messages:
                    self.page_of[m.id] = i
        self.post_of: dict[int, _Post] = {m.id: p for p in self.posts for m in p.messages}
        self.tags = self._collect_tags()
        self.topics = self._collect_topics()
        self.root_dir, self.dirs = self._folder_tree()
        self.has_toc = index.strategy.toc is not None and bool(
            index.strategy.toc.children or index.strategy.toc.title
        )
        # Page names are fixed here, before anything links to them.
        self.folder_pages = self._plan_folder_pages()
        self.row_page: dict[int, str] = {}
        for name, sections in self.folder_pages:
            for directory, files, _continued in sections:
                directory.page = directory.page or name
                for e in files:
                    self.row_page[e.msg.id] = name
        for key in sorted(self.tags):
            digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
            self.tags[key].page = _unique(f"tag-{digest}", self.used)
        self.topic_page: dict[int, str] = {
            tid: _unique(f"topic-{abs(tid)}", self.used) for tid in sorted(self.topics)
        }
        # The parts of long hashtag and topic lists (``tag-…-p2.html``), in the order the pages
        # are built: every name is known before the first page is.
        self.tag_parts = {
            key: self._part_names(self.tags[key].page, self.tags[key].posts) for key in sorted(self.tags)
        }
        self.topic_parts = {
            tid: self._part_names(self.topic_page[tid], self.topics[tid]) for tid in sorted(self.topics)
        }

    # ── grouping and pagination ──

    def _group_posts(self) -> list[_Post]:
        posts: list[_Post] = []
        for m in self.messages:
            if m.album_id and posts and posts[-1].first.album_id == m.album_id:
                posts[-1].messages.append(m)
            else:
                posts.append(_Post([m]))
        return posts

    def _paginate(self) -> list[_Page]:
        for post in self.posts:
            d = post.date
            if self.months and (self.months[-1].year, self.months[-1].month) == (d.year, d.month):
                self.months[-1].posts.append(post)
            else:
                self.months.append(_Month(d.year, d.month, [post]))
        pages: list[_Page] = []
        group: list[_Month] = []

        def flush() -> None:
            if group:
                posts = [p for month in group for p in month.posts]
                first = group[0]
                pages.append(_Page(_unique(f"{first.year:04d}-{first.month:02d}", self.used), "", posts))
                # Dates need not follow the message order: the title spans the months it holds.
                earliest = min(group, key=lambda m: (m.year, m.month))
                latest = max(group, key=lambda m: (m.year, m.month))
                pages[-1].title = self._range_title(earliest, latest)
                group.clear()

        for month in self.months:
            n = len(month.posts)
            if n > POSTS_PER_PAGE:
                flush()
                parts = -(-n // POSTS_PER_PAGE)
                size = -(-n // parts)
                for k in range(parts):
                    chunk = month.posts[k * size : (k + 1) * size]
                    name = _unique(f"{month.year:04d}-{month.month:02d}", self.used)
                    title = f"{_MONTHS[month.month - 1]} {month.year}, part {k + 1} of {parts}"
                    pages.append(_Page(name, title, chunk))
                continue
            if group and sum(len(m.posts) for m in group) + n > POSTS_PER_PAGE:
                flush()
            group.append(month)
        flush()
        return pages

    @staticmethod
    def _range_title(first: _Month, last: _Month) -> str:
        a = _MONTHS[first.month - 1]
        b = _MONTHS[last.month - 1]
        if (first.year, first.month) == (last.year, last.month):
            return f"{a} {first.year}"
        if first.year == last.year:
            return f"{a} – {b} {first.year}"
        return f"{a} {first.year} – {b} {last.year}"

    def _collect_tags(self) -> dict[str, _Tag]:
        tags: dict[str, _Tag] = {}
        for post in self.posts:
            for m in post.messages:
                for body in raw_hashtags(m):
                    key = normalize_tag(body)
                    if not key:
                        continue
                    entry = tags.setdefault(key, _Tag(clean(body)))
                    if not entry.posts or entry.posts[-1] is not post:
                        entry.posts.append(post)
        return tags

    def _collect_topics(self) -> dict[int, list[_Post]]:
        topics: dict[int, list[_Post]] = {}
        if not (self.info.is_forum or self.info.topics):
            return topics
        for post in self.posts:
            tid = post.first.topic_id
            if tid is not None:
                topics.setdefault(tid, []).append(post)
        return topics

    def _topic_name(self, tid: int) -> str:
        return clean(self.info.topics.get(tid) or f"Topic {tid}")

    # ── files ──

    def _location(self, m: Message) -> tuple[FileLocation | None, int | None]:
        """The location of a message's file and the message id of the entry that has it (a
        file posted again has the entry of its first message)."""
        if m.id in self.locations:
            return self.locations[m.id], m.id
        if m.media and m.media.unique_id and (owner := self.by_unique.get(m.media.unique_id)) is not None:
            return self.locations.get(owner), owner
        return None, None

    def _folder_tree(self) -> tuple[_Dir, list[_Dir]]:
        root = _Dir("", ())
        for entry in self.index.entries:
            loc = self.locations.get(entry.msg.id)
            if loc is None or not loc.layout:
                continue  # placed outside the channel folder: shown in its post only
            node = root
            for part in loc.layout[:-1]:
                node = node.dirs.setdefault(part, _Dir(part, (*node.path, part)))
            node.files.append(entry)
        ordered: list[_Dir] = []

        def walk(d: _Dir, depth: int) -> None:
            if depth > 64:
                return
            d.number = len(ordered)
            ordered.append(d)
            for child in d.dirs.values():
                walk(child, depth + 1)

        walk(root, 0)
        return root, ordered

    def _plan_folder_pages(self) -> list[tuple[str, list[tuple[_Dir, list[Entry], bool]]]]:
        if not self.index.entries or not any(d.files or d.dirs for d in self.dirs):
            return []
        pages: list[list[tuple[_Dir, list[Entry], bool]]] = [[]]
        rows = 0
        for d in self.dirs:
            if d is self.root_dir and not d.files:
                continue
            files, continued = d.files, False
            if not files:
                pages[-1].append((d, [], False))
                continue
            while files:
                if rows >= ROWS_PER_PAGE:
                    pages.append([])
                    rows = 0
                take = files[: ROWS_PER_PAGE - rows]
                pages[-1].append((d, take, continued))
                rows += len(take)
                files, continued = files[len(take) :], True
        return [(_unique("folders", self.used), sections) for sections in pages]

    # ── links ──

    def _post_url(self, msg_id: int, *, root: bool = False, here: int | None = None) -> SafeUrl | None:
        page = self.page_of.get(msg_id)
        if page is None:
            return None
        if here is not None and page == here and not root:
            return anchor_url(f"m{msg_id}")
        return page_url(self.pages[page].name, f"m{msg_id}", base=PAGES_FROM_ROOT if root else "")

    def _page(self, name: str, anchor: str | None = None, *, root: bool = False) -> SafeUrl:
        return page_url(name, anchor, base=PAGES_FROM_ROOT if root else "")

    def _home(self, anchor: str | None = None, *, root: bool = False) -> SafeUrl:
        if root:
            return anchor_url(anchor) if anchor else page_url(ENTRY_FILE_NAME)
        return page_url(ENTRY_FILE_NAME, anchor, base=ROOT_FROM_PAGES)

    def _links(self, here: int) -> Links:
        def hashtag(text: str) -> SafeUrl | None:
            found = self.tags.get(normalize_tag(text))
            return page_url(found.page) if found else None

        def post(url: str) -> SafeUrl | None:
            source = parse_source(url)
            if source.kind is not SourceKind.POST or source.comment or not source.post:
                return None
            if source.username:
                if source.username.lower() not in self.usernames:
                    return None
            elif source.chat_id != self.info.chat_id:
                return None
            return self._post_url(source.message_id, here=here)

        return Links(hashtag=hashtag, post=post)

    # ── the document ──

    def _nav(self, current: str, *, root: bool) -> Markup:
        items: list[tuple[str, str, SafeUrl]] = [("home", "Home", self._home(root=root))]
        if self.has_toc:
            items.append(("contents", "Contents", self._page("contents.html", root=root)))
        if self.folder_pages:
            items.append(("folders", "Folders", self._page(self.folder_pages[0][0], root=root)))
        if self.tags:
            items.append(("tags", "Hashtags", self._page("tags.html", root=root)))
        if self.topics:
            items.append(("topics", "Topics", self._page("topics.html", root=root)))
        items.append(("search", "Search", self._page("search.html", root=root)))
        lis = [
            tag("li", tag("a", label, href=url, aria_current="page" if key == current else None))
            for key, label, url in items
        ]
        return tag("nav", tag("ul", *lis), cls="site", aria_label="Archive")

    def _document(
        self,
        title: str,
        body: Markup,
        *,
        current: str = "",
        root: bool = False,
        media: bool = False,
        script: bool = False,
        footer: Markup | None = None,
    ) -> str:
        policy = content_security_policy(style=STYLE, script=SCRIPT if script else None, media=media)
        head = join(
            [
                Markup('<meta charset="utf-8">'),
                void("meta", http_equiv="Content-Security-Policy", content=policy),
                void("meta", name="referrer", content="no-referrer"),
                void("meta", name="viewport", content="width=device-width, initial-scale=1"),
                void("meta", name="color-scheme", content="light dark"),
                void("meta", name="generator", content=GENERATOR),
                tag("title", f"{title} · {self.title}" if title != self.title else title),
                Markup(f"<style>{STYLE}</style>"),
            ],
            Markup("\n"),
        )
        site = tag(
            "header",
            tag(
                "div",
                tag("a", tag("bdi", self.title), href=self._home(root=root), cls="home"),
                self._nav(current, root=root),
                cls="wrap",
            ),
            cls="site",
        )
        foot = tag(
            "footer",
            tag(
                "div",
                footer or "",
                tag("p", "An offline copy of a Telegram channel, made by tgdl. Times are UTC."),
                cls="wrap",
            ),
            cls="site",
        )
        page = join(
            [
                Markup("<!DOCTYPE html>"),
                Markup('<html lang="en">'),
                Markup("<head>"),
                head,
                Markup("</head>"),
                Markup("<body>"),
                tag("a", "Skip to the content", href=anchor_url("main"), cls="skip"),
                site,
                tag("main", body, id="main", cls="wrap"),
                foot,
                Markup("</body>"),
                Markup("</html>"),
            ],
            Markup("\n"),
        )
        return page + "\n"

    # ── posts ──

    def _file_view(self, m: Message) -> _FileView:
        """Where the file of `m` is and how it is named (shared by posts and folder rows)."""
        media = m.media
        assert media is not None
        loc, owner = self._location(m)
        loc = loc or FileLocation()
        real = (loc.local or loc.layout or ("",))[-1]
        state, url = loc.state, None
        folder: tuple[str, ...] | None = None
        if state is FileState.LOCAL:
            url = file_url(loc.local, base=ROOT_FROM_PAGES)
            if url is None:  # a path that cannot be a link inside the channel folder
                state = FileState.MISSING
            elif _ext_of(loc.local[-1]) not in DIRECT_TYPES:  # its name, size and folder only
                url, folder = None, loc.local[:-1]
        elif state is FileState.DRIVE and self.remote.provider in ("", "gdrive"):
            url = drive_file_url(loc.remote_id)
        return _FileView(
            state=state,
            url=url,
            shown=name_text(real or media.file_name or _KIND_WORDS.get(media.kind, "File")),
            ext=_ext_of(real) or _ext_of(media.file_name or "") or (media.ext or "").lower(),
            layout=loc.layout,
            owner=owner if owner is not None and owner in self.row_page else None,
            folder=folder,
        )

    def _file_block(self, m: Message, *, anchor: str | None) -> tuple[Markup, bool]:
        """One file of a post; the flag says whether it is shown as a picture or a player."""
        media = m.media
        assert media is not None
        f = self._file_view(m)
        view = self._view(media.kind, f.ext, media.size)
        details: list[str] = [tag("span", name_text(f.ext).upper() or _KIND_WORDS[media.kind], cls="type")]
        if media.size:
            details.append(tag("span", human_size(media.size), cls="size"))
        if media.duration:
            details.append(tag("span", _duration(int(media.duration)), cls="dur"))
        if f.state is not FileState.LOCAL:
            details.append(f.status())
        if f.owner is not None:
            folders = f.layout[:-1]
            trail = " › ".join(name_text(part) for part in folders) if folders else "the channel folder"
            details.append(
                tag(
                    "a",
                    "in ",
                    tag("bdi", trail),
                    href=page_url(self.row_page[f.owner], f"f{f.owner}"),
                    cls="where",
                )
            )
        if f.folder is not None:
            details.append(f.open_from_folder())
        caption = [f.name(), " ", join(details, " ")]
        if f.state is FileState.LOCAL and f.url is not None and view != "file":
            if view == "image":
                shown_media = tag(
                    "a",
                    void("img", src=f.url, alt=f.shown, loading="lazy", decoding="async"),
                    href=f.url,
                    tabindex="-1",
                )
            elif view == "audio":
                shown_media = tag("audio", "", src=f.url, controls=True, preload="none")
            else:
                loop = media.kind is MediaKind.ANIMATION
                shown_media = tag(
                    "video",
                    "",
                    src=f.url,
                    controls=True,
                    preload="none",
                    loop=loop,
                    muted=loop,
                    playsinline=True,
                    cls="round" if media.kind is MediaKind.VIDEO_NOTE else None,
                )
            figure = tag("figure", shown_media, tag("figcaption", *caption), cls=f"file-{view}", id=anchor)
            return figure, view in ("image", "video")
        css = "file card" + (" off" if f.state in (FileState.MISSING, FileState.PARTIAL) else "")
        return tag("div", *caption, cls=css, id=anchor), False

    @staticmethod
    def _view(kind: MediaKind, ext: str, size: int) -> str:
        if kind is MediaKind.PHOTO:
            return "image"
        if kind in (MediaKind.VIDEO, MediaKind.VIDEO_NOTE, MediaKind.ANIMATION):
            return "video" if not ext or ext in _VIDEO_EXTS else "file"
        if kind in (MediaKind.AUDIO, MediaKind.VOICE):
            return "audio" if not ext or ext in _AUDIO_EXTS else "file"
        if ext in _IMAGE_EXTS and (not size or size <= MAX_INLINE_IMAGE):
            return "image"
        if ext in _VIDEO_EXTS:
            return "video"
        if ext in _AUDIO_EXTS:
            return "audio"
        return "file"

    def _snippet(self, post: _Post, limit: int = 140) -> str:
        for m in post.messages:
            if m.text.strip():
                return _one_line(m.text, limit)
        names = [
            name_text(m.media.file_name or _KIND_WORDS.get(m.media.kind, "File"))
            for m in post.messages
            if m.media
        ]
        if names:
            return _one_line(", ".join(names), limit)
        return _content_words(post.first.content_type)

    def _meta(self, post: _Post) -> Markup:
        first = post.first
        d = post.date
        items: list[str] = [
            tag(
                "a",
                tag("time", d.strftime("%H:%M"), datetime=_iso(d)),
                href=anchor_url(f"m{first.id}"),
                cls="when",
                title=f"{_day_label(d)}, {d.strftime('%H:%M')} UTC",
            )
        ]
        number = _post_number(first.id)
        if number is not None:
            items.append(tag("span", f"#{number}", cls="num"))
        if any(m.is_pinned or m.id in self.info.pinned_ids for m in post.messages):
            items.append(tag("span", "Pinned", cls="badge"))
        edited = max(m.edit_date for m in post.messages)
        if edited:
            e = _moment(edited)
            items.append(tag("span", "Edited", cls="badge", title=f"Edited {_short_date(e)}, {e:%H:%M} UTC"))
        if first.topic_id is not None and first.topic_id in self.topic_page:
            items.append(
                tag(
                    "a",
                    "Topic: ",
                    tag("bdi", self._topic_name(first.topic_id)),
                    href=page_url(self.topic_page[first.topic_id]),
                )
            )
        if number is not None and self.username and (tme := telegram_url(self.username, number)):
            items.append(tag("a", "Telegram", href=tme, cls="ext", rel="noopener noreferrer"))
        return tag("header", join(items, " "), cls="meta")

    def _post(self, post: _Post, here: int) -> Markup:
        first = post.first
        links = self._links(here)
        parts: list[str] = [self._meta(post)]
        if first.forward_origin:
            origin: str = tag("bdi", clean(first.forward_origin))
            if (
                first.forward_chat_id == self.info.chat_id
                and first.forward_message_id is not None
                and (url := self._post_url(first.forward_message_id, here=here))
            ):
                origin = tag("a", origin, href=url)
            parts.append(tag("p", "Forwarded from ", origin, cls="fwd"))
        reply_to = next((m.reply_to_id for m in post.messages if m.reply_to_id), None)
        if reply_to is not None:
            target = self.post_of.get(reply_to)
            if target is not None and (url := self._post_url(reply_to, here=here)):
                parts.append(
                    tag(
                        "p",
                        "In reply to ",
                        tag("a", tag("bdi", self._snippet(target, 90)), href=url),
                        cls="reply",
                    )
                )
            else:
                parts.append(tag("p", "In reply to a message that is not in this copy", cls="reply"))
        blocks: list[str] = []
        visual = 0
        anchored: set[int] = {first.id}
        for m in post.messages:
            if m.media is None:
                continue
            anchor = None if m.id in anchored else f"m{m.id}"
            anchored.add(m.id)
            block, is_visual = self._file_block(m, anchor=anchor)
            blocks.append(block)
            visual += is_visual
        if blocks:
            parts.append(tag("div", *blocks, cls="files grid" if visual > 1 else "files"))
        for m in post.messages:
            if m.text:
                anchor = None if m.id in anchored else f"m{m.id}"
                anchored.add(m.id)
                parts.append(
                    tag("div", render_text(m.text, m.entities, links), cls="text", dir="auto", id=anchor)
                )
        for m in post.messages:
            if m.id not in anchored:  # neither a file nor a text: still a link target
                parts.append(tag("span", "", id=f"m{m.id}"))
                anchored.add(m.id)
        if not blocks and not any(m.text for m in post.messages):
            parts.append(tag("p", _content_words(first.content_type), cls="svc"))
        buttons = [b for m in post.messages for b in m.buttons]
        if buttons:
            shown = []
            for b in buttons:
                url = links.post(b.url) or None
                external = url is None
                url = url or external_url(b.url)
                label = tag("bdi", clean(b.text) or "(button)")
                if url is None:
                    shown.append(
                        tag(
                            "span",
                            label,
                            tag("span", f" (link not kept: {_one_line(b.url, 120)})", cls="blocked"),
                            cls="button",
                        )
                    )
                elif external:
                    shown.append(
                        tag("a", label, href=url, cls="button ext", rel="noopener noreferrer", title=url)
                    )
                    if shows_another_address(b.text, url):
                        shown.append(tag("span", f"({_one_line(url, 120)})", cls="real-target"))
                else:
                    shown.append(tag("a", label, href=url, cls="button"))
            parts.append(tag("p", join(shown, " "), cls="buttons"))
        return tag("article", *parts, cls="post", id=f"m{first.id}")

    def _pager(self, i: int, label: str) -> Markup:
        prev_link: str = ""
        next_link: str = ""
        if i > 0:
            prev = self.pages[i - 1]
            prev_link = tag("a", "← ", prev.title, href=page_url(prev.name), rel="prev")
        if i + 1 < len(self.pages):
            nxt = self.pages[i + 1]
            next_link = tag("a", nxt.title, " →", href=page_url(nxt.name), rel="next")
        middle = tag("a", "All months", href=self._home("months"), cls="up")
        return tag(
            "nav", tag("span", prev_link), middle, tag("span", next_link), cls="pager", aria_label=label
        )

    def _post_page(self, i: int) -> str:
        page = self.pages[i]
        parts: list[str] = [
            tag("h1", page.title),
            tag("p", _plural(len(page.posts), "post"), cls="lead"),
            self._pager(i, "Pages, top"),
        ]
        last_day = None
        days: set[str] = set()
        for post in page.posts:
            d = post.date
            day = d.strftime("%Y-%m-%d")
            if day != last_day:
                anchor = f"d{day}" if day not in days else None
                days.add(day)
                parts.append(tag("h2", tag("time", _day_label(d), datetime=day), cls="day", id=anchor))
                last_day = day
            parts.append(self._post(post, i))
        parts.append(self._pager(i, "Pages, bottom"))
        return self._document(page.title, join(parts, "\n"), media=True)

    # ── lists of posts (hashtags, topics) ──

    def _row(self, post: _Post, *, root: bool = False) -> Markup:
        d = post.date
        url = self._post_url(post.first.id, root=root)
        files = sum(1 for m in post.messages if m.media)
        inner = [
            tag("time", d.strftime("%Y-%m-%d"), datetime=_iso(d)),
            tag("span", self._snippet(post), cls="snip", dir="auto"),
        ]
        link = tag("a", *inner, href=url) if url else tag("span", *inner)
        return tag("li", link, tag("span", _plural(files, "file"), cls="count") if files else "")

    def _list_pages(
        self,
        names: Sequence[str],
        heading: Markup,
        lead: str,
        posts: Sequence[_Post],
        current: str,
        title: str,
    ) -> Iterator[tuple[str, str]]:
        parts_count = len(names)
        for k, name in enumerate(names):
            chunk = posts[k * ROWS_PER_PAGE : (k + 1) * ROWS_PER_PAGE]
            pager = ""
            if parts_count > 1:
                pager = tag(
                    "nav",
                    tag(
                        "span",
                        tag("a", "← Previous part", href=page_url(names[k - 1]), rel="prev") if k else "",
                    ),
                    tag("span", f"Part {k + 1} of {parts_count}"),
                    tag(
                        "span",
                        tag("a", "Next part →", href=page_url(names[k + 1]), rel="next")
                        if k + 1 < parts_count
                        else "",
                    ),
                    cls="pager",
                    aria_label="Parts",
                )
            body = join(
                [
                    heading,
                    tag("p", lead, cls="lead"),
                    pager,
                    tag("ol", *(self._row(p) for p in chunk), cls="rows"),
                    pager,
                ],
                "\n",
            )
            yield name, self._document(title, body, current=current)

    def _part_names(self, first: str, posts: Sequence[_Post]) -> list[str]:
        parts = max(1, -(-len(posts) // ROWS_PER_PAGE))
        stem = first.removesuffix(".html")
        return [first] + [_unique(f"{stem}-p{k}", self.used) for k in range(2, parts + 1)]

    def _tag_pages(self) -> Iterator[tuple[str, str]]:
        if not self.tags:
            return
        ordered = sorted(self.tags.items(), key=lambda kv: kv[0])
        rows = [
            tag(
                "li",
                tag("a", tag("bdi", f"#{t.shown}"), href=page_url(t.page)),
                " ",
                tag("span", _count(len(t.posts)), cls="count"),
            )
            for _key, t in ordered
        ]
        body = join(
            [
                tag("h1", "Hashtags"),
                tag(
                    "p",
                    f"{_plural(len(self.tags), 'hashtag')}, in alphabetical order, "
                    "with the number of posts that use each.",
                    cls="lead",
                ),
                tag("ul", *rows, cls="tags"),
            ],
            "\n",
        )
        yield "tags.html", self._document("Hashtags", body, current="tags")
        for key, t in ordered:
            heading = tag("h1", tag("bdi", f"#{t.shown}"))
            yield from self._list_pages(
                self.tag_parts[key],
                heading,
                _plural(len(t.posts), "post") + " with this hashtag, oldest first.",
                t.posts,
                "tags",
                f"#{t.shown}",
            )

    def _topic_pages(self) -> Iterator[tuple[str, str]]:
        if not self.topics:
            return
        rows = [
            tag(
                "li",
                tag("a", tag("bdi", self._topic_name(tid)), href=page_url(self.topic_page[tid])),
                " ",
                tag("span", _plural(len(posts), "post"), cls="count"),
            )
            for tid, posts in sorted(self.topics.items())
        ]
        body = join(
            [
                tag("h1", "Topics"),
                tag("p", f"The channel is a forum: {_plural(len(self.topics), 'topic')}.", cls="lead"),
                tag("ul", *rows, cls="rows"),
            ],
            "\n",
        )
        yield "topics.html", self._document("Topics", body, current="topics")
        for tid, posts in sorted(self.topics.items()):
            name = self._topic_name(tid)
            yield from self._list_pages(
                self.topic_parts[tid],
                tag("h1", tag("bdi", name)),
                _plural(len(posts), "post") + " in this topic, oldest first.",
                posts,
                "topics",
                name,
            )

    # ── contents and folders ──

    def _toc_target(self, node: TocNode, depth: int = 0) -> int | None:
        if node.msg_id is not None and node.msg_id in self.page_of:
            return node.msg_id
        for mid in node.media_ids:
            if mid in self.page_of:
                return mid
        if depth > 64:
            return None
        for child in node.children:
            if (found := self._toc_target(child, depth + 1)) is not None:
                return found
        return None

    def _toc_count(self, node: TocNode, depth: int = 0) -> int:
        if depth > 64:
            return 0
        return len(node.media_ids) + sum(self._toc_count(c, depth + 1) for c in node.children)

    def _toc_items(
        self,
        nodes: Iterable[TocNode],
        depth: int,
        seen: set[int],
        *,
        root: bool = False,
        limit_depth: int = 64,
        cls: str | None = None,
    ) -> Markup:
        items: list[str] = []
        for node in nodes:
            if id(node) in seen or depth > limit_depth:
                continue
            seen.add(id(node))
            target = self._toc_target(node)
            title = tag("bdi", clean(node.title) or "(untitled)")
            head = (
                tag("a", title, href=self._post_url(target, root=root))
                if target is not None
                else tag("span", title)
            )
            count = self._toc_count(node)
            sub = (
                self._toc_items(node.children, depth + 1, seen, root=root, limit_depth=limit_depth)
                if depth < limit_depth
                else Markup("")
            )
            items.append(
                tag("li", head, " ", tag("span", _plural(count, "file"), cls="count") if count else "", sub)
            )
        return tag("ul", *items, cls=cls) if items else Markup("")

    def _contents_page(self) -> Iterator[tuple[str, str]]:
        toc = self.index.strategy.toc
        if not self.has_toc or toc is None:
            return
        top = toc.children or [toc]
        body = join(
            [
                tag("h1", "Contents"),
                tag(
                    "p",
                    f"The table of contents tgdl found in the channel ({clean(self.index.strategy.label)}). "
                    "A title leads to the post where its section starts.",
                    cls="lead",
                ),
                self._toc_items(top, 0, set(), cls="tree"),
            ],
            "\n",
        )
        yield "contents.html", self._document("Contents", body, current="contents")

    def _file_row(self, e: Entry) -> Markup:
        f = self._file_view(e.msg)
        bits: list[str] = [f.status(), f.name()]
        if f.ext:
            bits.append(tag("span", name_text(f.ext).upper(), cls="type"))
        if e.size:
            bits.append(tag("span", human_size(e.size), cls="size"))
        post_url = self._post_url(e.msg.id)
        if post_url is not None:
            bits.append(tag("a", f"post of {_short_date(_moment(e.msg.date))}", href=post_url))
        if f.folder is not None:
            bits.append(f.open_from_folder())
        return tag("li", join(bits, " "), id=f"f{e.msg.id}")

    def _dir_outline(self, d: _Dir, depth: int = 0, cls: str | None = None) -> Markup:
        items: list[str] = []
        for child in d.dirs.values():
            if depth > 64:
                break
            count, size = child.totals()
            link = (
                tag("a", tag("bdi", name_text(child.name)), href=page_url(child.page, f"d{child.number}"))
                if child.page
                else tag("bdi", name_text(child.name))
            )
            items.append(
                tag(
                    "li",
                    link,
                    " ",
                    tag("span", f"{_plural(count, 'file')} · {human_size(size)}", cls="count"),
                    self._dir_outline(child, depth + 1),
                )
            )
        return tag("ul", *items, cls=cls) if items else Markup("")

    def _folder_pages(self) -> Iterator[tuple[str, str]]:
        total = len(self.folder_pages)
        count, size = self.root_dir.totals()
        for k, (name, sections) in enumerate(self.folder_pages):
            parts: list[str] = [tag("h1", "Folders" if total == 1 else f"Folders, part {k + 1} of {total}")]
            if k == 0:
                parts.append(
                    tag(
                        "p",
                        f"Where the files are saved: {_plural(count, 'file')}, {human_size(size)}. "
                        "Each file links to the post it came with.",
                        cls="lead",
                    )
                )
                parts.append(self._dir_outline(self.root_dir, cls="tree"))
            pager = ""
            if total > 1:
                pager = tag(
                    "nav",
                    tag(
                        "span",
                        tag("a", "← Previous part", href=page_url(self.folder_pages[k - 1][0]), rel="prev")
                        if k
                        else "",
                    ),
                    tag("span", f"Part {k + 1} of {total}"),
                    tag(
                        "span",
                        tag("a", "Next part →", href=page_url(self.folder_pages[k + 1][0]), rel="next")
                        if k + 1 < total
                        else "",
                    ),
                    cls="pager",
                    aria_label="Parts",
                )
                parts.append(pager)
            for d, files, continued in sections:
                trail = " › ".join(name_text(p) for p in d.path) if d.path else "Top of the channel folder"
                heading = tag(
                    "h2",
                    tag("bdi", trail),
                    " (continued)" if continued else "",
                    id=None if continued else f"d{d.number}",
                )
                sub_count, sub_size = d.totals()
                within = ", with its subfolders" if d.dirs else ""
                note = (
                    tag("p", f"{_plural(sub_count, 'file')}{within} · {human_size(sub_size)}", cls="note")
                    if not continued
                    else ""
                )
                rows = tag("ul", *(self._file_row(e) for e in files), cls="rows") if files else ""
                parts.append(tag("section", heading, note, rows, cls="folder"))
            if pager:
                parts.append(pager)
            yield name, self._document("Folders", join(parts, "\n"), current="folders")

    # ── search ──

    def search_data(self) -> str:
        """The JSON of the search page, ``{"pages": […], "posts": [[page, id, date, text,
        folded], …], "fold": {…}}`` as `json_block` writes it, made one post at a time: it is the
        largest thing of the copy (the text of every post, twice)."""
        rows: list[str] = []
        alphabet = {" "}
        for post in self.posts:
            pieces = [m.text for m in post.messages if m.text]
            pieces += [m.media.file_name for m in post.messages if m.media and m.media.file_name]
            if post.first.forward_origin:
                pieces.append(post.first.forward_origin)
            text = clean("\n".join(pieces))[:SEARCH_TEXT] or self._snippet(post)
            folded = fold(text)  # by tgdl's own fold: the page folds only the query
            alphabet.update(folded)
            rows.append(json_block([post.page, post.first.id, post.date.strftime("%Y-%m-%d"), text, folded]))
        pages = json_block([p.name for p in self.pages])
        table = json_block(table_for(alphabet), ascii=True)  # marks of every script: escaped
        return f'{{"pages":{pages},"posts":[{",".join(rows)}],"fold":{table}}}'

    def _search_page(self) -> str:
        data = self.search_data()
        body = join(
            [
                tag("h1", "Search"),
                tag(
                    "p",
                    f"Words in the text of the {_plural(len(self.posts), 'post')}, the names of their files "
                    "and where they were forwarded from. Case and accents do not count.",
                    cls="lead",
                ),
                tag(
                    "div",
                    tag("label", "Search the posts", for_="q", cls="skip"),
                    void(
                        "input",
                        type="search",
                        id="q",
                        autocomplete="off",
                        placeholder="Search the posts",
                        aria_describedby="status",
                    ),
                    tag("p", "", id="status", cls="note", aria_live="polite"),
                    tag("ol", "", id="results", cls="rows"),
                    id="search-form",
                    cls="search",
                    hidden=True,
                ),
                tag(
                    "noscript",
                    tag(
                        "p",
                        "Searching needs JavaScript, which is turned off. "
                        "The months, folders and hashtags work without it.",
                        cls="notice",
                    ),
                ),
                Markup(f'<script type="application/json" id="search-data">{data}</script>'),
                Markup(f"<script>{SCRIPT}</script>"),
            ],
            "\n",
        )
        return self._document("Search", body, current="search", script=True)

    # ── the entry page ──

    def _entry_page(self) -> str:
        info = self.info
        parts: list[str] = [tag("h1", tag("bdi", self.title))]
        sub: list[str] = []
        if self.username and (url := telegram_url(self.username)):
            sub.append(tag("a", f"@{self.username}", href=url, cls="ext", rel="noopener noreferrer"))
        if info.is_forum:
            sub.append(tag("span", "Forum"))
        if sub:
            parts.append(tag("p", join(sub, " · "), cls="lead"))
        files = [self.locations.get(e.msg.id) for e in self.index.entries]
        states = [loc.state if loc else FileState.MISSING for loc in files]
        local = states.count(FileState.LOCAL)
        drive = states.count(FileState.DRIVE)
        partial = states.count(FileState.PARTIAL)
        missing = states.count(FileState.MISSING)
        facts: list[tuple[str, str]] = []
        if self.posts:
            first, last = min(p.date for p in self.posts), max(p.date for p in self.posts)
            facts.append(
                ("Posts", f"{_count(len(self.posts))}, from {_short_date(first)} to {_short_date(last)}")
            )
        else:
            facts.append(("Posts", "none"))
        if self.index.entries:
            counts = [f"{_count(local)} on this computer"] if local else []
            if drive:
                counts.append(f"{_count(drive)} on Google Drive")
            if partial:
                counts.append(f"{_count(partial)} incomplete")
            if missing:
                counts.append(f"{_count(missing)} not downloaded")
            facts.append(("Files", f"{_count(len(self.index.entries))}: " + ", ".join(counts)))
        facts.append(("Organized by", clean(self.index.strategy.label or self.index.strategy.strategy)))
        parts.append(tag("dl", *(Markup(tag("dt", k) + tag("dd", v)) for k, v in facts), cls="facts"))
        if drive:
            folder = clean(self.remote.folder)
            where: list[str] = ["The files of this channel are on Google Drive"]
            if folder:
                folder_url = drive_folder_url(self.remote.folder_id)
                where += [
                    ", in ",
                    tag("a", tag("bdi", folder), href=folder_url, cls="ext", rel="noopener noreferrer")
                    if folder_url
                    else tag("bdi", folder),
                ]
            where.append(
                ". They open on drive.google.com, which needs an internet connection and the Google "
                "account they were sent with. These pages themselves are on this computer."
            )
            parts.append(tag("p", *where, cls="notice"))
        if self.posts:
            parts.append(
                tag(
                    "p",
                    tag("a", "Start with the oldest posts", href=self._page(self.pages[0].name, root=True)),
                    " · ",
                    tag(
                        "a",
                        "Newest posts",
                        href=self._page(self.pages[-1].name, f"m{self.posts[-1].first.id}", root=True),
                    ),
                    " · ",
                    tag("a", "Search", href=self._page("search.html", root=True)),
                )
            )
        pinned = [p for p in self.posts if any(m.is_pinned or m.id in info.pinned_ids for m in p.messages)]
        if pinned:
            parts.append(tag("h2", "Pinned posts", id="pinned"))
            parts.append(tag("ol", *(self._row(p, root=True) for p in pinned), cls="rows"))
        if self.months:
            parts.append(tag("h2", "Posts by month", id="months"))
            # Each month once, in date order, even when the dates of the history go back and
            # forth (`self.months` are runs of the message order): its count is all its posts,
            # its link the first of them in the copy.
            by_month: dict[tuple[int, int], list[_Post]] = {}
            for run in self.months:
                by_month.setdefault((run.year, run.month), []).extend(run.posts)
            by_year: dict[int, list[tuple[int, list[_Post]]]] = {}
            for (year, month), posts in sorted(by_month.items()):
                by_year.setdefault(year, []).append((month, posts))
            for year, months in by_year.items():
                lis = []
                for month, posts in months:
                    url = self._post_url(posts[0].first.id, root=True)
                    label = _MONTHS[month - 1]
                    lis.append(
                        tag(
                            "li",
                            tag("a", label, href=url) if url else label,
                            " ",
                            tag("span", f"({_count(len(posts))})", cls="count"),
                        )
                    )
                parts.append(tag("h3", str(year)))
                parts.append(tag("ul", *lis, cls="months"))
        toc = self.index.strategy.toc
        if self.has_toc and toc is not None:
            parts.append(tag("h2", "Sections", id="sections"))
            top = toc.children or [toc]
            parts.append(self._toc_items(top, 0, set(), root=True, limit_depth=0, cls="tree"))
            parts.append(
                tag("p", tag("a", "The whole table of contents", href=self._page("contents.html", root=True)))
            )
        elif self.root_dir.dirs:
            parts.append(tag("h2", "Folders", id="sections"))
            items = []
            for child in self.root_dir.dirs.values():
                count, size = child.totals()
                link = (
                    tag(
                        "a",
                        tag("bdi", name_text(child.name)),
                        href=self._page(child.page, f"d{child.number}", root=True),
                    )
                    if child.page
                    else tag("bdi", name_text(child.name))
                )
                items.append(
                    tag(
                        "li",
                        link,
                        " ",
                        tag("span", f"{_plural(count, 'file')} · {human_size(size)}", cls="count"),
                    )
                )
            parts.append(tag("ul", *items, cls="tree"))
        if self.folder_pages:
            parts.append(
                tag(
                    "p",
                    tag(
                        "a",
                        "Every file, folder by folder",
                        href=self._page(self.folder_pages[0][0], root=True),
                    ),
                )
            )
        if self.topics:
            parts.append(tag("h2", "Topics", id="topics"))
            parts.append(
                tag(
                    "ul",
                    *(
                        tag(
                            "li",
                            tag(
                                "a",
                                tag("bdi", self._topic_name(tid)),
                                href=self._page(self.topic_page[tid], root=True),
                            ),
                            " ",
                            tag("span", _plural(len(posts), "post"), cls="count"),
                        )
                        for tid, posts in sorted(self.topics.items())
                    ),
                    cls="rows",
                )
            )
        if self.tags:
            parts.append(tag("h2", "Hashtags", id="hashtags"))
            top_tags = sorted(self.tags.items(), key=lambda kv: (-len(kv[1].posts), kv[0]))[:40]
            parts.append(
                tag(
                    "ul",
                    *(
                        tag(
                            "li",
                            tag("a", tag("bdi", f"#{t.shown}"), href=self._page(t.page, root=True)),
                            " ",
                            tag("span", _count(len(t.posts)), cls="count"),
                        )
                        for _k, t in top_tags
                    ),
                    cls="tags",
                )
            )
            if len(self.tags) > len(top_tags):
                parts.append(
                    tag(
                        "p",
                        tag(
                            "a",
                            f"All {_count(len(self.tags))} hashtags",
                            href=self._page("tags.html", root=True),
                        ),
                    )
                )
        generated = (
            join(
                [
                    tag("p", self.generated, cls="generated"),
                    tag(
                        "p",
                        AGE_NOTE,
                        tag("code", "tgdl export CHAT --format html"),
                        " makes it again at any time.",
                        cls="age",
                    ),
                ],
                "\n",
            )
            if self.generated
            else None
        )
        return self._document(self.title, join(parts, "\n"), current="home", root=True, footer=generated)

    # ── all of it ──

    def page_names(self) -> list[str]:
        """Every page `iter_pages` builds, in that order (all named in `__init__`)."""
        names = [page.name for page in self.pages]
        if self.has_toc and self.index.strategy.toc is not None:
            names.append("contents.html")
        names += [name for name, _sections in self.folder_pages]
        if self.tags:
            names += ["tags.html", *(n for key in sorted(self.tags) for n in self.tag_parts[key])]
        if self.topics:
            names += ["topics.html", *(n for tid in sorted(self.topics) for n in self.topic_parts[tid])]
        names.append("search.html")
        return names

    def iter_pages(self) -> Iterator[tuple[str, str]]:
        """The pages, one at a time, in the order of `page_names`."""
        for i in range(len(self.pages)):
            yield self.pages[i].name, self._post_page(i)
        yield from self._contents_page()
        yield from self._folder_pages()
        yield from self._tag_pages()
        yield from self._topic_pages()
        yield "search.html", self._search_page()

    def build(self) -> Archive:
        return Archive(entry=self._entry_page(), pages=dict(self.iter_pages()))

    def stream(self) -> ArchiveStream:
        return ArchiveStream(self.page_names(), self.iter_pages(), self._entry_page)


def build_archive(
    info: ChannelInfo,
    messages: Sequence[Message],
    index: IndexResult,
    locations: Mapping[int, FileLocation],
    *,
    title: str = "",
    remote: RemoteFolder | None = None,
    generated: str = "",
) -> Archive:
    """The pages of the archive (see the module docstring). `messages` is the history, oldest
    first; messages of `index` that are not in it are added. `locations` says where the file of
    each indexed message is (`files.locate_files`); `generated` is the one line of the entry
    page that says when it was made (empty: none)."""
    return _Builder(info, messages, index, locations, title, remote, generated).build()


def stream_archive(
    info: ChannelInfo,
    messages: Sequence[Message],
    index: IndexResult,
    locations: Mapping[int, FileLocation],
    *,
    title: str = "",
    remote: RemoteFolder | None = None,
    generated: str = "",
) -> ArchiveStream:
    """`build_archive`, one page at a time (`ArchiveStream`): the same pages, the same text."""
    return _Builder(info, messages, index, locations, title, remote, generated).stream()
