from __future__ import annotations

from datetime import datetime, timedelta

import pytz
import pytest

from rans.domain.models import Candle
from rans.strategies import structure_pivot_breakout as spb_mod
from rans.strategies.structure_pivot_breakout import StructurePivotBreakoutStrategy


def _candles_for_signal() -> list[Candle]:
    tz = pytz.timezone("America/New_York")
    candles: list[Candle] = []
    day0 = datetime(2026, 1, 1, 10, 0)
    for day_idx in range(25):
        base_close = 100.0 + (day_idx * 0.1)
        for k in range(4):
            ts = tz.localize(day0 + timedelta(days=day_idx, minutes=15 * k))
            close = base_close + (k * 0.02)
            candles.append(
                Candle(
                    symbol="AAPL",
                    timestamp=ts,
                    open=close - 0.2,
                    high=close + 0.3,
                    low=close - 0.4,
                    close=close,
                    volume=4_000_000,
                )
            )
    return candles


def test_structure_pivot_long_uses_signal_bar_low_with_buffer(monkeypatch):
    candles = _candles_for_signal()
    signal_idx = len(candles) - 1
    breakout_idx = signal_idx - 2
    pivot_value = 100.5
    candles[breakout_idx] = Candle(
        symbol="AAPL",
        timestamp=candles[breakout_idx].timestamp,
        open=100.2,
        high=101.6,
        low=100.0,
        close=101.2,
        volume=1000,
    )
    candles[-1] = Candle(
        symbol="AAPL",
        timestamp=candles[-1].timestamp,
        open=100.7,
        high=100.95,
        low=100.7,
        close=100.85,
        volume=1200,
    )

    monkeypatch.setattr(
        spb_mod,
        "pivot_levels",
        lambda *_args, **_kwargs: {
            "month_r1": pivot_value,
            "month_r3": 103.0,
            "week_r1": 103.1,
            "week_r3": 103.2,
            "month_s1": 97.0,
            "month_s3": 96.5,
            "week_s1": 97.1,
            "week_s3": 96.8,
        },
    )

    strat = StructurePivotBreakoutStrategy(
        rr_target=2.0,
        breakout_min_pct=0.001,
        retest_zone_pct=0.01,
        min_retest_body_ratio=0.05,
        stop_buffer_pct=0.005,
        min_avg_dollar_volume_20d=0.0,
        max_signal_spread_pct=0.02,
        no_entry_before_hour=0,
        no_entry_after_hour=23,
    )
    sig = strat.evaluate("AAPL", candles, candles[-1].timestamp, allowed_side="BUY")

    assert sig is not None
    assert sig.side == "BUY"
    assert sig.stop_loss == pytest.approx(candles[-1].low * 0.995)


def test_structure_pivot_short_uses_signal_bar_high_with_buffer(monkeypatch):
    candles = _candles_for_signal()
    signal_idx = len(candles) - 1
    breakout_idx = signal_idx - 2
    pivot_value = 101.5
    candles[breakout_idx] = Candle(
        symbol="AAPL",
        timestamp=candles[breakout_idx].timestamp,
        open=101.4,
        high=101.6,
        low=100.0,
        close=100.9,
        volume=1000,
    )
    candles[-1] = Candle(
        symbol="AAPL",
        timestamp=candles[-1].timestamp,
        open=101.28,
        high=101.3,
        low=100.9,
        close=101.2,
        volume=1200,
    )

    monkeypatch.setattr(
        spb_mod,
        "pivot_levels",
        lambda *_args, **_kwargs: {
            "month_r1": 104.0,
            "month_r3": 104.5,
            "week_r1": 104.2,
            "week_r3": 104.8,
            "month_s1": pivot_value,
            "month_s3": 97.0,
            "week_s1": 97.2,
            "week_s3": 96.9,
        },
    )

    strat = StructurePivotBreakoutStrategy(
        rr_target=2.0,
        breakout_min_pct=0.001,
        retest_zone_pct=0.01,
        min_retest_body_ratio=0.05,
        stop_buffer_pct=0.005,
        min_avg_dollar_volume_20d=0.0,
        max_signal_spread_pct=0.02,
        no_entry_before_hour=0,
        no_entry_after_hour=23,
    )
    sig = strat.evaluate("AAPL", candles, candles[-1].timestamp, allowed_side="SELL")

    assert sig is not None
    assert sig.side == "SELL"
    assert sig.stop_loss == pytest.approx(candles[-1].high * 1.005)
