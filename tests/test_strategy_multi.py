from __future__ import annotations

from datetime import datetime, timedelta

import pytz

from rans.domain.models import Candle
from rans.strategies.ema_multi_breakout import EmaMultiBreakoutStrategy


def test_ema_multi_breakout_generates_signal_on_min_two_ema_cross():
    tz = pytz.timezone("America/New_York")
    start = tz.localize(datetime(2026, 1, 5, 10, 0))
    candles: list[Candle] = []
    for i in range(80):
        ts = start + timedelta(minutes=15 * i)
        open_ = 100.0
        close = 100.0
        low = 99.8
        high = 100.2
        if i == 78:
            open_ = 104.8
            close = 104.6
            low = 101.0
            high = 105.0
        if i == 79:
            open_ = 104.8
            close = 105.6
            low = 99.4
            high = 105.8
        candles.append(
            Candle(
                symbol="AAPL",
                timestamp=ts,
                open=open_,
                high=high,
                low=low,
                close=close,
                volume=1000,
            )
        )

    strat = EmaMultiBreakoutStrategy(rr_target=2.0)
    signal = strat.evaluate("AAPL", candles, candles[-1].timestamp, allowed_side="BUY")

    assert signal is not None
    assert signal.side == "BUY"
    assert signal.strategy.startswith("ema_multi_breakout_")
