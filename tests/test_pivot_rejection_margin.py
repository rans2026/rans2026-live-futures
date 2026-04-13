from __future__ import annotations

from datetime import datetime

import pytz

from rans.domain.models import Candle
from rans.strategies import structure as structure_mod


def _mk_candle(ts: datetime, open_: float, high: float, low: float, close: float) -> Candle:
    return Candle(symbol="AAPL", timestamp=ts, open=open_, high=high, low=low, close=close, volume=1000)


def test_sell_rejection_margin_accepts_near_pivot(monkeypatch):
    tz = pytz.timezone("America/New_York")
    ts0 = tz.localize(datetime(2026, 1, 6, 10, 0))
    candles = [
        _mk_candle(ts0, 100.0, 100.4, 99.7, 100.1),
        _mk_candle(ts0.replace(hour=10, minute=5), 100.1, 100.2, 99.8, 100.0),
        _mk_candle(ts0.replace(hour=10, minute=15), 100.2, 100.6, 99.2, 99.4),
    ]

    monkeypatch.setattr(
        structure_mod,
        "pivot_levels",
        lambda _candles: {"week_pivot": 100.0, "month_pivot": 101.0, "week_r3": 103.0, "week_s3": 97.0},
    )

    hits = structure_mod.pivot_rejection_hits("SELL", candles, margin_pct=0.005)
    assert ("Week Pivot", 100.0) in hits


def test_sell_rejection_margin_rejects_without_close_below_zone(monkeypatch):
    tz = pytz.timezone("America/New_York")
    ts0 = tz.localize(datetime(2026, 1, 6, 10, 0))
    candles = [
        _mk_candle(ts0, 100.0, 100.4, 99.7, 100.1),
        _mk_candle(ts0.replace(hour=10, minute=5), 100.1, 100.2, 99.8, 100.0),
        _mk_candle(ts0.replace(hour=10, minute=15), 100.2, 100.6, 99.2, 99.6),
    ]

    monkeypatch.setattr(
        structure_mod,
        "pivot_levels",
        lambda _candles: {"week_pivot": 100.0, "month_pivot": 101.0, "week_r3": 103.0, "week_s3": 97.0},
    )

    hits = structure_mod.pivot_rejection_hits("SELL", candles, margin_pct=0.005)
    assert ("Week Pivot", 100.0) not in hits
