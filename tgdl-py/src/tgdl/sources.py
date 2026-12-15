"""Where to download from, as the user typed it: a chat id, part of a title, an @username,
or a link to a chat, to one post or to an invitation.

A *query* (a numeric id or part of a title) is looked up in the user's chats, as ever. A
*reference* (an @username or a Telegram link) is something else, and only three things make
a text one: a leading `@`, a `t.me` / `telegram.me` host, or the `tg:` scheme. A title that
merely looks like a username therefore stays a title.

The module is pure — no terminal, no TDLib, and the one function that reads a file says so:

    source = parse_source("<https://Telegram.me/s/somechannel/123?single>")
    source.kind, source.username, source.post, source.single   # POST, "somechannel", 123, True
    source.link                                                # https://t.me/somechannel/123?single

Who decides what. With Telegram at hand (`tgdl.app.sources`) TDLib's own link parser is the
authority: it is given `Source.link` and says what the link is and which chat and message it
names. What is read here is only what has to be known without TDLib:

- that the text is a reference at all, and its cleaned form (white space and `<>` around it,
  a missing scheme, another host name, the `/s/` of the web preview, a trailing slash);
- the username or the private chat number of the link, so that `export`, `verify` and
  `search` find a channel that is already on the disk without connecting;
- the post number, so that a link that `--messages` rules out is a usage error before
  anything starts when it is the only source (`messages_conflict`);
- `?comment=`, which TDLib resolves, without a word, to a message of another chat (the
  discussion group).

A link this module does not read is `SourceKind.OTHER`: TDLib names its kind.

`LinkedPosts` turns the linked posts of a chat into what `ChannelFlow(only=...)` takes.
"""

from __future__ import annotations

import dataclasses
import re
import sys
import unicodedata
from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, unquote

from tgdl.models import Context, Entry, Message
from tgdl.selection import SERVER_SHIFT, Selection, post_number

if TYPE_CHECKING:
    from tgdl.indexer.filters import MediaFilter

#: Longer than any chat title, username or link: such a text is refused, not looked up.
MAX_SOURCE_LENGTH = 512
#: Messages in the largest album Telegram makes; their numbers are consecutive.
ALBUM_SIZE = 10
#: Characters of a typed text shown in a message before it is cut.
SHOWN_LENGTH = 80
#: A list of sources is short: `--from-file` refuses a larger file (a video, a log) at once.
MAX_SOURCE_FILE_SIZE = 1 << 20
#: Sources one `--from-file` may hold.
MAX_FILE_SOURCES = 1000

_AT_RE = re.compile(r"[A-Za-z0-9_]{1,64}")
_USERNAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{3,31}")
_HTTP_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:(?P<sub>[a-z0-9_]+)\.t\.me|t\.me|telegram\.me|telegram\.dog)"
    r"(?P<rest>(?:[/?#].*)?)",
    re.IGNORECASE | re.DOTALL,
)
_TG_RE = re.compile(r"tg:(?://)?(?P<rest>.*)", re.IGNORECASE | re.DOTALL)

#: First path words of t.me links that are not usernames. The list need not be complete: a
#: word missing here is looked up as a username, and with Telegram at hand TDLib decides.
_RESERVED = frozenset(
    {
        *("addemoji", "addlist", "addstickers", "addtheme", "boost", "call", "confirmphone"),
        *("contact", "giftcode", "invoice", "joinchat", "login", "nft", "proxy", "setlanguage"),
        *("share", "socks", "stars"),
    }
)
#: Query keys that make a link to a chat a link to something else (a bot command, a video
#: chat, a story, …).
_OTHER_KEYS = frozenset(
    {
        *("admin", "appname", "attach", "boost", "choose", "direct", "game", "livestream", "ref"),
        *("start", "startapp", "startattach", "startchannel", "startgroup", "story", "videochat"),
        "voicechat",
    }
)
#: The options this module reads.
_READ_KEYS = frozenset({"domain", "post", "channel", "single", "comment", "invite", *_OTHER_KEYS})
#: The code of an invite link, after `+`, `joinchat/` or `invite=`.
_INVITE_CODE_RE = re.compile(r"(\+|joinchat/|invite=)([^/?&#\s<>]+)", re.IGNORECASE)
_BIDI = frozenset("\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u061c")
#: Characters that take no room and that no ordinary name needs: a text that holds one looks
#: like another text (a zero-width space in a link, a byte-order mark inside a line).
_INVISIBLE = frozenset("\u180e\u200b\u2060\u2061\u2062\u2063\u2064\u206a\u206b\u206c\u206d\u206e\u206f\ufeff")
#: The zero-width non-joiner and joiner: names need them between letters of other scripts and
#: in emoji; between plain ASCII characters (or at an end) they join nothing.
_JOINERS = frozenset("\u200c\u200d")


# ─── What was typed ───────────────────────────────────────────


class SourceKind(StrEnum):
    QUERY = "query"  # a numeric id or part of a title: the chat list decides
    CHAT = "chat"  # an @username, or a link to a chat
    POST = "post"  # a link to one message
    INVITE = "invite"  # an invite link
    OTHER = "other"  # a Telegram link of a kind this module does not read


@dataclass(frozen=True, slots=True)
class Source:
    """One source as it was typed. Everything but `text` is empty for a query."""

    #: The text, without the white space around it; a reference also loses its `<>`.
    text: str
    kind: SourceKind = SourceKind.QUERY
    #: The link in the form given to TDLib: `https://t.me/…` or `tg://…`. Empty for a query
    #: and for a bare @username.
    link: str = ""
    #: The public chat's username, without the `@`, as typed.
    username: str = ""
    #: The number of a private link (`t.me/c/<channel>/…`); see `chat_id`.
    channel: int = 0
    #: The message number the link shows; 0 when it names a whole chat.
    post: int = 0
    #: `?single`: the message alone, not the album it is part of.
    single: bool = False
    #: `?comment=` (on a link of any kind): TDLib opens a comment below the post, which
    #: lives in another chat.
    comment: bool = False
    #: Why the text cannot be used at all (not a title, not a readable link); else empty.
    problem: str = ""

    @property
    def is_query(self) -> bool:
        """True for an id or a title that the chat list resolves as it always did."""
        return self.kind is SourceKind.QUERY and not self.problem

    @property
    def chat_id(self) -> int | None:
        """The chat a private link names (`t.me/c/1234567890/…` is chat -1001234567890)."""
        return -(10**12) - self.channel if self.channel else None

    @property
    def message_id(self) -> int:
        """`Message.id` of the linked post (0 without one)."""
        return self.post << SERVER_SHIFT

    @property
    def key(self) -> str:
        """Equal for two texts that are plainly the same source. Usernames and titles ignore
        case; the code of an invite link does not (`t.me/+AbC` and `t.me/+abc` are two
        different invitations)."""
        if self.kind is SourceKind.INVITE:
            return self.link
        return (self.link or self.text).casefold()


def shown(text: str, limit: int = SHOWN_LENGTH) -> str:
    """A typed or foreign text as a message may show it: control characters, text-direction
    marks and invisible characters made visible, and cut at `limit` characters. Still not
    markup: escape it, or print it as `Text`.

    Every message that quotes what was typed, a chat title or an error text of Telegram goes
    through here, so this is where a text that only looks like another one is told apart: a
    zero-width space, a word joiner or a byte-order mark inside it, or a joiner between two
    plain ASCII characters, shows as U+FFFD. What names need stays as it is: joiners in
    emoji and in other scripts, variation selectors, the tag characters of flags, a soft
    hyphen. The console (`tgdl.safetext.printable`) leaves them all alone: it makes
    everything printed safe for the terminal, and must not change how names look."""
    head = text[: limit + 1]
    clean = "".join(
        "\N{REPLACEMENT CHARACTER}"
        if ch in _BIDI
        or ch in _INVISIBLE
        or unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp")
        or (ch in _JOINERS and _joins_nothing(head, i))
        else ch
        for i, ch in enumerate(head)
    )
    if len(text) > limit:
        return f"{clean[:limit]}… ({len(text)} characters)"
    return clean


def _joins_nothing(text: str, i: int) -> bool:
    """Whether the joiner at `text[i]` stands at an end of the text or between two ASCII
    characters, where it joins nothing a name needs."""
    return i == 0 or i == len(text) - 1 or (text[i - 1].isascii() and text[i + 1].isascii())


def shown_source(text: str) -> str:
    """A source as typed, as a message shows it (`shown`); in a link, the code of an
    invitation keeps only its first characters: it is a key to its chat."""
    if parse_source(text).kind in (SourceKind.INVITE, SourceKind.OTHER):
        text = _INVITE_CODE_RE.sub(lambda m: f"{m[1]}{m[2][:4]}…", text)
    return shown(text.strip())


def parse_source(text: str) -> Source:
    """Read one source. Never raises: what cannot be used has a `problem`."""
    typed = text.strip()
    if len(typed) > MAX_SOURCE_LENGTH:
        return Source(
            typed[:MAX_SOURCE_LENGTH],
            problem=f"{shown(typed)} is too long to be a chat title, a username or a link.",
        )
    inner = typed[1:-1].strip() if typed.startswith("<") and typed.endswith(">") else typed
    if not inner or any(ch.isspace() or unicodedata.category(ch) == "Cc" for ch in inner):
        return Source(typed)  # a link is one word; a title may be anything
    if inner.startswith("@"):
        name = inner[1:]
        return Source(inner, SourceKind.CHAT, username=name) if _AT_RE.fullmatch(name) else Source(typed)
    if match := _TG_RE.fullmatch(inner):
        return _tg_link(inner, match["rest"])
    if match := _HTTP_RE.fullmatch(inner):
        return _web_link(inner, match["sub"] or "", match["rest"])
    return Source(typed)


def _number(value: str | None) -> int:
    """A chat or message number of a link; 0 when the text is not one."""
    if value and value.isascii() and value.isdigit() and len(value) <= 12:
        return int(value)
    return 0


def _params(query: str) -> dict[str, str]:
    """The options of a link as TDLib reads them: a key as it is written, and the first of a
    key that is repeated."""
    params: dict[str, str] = {}
    for key, value in parse_qsl(query, keep_blank_values=True):
        params.setdefault(key, value)
    return params


def _misspelled(params: Collection[str]) -> bool:
    """An option read here written in other letters (`?SINGLE`, `&POST=5`): TDLib ignores
    it, so the link is not what it looks like, and TDLib alone says what it is."""
    return any(key.lower() in _READ_KEYS and key not in _READ_KEYS for key in params)


def _is_username(word: str) -> bool:
    return _USERNAME_RE.fullmatch(word) is not None and word.lower() not in _RESERVED


def _web_link(typed: str, subdomain: str, rest: str) -> Source:
    rest = rest.partition("#")[0]
    path, _, query = rest.partition("?")
    raw = [part for part in path.split("/") if part]
    if subdomain:  # https://username.t.me/123
        raw.insert(0, subdomain)
    if len(raw) > 1 and raw[0] == "s":  # the web preview: t.me/s/username
        raw = raw[1:]
    if not raw:
        return Source(
            typed,
            problem=f"{shown(typed)} names no chat: a link looks like https://t.me/username "
            "or https://t.me/username/123.",
        )
    link = "https://t.me/" + "/".join(raw) + (f"?{query}" if query else "")
    params = _params(query)
    other = Source(typed, SourceKind.OTHER, link=link, comment="comment" in params)
    parts = [unquote(part) for part in raw]
    first, tail = parts[0], parts[1:]
    if first.startswith("+"):
        code = first[1:]
        # t.me/+15551234567 is a phone number, not an invitation.
        return Source(typed, SourceKind.INVITE, link=link) if code and not code.isdigit() else other
    if first.lower() == "joinchat":
        return Source(typed, SourceKind.INVITE, link=link) if tail else other
    if first.lower() == "c":
        return _chat_or_post(typed, link, params, channel=_number(tail[0]) if tail else 0, tail=tail[1:])
    if not _is_username(first) or _OTHER_KEYS & params.keys():
        return other
    return _chat_or_post(typed, link, params, username=first, tail=tail)


def _chat_or_post(
    typed: str,
    link: str,
    params: dict[str, str],
    *,
    username: str = "",
    channel: int = 0,
    tail: Sequence[str] = (),
) -> Source:
    """`…/<post>`, or `…/<topic>/<post>`, after the chat; nothing after it names the chat."""
    other = Source(typed, SourceKind.OTHER, link=link, comment="comment" in params)
    if (not username and not channel) or _misspelled(params):
        return other
    if not tail:
        return Source(typed, SourceKind.CHAT, link=link, username=username, channel=channel)
    if len(tail) > 2 or not all(_number(part) for part in tail):
        return other
    return Source(
        typed,
        SourceKind.POST,
        link=link,
        username=username,
        channel=channel,
        post=_number(tail[-1]),
        single="single" in params,
        comment="comment" in params,
    )


def _tg_link(typed: str, rest: str) -> Source:
    rest = rest.partition("#")[0]
    path, _, query = rest.partition("?")
    action = path.strip("/").lower()
    link = f"tg://{action}" + (f"?{query}" if query else "")
    params = _params(query)
    other = Source(typed, SourceKind.OTHER, link=link, comment="comment" in params)
    if action == "join":
        return Source(typed, SourceKind.INVITE, link=link) if params.get("invite") else other
    if action == "resolve":
        username = params.get("domain", "")
        if not _is_username(username) or _OTHER_KEYS & params.keys():
            return other
        channel = 0
    elif action == "privatepost":
        username, channel = "", _number(params.get("channel"))
    else:
        return other
    tail = [params["post"]] if "post" in params else []
    return _chat_or_post(typed, link, params, username=username, channel=channel, tail=tail)


# ─── Several sources ──────────────────────────────────────────


def source_lines(text: str) -> list[str]:
    """The sources in the text of a file: one per line; blank lines and lines that start
    with `#` are skipped."""
    lines = (line.strip() for line in text.lstrip("\ufeff").splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def stdin_is_terminal() -> bool:
    """Whether standard input is the terminal (nothing was piped in): reading it would
    wait for the user to type."""
    isatty = getattr(sys.stdin, "isatty", None)
    try:
        return bool(isatty()) if isatty is not None else False
    except (OSError, ValueError):  # closed, or not a stream at all
        return False


def read_source_file(name: str) -> list[str]:
    """The sources of the file `name` (`-` is standard input). This is the module's only
    I/O. UTF-8 with or without a byte-order mark; UTF-16 with one, which is what Windows
    PowerShell writes with `>`. Raises `ValueError` with a text for the user, also for a
    file that is plainly no list of sources (a video, a log): more than
    `MAX_SOURCE_FILE_SIZE` bytes, not text, more than `MAX_FILE_SOURCES` sources. Only
    that much is read."""
    data: bytes | str
    if name == "-":
        buffer = getattr(sys.stdin, "buffer", None)
        data = (
            buffer.read(MAX_SOURCE_FILE_SIZE + 1)
            if buffer is not None
            else sys.stdin.read(MAX_SOURCE_FILE_SIZE + 1)
        )
        label = "standard input"
    else:
        label = f"the file {shown(name, MAX_SOURCE_LENGTH)}"  # a path is not cut short
        try:
            with Path(name).open("rb") as stream:
                data = stream.read(MAX_SOURCE_FILE_SIZE + 1)
        except OSError as exc:
            raise ValueError(f"--from-file: cannot read {label}: {exc.strerror or exc}") from None
    if len(data) > MAX_SOURCE_FILE_SIZE:
        raise ValueError(
            f"--from-file: {label} is larger than {MAX_SOURCE_FILE_SIZE >> 20} MB: that is not a list of "
            "sources (one chat per line)"
        )
    if isinstance(data, bytes):
        encoding = "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
        try:
            data = data.decode(encoding)
        except UnicodeDecodeError:
            raise ValueError(f"--from-file: {label} is not UTF-8 text") from None
    if "\x00" in data:
        raise ValueError(f"--from-file: {label} is not a text file: that is not a list of sources")
    lines = source_lines(data)
    if len(lines) > MAX_FILE_SOURCES:
        raise ValueError(
            f"--from-file: {label} has {len(lines)} sources: one command takes at most "
            f"{MAX_FILE_SOURCES} (split the list)"
        )
    return lines


def unique_sources(texts: Iterable[str]) -> list[str]:
    """The texts in their order, without the ones that repeat an earlier one."""
    seen: dict[str, str] = {}
    for text in texts:
        if text.strip():
            seen.setdefault(parse_source(text).key, text)
    return list(seen.values())


def messages_conflict(
    source: Source, ranges: Sequence[tuple[int, int]], ids: Collection[int] | None = None
) -> str | None:
    """Why the message `ranges` and exact `ids` of `--messages` (numbers, and `id:N`) can
    accept nothing a post link names, or None when they can. A link that does not say
    `?single` also names the other messages of the post's album: they are at most
    `ALBUM_SIZE - 1` numbers away."""
    if source.kind is not SourceKind.POST or (not ranges and ids is None):
        return None
    named = Selection(messages=tuple(ranges), message_ids=None if ids is None else frozenset(ids))
    if _within(named, source.post, album=not source.single):
        return None
    album = "" if source.single else ", nor any message of an album it is part of"
    return (
        f"--messages leaves out post {source.post} of {shown(source.text)}{album}: "
        "nothing could be downloaded from that link"
    )


def sources_from_args(
    typed: Sequence[str],
    from_file: str | None,
    selection: Selection | None = None,
    *,
    yes: bool = False,
) -> list[str]:
    """The sources of `tgdl download`: the ones typed, then the ones of `--from-file`, each
    once. Raises `ValueError` (a usage error) when there is none, when standard input was
    given without `--yes`, or when `--messages` rules out the post link that is the only
    source. With several, such a link is one source that cannot be used, judged once the
    chats are known (`tgdl.app.sources.resolve_sources`): the same chat may be named whole."""
    if from_file == "-" and stdin_is_terminal():
        raise ValueError(
            "--from-file - reads the sources from standard input, which is this terminal: nothing was "
            "piped in. Pipe a list in (cat sources.txt | tgdl download --from-file - --yes) or name "
            "the file (--from-file sources.txt)"
        )
    if from_file == "-" and not yes:
        raise ValueError(
            "--from-file - reads the sources from standard input, so no question can be asked: add --yes"
        )
    texts = unique_sources([*typed, *(read_source_file(from_file) if from_file else ())])
    if not texts:
        if from_file:
            raise ValueError("--from-file: no source in it (one per line; lines starting with # are skipped)")
        raise ValueError(
            "no source given: name a chat (id, title, @username or link) or use --from-file. "
            'In PowerShell an @username needs quotes: "@name"'
        )
    if selection and len(texts) == 1:
        problem = messages_conflict(parse_source(texts[0]), selection.messages, selection.message_ids)
        if problem:
            raise ValueError(problem)
    return texts


# ─── The posts of a chat, as a selection ──────────────────────


@dataclass(frozen=True, slots=True)
class Post:
    """One linked message."""

    #: `Message.id` of the message.
    message_id: int
    #: Its album (`Message.album_id`) when the link stands for the whole album; 0 when it
    #: stands for the message alone (no album, or `?single`).
    album_id: int = 0

    @property
    def number(self) -> int:
        """The number the link shows."""
        return post_number(self.message_id)


def _accepts(selection: Selection, message_id: int) -> bool:
    """Whether the message criteria of `selection` accept this `Message.id`."""
    probe = Selection(messages=selection.messages, message_ids=selection.message_ids)
    entry = Entry(msg=Message(id=message_id, chat_id=0, date=0), ctx=Context(), path=Path())
    return probe.accepts(entry, Path())


def _within(selection: Selection, number: int, *, album: bool) -> bool:
    """Whether the message criteria of `selection` can accept post `number` or, with
    `album`, another message of an album it may be part of: the numbers of an album are
    consecutive, so they are at most `ALBUM_SIZE - 1` away."""
    if not selection.messages and selection.message_ids is None:
        return True
    reach = ALBUM_SIZE - 1 if album else 0
    numbers = range(max(1, number - reach), number + reach + 1)
    return any(_accepts(selection, n << SERVER_SHIFT) for n in numbers)


@dataclass(frozen=True, slots=True)
class LinkedPosts:
    """What `ChannelFlow(only=...)` takes for the linked posts of one chat.

    Called with the channel's history it returns the `Selection`: it is made once the
    history is there, because the other messages of an album are found in it
    (`Message.album_id`). `base` holds the other criteria of the command (`--since`,
    `--messages`, `--name`, …), and every one of them must hold as well: of the linked
    messages only those its message numbers accept are kept, and its dates, names and size
    limit stay as they are.
    """

    posts: tuple[Post, ...]
    base: Selection | None = None

    def __call__(self, messages: Sequence[Message]) -> Selection:
        kept = self._kept(messages)
        if self.base is None:
            return Selection.of_messages(kept)
        return dataclasses.replace(self.base, messages=(), message_ids=frozenset(kept))

    def _kept(self, messages: Sequence[Message]) -> set[int]:
        ids = {post.message_id for post in self.posts}
        albums = {post.album_id for post in self.posts if post.album_id}
        if albums:
            ids |= {message.id for message in messages if message.album_id in albums}
        base = self.base
        if base is None or (not base.messages and base.message_ids is None):
            return ids
        return {i for i in ids if _accepts(base, i)}

    def describe(self) -> str:
        """`post 123`, `post 123 and its album`, `posts 123, 130`."""
        if len(self.posts) == 1:
            post = self.posts[0]
            return f"post {post.number}" + (" and its album" if post.album_id else "")
        return "posts " + ", ".join(str(post.number) for post in self.posts)

    def conflict(self) -> str | None:
        """Why the message numbers of `base` (`--messages`) leave out every linked post and
        the albums the links stand for, or None when they may not."""
        base = self.base
        if base is None or any(_within(base, post.number, album=bool(post.album_id)) for post in self.posts):
            return None
        links = "that link" if len(self.posts) == 1 else "those links"
        return f"--messages leaves out {self.describe()}: nothing could be downloaded from {links}"

    def why_nothing(
        self, messages: Sequence[Message], entries: Iterable[Entry], media_filter: MediaFilter | None
    ) -> str:
        """Why the selection takes no file of the channel, in one line for the user:
        `entries` is the channel's index, `media_filter` the file types chosen."""
        what = f"Nothing to download from {self.describe()}"
        one = len(self.posts) == 1
        kept = self._kept(messages)
        if not kept:
            return f"{what}: --messages leaves {'it' if one else 'them'} out."
        linked = [message for message in messages if message.id in kept]
        if not linked:
            return (
                f"{what}: {'it is' if one else 'they are'} not in the history tgdl has of this channel "
                "(fetch its new messages first)."
            )
        files = [message for message in linked if message.media is not None]
        if not files:
            return f"{what}: {'it has' if one else 'they have'} no file, only text."
        if media_filter is not None and not any(media_filter.accepts(message) for message in files):
            kinds = sorted({str(message.media.kind) for message in files if message.media is not None})
            return f"{what}: the file types chosen leave out {_kinds(kinds, one)}."
        if any(entry.msg.id in kept for entry in entries):
            assert self.base is not None  # nothing but its other criteria can leave them out
            others = dataclasses.replace(self.base, messages=(), message_ids=None).describe()
            return f"{what}: the other options ({others}) leave out {'its file' if one else 'their files'}."
        return (
            f"{what}: the channel's index has no entry of its own for "
            f"{'its file' if one else 'their files'} (a file posted more than once is listed once)."
        )


def _kinds(kinds: Sequence[str], one: bool) -> str:
    """`["video"]` -> `its video`; `["document", "photo"]` -> `its document and photo files`."""
    owner = "its" if one else "their"
    if len(kinds) == 1:
        return f"{owner} {kinds[0].replace('_', ' ')}" + ("" if one else " files")
    return f"{owner} " + " and ".join(kind.replace("_", " ") for kind in kinds) + " files"


__all__ = [
    "ALBUM_SIZE",
    "MAX_SOURCE_LENGTH",
    "LinkedPosts",
    "Post",
    "Source",
    "SourceKind",
    "messages_conflict",
    "parse_source",
    "read_source_file",
    "shown",
    "shown_source",
    "source_lines",
    "sources_from_args",
    "unique_sources",
]
