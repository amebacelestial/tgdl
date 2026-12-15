"""The fourth layer of `App`: a channel's history, through the message cache, and its hashtag index."""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from rich.markup import escape

from tgdl.app.drive import AppDrive
from tgdl.app.types import (
    MAX_VERIFIED_TAGS,
    TAG_SEARCH_ALL,
    TAG_SEARCH_AUTO,
    TAG_SEARCH_OFF,
    ChannelData,
    HistoryMode,
    _normalize_tags,
)
from tgdl.models import Chat
from tgdl.ui import plural

if TYPE_CHECKING:
    from tgdl.models import ChannelInfo, Message
    from tgdl.tdlib.api import TdApi

log = logging.getLogger("tgdl.app")


class AppHistory(AppDrive):
    """The fourth layer of `App`: loads a channel's history and keeps its hashtag index."""

    # ─── history ──────────────────────────────────────────────

    def has_cache(self, chat_id: int) -> bool:
        from tgdl.store.cache import MessageCache
        from tgdl.store.layout import META_DIR_NAME

        return MessageCache(self.settings.export_dir / str(chat_id) / META_DIR_NAME).exists

    async def load_channel(
        self, chat: Chat, mode: HistoryMode = HistoryMode.INCREMENTAL, *, keep_drive_folder: bool = False
    ) -> ChannelData:
        """History + channel info + Telegram's hashtag index, cached in `.tgdl/messages.json`.

        INCREMENTAL fetches only messages newer than the cache and re-queries only the hashtags
        seen in them; FULL re-fetches and re-queries everything; CACHE stays offline.
        `keep_drive_folder` (sync): a drive channel whose folder is gone raises
        `DriveFolderGoneError` instead of forgetting the folder, and no new one is made for it.
        """
        from tgdl.store.cache import MessageCache
        from tgdl.store.layout import meta_dir

        out_dir = self.channel_dir(chat.id)
        cache = MessageCache(meta_dir(out_dir))
        # FULL keeps the old cache on disk until the new history replaces it (safe on Ctrl+C).
        cached_info, cached = (None, []) if mode is HistoryMode.FULL else cache.load()

        if mode is HistoryMode.CACHE and cached:
            from tgdl.models import ChannelInfo

            info = cached_info or ChannelInfo(chat_id=chat.id, title=chat.title)
            self.console.print(f"[dim]Using {len(cached)} cached messages (offline).[/dim]")
            data = self._with_destination(ChannelData(chat, info, cached, out_dir, 0, from_cache=True))
            return self._apply_folder_choice(data)

        api = await self.api()
        newer_than = max((m.id for m in cached), default=0) or None
        verb = "Fetching new messages" if newer_than else "Fetching the message history"
        with self.console.status(f"{verb}…") as status:

            def on_progress(count: int) -> None:
                status.update(f"{verb}… {count} messages")

            new = await api.fetch_history(chat.id, newer_than=newer_than, on_progress=on_progress)
            status.update("Reading channel info…")
            info = await api.channel_info(chat.id)
        messages = cache.merge(cached, new)
        previous_index = dict(cached_info.tag_index) if cached_info is not None else {}
        # Save the history right away (keeping the previous tag index) so Ctrl+C below loses nothing.
        info = dataclasses.replace(info, tag_index=previous_index)
        cache.save(info, messages)
        if newer_than:
            self.console.print(f"[dim]{len(new)} new message(s); {len(messages)} in total.[/dim]")
        else:
            self.console.print(f"[dim]{len(messages)} message(s) fetched.[/dim]")
        log.info("History of %s: %d messages (%d new)", chat.id, len(messages), len(new))

        tag_index = await self._update_tag_index(api, info, messages, new, previous_index)
        if tag_index != previous_index:
            info = dataclasses.replace(info, tag_index=tag_index)
            cache.save(info, messages)
        data = self._with_destination(ChannelData(chat, info, messages, out_dir, len(new), from_cache=False))
        if data.drive:
            self._drive[chat.id].keep_folder = keep_drive_folder
            await self._check_remote_folder(data, keep=keep_drive_folder)
        return self._apply_folder_choice(data)

    async def _update_tag_index(
        self,
        api: TdApi,
        info: ChannelInfo,
        messages: Sequence[Message],
        new: Sequence[Message],
        previous: dict[str, tuple[int, ...]],
    ) -> dict[str, tuple[int, ...]]:
        """Server-side hashtag search results (tag -> message ids), merged with the cached ones.

        The hashtag entities Telegram attached to the messages already tell which messages carry
        each tag, and the `tag_index` strategy builds its index from them. A server search per
        tag returns the same messages again (measured on a real channel: 432 tags, 284 s, zero
        differences), so the default mode only asks Telegram about tags the local picture cannot
        explain. Modes (`self.tag_search`):

        - auto: search only the tags listed in the table of contents that have no files;
        - all: search every tag (a full cross-check; minutes on channels with hundreds of tags);
        - off: never search.

        Whatever is not searched, or fails, falls back to the entities.
        """
        try:
            from tgdl.indexer.tags import collect_hashtags
        except ImportError as exc:  # pragma: no cover - partial installation
            log.warning("Hashtag index unavailable: %s", exc)
            return previous

        chat_id = info.chat_id
        all_tags = _normalize_tags(collect_hashtags(messages))
        if not all_tags:
            return {}
        new_tags = _normalize_tags(collect_hashtags(new))
        kept = {tag: ids for tag, ids in previous.items() if tag in all_tags}
        if self.tag_search == TAG_SEARCH_OFF:
            return kept
        if self.tag_search == TAG_SEARCH_ALL:
            to_query = (new_tags | (all_tags - kept.keys())) if kept else all_tags
        else:
            # An old answer may miss the new messages of its tag: let the entities speak again.
            kept = {tag: ids for tag, ids in kept.items() if tag not in new_tags}
            to_query = {tag for tag in self._tags_to_verify(messages, info) if tag not in kept}
        if not to_query:
            return kept

        from rich.progress import BarColumn, MofNCompleteColumn, Progress, TextColumn, TimeElapsedColumn

        progress = Progress(
            TextColumn("{task.description}"),
            BarColumn(bar_width=30),
            MofNCompleteColumn(),
            TimeElapsedColumn(),
            console=self.console,
            transient=True,
        )
        task = progress.add_task("Querying Telegram hashtag index", total=len(to_query))

        plain_progress = not self.console.is_terminal  # no live bar in logs and pipes

        def on_progress(done: int, total: int) -> None:
            progress.update(task, completed=done, total=total or len(to_query))
            if plain_progress and done and (done % 50 == 0 or done == len(to_query)):
                self.console.print(f"[dim]Hashtag search: {done}/{len(to_query)} tags[/dim]")

        try:
            with progress:
                result = await api.build_tag_index(chat_id, sorted(to_query), on_progress=on_progress)
        except Exception as exc:
            log.warning("Hashtag index query failed: %s", exc, exc_info=True)
            self.console.print(
                f"[yellow]Telegram hashtag search failed ({escape(str(exc))}); using the hashtags found in "
                "the messages instead.[/yellow]"
            )
            return kept
        merged = dict(kept)
        merged.update({tag.lstrip("#").lower(): tuple(ids) for tag, ids in result.items()})
        self.console.print(
            f"[dim]Hashtag search: {plural(len(to_query), 'tag')} checked with Telegram"
            + (" (tags of the table of contents without files)" if self.tag_search == TAG_SEARCH_AUTO else "")
            + ".[/dim]"
        )
        return merged

    def _tags_to_verify(self, messages: Sequence[Message], info: ChannelInfo) -> list[str]:
        """Tags a Telegram search could still change; empty if the analysis is unavailable."""
        try:
            from tgdl.indexer.pipeline import prepare_messages
            from tgdl.indexer.strategies.tag_index import tags_to_verify

            return tags_to_verify(prepare_messages(messages, info), info, limit=MAX_VERIFIED_TAGS)
        except Exception:
            log.warning("Could not decide which hashtags to verify", exc_info=True)
            return []
