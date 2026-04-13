from __future__ import annotations

from datetime import datetime, timedelta

import pytz

from rans.domain.models import Candle
from rans.strategies.master_candle_breakout import MasterCandleBreakoutStrategy


def test_master_candle_breakout_generates_long_signal():
    tz = pytz.timezone("America/New_York")
    start = tz.localize(datetime(2026, 1, 5, 10, 0))
    candles: list[Candle] = []

    # Warmup candles
    for i in range(30):
        ts = start + timedelta(minutes=15 * i)
        candles.append(
            Candle(
                symbol="AAPL",
                timestamp=ts,
                open=100.0,
                high=100.2,
                low=99.8,
                close=100.0,
                volume=1000,
            )
        )

    # Master candle
    candles.append(
        Candle(
            symbol="AAPL",
            timestamp=start + timedelta(minutes=15 * 30),
            open=100.0,
            high=106.0,
            low=99.5,
            close=105.0,
            volume=2000,
        )
    )

    # 5 consolidation candles, inside master range, short wicks.
    for j in range(5):
        ts = start + timedelta(minutes=15 * (31 + j))
        candles.append(
            Candle(
                symbol="AAPL",
                timestamp=ts,
                open=103.0,
                high=103.14,
                low=102.96,
                close=103.1,
                volume=900,
            )
        )

    # Breakout candle: range >= 3x consolidation range (cons range ~=0.4).
    candles.append(
        Candle(
            symbol="AAPL",
            timestamp=start + timedelta(minutes=15 * 36),
            open=105.0,
            high=107.0,
            low=105.0,
            close=106.7,
            volume=2500,
        )
    )

    strat = MasterCandleBreakoutStrategy(
        rr_target=2.0,
        min_signal_price=10.0,
        max_breakout_to_prev_range_multiple=20.0,  # don't block this synthetic setup
        consolidation_bars=5,
        consolidation_wick_to_range_max=0.25,
        breakout_to_consolidation_range_multiple=3.0,
    )
    signal = strat.evaluate("AAPL", candles, candles[-1].timestamp, allowed_side="BUY")

    assert signal is not None
    assert signal.side == "BUY"
    assert signal.strategy == "master_candle_breakout"
    assert signal.stop_loss == candles[-1].low
