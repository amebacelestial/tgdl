"""Fallback layouts that always apply: linear and mirror (Node forceLinear / mirrorMode)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from tgdl.indexer.strategies.base import make_result
from tgdl.indexer.toc import lesson_caption, node_caption
from tgdl.models import ChannelInfo, Context, Layout, Message, StrategyResult


@dataclass(slots=True)
class Fallback:
    id: str
    label: str
    description: str
    prior: float
    layout: Layout
    note: str

    def build(self, messages: Sequence[Message]) -> StrategyResult:
        """The result for any message list (empty contexts when there is no media)."""
        contexts = {
            m.id: Context(caption=lesson_caption(None, node_caption(m.text), m.file_name))
            for m in messages
            if m.media is not None
        }
        return make_result(
            self, messages, contexts, layout=self.layout, notes=[self.note], fixed_score=self.prior
        )

    def analyze(self, messages: Sequence[Message], info: ChannelInfo) -> StrategyResult | None:
        if not any(m.media is not None for m in messages):
            return None
        return self.build(messages)


linear = Fallback(
    id="linear",
    label="Linear",
    description="Every file in one folder, numbered in message order (_downloads/NNNN. caption.ext).",
    prior=0.10,
    layout=Layout.LINEAR,
    note="all files in _downloads, numbered in message order",
)

mirror = Fallback(
    id="mirror",
    label="Mirror",
    description="Every file in one folder under its original name (_mirror/name.ext).",
    prior=0.05,
    layout=Layout.MIRROR,
    note="all files in _mirror with their original names",
)

STRATEGIES = [linear, mirror]
