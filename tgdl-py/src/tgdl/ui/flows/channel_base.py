"""The first layer of `ChannelFlow`: the state of one channel, the output helpers and the index."""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable, Sequence
from typing import TYPE_CHECKING, Concatenate

from rich.text import Text

from tgdl.app import App, ChannelData, DownloadOutcome, HistoryMode
from tgdl.models import Chat, Entry, IndexResult, Message, StrategyResult
from tgdl.selection import Selection
from tgdl.ui import plural
from tgdl.ui.flows.render import _pending, repeats_text, selection_text

if TYPE_CHECKING:
    from rich.console import Console, RenderableType

    from tgdl.indexer.filters import MediaFilter
    from tgdl.sources import LinkedPosts


class ChannelFlowBase:
    """What every layer of `ChannelFlow` shares: the state of the channel, `_page`, `_say`
    and `_rebuild`. The arguments are described on `ChannelFlow`."""

    #: What the hooks are told started the downloads of this flow (`tgdl.hooks.events`).
    hook_trigger = "download"

    def __init__(
        self,
        app: App,
        chat: Chat,
        *,
        media_filter: MediaFilter | None = None,
        strategy_id: str | None = None,
        history_mode: HistoryMode | None = None,
        inspect: bool = False,
        auto: bool = False,
        post_menu: bool = True,
        trail: Sequence[str] = (),
        only: Selection | LinkedPosts | None = None,
    ) -> None:
        self.app = app
        self.console: Console = app.console
        self.screen = app.screen
        self.chat = chat
        self.media_filter = media_filter
        self.strategy_id = strategy_id
        self.history_mode = history_mode
        self.inspect = inspect
        self.auto = auto
        self.post_menu = post_menu and not auto
        self.trail: tuple[str, ...] = (*trail, chat.title or str(chat.id))
        #: What the caller asked to download (`tgdl.selection`); None for everything.
        self.only: Selection | None = None
        #: A selection that needs the history (a linked post and its album): `_loaded` makes it.
        #: Topics, hashtags and pinned posts need it too: `_loaded` works them out in `only`.
        self._only_maker: LinkedPosts | None = None
        if isinstance(only, Selection):
            self.only = None if only.is_empty else only
        elif only is not None:
            self._only_maker = only
        self.data: ChannelData | None = None
        self.candidates: list[StrategyResult] = []
        self.result: StrategyResult | None = None
        self.index: IndexResult | None = None
        self.outcomes: list[DownloadOutcome] = []
        #: Message ids chosen in the tree; kept while the channel page is open. `only` fills
        #: it when the page opens (`_preselected` is what it put there: while the two are
        #: equal the choice is still the selection's).
        self.selection: set[int] = set()
        self._preselected: frozenset[int] = frozenset()
        self._declined = False
        self._last_action: str | None = None
        #: The download under way takes a one-off part of the channel (`_remember_choice`).
        self._one_off = False

    # ─── output ───────────────────────────────────────────────

    def _page(self, *more: str, body: RenderableType | None = None) -> None:
        """A new page below the channel (nothing in automatic mode: its output just flows)."""
        if not self.auto:
            self.screen.page(*self.trail, *more, body=body)

    def _say(self, *renderables: RenderableType) -> None:
        """A result or a warning: a note of the next page, or printed at once in automatic mode."""
        if self.auto:
            for renderable in renderables:
                self.console.print(renderable)
        else:
            self.screen.note(*renderables)

    # ─── the channel page ─────────────────────────────────────

    def _loaded(self, data: ChannelData) -> None:
        """The history is there: make the selection that was waiting for it — the linked
        posts, then the topics, hashtags and pinned posts (`for_channel`)."""
        if self._only_maker is not None:
            self.only = self._only_maker(data.messages)  # never empty: it names messages
        if self.only is not None:
            self.only = self.for_channel(self.only, data)

    def for_channel(self, selection: Selection, data: ChannelData) -> Selection:
        """`selection` for this channel (`Selection.for_channel`). A topic the channel does not
        have, or a chat that is no forum, is an error of this channel: with several sources
        or in a sync round the others go on."""
        try:
            return selection.for_channel(data.messages, data.info)
        except ValueError as exc:
            from tgdl.app.sources import SourceUsageError, shown_title

            raise SourceUsageError(f"{shown_title(self.chat)}: {exc}") from None

    def _rebuild(self, data: ChannelData) -> IndexResult:
        assert self.result is not None and self.media_filter is not None
        self.index = self.app.build_index(data, self.result, self.media_filter, self.candidates)
        return self.index

    def _selected(self, data: ChannelData, index: IndexResult) -> list[Entry]:
        """The pending files `only` takes, after saying what it is and how much it takes.
        The index is not touched: the files it leaves out stay as they are."""
        assert self.only is not None
        pending = _pending(index.entries)
        matching = self.only.filter(index.entries, data.out_dir)
        repeats = self._repeats(data, index)
        if repeats:
            taken = {e.msg.id for e in matching} | {kept.msg.id for _, kept in repeats}
            matching = [e for e in index.entries if e.msg.id in taken]
        wanted = _pending(matching)
        self._say(selection_text(self.only, len(wanted), len(pending), len(matching) - len(wanted)))
        if repeats:
            self._say(repeats_text([(msg.id, kept.msg.id) for msg, kept in repeats]))
        if not matching and self._only_maker is not None:
            why = self._only_maker.why_nothing(data.messages, index.entries, self.media_filter)
            self._say(Text(why, style="yellow"))
        elif not matching:
            for line in self.only.unmatched(data.messages, data.info):
                self._say(Text(line, style="yellow"))
        return wanted

    def _repeats(self, data: ChannelData, index: IndexResult) -> list[tuple[Message, Entry]]:
        """Messages `only` names (by number or id) that have no entry because their file was
        posted earlier, each with the entry of that earlier message: the index lists a file
        once (`build_entries` drops a later message whose file has the key of an earlier one).
        A message counts when `only` accepts it at the place its file has."""
        only = self.only
        if only is None or (not only.messages and only.message_ids is None):
            return []
        listed = {e.msg.id: e for e in index.entries}
        first: dict[str, Entry] = {}
        found: list[tuple[Message, Entry]] = []
        for msg in data.messages:  # oldest first, as the index was built
            key = _file_key(msg)
            if key is None:
                continue
            entry = listed.get(msg.id)
            if entry is not None:
                first.setdefault(key, entry)
                continue
            kept = first.get(key)
            if kept is not None and only.accepts(Entry(msg=msg, ctx=kept.ctx, path=kept.path), data.out_dir):
                found.append((msg, kept))
        return found

    def _choose_selected(self, data: ChannelData, index: IndexResult, *, again: bool = False) -> None:
        """Make the files `only` takes the choice of the channel page. From there on it is an
        ordinary choice: the tree opens with it and can change or clear it.

        `again=True` after the layout changed (another strategy, other file types, folders
        arranged): the choice is made anew, names being matched on the new paths, unless the
        user changed it meanwhile."""
        if self.only is None or self.inspect:
            return
        if again and self.selection != self._preselected:
            return
        self.selection = {e.msg.id for e in self._selected(data, index)}
        self._preselected = frozenset(self.selection)

    # ─── keeping the channel up to date ───────────────────────

    def _remember_choice(self, data: ChannelData, index: IndexResult, to_download: Sequence[Entry]) -> None:
        """The user's choice of a download of this channel is final and its first file is
        about to start: the sync mark goes to the newest message of the history it works
        from and what it downloads becomes the channel's standing filter (`tgdl.sync`, rules
        2 and 5) — now, so that a crash or a kill before the end cannot leave the old mark.
        The name patterns and the size limit of `only` are kept when the download is that
        selection: automatic mode, or the files it had chosen on the channel page. A
        selection of some dates or some messages (a linked post) changes nothing for sync —
        on a channel never downloaded before, it records that sync does not follow it.
        Files an earlier download could not get that the new filter does not take leave the
        retry list (sync could never try them), and the user is told."""
        from tgdl import sync
        from tgdl.store.layout import meta_dir

        assert self.media_filter is not None
        chosen = {e.msg.id for e in to_download}
        by_selection = self.only is not None and (self.auto or chosen <= self._preselected)
        self._one_off = by_selection and sync.is_one_off(self.only)
        meta = meta_dir(data.out_dir)
        if self._one_off:
            sync.remember_one_off(meta)  # one post does not make sync follow a new channel
            return
        standing = sync.StandingFilter.of(self.media_filter, self.only if by_selection else None)
        options = self.for_channel(standing.options(), data)  # topics and hashtags need the history
        leaving = _not_taken(sync.load_state(meta).retry, data, index, standing.media_filter(), options)
        sync.remember_choice(meta, data.messages, standing, chosen=chosen, leaving=leaving)
        if leaving:
            one = len(leaving) == 1
            it = "it" if one else "them"
            self._say(
                Text(
                    f"{plural(len(leaving), 'file')} an earlier download could not get "
                    f"{'is' if one else 'are'} not of the kinds this download takes "
                    f"({standing.describe()}): sync no longer tries {it}. Download {it} from the "
                    f"channel page if you still want {it}.",
                    style="yellow",
                )
            )

    def _remember_download(self, data: ChannelData, outcome: DownloadOutcome) -> None:
        """A download of this channel ended: the files it failed to get join those sync owes
        (`tgdl.sync`, rules 2 and 6); what it got, and what is downloaded now, leave them and
        the files sync gave up on. A download stopped with Ctrl+C leaves the files it did not
        get to as unfinished (rule 7): sync does not take them, but says how many there are.
        A one-off download adds nothing of its own: it only settles the files already owed
        or given up."""
        from tgdl import sync
        from tgdl.models import EntryStatus
        from tgdl.store.layout import meta_dir

        done = {e.msg.id for e in outcome.done}
        if self.index is not None:
            done |= {e.msg.id for e in self.index.entries if e.status is EntryStatus.DONE}
        meta = meta_dir(data.out_dir)
        stopped = [e.msg.id for e in outcome.not_started] if outcome.cancelled else []
        sync.remember_outcome(
            meta, data.messages, outcome.failed, done, not_started=stopped, one_off=self._one_off
        )


def _not_taken(
    owed: Sequence[int], data: ChannelData, index: IndexResult, media: MediaFilter, options: Selection
) -> list[int]:
    """The files of `owed` that a channel with a standing filter of `media` types and `options`
    (made for the channel) does not take: their type is left out, or (being in `index`, which
    was built with those types) their name, size, topic or hashtag. A file whose message is
    gone is not one of them: the end of the run settles it."""
    messages = {m.id: m for m in data.messages}
    entries = {e.msg.id: e for e in index.entries}
    left: list[int] = []
    for message_id in owed:
        msg = messages.get(message_id)
        if msg is None or msg.media is None:
            continue
        entry = entries.get(message_id)
        if not media.accepts(msg) or (entry is not None and not options.accepts(entry, data.out_dir)):
            left.append(message_id)
    return left


def writes_channel[F: ChannelFlowBase, **P, R](
    action: Callable[Concatenate[F, P], Awaitable[R]],
) -> Callable[Concatenate[F, P], Awaitable[R | None]]:
    """For an action of the channel page that rewrites the channel's files, its manifest or
    its arrangement: run it holding the data folder's lock (`App.library_lock`; the page may
    be offline and hold none), so that a scheduled `tgdl sync` never writes the same folder
    at the same time. When another tgdl holds it, nothing is done: the page says who, and
    the action returns None."""

    @functools.wraps(action)
    async def locked(flow: F, *args: P.args, **kwargs: P.kwargs) -> R | None:
        from tgdl.app import LibraryBusyError

        try:
            with flow.app.library_lock():
                return await action(flow, *args, **kwargs)
        except LibraryBusyError as busy:
            text = str(busy)
            flow._say(Text(f"Not done: {text[:1].lower()}{text[1:]}", style="yellow"))
            return None

    return locked


def _file_key(msg: Message) -> str | None:
    """What the index tells two files apart by, as `tgdl.indexer.pipeline` does: the file's
    unique id, else its TDLib file id; None for a message without a file."""
    media = msg.media
    if media is None:
        return None
    if media.unique_id:
        return f"u:{media.unique_id}"
    if media.file_id:
        return f"f:{media.file_id}"
    return None
