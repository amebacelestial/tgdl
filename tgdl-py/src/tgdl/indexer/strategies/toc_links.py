"""Strategy `toc_links`: a table of contents whose lines link to posts of the channel.

Channels often pin (or post first) an index like::

    📚 SEASON 1
    Episode 1 - Introduction  <- textUrl entity -> https://t.me/c/1234567890/15
    Episode 2 - Harbours      <- https://t.me/c/1234567890/22
    SEASON 2
    ...

Every linked post starts a section that runs until the next linked post (message-id order).
A non-link line above a group of link lines becomes the parent folder. Link message ids are
*server* ids; TDLib ids are `server_id << 20` (detected automatically, identity also handled).
"""

from __future__ import annotations

import itertools
import logging
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from tgdl.indexer.strategies._textparse import (
    LinkSpan,
    MessageLink,
    channel_internal_id,
    dedupe_seq_hints,
    extract_links,
    final_caption,
    first_line,
    fold,
    is_url_like,
    media_caption,
    parse_message_link,
    server_to_tdlib,
    strip_urls,
    tidy,
    truncate_words,
    word_set,
)
from tgdl.indexer.strategies.base import make_result, media_messages
from tgdl.models import ChannelInfo, Context, Message, StrategyResult, TocNode

log = logging.getLogger(__name__)

MIN_LINKS = 3  # valid same-channel links needed for a TOC anchor
MAX_GAP = 6  # max messages between two fragments of a multi-message TOC
MIN_LINK_LINE_SHARE = 0.4  # a TOC is mostly link lines (prose with a few links is not)
MIN_ASCENDING_SHARE = 0.7  # and lists its targets mostly in channel order

#: First words of lines that title the TOC itself rather than a group of sections.
_HEADER_STOP = word_set(
    "indice sumario conteudo conteudos menu cronograma contents content index toc ementa navegacao "
    "links clique click acesse toque tap table tabla haga"
)


@dataclass(slots=True)
class _Candidate:
    msg: Message
    pos: int
    pinned: bool
    refs: list[tuple[LinkSpan, MessageLink]]
    valid: int = 0
    toc_like: bool = False


@dataclass(slots=True)
class _Entry:
    target: int  # TDLib message id of the linked post
    title: str
    header: str | None
    toc_id: int


def _quick_has_links(m: Message) -> bool:
    if m.buttons:
        return True
    if any(e.type.lower() in ("url", "texturl") for e in m.entities):
        return True
    low = m.text.lower()
    return any(k in low for k in ("t.me/", "telegram.me/", "telegram.dog/", "tg://"))


def _header_ok(s: str) -> bool:
    if not (2 <= len(s) <= 80) or is_url_like(s):
        return False
    words = re.findall(r"[a-z0-9]+", fold(s))
    return bool(words) and words[0] not in _HEADER_STOP


def _line_titles(line: str, line_start: int, links: list[tuple[LinkSpan, MessageLink]]) -> list[str]:
    if len(links) == 1:
        sp = links[0][0]
        if not sp.label.strip() or is_url_like(sp.label):
            rel_s, rel_e = sp.start - line_start, sp.end - line_start
            return [tidy(strip_urls(line[:rel_s] + " " + line[rel_e:]))]
        return [tidy(strip_urls(line))]
    titles: list[str] = []
    prev = 0
    for sp, _ in links:
        rel_s, rel_e = sp.start - line_start, sp.end - line_start
        if sp.label.strip() and not is_url_like(sp.label):
            titles.append(tidy(sp.label))
        else:
            titles.append(tidy(strip_urls(line[prev:rel_s])))
        prev = rel_e
    return titles


def _pick_header(pending: list[str]) -> str | None:
    for cand in reversed(pending):
        if _header_ok(cand):
            return cand
    return None


def _parse_toc(
    cand: _Candidate, accepted: set[str], to_id: Callable[[int], int], header: str | None
) -> tuple[list[_Entry], str | None]:
    """Turn one TOC message into entries (target, title, parent header)."""
    text = cand.msg.text or ""
    valid = [(sp, ml) for sp, ml in cand.refs if ml.chat in accepted]
    valid_starts = {sp.start for sp, _ in valid if not sp.button}
    other = [sp for sp in extract_links(cand.msg) if not sp.button and sp.start not in valid_starts]
    entries: list[_Entry] = []
    pending: list[str] = []

    def emit(links: list[tuple[LinkSpan, MessageLink]], titles: list[str]) -> None:
        nonlocal header
        if titles and not any(titles) and pending:
            titles[0] = pending.pop()
        if pending and (h := _pick_header(pending)):
            header = h
        pending.clear()
        for (_, ml), title in zip(links, titles, strict=True):
            entries.append(_Entry(to_id(ml.server_id), title, header, cand.msg.id))

    pos = 0
    text_links = [(sp, ml) for sp, ml in valid if not sp.button]
    for line in text.split("\n"):
        start, end = pos, pos + len(line)
        pos = end + 1
        if not line.strip():
            continue
        line_links = [(sp, ml) for sp, ml in text_links if start <= sp.start < end]
        if not line_links:
            if any(start <= sp.start < end for sp in other):
                continue  # a line carrying only external links is noise
            cleaned = tidy(line)
            if cleaned:
                pending.append(truncate_words(cleaned))
            continue
        emit(line_links, _line_titles(line, start, line_links))

    buttons = [(sp, ml) for sp, ml in valid if sp.button]
    if buttons:
        emit(buttons, [tidy(sp.label) for sp, _ in buttons])
    return entries, header


def _toc_shaped(cand: _Candidate, accepted: set[str]) -> bool:
    """Most lines carry a same-channel link and the targets mostly go forward."""
    valid = [(sp, ml) for sp, ml in cand.refs if ml.chat in accepted]
    if not valid:
        return False
    text = cand.msg.text or ""
    lines, link_lines, pos = 0, 0, 0
    starts = sorted(sp.start for sp, _ in valid if not sp.button)
    for line in text.split("\n"):
        start, end = pos, pos + len(line)
        pos = end + 1
        if line.strip():
            lines += 1
            link_lines += any(start <= x < end for x in starts)
    buttons = sum(1 for sp, _ in valid if sp.button)
    lines += buttons
    link_lines += buttons
    if not lines or link_lines / lines < MIN_LINK_LINE_SHARE:
        return False
    targets = [ml.server_id for _, ml in valid]
    pairs = list(itertools.pairwise(targets))
    return not pairs or sum(b > a for a, b in pairs) / len(pairs) >= MIN_ASCENDING_SHARE


class TocLinksStrategy:
    id = "toc_links"
    label = "TOC with message links"
    description = (
        "A table-of-contents message whose lines link to posts of the channel; "
        "each linked post starts a section."
    )
    prior = 0.95

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        cands: list[_Candidate] = []
        for pos, m in enumerate(messages):
            pinned = m.id in info.pinned_ids or m.is_pinned
            if (m.media is not None and not pinned) or not _quick_has_links(m):
                continue
            refs = [(sp, ml) for sp in extract_links(m) if (ml := parse_message_link(sp.url)) is not None]
            if refs:
                cands.append(_Candidate(m, pos, pinned, refs))
        if not cands:
            return None

        ids = {m.id for m in messages}
        all_refs = [ml for c in cands for _, ml in c.refs]
        shift_hits = sum(server_to_tdlib(ml.server_id) in ids for ml in all_refs)
        ident_hits = sum(ml.server_id in ids for ml in all_refs)
        to_id: Callable[[int], int] = server_to_tdlib if shift_hits >= ident_hits else int

        accepted = self._accepted_chats(all_refs, info, ids, to_id)
        for c in cands:
            c.valid = sum(ml.chat in accepted for _, ml in c.refs)
            c.toc_like = _toc_shaped(c, accepted)
        strong = [c for c in cands if c.valid >= MIN_LINKS and c.toc_like]
        if not strong:
            return None
        pinned_strong = [c for c in strong if c.pinned]
        anchor = max(pinned_strong or strong, key=lambda c: (c.valid, -c.pos))
        members = self._members(cands, anchor, messages)

        entries: list[_Entry] = []
        header: str | None = None
        prev: _Candidate | None = None
        for c in members:
            if prev is None or not self._adjacent(prev, c, messages):
                header = None
            new, header = _parse_toc(c, accepted, to_id, header)
            entries.extend(new)
            prev = c

        member_ids = {c.msg.id for c in members}
        by_target: dict[int, _Entry] = {}
        for e in sorted(entries, key=lambda e: e.toc_id != anchor.msg.id):  # anchor wins conflicts
            if e.target not in member_ids:
                by_target.setdefault(e.target, e)
        if len(by_target) < 2:
            return None

        headers = [e.header for e in by_target.values()]
        if len(set(headers)) == 1:  # one header over everything = title of the TOC itself
            for e in by_target.values():
                e.header = None

        by_id = {m.id: m for m in messages}
        starts = sorted(by_target)
        folders: list[tuple[str, ...]] = []
        for k, tid in enumerate(starts, 1):
            e = by_target[tid]
            title = e.title
            if not title and (target := by_id.get(tid)) is not None:
                title = truncate_words(tidy(first_line(target.text)))
            title = title or f"Section {k:02d}"
            folders.append((e.header, title) if e.header and e.header != title else (title,))

        toc_ids = sorted(member_ids)
        later = [i for i in toc_ids if i > starts[-1]]
        boundary = min(later) if later else None

        excluded = {c.msg.id for c in members if c.msg.media is None}
        contexts: dict[int, Context] = {}
        outside = 0
        for m in media_messages(messages, excluded):
            own, seq = media_caption(m)
            caption = final_caption(m, own)  # the section title is the leaf folder
            i = bisect_right(starts, m.id) - 1
            if i < 0 or (boundary is not None and m.id > boundary):
                outside += boundary is not None and m.id > boundary
                contexts[m.id] = Context(caption=caption, seq_hint=seq)
            else:
                contexts[m.id] = Context(folders=folders[i], caption=caption, seq_hint=seq)
        dedupe_seq_hints(contexts, by_id)

        n_links = sum(c.valid for c in members)
        notes = [
            f"TOC found in message {anchor.msg.id} with {anchor.valid} links"
            + (" (pinned)" if anchor.pinned else "")
        ]
        if len(members) > 1:
            notes.append(f"Merged {len(members)} TOC messages ({n_links} links in total)")
        missing = sum(t not in ids for t in starts)
        if missing:
            notes.append(f"{missing} linked messages are missing from the history")
        groups = {h for h in (by_target[t].header for t in starts) if h}
        if groups:
            notes.append(f"{len(groups)} parent groups from heading lines")
        if outside:
            notes.append(f"{outside} media posted after the TOC are outside it")

        result = make_result(
            self,
            messages,
            contexts,
            excluded_ids=excluded,
            notes=notes,
            extra_stats={"toc_ids": toc_ids, "links": n_links, "targets": len(starts)},
        )
        result.toc = self._toc(info, starts, folders, contexts, messages)
        return result

    @staticmethod
    def _accepted_chats(
        refs: list[MessageLink], info: ChannelInfo, ids: set[int], to_id: Callable[[int], int]
    ) -> set[str]:
        internal = channel_internal_id(info.chat_id)
        users = {f"u:{u.lower().lstrip('@')}" for u in info.usernames}
        total = Counter(ml.chat for ml in refs)
        hits = Counter(ml.chat for ml in refs if to_id(ml.server_id) in ids)
        accepted: set[str] = set()
        for chat, n in total.items():
            ratio = hits[chat] / n
            if chat.startswith("c:"):
                ok = chat[2:] == internal if internal else ratio >= 0.5
            else:
                ok = chat in users if users else ratio >= 0.5
            if ok:
                accepted.add(chat)
        return accepted

    @staticmethod
    def _adjacent(a: _Candidate, b: _Candidate, messages: Sequence[Message]) -> bool:
        lo, hi = sorted((a.pos, b.pos))
        if hi - lo > MAX_GAP:
            return False
        return all(messages[i].media is None for i in range(lo + 1, hi))

    def _members(
        self, cands: list[_Candidate], anchor: _Candidate, messages: Sequence[Message]
    ) -> list[_Candidate]:
        threshold = max(MIN_LINKS, round(anchor.valid * 0.25))
        members = {anchor.msg.id: anchor}
        for c in cands:
            if c.msg.media is None and c.valid >= threshold and c.toc_like:
                members[c.msg.id] = c
        changed = True
        while changed:
            changed = False
            for c in cands:
                if c.msg.id in members or c.msg.media is not None or c.valid == 0:
                    continue
                if any(self._adjacent(c, mm, messages) for mm in members.values()):
                    members[c.msg.id] = c
                    changed = True
        return sorted(members.values(), key=lambda c: c.pos)

    @staticmethod
    def _toc(
        info: ChannelInfo,
        starts: list[int],
        folders: list[tuple[str, ...]],
        contexts: dict[int, Context],
        messages: Sequence[Message],
    ) -> TocNode:
        root = TocNode(title=info.title or "Table of contents")
        nodes: dict[tuple[str, ...], TocNode] = {}
        for tid, path in zip(starts, folders, strict=True):
            parent = root
            for depth in range(len(path)):
                key = path[: depth + 1]
                node = nodes.get(key)
                if node is None:
                    node = TocNode(title=path[depth], msg_id=tid if depth == len(path) - 1 else None)
                    nodes[key] = node
                    parent.children.append(node)
                parent = node
        for m in messages:
            ctx = contexts.get(m.id)
            if ctx is not None and ctx.folders in nodes:
                nodes[ctx.folders].media_ids.append(m.id)
        return root


STRATEGY = TocLinksStrategy()
