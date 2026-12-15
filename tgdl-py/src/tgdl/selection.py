"""What to download: a selection of a channel's files by message date, message number,
forum topic, hashtag, pinned posts, path and size.

A `Selection` only restricts which entries of an index are downloaded. It never changes
indexing: every file is still indexed and placed as without it, and the paths, statuses,
manifest records and exports of the files it leaves out are untouched.

The module is pure (no terminal, no TDLib, no I/O), so every command can share it:

    selection = Selection(since=parse_since("2026-01-01"), names=("*.pdf",))
    wanted = selection.filter(pending_entries, out_dir)
    print(selection.describe())            # since 2026-01-01 · name "*.pdf"

    Selection.of_messages(ids)             # exactly these `Message.id` values

Every criterion that is set must hold (AND); a criterion with several values (message
ranges, name patterns) holds when any of them does. `Selection()` is empty: it accepts
every entry.

Message numbers. `Message.id` is TDLib's id: for a message that exists on the server it is
the server's number shifted left by 20 bits, and that server number is what a message link
shows (`t.me/c/1234/456` is post 456, `Message.id` 456 << 20). `post_number` is that
mapping. A number N given in `messages` matches the message whose post number is N, however
large N is: `1048576` is post 1048576, never post 1 (whose `Message.id` is 1048576). Ids that
are not multiples of 2**20 (messages that only exist locally, histories written by other
tools) have no post number and are matched by the id itself. `message_ids` holds exact
`Message.id` values and nothing else; on the command line they are written `id:N`
(`parse_message_spec`): `id:478150656` is post 456.

Topics, hashtags and pinned posts are known only once the channel's history is there: a
topic is named by what the user typed and looked up among the channel's topics, a hashtag
also counts for the other files of an album that carries it in its caption, a pinned post
brings its whole album. `for_channel(messages, info)` works that out for one channel; a
selection that names any of them accepts an entry only after it (`accepts` refuses to
guess).

The parsers raise `ValueError` with a text meant for the user.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from functools import lru_cache
from pathlib import Path

from tgdl.indexer.enrich import propagate_album_captions
from tgdl.indexer.tags import entity_hashtags, normalize_tag
from tgdl.indexer.text import fold
from tgdl.models import ChannelInfo, Entry, Message
from tgdl.safetext import one_line

#: TDLib ids of server messages are the server's number shifted by this many bits.
SERVER_SHIFT = 20

#: Message numbers listed by `describe()` before it only counts the rest.
_DESCRIBED_MESSAGES = 6
#: The topic of the messages of a forum that name none (`Message.topic_id` None): Telegram's
#: "General" topic, as the `forum_topics` strategy files them.
GENERAL_TOPIC_ID = 1
#: Topics an error lists before it only counts the rest.
_LISTED_TOPICS = 20
#: Characters of a topic name a message shows.
_TOPIC_NAME_LENGTH = 60

_SIZE_UNITS = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4, "p": 1024**5}
_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?|\.\d+)\s*([kmgtp]?)(?:i?b)?", re.IGNORECASE)
_RANGE_RE = re.compile(r"(\d+)(?:\s*-\s*(\d+))?")
_ID_RE = re.compile(r"id:\s*(\d+)", re.IGNORECASE)


def _is_server_id(value: int) -> bool:
    """Whether `value` has the form of the TDLib id of a server message."""
    return value > 0 and value % (1 << SERVER_SHIFT) == 0


def post_number(message_id: int) -> int:
    """The number a message link shows for `message_id` (the id itself when it is not the
    id of a server message)."""
    return message_id >> SERVER_SHIFT if _is_server_id(message_id) else message_id


# ─── The selection ────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Selection:
    """Which files of a channel to download. Immutable; build variants with
    `dataclasses.replace`."""

    #: First moment accepted (`Message.date`). Without a time zone it is local time.
    since: datetime | None = None
    #: Last moment accepted, inclusive.
    until: datetime | None = None
    #: Inclusive `(first, last)` ranges of post numbers (see the module text).
    messages: tuple[tuple[int, int], ...] = ()
    #: Exact `Message.id` values; None when messages are not chosen this way. An empty set
    #: is a criterion too: it accepts nothing.
    message_ids: frozenset[int] | None = None
    #: Patterns on the path inside the channel folder; any of them may match.
    names: tuple[str, ...] = ()
    #: Largest size accepted, in bytes. Files of unknown size (0) always pass.
    max_size: int | None = None
    #: `--topic`: forum topics as typed — a topic's name, part of one, or its id — not looked
    #: up yet; `for_channel` finds them (`topic_ids`). Any of them.
    topics: tuple[str, ...] = ()
    #: Forum topics as `(topic id, name)`: files of messages in any of them. What
    #: `for_channel` found for `topics`, or what sync kept from a download.
    topic_ids: tuple[tuple[int, str], ...] = ()
    #: `--tag`: hashtags as the tag index keys them (`normalize_tag`: no `#`, case-folded); a
    #: file passes when its message carries any of them.
    tags: tuple[str, ...] = ()
    #: `--pinned`: only files of pinned posts.
    pinned: bool = False
    #: The `Message.id`s of the channel that `topics`, `topic_ids`, `tags` and `pinned` accept,
    #: worked out by `for_channel`; None before. Make it again after changing one of them.
    within: frozenset[int] | None = None

    def __post_init__(self) -> None:
        since, until = self.since, self.until
        if since is not None and until is not None and _timestamp(since) > _timestamp(until):
            raise ValueError(
                f"nothing can match: since {_moment(since, time.min)} is after "
                f"until {_moment(until, time.max)}"
            )

    @classmethod
    def of_messages(cls, ids: Iterable[int]) -> Selection:
        """The files of exactly these messages (`Message.id` values, e.g. a post and the
        other members of its album)."""
        return cls(message_ids=frozenset(ids))

    @property
    def is_empty(self) -> bool:
        """True when no criterion is set: every entry is accepted."""
        return (
            self.since is None
            and self.until is None
            and not self.messages
            and self.message_ids is None
            and not self.names
            and self.max_size is None
            and not self.needs_history
        )

    @property
    def needs_history(self) -> bool:
        """True when a criterion needs the channel's history and topics (`for_channel`)."""
        return bool(self.topics or self.topic_ids or self.tags or self.pinned)

    def __bool__(self) -> bool:
        return not self.is_empty

    def for_channel(self, messages: Sequence[Message], info: ChannelInfo) -> Selection:
        """This selection for one channel: `topics` looked up among the channel's topics, and
        the messages the topics, the hashtags and `pinned` accept (`within`). `messages` is the
        channel's history, `info` what Telegram says about the channel. A selection without
        such criteria is returned as it is.

        Raises `ValueError` (a text for the user) when the chat is no forum, or a topic is not
        there or could be several."""
        if not self.needs_history:
            return self
        found = list(self.topic_ids)
        for query in self.topics:
            topic = find_topic(query, info)
            if topic not in found:
                found.append(topic)
        ids = {m.id for m in messages}
        if found:
            wanted = {topic_id for topic_id, _ in found}
            ids &= {m.id for m in messages if _topic_of(m) in wanted}
        if self.tags:
            ids &= _tagged(messages, self.tags)
        if self.pinned:
            ids &= _pinned(messages, info)
        return dataclasses.replace(self, topics=(), topic_ids=tuple(found), within=frozenset(ids))

    def unmatched(self, messages: Sequence[Message], info: ChannelInfo) -> list[str]:
        """Why the topics, hashtags or `pinned` of this selection take nothing at all in the
        channel, one sentence each (none when each of them takes something)."""
        lines = [
            f"No message of this channel carries #{tag}."
            for tag in self.tags
            if not _tagged(messages, (tag,))
        ]
        if self.pinned and not _pinned(messages, info):
            lines.append("No message of this channel is pinned.")
        return lines

    def accepts(self, entry: Entry, out_dir: Path) -> bool:
        """Whether `entry` is part of the selection. `out_dir` is the channel folder its
        path is relative to (what the name patterns see)."""
        msg = entry.msg
        if self.since is not None and msg.date < _timestamp(self.since):
            return False
        if self.until is not None and msg.date > _timestamp(self.until):
            return False
        if (self.messages or self.message_ids is not None) and not self._has_message(msg.id):
            return False
        if self.needs_history:
            if self.within is None:
                raise RuntimeError(
                    "topics, hashtags and pinned posts are known per channel: use for_channel first"
                )
            if msg.id not in self.within:
                return False
        if self.max_size is not None and entry.size > self.max_size:
            return False
        if self.names:
            shown = _shown_path(entry.path, out_dir)
            return any(_name_matcher(pattern)(shown) for pattern in self.names)
        return True

    def filter(self, entries: Iterable[Entry], out_dir: Path) -> list[Entry]:
        """The entries the selection accepts, in their order."""
        return [entry for entry in entries if self.accepts(entry, out_dir)]

    def describe(self) -> str:
        """One short line for messages: `since 2026-01-01 · messages 120-180 · name "*.pdf"
        · up to 2.0 GB`. It contains what the user typed: never print it as markup."""
        parts: list[str] = []
        if self.since is not None:
            parts.append(f"since {_moment(self.since, time.min)}")
        if self.until is not None:
            parts.append(f"until {_moment(self.until, time.max)}")
        if self.messages or self.message_ids is not None:
            parts.append(self._describe_messages())
        if self.topic_ids or self.topics:
            shown = [_topic_name(topic_id, name) for topic_id, name in self.topic_ids]
            parts.append("topic " + " or ".join([*shown, *(f'"{query}"' for query in self.topics)]))
        if self.tags:
            parts.append("tag " + " or ".join(f"#{tag}" for tag in self.tags))
        if self.pinned:
            parts.append("pinned")
        if self.names:
            parts.append("name " + " or ".join(f'"{pattern}"' for pattern in self.names))
        if self.max_size is not None:
            parts.append(f"up to {_fmt_size(self.max_size)}")
        return " · ".join(parts) or "everything"

    # ── internals ──

    def _has_message(self, message_id: int) -> bool:
        if self.message_ids is not None and message_id in self.message_ids:
            return True
        number = post_number(message_id)
        return any(first <= number <= last for first, last in self.messages)

    def _describe_messages(self) -> str:
        labels = [str(first) if first == last else f"{first}-{last}" for first, last in self.messages]
        ids = self.message_ids or frozenset()
        labels += _runs(sorted({post_number(i) for i in ids if _is_server_id(i)}))
        # An id without a post number is not post N: say what it is.
        labels += [f"id:{i}" for i in sorted(i for i in ids if not _is_server_id(i))]
        if not labels:
            return "no message"
        single = len(labels) == 1 and "-" not in labels[0]
        if len(labels) > _DESCRIBED_MESSAGES:
            labels = [*labels[:_DESCRIBED_MESSAGES], f"… {len(labels) - _DESCRIBED_MESSAGES} more"]
        return ("message " if single else "messages ") + ", ".join(labels)


def _runs(numbers: list[int]) -> list[str]:
    """Sorted numbers with consecutive ones joined: [4, 5, 6, 9] -> ["4-6", "9"]."""
    labels: list[str] = []
    start = 0
    for i in range(1, len(numbers) + 1):
        if i == len(numbers) or numbers[i] != numbers[i - 1] + 1:
            first, last = numbers[start], numbers[i - 1]
            labels.append(str(first) if first == last else f"{first}-{last}")
            start = i
    return labels


def _timestamp(moment: datetime) -> float:
    """`moment` as unix time, the unit of `Message.date`. A local time the platform cannot
    convert (on Windows: 1970-01-01 and earlier, and the far future) is read as UTC: no
    message is within decades of it, so its hours decide nothing."""
    try:
        return moment.timestamp()
    except (OSError, OverflowError, ValueError):
        return (moment.replace(tzinfo=None) - datetime(1970, 1, 1)).total_seconds()


def _moment(value: datetime, whole_day: time) -> str:
    """A bound as it was meant: only the date when it stands for a whole day."""
    if value.tzinfo is None and value.time() == whole_day:
        return value.date().isoformat()
    return value.isoformat(sep=" ", timespec="seconds" if value.second or value.microsecond else "minutes")


def _fmt_size(num_bytes: int) -> str:
    """Binary multiples, written like `tgdl.ui.fmt_size` writes them: 2147483648 -> '2.0 GB'."""
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024:
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} PB"


# ─── Topics, hashtags and pinned posts ────────────────────────


def channel_topics(info: ChannelInfo) -> dict[int, str]:
    """The topics of a forum by id, "General" included; empty for a chat that is no forum."""
    topics = dict(info.topics)
    if (info.is_forum or topics) and GENERAL_TOPIC_ID not in topics:
        topics[GENERAL_TOPIC_ID] = "General"
    return topics


def find_topic(query: str, info: ChannelInfo) -> tuple[int, str]:
    """The topic `query` names (what `--topic` took): a topic id, else a topic name compared
    as `--name` compares names (case, accents and runs of spaces do not count). A name equal
    to it wins; else the one topic whose name contains it. Returns `(topic id, name)`.

    Raises `ValueError` for a chat that is no forum, and for a topic that is not there or
    could be several: the message lists the topics (several: with their ids, which settle it)."""
    topics = channel_topics(info)
    typed = repr(query)
    if not topics:
        raise ValueError(f"--topic {typed}: this chat is not a forum, so it has no topics")
    text = query.strip()
    if text.isascii() and text.isdigit() and int(text) in topics:
        return int(text), topics[int(text)]
    wanted = fold(text)
    folded = {topic_id: fold(name) for topic_id, name in topics.items()}
    exact = [topic_id for topic_id, name in folded.items() if name == wanted]
    found = exact or [topic_id for topic_id, name in folded.items() if wanted and wanted in name]
    if len(found) == 1:
        return found[0], topics[found[0]]
    if not found:
        listed = sorted(topics, key=lambda topic_id: (folded[topic_id], topic_id))
        raise ValueError(
            f"--topic {typed}: no topic of this chat has that name or id. Its topics: "
            + _topic_list(listed, topics)
        )
    found.sort()
    advice = "give the topic id" if exact else "give more of the name, or the topic id"
    raise ValueError(
        f"--topic {typed} matches {len(found)} topics: {_topic_list(found, topics)}. To take one, "
        f"{advice} (--topic {found[0]}); to take them all, give each one"
    )


def _topic_list(ids: Sequence[int], topics: Mapping[int, str]) -> str:
    labels = [f"{_short(topics[topic_id])!r} ({topic_id})" for topic_id in ids[:_LISTED_TOPICS]]
    if len(ids) > _LISTED_TOPICS:
        labels.append(f"… {len(ids) - _LISTED_TOPICS} more")
    return ", ".join(labels)


def _short(name: str) -> str:
    """A topic name on one line, cut to `_TOPIC_NAME_LENGTH` characters."""
    line = one_line(name)
    return line if len(line) <= _TOPIC_NAME_LENGTH else line[: _TOPIC_NAME_LENGTH - 1] + "…"


def _topic_name(topic_id: int, name: str) -> str:
    """A topic as `describe()` writes it: its name in quotes, or its id without a name."""
    return f'"{_short(name)}"' if name.strip() else f"id {topic_id}"


def _topic_of(msg: Message) -> int:
    """The forum topic of a message; a message of a forum without one is in "General"."""
    return msg.topic_id if msg.topic_id is not None else GENERAL_TOPIC_ID


def _tagged(messages: Sequence[Message], tags: Iterable[str]) -> set[int]:
    """The messages that carry one of `tags`: the hashtags Telegram marked in their text
    (`entity_hashtags`, what its search for a hashtag finds), compared without case and
    accents. A file of an album without a caption of its own carries the album's caption, as
    the indexer reads it (`propagate_album_captions`); a menu or header post that lists a
    file under a hashtag gives it nothing."""
    wanted = {fold(tag) for tag in tags}
    album_read = propagate_album_captions(list(messages), ChannelInfo(chat_id=0))
    return {msg.id for msg in album_read if wanted & {fold(tag) for tag in entity_hashtags(msg)}}


def _pinned(messages: Sequence[Message], info: ChannelInfo) -> set[int]:
    """The pinned messages — pinned when the history was fetched (`Message.is_pinned`) or in
    the channel's list of pinned messages (`ChannelInfo.pinned_ids`), as the offline copy
    counts them — with every message of their albums: an album is one post."""
    pinned = {msg.id for msg in messages if msg.is_pinned or msg.id in info.pinned_ids}
    albums = {msg.album_id for msg in messages if msg.album_id and msg.id in pinned}
    return pinned | {msg.id for msg in messages if msg.album_id and msg.album_id in albums}


# ─── Name patterns ────────────────────────────────────────────


def _fold(text: str) -> str:
    """`text` (parts separated by `/`) as the tree's search compares names: `fold` of each
    part, so accents, case, composition and runs of spaces do not count. A `/` that folding
    makes inside a part (from a full-width solidus) stays part of it."""
    return "/".join(fold(part).replace("/", "／") for part in text.split("/"))


def _shown_path(path: Path, out_dir: Path) -> str:
    """The path inside the channel folder as the layout shows it, with `/` between its parts."""
    try:
        shown = path.relative_to(out_dir)
    except ValueError:
        shown = path
    return _fold(shown.as_posix())


@lru_cache(maxsize=256)
def _name_matcher(pattern: str) -> Callable[[str], bool]:
    """The test one `--name` pattern makes on a folded path (see `parse_name`)."""
    folded = _fold(pattern.replace("\\", "/"))
    anchored = folded.startswith("/")  # at the channel folder
    if anchored:
        folded = folded.lstrip("/")
    if "*" not in folded and "?" not in folded:
        if anchored:
            return lambda shown: shown.startswith(folded)
        return lambda shown: folded in shown
    # Only * and ? are special: names from Telegram are full of brackets.
    body = "".join(".*" if char == "*" else "[^/]" if char == "?" else re.escape(char) for char in folded)
    if anchored or "/" in folded:
        # The whole path, or its end from any folder on: "material/*" is that folder anywhere.
        regex = re.compile(body if anchored else f"(?:.*/)?{body}", re.DOTALL)
        return lambda shown: regex.fullmatch(shown) is not None
    regex = re.compile(body, re.DOTALL)
    return lambda shown: regex.fullmatch(shown.rsplit("/", 1)[-1]) is not None


# ─── Parsers (the command line) ───────────────────────────────


def _parse_moment(value: str, whole_day: time) -> datetime:
    text = value.strip()
    try:
        return datetime.combine(date.fromisoformat(text), whole_day)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(
            f"invalid date {value!r}: use YYYY-MM-DD or YYYY-MM-DDTHH:MM, e.g. 2026-01-31 or 2026-01-31T18:30"
        ) from None


def parse_since(value: str) -> datetime:
    """`--since`: `YYYY-MM-DD` (from the start of that day) or an ISO date-time. Local time
    unless the text carries a UTC offset."""
    return _parse_moment(value, time.min)


def parse_until(value: str) -> datetime:
    """`--until`: `YYYY-MM-DD` (to the end of that day) or an ISO date-time, inclusive."""
    return _parse_moment(value, time.max)


def parse_messages(value: str) -> tuple[tuple[int, int], ...]:
    """`--messages`: one or more numbers and ranges separated by commas: `250`, `120-180`,
    `120-180,250`. Returns inclusive `(first, last)` pairs."""
    ranges: list[tuple[int, int]] = []
    for token in value.split(","):
        token = token.strip()
        if not token:
            continue
        match = _RANGE_RE.fullmatch(token)
        if match is None:
            raise ValueError(
                f"invalid message number {token!r}: use a number or a range, e.g. 250 or 120-180"
            )
        first = int(match.group(1))
        last = int(match.group(2)) if match.group(2) else first
        if first < 1:
            raise ValueError(f"invalid message number {token!r}: message numbers start at 1")
        if last < first:
            raise ValueError(f"invalid message range {token!r}: it ends before it starts")
        ranges.append((first, last))
    if not ranges:
        raise ValueError("no message number given: use a number or a range, e.g. 250 or 120-180")
    return tuple(ranges)


def parse_message_spec(value: str) -> tuple[tuple[tuple[int, int], ...], frozenset[int]]:
    """`--messages` as the command line takes it: what `parse_messages` reads, plus TDLib
    message ids written `id:N` (one id each, no ranges), e.g. `120-180,id:478150656`.
    Returns the ranges of post numbers (for `Selection.messages`) and the exact ids (for
    `Selection.message_ids`)."""
    ids: set[int] = set()
    numbers: list[str] = []
    for token in value.split(","):
        token = token.strip()
        if token[:3].lower() == "id:":
            ids.add(_message_id(token))
        elif token:
            numbers.append(token)
    if ids and not numbers:
        return (), frozenset(ids)
    return parse_messages(",".join(numbers)), frozenset(ids)


def _message_id(token: str) -> int:
    match = _ID_RE.fullmatch(token)
    if match is None:
        raise ValueError(
            f"invalid message id {token!r}: id: takes one TDLib message id (no range), e.g. id:478150656"
        )
    number = int(match.group(1))
    if number < 1:
        raise ValueError(f"invalid message id {token!r}: message ids start at 1")
    return number


def parse_name(value: str) -> str:
    """`--name`: a pattern on the file's path inside the channel folder (folders and file
    name, `/` or `\\` between them), ignoring case and accents as the tree's search does.

    Without `*` or `?` it matches when the path contains it. With them it is a glob (`*` any
    text, `?` one character; nothing else is special) that must match the whole file name,
    or, when the pattern has a `/`, the path from a folder on to its end (`material/*.pdf`
    matches `material/x.pdf` and `S1/material/x.pdf`). A `/` in front anchors either form at
    the channel folder (`/material/` is that folder at the top only).
    """
    if not value.strip():
        raise ValueError("the name pattern is empty")
    return value


def parse_topic(value: str) -> str:
    """`--topic`: a forum topic as the user named it — its name, part of it, or its id. It is
    looked up once the channel is loaded (`find_topic`)."""
    text = value.strip()
    if not text:
        raise ValueError("the topic is empty: give its name, part of it, or its id")
    return text


def parse_tag(value: str) -> str:
    """`--tag`: one hashtag, with or without `#` (`#Recipes`, `recipes`, `#tag@channel`).
    Returns it as the tag index keys it (`normalize_tag`: case-folded, no `#`)."""
    text = value.strip()
    body = text[1:] if text.startswith("#") else text
    name, at, channel = body.partition("@")
    tag = normalize_tag(name)
    if not tag or tag != name.casefold() or (at and not re.fullmatch(r"\w+", channel)):
        raise ValueError(
            f"invalid hashtag {value!r}: one hashtag of letters, digits and _ per --tag, with or "
            'without # (e.g. --tag recipes or --tag "#recipes"); repeat --tag for others'
        )
    return tag


def parse_size(value: str) -> int:
    """`--max-size`: bytes, or a number with a unit (`k`, `m`, `g`, `t`, `p`, optionally
    followed by `b` or `ib`), in binary multiples like the sizes tgdl shows: `500MB`, `2GB`,
    `1.5g`, `1048576`."""
    match = _SIZE_RE.fullmatch(value.strip())
    if match is None:
        raise ValueError(
            f"invalid size {value!r}: use bytes or a number with a unit, e.g. 500MB, 2GB or 1.5g"
        )
    try:
        size = int(float(match.group(1)) * _SIZE_UNITS[match.group(2).lower()])
    except OverflowError:  # hundreds of digits: no float holds it
        raise ValueError(f"invalid size {value!r}: it is too large") from None
    if size <= 0:
        raise ValueError(f"invalid size {value!r}: it must be greater than 0")
    return size


__all__ = [
    "GENERAL_TOPIC_ID",
    "SERVER_SHIFT",
    "Selection",
    "channel_topics",
    "find_topic",
    "parse_message_spec",
    "parse_messages",
    "parse_name",
    "parse_since",
    "parse_size",
    "parse_tag",
    "parse_topic",
    "parse_until",
    "post_number",
]
