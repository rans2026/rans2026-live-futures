from __future__ import annotations

from datetime import datetime, timedelta

import pytz

from rans.domain.models import Candle
from rans.strategies.ema200_breakout import Ema200BreakoutStrategy


def _candles_with_rejection() -> list[Candle]:
    tz = pytz.timezone("America/New_York")
    start = tz.localize(datetime(2026, 1, 5, 10, 0))
    candles: list[Candle] = []

    for i in range(205):
        ts = start + timedelta(minutes=5 * i)
        close = 100.0
        open_ = 99.9
        low = 99.7
        if i == 203:
            close = 101.0
            open_ = 101.2
            low = 100.8
        if i == 204:
            close = 102.0
            open_ = 101.4
            low = 99.8
        candles.append(
            Candle(
                symbol="AAPL",
                timestamp=ts,
                open=open_,
                high=max(open_, close) + 0.5,
                low=low,
                close=close,
                volume=1000,
            )
        )
    return candles


def test_ema200_breakout_signal_generated():
    strat = Ema200BreakoutStrategy(rr_target=1.0)
    candles = _candles_with_rejection()
    now = candles[-1].timestamp

    signal = strat.evaluate("AAPL", candles, now)

    assert signal is not None
    assert signal.symbol == "AAPL"
    assert signal.side == "BUY"
    assert signal.entry_price == candles[-1].close
    assert signal.stop_loss == candles[-1].low
    assert signal.target > signal.entry_price


def test_ema200_breakout_requires_green_candle():
    strat = Ema200BreakoutStrategy(rr_target=1.0)
    candles = _candles_with_rejection()
    last = candles[-1]
    candles[-1] = Candle(
        symbol=last.symbol,
        timestamp=last.timestamp,
        open=last.close + 0.1,
        high=last.high,
        low=last.low,
        close=last.close,
        volume=last.volume,
    )

    signal = strat.evaluate("AAPL", candles, candles[-1].timestamp)
    assert signal is None


def test_ema200_breakout_short_signal_generated():
    strat = Ema200BreakoutStrategy(rr_target=1.0)
    candles = _candles_with_rejection()
    last = candles[-1]
    prev = candles[-2]
    candles[-2] = Candle(
        symbol=prev.symbol,
        timestamp=prev.timestamp,
        open=99.2,
        high=99.5,
        low=98.9,
        close=99.0,
        volume=prev.volume,
    )
    candles[-1] = Candle(
        symbol=last.symbol,
        timestamp=last.timestamp,
        open=99.0,
        high=100.4,
        low=98.7,
        close=98.8,
        volume=last.volume,
    )
    signal = strat.evaluate("AAPL", candles, candles[-1].timestamp, allowed_side="SELL")
    assert signal is not None
    assert signal.side == "SELL"
    assert signal.target < signal.entry_price


def test_ema200_breakout_rejects_when_prior_candle_touches_ema_for_long():
    strat = Ema200BreakoutStrategy(rr_target=1.0)
    candles = _candles_with_rejection()
    prev = candles[-2]
    # make prior candle wick touch EMA region
    candles[-2] = Candle(
        symbol=prev.symbol,
        timestamp=prev.timestamp,
        open=99.2,
        high=100.2,
        low=98.8,
        close=99.0,
        volume=prev.volume,
    )
    signal = strat.evaluate("AAPL", candles, candles[-1].timestamp, allowed_side="BUY")
    assert signal is None


def test_ema200_breakout_rejects_buy_when_momentum_not_positive():
    strat = Ema200BreakoutStrategy(rr_target=1.0)
    candles = _candles_with_rejection()
    prev = candles[-2]
    last = candles[-1]
    candles[-2] = Candle(
        symbol=prev.symbol,
        timestamp=prev.timestamp,
        open=101.2,
        high=101.3,
        low=100.7,
        close=101.0,
        volume=prev.volume,
    )
    candles[-1] = Candle(
        symbol=last.symbol,
        timestamp=last.timestamp,
        open=100.8,
        high=101.1,
        low=100.5,
        close=100.9,  # still green, but lower than previous close
        volume=last.volume,
    )
    signal = strat.evaluate("AAPL", candles, candles[-1].timestamp, allowed_side="BUY")
    assert signal is None
