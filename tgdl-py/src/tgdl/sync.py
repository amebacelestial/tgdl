"""Keeping downloaded channels up to date: the rules of `tgdl sync`, without any App.

Everything here is a value or a small function over a channel's metadata folder, so what
counts as new, where the mark goes, what the standing filter is and how `--every` is read
can be tested on their own. `tgdl.ui.flows.sync` applies them; `ChannelFlow` calls
`remember_choice` when one of its downloads starts and `remember_outcome` when it ends.

The rules:

1. **The mark.** Each channel keeps, in `.tgdl/sync.json`, the id of the newest message
   whose content was already *offered* to the user. Sync only considers files of messages
   above it (`RunFilter.is_new`): what existed when the user last downloaded from the
   channel was either chosen or left out on purpose, and is never fetched behind their back.
   The one exception are the files that download chose and could not get (`retry`).
2. **A download moves it.** When the user's choice of a download from the channel page (a
   batch included) or by `tgdl download` is final — after the confirmation, before the first
   file starts; not when it was declined or found nothing to do — the mark becomes the
   newest message of the history that run works from and the channel's standing filter is
   replaced (`remember_choice`). When it ends — finished, with failures, or cancelled after
   it started — the files it failed to download join the channel's `retry` list
   (`remember_outcome`): a failure is never the user's choice, so sync tries them again.
   The list is merged, not replaced: it loses only what is downloaded now, what is gone
   from the history, and what the new standing filter does not take (said to the user).
   A download of a one-off part of the channel — some dates or some messages, such as a
   link to a post — changes none of it (`is_one_off`): nothing else was offered.
3. **No mark yet** (a channel downloaded before sync existed): when the manifest has a
   downloaded file, the mark is the newest message of the cached history — the history the
   last visit of the channel worked from — and never below the newest downloaded file
   (`default_mark`); without any downloaded file the channel is not a sync candidate. The
   standing filter is then the kinds of files already downloaded (`infer_filter`). The
   first sync says so and writes both down (`adopt`) before it fetches anything.
4. **A sync round moves it** to the newest message of that round's history, whether files
   failed or not, when the round ran with the channel's own filter (`mark_after_round`); the
   files it selected and did not get become the retry list, so they are owed rather than
   held up by the mark (a mark that waited for one failing file took again, in every round,
   the files above it that the user had deleted on purpose). Options given for one run
   leave the mark where it is. Files of the retry list that are downloaded now, or gone,
   leave it (`finish_round`).
6. **Giving up.** Each file of the retry list counts the rounds in which its own download
   was tried and failed — not a round that could not really try it (no connection or a
   session error, no room, a run stopped by a limit of the drive, an interruption). After
   `GIVE_UP_AFTER` of them it moves to `given_up`: sync stops trying it, says so once and
   the channel no longer fails because of it. A later download that gets it (any download,
   one-off or not) takes it off both lists; one that tries it and fails owes it again,
   counted afresh (`remember_outcome`).
7. **A stopped download.** The files a download chose and did not get to because it was
   stopped (Ctrl+C) are not owed: stopping was the user's decision. They are remembered
   (`unfinished`) only so that sync can say how many are left (`unfinished_left`) until a
   download that is not stopped comes after it. A download that never reaches its end (a
   kill, a crash) leaves all the files it chose there, so the same is said of what it did
   not get.
8. **Not followed.** A one-off download (rule 2) of a channel that has no sync state and
   nothing downloaded yet records that the channel is not followed (`remember_one_off`):
   one post does not subscribe a channel to sync, so `tgdl sync` without names leaves it
   out, as it does a paused one. `--resume`, or a download that is not a one-off, makes it
   followed (`set_paused`, `remember_choice`). A channel downloaded before sync existed
   (files and no state) stays followed whatever one-off comes after (rule 3).
5. **The standing filter** is what sync downloads from a channel: the media types and the
   `--name` / `--max-size` / `--topic` / `--tag` options of the channel's last download (the
   topics by id: a renamed topic is still the one chosen). Options on the `tgdl sync` command
   line replace their stored counterpart for that run only (`run_filter`); `--since`,
   `--until`, `--messages` and `--pinned` are one-off and never stored.

The strategy (manifest), the folder arrangement (`arrangement.json`) and the destination
(the manifest's `remote`) are stored elsewhere already and are not repeated here.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from tgdl.indexer.filters import ALL, CATEGORIES, MediaFilter
from tgdl.models import Context, Entry, EntryStatus, MediaKind, Message
from tgdl.selection import Selection
from tgdl.store.cache import MessageCache
from tgdl.store.layout import META_DIR_NAME, atomic_write_text, read_text_settled
from tgdl.store.manifest import Manifest, utc_now_iso

log = logging.getLogger(__name__)

SYNC_FILE_NAME = "sync.json"
SYNC_VERSION = 1

#: Where a mark came from (`SyncState.origin`).
ORIGIN_DOWNLOAD = "download"  # a download from the channel page, a batch or `tgdl download`
ORIGIN_SYNC = "sync"  # advanced by a sync round
ORIGIN_HISTORY = "history"  # deduced for a channel downloaded before sync existed (rule 3)

#: The file types of `tgdl download --yes` without `--types` (`ui.prompts.DEFAULT_CATEGORIES`):
#: what a channel gets when its downloaded files say nothing.
DEFAULT_TYPES: tuple[str, ...] = ("image", "video", "audio", "pdf", "archive")

#: Rounds in which a file's own download fails before sync gives up on it (rule 6).
GIVE_UP_AFTER = 5
#: The downloads of only some posts (`is_one_off`), as every message names them: the `--list`
#: of `tgdl sync`, the status page and docs/sync.md › What sync downloads say the same.
ONE_OFF_DOWNLOADS = "a link to a post, --messages, --since, --until or --pinned"

#: `--every` never runs more often than this (seconds).
MIN_INTERVAL = 60.0
#: ... nor less often than this: the time of the next round must stay a date.
MAX_INTERVAL = 365 * 86400.0

_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)\s*([smhd])", re.IGNORECASE)

_KIND_TYPES: dict[MediaKind, str] = {
    MediaKind.PHOTO: "image",
    MediaKind.VIDEO: "video",
    MediaKind.VIDEO_NOTE: "video",
    MediaKind.AUDIO: "audio",
    MediaKind.STICKER: "other",
    MediaKind.VOICE: "other",
    MediaKind.ANIMATION: "other",
}
_PDF = MediaFilter.from_choices(["pdf"])
_ARCHIVE = MediaFilter.from_choices(["archive"])


# ─── The standing filter ──────────────────────────────────────


def describe_categories(media_filter: MediaFilter) -> tuple[str, ...]:
    """The categories of a media filter, in their usual order."""
    return tuple(c for c in CATEGORIES if c in media_filter.categories)


def describe_types(media_filter: MediaFilter) -> str:
    """`video, pdf + .epub` / `every file` (the wording of `ui.prompts.describe_media_filter`)."""
    if media_filter.is_all:
        return "every file"
    text = ", ".join(describe_categories(media_filter))
    if media_filter.extensions:
        extra = ", ".join(f".{e}" for e in sorted(media_filter.extensions))
        text = f"{text} + {extra}" if text else extra
    return text or "nothing"


@dataclass(frozen=True, slots=True)
class StandingFilter:
    """What sync downloads from a channel: "the same kind of thing" as its last download."""

    #: Media categories of `MediaFilter` (`("all",)` = every file).
    types: tuple[str, ...] = (ALL,)
    #: Extra extensions of the media filter, lowercase, no dot.
    extensions: tuple[str, ...] = ()
    #: `--name` patterns of the last download.
    names: tuple[str, ...] = ()
    #: `--max-size` of the last download, in bytes.
    max_size: int | None = None
    #: Deduced from the files already downloaded (`infer_filter`), not left by a download.
    inferred: bool = False
    #: `--topic` of the last download, as found in the channel: `(topic id, name)`.
    topics: tuple[tuple[int, str], ...] = ()
    #: `--tag` of the last download (`Selection.tags`).
    tags: tuple[str, ...] = ()

    @classmethod
    def of(cls, media_filter: MediaFilter, selection: Selection | None = None) -> StandingFilter:
        """The filter a download leaves behind: its media types and, when it was made with a
        selection, that selection's name patterns, size limit, topics and hashtags (nothing
        else of it). The topics are the ones the download found (`Selection.for_channel`)."""
        return cls(
            types=(ALL,) if media_filter.is_all else describe_categories(media_filter),
            extensions=() if media_filter.is_all else tuple(sorted(media_filter.extensions)),
            names=tuple(selection.names) if selection is not None else (),
            max_size=selection.max_size if selection is not None else None,
            topics=tuple(selection.topic_ids) if selection is not None else (),
            tags=tuple(selection.tags) if selection is not None else (),
        )

    def media_filter(self) -> MediaFilter:
        try:
            return MediaFilter.from_choices(self.types, self.extensions)
        except ValueError:  # a category this version does not know: do not guess, take all
            return MediaFilter.all()

    def options(self) -> Selection:
        """The standing selection options (names, size limit, topics, hashtags) as a `Selection`."""
        return Selection(names=self.names, max_size=self.max_size, topic_ids=self.topics, tags=self.tags)

    def describe(self) -> str:
        """`video, pdf · name "*.pdf" · up to 2.0 GB`. It holds what the user typed: print it
        as `Text`, or escaped."""
        options = self.options()
        parts = [describe_types(self.media_filter())]
        if not options.is_empty:
            parts.append(options.describe())
        return " · ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"types": list(self.types)}
        if self.extensions:
            data["extensions"] = list(self.extensions)
        if self.names:
            data["names"] = list(self.names)
        if self.max_size is not None:
            data["max_size"] = self.max_size
        if self.inferred:
            data["inferred"] = True
        if self.topics:
            data["topics"] = [{"id": topic_id, "name": name} for topic_id, name in self.topics]
        if self.tags:
            data["tags"] = list(self.tags)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> StandingFilter:
        size = data.get("max_size")
        types = data.get("types")
        return cls(
            # An empty list is a filter of extensions only (`--types epub`), not every file.
            types=tuple(str(t) for t in types) if isinstance(types, list) else (ALL,),
            extensions=tuple(str(e) for e in data.get("extensions") or ()),
            names=tuple(str(n) for n in data.get("names") or ()),
            max_size=int(size) if isinstance(size, int | float) and size > 0 else None,
            inferred=bool(data.get("inferred")),
            topics=_stored_topics(data.get("topics")),
            tags=_stored_tags(data.get("tags")),
        )


def _stored_topics(raw: object) -> tuple[tuple[int, str], ...]:
    """The topics of a stored filter; `ValueError` when they are not `[{"id": 12, "name":
    "News"}, ...]`: a filter that cannot be read as written must not take more than it says."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(
        isinstance(t, dict) and _message_id(t.get("id")) is not None for t in raw
    ):
        raise ValueError("the topics of its filter are not a list of topics with an id")
    return tuple((int(t["id"]), str(t.get("name") or "")) for t in raw)


def _stored_tags(raw: object) -> tuple[str, ...]:
    """The hashtags of a stored filter; `ValueError` when they are not a list of texts."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(t, str) and t for t in raw):
        raise ValueError("the hashtags of its filter are not a list of hashtags")
    return tuple(raw)


def _kind(msg: Message) -> tuple[str, str]:
    """`(media type, "")` of a file, or `("", extension)` for a document that is neither a
    PDF nor an archive."""
    media = msg.media
    assert media is not None
    if media.kind in _KIND_TYPES:
        return _KIND_TYPES[media.kind], ""
    if _PDF.accepts(msg):
        return "pdf", ""
    if _ARCHIVE.accepts(msg):
        return "archive", ""
    return "", (media.ext or "bin").lower()


def infer_filter(messages: Iterable[Message], downloaded: Collection[int]) -> StandingFilter:
    """The standing filter of a channel that never stored one: the kinds of files already
    downloaded from it (`downloaded`: their message ids). Documents that are neither PDFs
    nor archives count by extension. Without a clue, the default types of a download."""
    wanted = set(downloaded)
    types: set[str] = set()
    extensions: set[str] = set()
    for msg in messages:
        if msg.id in wanted and msg.media is not None:
            kind, extension = _kind(msg)
            if kind:
                types.add(kind)
            else:
                extensions.add(extension)
    if not types and not extensions:
        return StandingFilter(types=DEFAULT_TYPES, inferred=True)
    return StandingFilter(
        types=tuple(c for c in CATEGORIES if c in types), extensions=tuple(sorted(extensions)), inferred=True
    )


# ─── The state of a channel (.tgdl/sync.json) ─────────────────


@dataclass(slots=True)
class SyncState:
    """What `.tgdl/sync.json` holds. Unknown keys are kept when it is saved."""

    #: `Message.id` up to which the channel's content was offered; None: nothing recorded.
    mark: int | None = None
    #: `Message.date` of that message (0 when unknown).
    mark_date: int = 0
    origin: str = ""
    #: Left out of `tgdl sync` without a channel name.
    paused: bool = False
    #: False when only one-off downloads were made from the channel (rule 8): also left out.
    followed: bool = True
    filter: StandingFilter | None = None
    #: `Message.id`s of files a download or a round chose and failed to get: sync takes them
    #: although they are not above the mark (rules 2 and 4).
    retry: tuple[int, ...] = ()
    #: Rounds in which the file of a retry entry was tried and failed on its own (rule 6);
    #: an entry missing here has none.
    attempts: dict[int, int] = field(default_factory=dict)
    #: Files sync gave up on (rule 6): never taken again until a download gets them.
    given_up: tuple[int, ...] = ()
    #: Files the last download chose and had not got to when it was stopped (rule 7).
    unfinished: tuple[int, ...] = ()
    updated_at: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    #: Why the file is there but cannot be used (not JSON, values of the wrong kind, a file
    #: type this version does not know, written by a later version); "" when it was read or
    #: is missing. Such a state is not a channel that never synced: sync leaves the channel
    #: alone and never writes over the file (`unreadable_text`).
    problem: str = ""

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {**self.extra, "version": SYNC_VERSION, "paused": self.paused}
        if not self.followed:
            data["followed"] = False
        if self.mark is not None:
            data.update(mark=self.mark, mark_date=self.mark_date, origin=self.origin)
        if self.filter is not None:
            data["filter"] = self.filter.to_dict()
        if self.retry:
            data["retry"] = list(self.retry)
        attempts = {str(i): n for i, n in sorted(self.attempts.items()) if i in self.retry and n > 0}
        if attempts:
            data["attempts"] = attempts
        if self.given_up:
            data["given_up"] = list(self.given_up)
        if self.unfinished:
            data["unfinished"] = list(self.unfinished)
        data["updated_at"] = self.updated_at
        return data


_STATE_KEYS = frozenset(
    {
        "version",
        "mark",
        "mark_date",
        "origin",
        "paused",
        "followed",
        "filter",
        "retry",
        "attempts",
        "given_up",
        "unfinished",
        "updated_at",
    }
)


def _message_id(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _message_ids(value: object) -> tuple[int, ...]:
    """A stored list of message ids, sorted; what is not a message id is dropped."""
    return tuple(sorted({i for i in map(_message_id, value) if i})) if isinstance(value, list) else ()


def _attempts(value: object) -> dict[int, int]:
    """The stored counts of rule 6 (`{"<message id>": count}`); what cannot be read is dropped."""
    found: dict[int, int] = {}
    if isinstance(value, dict):
        for key, count in value.items():
            message_id = _message_id(int(key)) if isinstance(key, str) and key.isdigit() else None
            if message_id and isinstance(count, int) and not isinstance(count, bool) and count > 0:
                found[message_id] = count
    return found


def state_path(meta_dir: Path) -> Path:
    return Path(meta_dir) / SYNC_FILE_NAME


def _read_filter(raw: object) -> StandingFilter:
    """The stored standing filter; `ValueError` when this version cannot apply it as it is."""
    if not isinstance(raw, dict):
        raise ValueError("its filter is not an object")
    if "types" in raw and not isinstance(raw["types"], list):
        raise ValueError("the file types of its filter are not a list")
    standing = StandingFilter.from_dict(raw)
    MediaFilter.from_choices(standing.types, standing.extensions)  # an unknown file type raises
    return standing


def load_state(meta_dir: Path) -> SyncState:
    """The sync state of a channel; empty when the file is missing. A file that is there but
    cannot be used gives an empty state with `problem` set: it is not taken for a channel
    that never recorded anything (rule 3), since that would forget its pause, its mark and
    its filter."""
    path = state_path(meta_dir)
    if not path.is_file():
        return SyncState()
    try:
        data = json.loads(read_text_settled(path))  # another tgdl may be replacing it
        if not isinstance(data, dict):
            raise ValueError("top-level value is not an object")
        version = data.get("version", SYNC_VERSION)
        if isinstance(version, int) and version > SYNC_VERSION:
            raise ValueError(f"written by a later version of tgdl: format {version}")
        mark = data.get("mark")
        if mark is not None and _message_id(mark) is None:
            raise ValueError(f"its mark {mark!r} is not a message id")
        raw_filter = data.get("filter")
        retry = _message_ids(data.get("retry"))
        return SyncState(
            mark=_message_id(mark),
            mark_date=int(data.get("mark_date") or 0),
            origin=str(data.get("origin") or ""),
            paused=bool(data.get("paused")),
            followed=data.get("followed") is not False,
            filter=_read_filter(raw_filter) if raw_filter is not None else None,
            retry=retry,
            attempts={i: n for i, n in _attempts(data.get("attempts")).items() if i in retry},
            given_up=tuple(i for i in _message_ids(data.get("given_up")) if i not in retry),
            unfinished=_message_ids(data.get("unfinished")),
            updated_at=str(data.get("updated_at") or ""),
            extra={k: v for k, v in data.items() if k not in _STATE_KEYS},
        )
    except (OSError, ValueError, TypeError, OverflowError) as exc:  # Overflow: a date of 1e400
        log.warning("Unreadable sync state %s (%s)", path, exc)
        return SyncState(problem=str(exc) or type(exc).__name__)


def unreadable_text(meta_dir: Path, problem: str) -> str:
    """What the user is told about a state file sync cannot use, and what to do about it."""
    return (
        f"{state_path(meta_dir)} cannot be read ({problem}), so sync leaves the channel alone: "
        "nothing is downloaded from this channel and the file is not changed. Correct the file, or "
        "delete it (sync then starts again after the newest message tgdl has seen in the channel); "
        "a download from the channel page also writes it anew."
    )


def save_state(meta_dir: Path, state: SyncState) -> None:
    state.updated_at = utc_now_iso()
    atomic_write_text(state_path(meta_dir), json.dumps(state.to_dict(), ensure_ascii=False, indent=1))


def set_paused(meta_dir: Path, paused: bool) -> bool:
    """Pause or resume a channel; resuming also follows a channel that was not followed
    (rule 8). False when it already was that way (nothing is written). Raises `ValueError`
    (with `unreadable_text`) rather than write over a state it cannot read."""
    state = load_state(meta_dir)
    if state.problem:
        raise ValueError(unreadable_text(meta_dir, state.problem))
    if state.paused == paused and (paused or state.followed):
        return False
    state.paused = paused
    state.followed = state.followed or not paused
    save_state(meta_dir, state)
    return True


# ─── The mark ─────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Mark:
    """The sync mark in force for a channel."""

    id: int
    date: int = 0  # `Message.date` of the message (0 when unknown)
    origin: str = ORIGIN_HISTORY
    #: False while it is only deduced (rule 3) and not written down yet.
    stored: bool = False


def newest_message(messages: Iterable[Message]) -> tuple[int, int]:
    """`(id, date)` of the newest message; `(0, 0)` without messages."""
    newest = max(messages, key=lambda m: m.id, default=None)
    return (newest.id, newest.date) if newest is not None else (0, 0)


def message_date(messages: Iterable[Message], message_id: int) -> int:
    """The date of the message `message_id`, or of the newest one before it (0: none)."""
    best: Message | None = None
    for msg in messages:
        if msg.id <= message_id and (best is None or msg.id > best.id):
            best = msg
    return best.date if best is not None else 0


def downloaded_ids(manifest: Manifest) -> list[int]:
    """Message ids whose file was downloaded: recorded as done, or uploaded to the drive."""
    return [r.msg_id for r in manifest.records if r.status is EntryStatus.DONE or r.remote_id]


def newest_downloaded(manifest: Manifest) -> int | None:
    """The newest message that has a downloaded file; None when there is none."""
    return max(downloaded_ids(manifest), default=None)


def default_mark(manifest: Manifest, messages: Sequence[Message]) -> Mark | None:
    """Rule 3, for a channel without a stored mark. `messages` is its cached history as it
    was before this run fetched anything. None when nothing was ever downloaded from it."""
    newest_file = newest_downloaded(manifest)
    if newest_file is None:
        return None
    mark = max(newest_message(messages)[0], newest_file)
    return Mark(mark, message_date(messages, mark), ORIGIN_HISTORY, stored=False)


def current_mark(state: SyncState, manifest: Manifest, messages: Sequence[Message] = ()) -> Mark | None:
    """The mark of a channel: the stored one, else the one rule 3 deduces from `messages`
    (the cached history before anything new was fetched), else None — the channel is not
    a sync candidate. `messages` also date a stored mark that has no date."""
    if state.mark is not None:
        date = state.mark_date or message_date(messages, state.mark)
        return Mark(state.mark, date, state.origin or ORIGIN_SYNC, stored=True)
    return default_mark(manifest, messages)


def mark_after_round(mark: int, newest: int, *, overridden: bool, dry_run: bool = False) -> int:
    """Rule 4. `newest`: the newest message id of the round's history; `overridden`: the round
    ran with options of its own instead of the channel's standing filter. Files the round
    could not get do not hold the mark: they are owed (`finish_round`)."""
    if dry_run or overridden:
        return mark
    return max(mark, newest)


def is_one_off(selection: Selection | None) -> bool:
    """Whether a download that was `selection` took a one-off part of the channel: some
    dates (`--since`, `--until`) or some messages (`--messages`, a link to a post, the
    pinned posts). Such a download offered nothing else, so it leaves the sync state as it
    was (rule 2)."""
    if selection is None:
        return False
    dated = selection.since is not None or selection.until is not None
    # Posts are pinned after they came in, below the mark: no standing filter could follow.
    return dated or bool(selection.messages) or selection.message_ids is not None or selection.pinned


def remember_choice(
    meta_dir: Path,
    messages: Sequence[Message],
    standing: StandingFilter,
    *,
    chosen: Collection[int] = (),
    leaving: Collection[int] = (),
) -> SyncState:
    """Rules 2 and 5, when the user's choice of a download from the channel is final — after
    the confirmation, before its first file starts: the mark goes to the newest message of
    `messages` (the history the run works from; it never moves back) and the standing filter
    becomes `standing` (`StandingFilter.of` the download's media filter and, when the download
    was that selection, its options). Written now and not when the run ends: a crash, a kill
    or a save that fails in between would leave the old mark, and the next sync would take
    the files the user had just left out. Pausing is not touched. `leaving`: files of the
    retry list that `standing` does not take (other file types, names or sizes): sync could
    never try them, so they leave it — the caller says so. `chosen` (the files of the run)
    are unfinished until the run says otherwise at its end (rule 7)."""
    state = load_state(meta_dir)
    newest, date = newest_message(messages)
    if newest and (state.mark is None or newest >= state.mark):
        state.mark, state.mark_date, state.origin = newest, date, ORIGIN_DOWNLOAD
    state.filter = standing
    state.followed = True
    state.retry = tuple(i for i in state.retry if i not in leaving)
    state.unfinished = tuple(sorted(set(chosen)))
    save_state(meta_dir, state)
    return state


def remember_one_off(meta_dir: Path) -> SyncState | None:
    """Rule 8, when a one-off download starts (its choice is final): a channel without a sync
    state from which nothing was downloaded yet is recorded as not followed. Any other
    channel is left as it is (None)."""
    if state_path(meta_dir).exists() or newest_downloaded(Manifest.load(meta_dir)) is not None:
        return None
    state = SyncState(followed=False)
    save_state(meta_dir, state)
    return state


def remember_outcome(
    meta_dir: Path,
    messages: Sequence[Message],
    failed: Iterable[int] = (),
    done: Collection[int] = (),
    *,
    not_started: Collection[int] = (),
    one_off: bool = False,
) -> SyncState:
    """Rules 2 and 6, when that download ended (finished, with failures, or cancelled after
    it started): the retry list is what was owed before plus the files it `failed` to get,
    minus what is downloaded now (`done`) or no longer in the history (`messages`, the
    history the run worked from). It is merged, not replaced: a later download of fewer
    files must not forget what an earlier one still owes. A file it failed to get is owed
    with its count of attempts started afresh, given up on or not; one it got is neither
    owed nor given up any more. A `one_off` download (some dates or some messages) adds no
    file of its own to the list and creates no state: it only settles the files already
    owed or given up. Rule 7: `not_started` are the files it did not get to when it was
    stopped (empty when it was not); a one-off download leaves them as they were. Writes
    only when something changed; a state that cannot be read now is left as it is."""
    if one_off and not state_path(meta_dir).is_file():
        return SyncState()
    state = load_state(meta_dir)
    if state.problem:
        return state
    known = {m.id for m in messages}
    again = set(failed)
    if one_off:
        again &= {*state.retry, *state.given_up}
    retry = tuple(sorted({i for i in state.retry if i in known and i not in done} | again))
    given_up = tuple(i for i in state.given_up if i in known and i not in done and i not in again)
    attempts = {i: n for i, n in state.attempts.items() if i in retry and i not in again}
    unfinished = state.unfinished if one_off else tuple(sorted(set(not_started)))
    if (retry, given_up, attempts, unfinished) != (
        state.retry,
        state.given_up,
        state.attempts,
        state.unfinished,
    ):
        state.retry, state.given_up, state.attempts, state.unfinished = retry, given_up, attempts, unfinished
        save_state(meta_dir, state)
    return state


def unfinished_left(
    state: SyncState, downloaded: Collection[int], messages: Iterable[Message] | None = None
) -> int:
    """Rule 7: how many files the last download left when it was stopped are still not
    downloaded (`downloaded`: the message ids whose file is there) — and still in the history,
    when `messages` is given."""
    known = None if messages is None else {m.id for m in messages}
    return sum(1 for i in state.unfinished if i not in downloaded and (known is None or i in known))


def adopt(meta_dir: Path, mark: Mark, standing: StandingFilter) -> SyncState:
    """Rule 3, when the first sync of an older channel starts: write down the mark and the
    filter it deduced, so that what this round fetches or downloads cannot shift them."""
    state = load_state(meta_dir)
    if state.mark is None:
        state.mark, state.mark_date, state.origin = mark.id, mark.date, mark.origin
    if state.filter is None:
        state.filter = standing
    save_state(meta_dir, state)
    return state


def finish_round(
    meta_dir: Path,
    messages: Sequence[Message],
    mark: int,
    done: Collection[int],
    gone: Collection[int] = (),
    owed: Collection[int] | None = None,
    failed: Collection[int] = (),
) -> SyncState:
    """Rule 4, after a sync round: store `mark` (what `mark_after_round` decided; a mark never
    moves back) and settle the retry list. `owed`: the files the round selected and did not
    get — after a round with the channel's own filter they are the retry list from now on
    (what it did not select is downloaded already, or no longer something the channel
    takes); None after a round with options of its own, which adds nothing. Either way the
    files that are downloaded now (`done`) or no longer in the history leave it: not in
    `messages`, or `gone` (Telegram says their message was deleted or has no file any more;
    the history cache keeps deleted messages); so do given-up files. Rule 6: `failed` are
    the owed files whose own download was tried and failed in this round; each counts one
    attempt, and a file that reaches `GIVE_UP_AFTER` moves to the given-up list (a round
    with options of its own counts nothing). Writes only when something changed."""
    state = load_state(meta_dir)
    changed = False
    if state.mark is None or mark > state.mark:
        state.mark, state.mark_date, state.origin = mark, message_date(messages, mark), ORIGIN_SYNC
        changed = True
    known = {m.id for m in messages}
    candidates = state.retry if owed is None else tuple(sorted(set(owed)))
    retry = tuple(i for i in candidates if i in known and i not in done and i not in gone)
    attempts = {i: n for i, n in state.attempts.items() if i in retry}
    if owed is not None:
        for message_id in set(failed) & set(retry):
            attempts[message_id] = attempts.get(message_id, 0) + 1
    quit_now = {i for i, n in attempts.items() if n >= GIVE_UP_AFTER}
    retry = tuple(i for i in retry if i not in quit_now)
    attempts = {i: n for i, n in attempts.items() if i not in quit_now}
    kept = {i for i in state.given_up if i in known and i not in done and i not in gone}
    given_up = tuple(sorted(kept | quit_now))
    if (retry, attempts, given_up) != (state.retry, state.attempts, state.given_up):
        state.retry, state.attempts, state.given_up = retry, attempts, given_up
        changed = True
    if changed:
        save_state(meta_dir, state)
    return state


# ─── What one run downloads ───────────────────────────────────


@dataclass(frozen=True, slots=True)
class RunFilter:
    """The filter of one sync run on one channel."""

    #: What the index is built with (the channel's types, or `--types`).
    media_filter: MediaFilter
    #: The standing options and the one-off ones of the command line (never the mark).
    selection: Selection
    #: Files of messages above this `Message.id` are new.
    mark: int = 0
    #: ... and so are these (files an earlier download failed to get).
    retry: frozenset[int] = frozenset()
    #: ... but not these (files sync gave up on, rule 6).
    given_up: frozenset[int] = frozenset()
    #: The command line changed something for this run: it does not move the mark.
    overridden: bool = False

    def is_new(self, message_id: int) -> bool:
        return (message_id > self.mark or message_id in self.retry) and message_id not in self.given_up

    def takes_message(self, msg: Message) -> bool:
        """`takes` for a message of the history, without the index (`tgdl status` counts what
        the next round takes): every rule but the name patterns, which match the folders of
        the index. The selection must have been made for the channel (`for_channel`)."""
        if msg.media is None or not self.is_new(msg.id) or not self.media_filter.accepts(msg):
            return False
        unnamed = replace(self.selection, names=())
        return unnamed.accepts(Entry(msg=msg, ctx=Context(), path=Path(str(msg.id))), Path())

    def takes(self, entry: Entry, out_dir: Path) -> bool:
        """Whether the run downloads `entry` (when it is still pending)."""
        return (
            self.is_new(entry.msg.id)
            and self.media_filter.accepts(entry.msg)
            and self.selection.accepts(entry, out_dir)
        )

    def describe(self) -> str:
        """`video, pdf · name "*.pdf" · up to 2.0 GB`, without the mark. What the user typed
        is in it: print it as `Text`, or escaped."""
        parts = [describe_types(self.media_filter)]
        if not self.selection.is_empty:
            parts.append(self.selection.describe())
        return " · ".join(parts)


def run_filter(
    mark: int,
    standing: StandingFilter,
    *,
    retry: Iterable[int] = (),
    given_up: Iterable[int] = (),
    types: MediaFilter | None = None,
    options: Selection | None = None,
) -> RunFilter:
    """Rules 1 and 5 for one run: files above `mark` (or in `retry`) that pass the standing
    filter, where an option of the command line (`types`: `--types`; `options`: the
    selection options) replaces its stored counterpart. `--since`, `--until` and
    `--messages` restrict the run further and are never part of a standing filter."""
    given = options if options is not None and not options.is_empty else None
    selection = Selection(
        since=given.since if given else None,
        until=given.until if given else None,
        messages=given.messages if given else (),
        message_ids=given.message_ids if given else None,
        names=given.names if given and given.names else standing.names,
        max_size=given.max_size if given and given.max_size is not None else standing.max_size,
        topics=given.topics if given else (),
        topic_ids=() if given and given.topics else standing.topics,
        tags=given.tags if given and given.tags else standing.tags,
        pinned=bool(given and given.pinned),
    )
    return RunFilter(
        media_filter=types if types is not None else standing.media_filter(),
        selection=selection,
        mark=mark,
        retry=frozenset(retry),
        given_up=frozenset(given_up),
        overridden=types is not None or given is not None,
    )


def new_files(entries: Iterable[Entry], run: RunFilter, out_dir: Path) -> list[Entry]:
    """The files of an index the run takes and that are not downloaded yet, in index order."""
    return [e for e in entries if e.status is not EntryStatus.DONE and run.takes(e, out_dir)]


# ─── The channels ─────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SyncChannel:
    """A downloaded channel as sync sees it, read from its folder without any network."""

    chat_id: int
    title: str
    out_dir: Path
    state: SyncState
    #: None: nothing was ever downloaded from it, so there is nothing to keep up to date.
    mark: Mark | None
    #: The standing filter (stored, or deduced from the downloaded files); None without a mark.
    standing: StandingFilter | None
    #: The channel's files are on the cloud drive: that is where sync sends the new ones.
    on_drive: bool = False
    drive_folder: str = ""
    #: The newest message with a downloaded file (rule 3 says how far the mark is above it).
    newest_file: int | None = None
    #: Files the last download left when it was stopped, still not downloaded (rule 7).
    unfinished: int = 0

    @property
    def candidate(self) -> bool:
        return self.mark is not None

    @property
    def paused(self) -> bool:
        return self.state.paused

    @property
    def followed(self) -> bool:
        return self.state.followed

    @property
    def meta_dir(self) -> Path:
        return self.out_dir / META_DIR_NAME

    @property
    def destination(self) -> str:
        return f"Google Drive › {self.drive_folder}" if self.on_drive else str(self.out_dir)


def read_channel(out_dir: Path) -> SyncChannel | None:
    """The channel in `out_dir` (`<export>/<chat id>`); None when the folder is not a channel
    with a history cache. Reads before any fetch: rule 3 deduces the mark from this history."""
    try:
        chat_id = int(out_dir.name)
    except ValueError:
        return None
    meta = out_dir / META_DIR_NAME
    cache = MessageCache(meta)
    if not cache.exists:
        return None
    info, messages = cache.load()
    manifest = Manifest.load(meta)
    state = load_state(meta)
    mark = current_mark(state, manifest, messages)
    standing = state.filter
    if mark is not None and standing is None:
        standing = infer_filter(messages, downloaded_ids(manifest))
    remote = manifest.remote
    folder = remote.get("folder") if remote.get("folder_id") else remote.get("lost") or remote.get("wanted")
    return SyncChannel(
        chat_id=chat_id,
        title=info.title if info is not None and info.title else out_dir.name,
        out_dir=out_dir,
        state=state,
        mark=mark,
        standing=standing,
        # A channel whose folder was found gone is still a drive channel (it keeps `provider`).
        on_drive=bool(remote.get("folder_id") or remote.get("provider")),
        drive_folder=str(folder or ""),
        newest_file=newest_downloaded(manifest),
        unfinished=unfinished_left(state, set(downloaded_ids(manifest)), messages),
    )


def without_history(export_dir: Path) -> list[tuple[Path, SyncState]]:
    """The channel folders that have a sync state but no history cache (`messages.json`
    deleted or lost): sync cannot read them (`read_channel`), and must say so rather than
    leave them out without a word. `(folder, its state)`, by folder."""
    if not export_dir.is_dir():
        return []
    found: list[tuple[Path, SyncState]] = []
    for path in sorted(export_dir.glob(f"*/{META_DIR_NAME}/{SYNC_FILE_NAME}")):
        meta = path.parent
        if meta.parent.name.lstrip("-").isdigit() and not MessageCache(meta).exists:
            found.append((meta.parent, load_state(meta)))
    return found


def without_history_text(out_dir: Path) -> str:
    """What the user is told about such a folder. It holds a path: print it as `Text`."""
    return (
        f"{out_dir}: it has .tgdl/sync.json but no history cache (.tgdl/messages.json), so sync "
        "cannot read it and leaves it out. Open the channel once (the menu, or `tgdl download`) to "
        "fetch its history again."
    )


def sync_channels(export_dir: Path) -> list[SyncChannel]:
    """Every channel of the export folder that has a history cache, by title. The ones sync
    can keep up to date are those with `candidate`."""
    if not export_dir.is_dir():
        return []
    found = [read_channel(meta.parent) for meta in sorted(export_dir.glob(f"*/{META_DIR_NAME}"))]
    return sorted((c for c in found if c is not None), key=lambda c: (c.title.casefold(), c.chat_id))


# ─── --every ──────────────────────────────────────────────────


def parse_duration(value: str) -> float:
    """`--every`: `30m`, `2h`, `1d`, `90s`, `1h30m` -> seconds. Raises `ValueError` with a
    text for the user; the shortest interval is one minute, the longest a year."""
    text = value.strip()
    position, seconds = 0, 0.0
    for match in _DURATION_PART.finditer(text):
        if text[position : match.start()].strip():
            break
        seconds += float(match.group(1)) * _UNIT_SECONDS[match.group(2).lower()]
        position = match.end()
    if not text or position == 0 or text[position:].strip():
        raise ValueError(
            f"invalid duration {value!r}: use a number with a unit (s, m, h or d), e.g. 30m, 2h or 1d"
        )
    if seconds < MIN_INTERVAL:
        raise ValueError(f"invalid duration {value!r}: the shortest interval is 1m")
    if not seconds <= MAX_INTERVAL:  # also a number so long that it reads as infinity
        raise ValueError(f"invalid duration {value!r}: the longest interval is 365d")
    return seconds


def format_duration(seconds: float) -> str:
    """Seconds as `parse_duration` reads them: 5400 -> `1h 30m`."""
    left = round(seconds)
    parts: list[str] = []
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        count, left = divmod(left, size)
        if count:
            parts.append(f"{count}{unit}")
    return " ".join(parts) or "0s"


__all__ = [
    "DEFAULT_TYPES",
    "GIVE_UP_AFTER",
    "MAX_INTERVAL",
    "MIN_INTERVAL",
    "ORIGIN_DOWNLOAD",
    "ORIGIN_HISTORY",
    "ORIGIN_SYNC",
    "SYNC_FILE_NAME",
    "Mark",
    "RunFilter",
    "StandingFilter",
    "SyncChannel",
    "SyncState",
    "adopt",
    "current_mark",
    "default_mark",
    "describe_types",
    "downloaded_ids",
    "finish_round",
    "format_duration",
    "infer_filter",
    "is_one_off",
    "load_state",
    "mark_after_round",
    "message_date",
    "new_files",
    "newest_downloaded",
    "newest_message",
    "parse_duration",
    "read_channel",
    "remember_choice",
    "remember_one_off",
    "remember_outcome",
    "run_filter",
    "save_state",
    "set_paused",
    "state_path",
    "sync_channels",
    "unfinished_left",
    "unreadable_text",
    "without_history",
    "without_history_text",
]
