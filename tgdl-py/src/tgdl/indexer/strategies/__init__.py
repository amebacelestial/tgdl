"""Strategy discovery.

Any module in this package (except `base` and names starting with "_") that defines
`STRATEGIES` (a list) or `STRATEGY` (a single object) is registered automatically.
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
from functools import cache

from tgdl.indexer.strategies.base import Strategy

log = logging.getLogger(__name__)


@cache
def all_strategies() -> tuple[Strategy, ...]:
    """Every registered strategy, highest prior first (ties broken by id)."""
    found: dict[str, Strategy] = {}
    for mod_info in pkgutil.iter_modules(__path__):
        name = mod_info.name
        if name == "base" or name.startswith("_"):
            continue
        try:
            module = importlib.import_module(f"{__name__}.{name}")
        except Exception:  # one broken strategy must not take the others down
            log.exception("Failed to import strategy module %s; skipping it", name)
            continue
        items = list(getattr(module, "STRATEGIES", ()))
        if (single := getattr(module, "STRATEGY", None)) is not None:
            items.append(single)
        for strategy in items:
            if strategy.id in found:
                raise RuntimeError(f"duplicate strategy id {strategy.id!r} in module {name}")
            found[strategy.id] = strategy
    return tuple(sorted(found.values(), key=lambda s: (-s.prior, s.id)))


def get_strategy(strategy_id: str) -> Strategy:
    for strategy in all_strategies():
        if strategy.id == strategy_id:
            return strategy
    raise KeyError(f"unknown strategy: {strategy_id}")


__all__ = ["Strategy", "all_strategies", "get_strategy"]
