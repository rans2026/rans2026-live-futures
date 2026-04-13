from __future__ import annotations

from rans.core.interfaces import Strategy
from rans.strategies.futures_selected import AVAILABLE_FUTURES_LIVE_STRATEGIES, SELECTED_FUTURES_LIVE_STRATEGIES

AVAILABLE_STRATEGIES = AVAILABLE_FUTURES_LIVE_STRATEGIES


def build_strategy(
    name: str,
    rr_target: float,
    **_: object,
) -> Strategy:
    key = name.strip().lower()
    factory = SELECTED_FUTURES_LIVE_STRATEGIES.get(key)
    if factory is None:
        raise ValueError(f"Unknown futures strategy: {name}")
    return factory(rr_target)


def build_strategies(
    selection: str,
    rr_target: float,
    **kwargs: object,
) -> list[Strategy]:
    raw = selection.strip().lower()
    if raw == "all":
        names = list(AVAILABLE_STRATEGIES)
    else:
        names = [s.strip() for s in raw.split(",") if s.strip()]
    return [build_strategy(name, rr_target=rr_target, **kwargs) for name in names]
