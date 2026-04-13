from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time, timedelta
from statistics import mean, pstdev
from typing import Callable

from rans.core.interfaces import Strategy
from rans.domain.models import Candle, TradeIntent

TRADE_START = time(9, 30)
ENTRY_CUTOFF = time(16, 0)
SESSION_START = time(9, 0)
SESSION_END = time(17, 0)
PREMARKET_START = time(4, 0)
PREMARKET_END = time(9, 29)
SignalFn = Callable[["SelectedFuturesStrategy", str, list[Candle], str], TradeIntent | None]


@dataclass(frozen=True)
class StrategyGate:
    start: time | None = None
    end: time | None = None
    allowed_symbols: frozenset[str] | None = None


SELECTED_STRATEGY_GATES: dict[str, StrategyGate] = {
    "camarilla_squeeze_reversal": StrategyGate(start=time(10, 0)),
    "pivot_rejection": StrategyGate(end=time(12, 0)),
    "fair_value_gap": StrategyGate(end=time(12, 0)),
    "gap_fill": StrategyGate(end=time(10, 0)),
    "fvg_retrace": StrategyGate(start=time(10, 0), allowed_symbols=frozenset({"MNQ"})),
    "pdh_pdl_break_retest": StrategyGate(allowed_symbols=frozenset({"MNQ"})),
    "classic_pivot_bounce": StrategyGate(start=time(10, 0), allowed_symbols=frozenset({"MES"})),
}


@dataclass
class SelectedFuturesStrategy(Strategy):
    name: str
    data_bar_size_minutes: int
    evaluator: SignalFn
    rr_target: float = 2.0
    preferred_trailing_stop_mode: str = "none"

    def evaluate(self, symbol: str, candles: list[Candle], now, allowed_side: str = "BOTH") -> TradeIntent | None:
        return self.evaluator(self, symbol, candles, allowed_side)


def _series(candles: list[Candle], field: str) -> list[float]:
    return [float(getattr(c, field)) for c in candles]


def _ema(values: list[float], length: int) -> list[float]:
    if not values:
        return []
    alpha = 2.0 / (length + 1.0)
    out = [float(values[0])]
    for value in values[1:]:
        out.append((alpha * float(value)) + ((1.0 - alpha) * out[-1]))
    return out


def _std(values: list[float]) -> float | None:
    if len(values) < 2:
        return None
    return float(pstdev(values))


def _atr(candles: list[Candle], period: int = 14) -> float | None:
    if len(candles) < period + 1:
        return None
    trs: list[float] = []
    for prev, curr in zip(candles[-(period + 1):-1], candles[-period:]):
        high = float(curr.high)
        low = float(curr.low)
        prev_close = float(prev.close)
        trs.append(max(high - low, abs(high - prev_close), abs(low - prev_close)))
    return sum(trs) / float(len(trs)) if trs else None


def _body_pct(candle: Candle) -> float:
    rng = max(float(candle.high) - float(candle.low), 1e-9)
    return abs(float(candle.close) - float(candle.open)) / rng


def _lower_wick_pct(candle: Candle) -> float:
    rng = max(float(candle.high) - float(candle.low), 1e-9)
    return (min(float(candle.open), float(candle.close)) - float(candle.low)) / rng


def _upper_wick_pct(candle: Candle) -> float:
    rng = max(float(candle.high) - float(candle.low), 1e-9)
    return (float(candle.high) - max(float(candle.open), float(candle.close))) / rng


def _vwap(candles: list[Candle]) -> float | None:
    if not candles:
        return None
    numer = 0.0
    denom = 0.0
    for candle in candles:
        typical = (float(candle.high) + float(candle.low) + float(candle.close)) / 3.0
        vol = float(candle.volume)
        numer += typical * vol
        denom += vol
    if denom <= 1e-9:
        return None
    return numer / denom


def _trade_window_ok(ts, start: time, end: time | None = None) -> bool:
    current = ts.time()
    if current < TRADE_START or current >= ENTRY_CUTOFF:
        return False
    if current < start:
        return False
    if end is not None and current >= end:
        return False
    return True


def _passes_selected_strategy_gate(strategy_name: str, symbol: str, ts) -> bool:
    gate = SELECTED_STRATEGY_GATES.get(str(strategy_name or "").strip().lower())
    if gate is None:
        return True
    current = ts.time()
    if gate.start is not None and current < gate.start:
        return False
    if gate.end is not None and current >= gate.end:
        return False
    if gate.allowed_symbols is not None and str(symbol or "").upper() not in gate.allowed_symbols:
        return False
    return True


def _session_rows(candles: list[Candle], day: date) -> list[Candle]:
    return [c for c in candles if c.timestamp.date() == day]


def _rth_rows(rows: list[Candle]) -> list[Candle]:
    return [c for c in rows if SESSION_START <= c.timestamp.time() < SESSION_END]


def _day_rows(candles: list[Candle], ts) -> list[Candle]:
    return _rth_rows(_session_rows(candles, ts.date()))


def _prev_day_rth_rows(candles: list[Candle], ts) -> list[Candle]:
    day = ts.date() - timedelta(days=1)
    for _ in range(7):
        rows = _rth_rows(_session_rows(candles, day))
        if rows:
            return rows
        day -= timedelta(days=1)
    return []


def _prev_day_ohlc(candles: list[Candle], ts) -> tuple[float, float, float, float] | None:
    rows = _prev_day_rth_rows(candles, ts)
    if not rows:
        return None
    return float(rows[0].open), max(float(c.high) for c in rows), min(float(c.low) for c in rows), float(rows[-1].close)


def _daily_pivots(candles: list[Candle], ts) -> dict[str, float] | None:
    prev = _prev_day_ohlc(candles, ts)
    if prev is None:
        return None
    prev_open, high, low, close = prev
    pp = (high + low + close) / 3.0
    rng = high - low
    return {
        "pdo": prev_open,
        "pdh": high,
        "pdl": low,
        "pdc": close,
        "mid": (high + low) / 2.0,
        "pp": pp,
        "r1": (2 * pp) - low,
        "s1": (2 * pp) - high,
        "r2": pp + rng,
        "s2": pp - rng,
        "r3": high + 2 * (pp - low),
        "s3": low - 2 * (high - pp),
        "range": rng,
    }


def _camarilla(candles: list[Candle], ts) -> dict[str, float] | None:
    prev = _prev_day_ohlc(candles, ts)
    if prev is None:
        return None
    _, high, low, close = prev
    rng = high - low
    return {
        "h3": close + (rng * 1.1 / 4.0),
        "l3": close - (rng * 1.1 / 4.0),
        "h4": close + (rng * 1.1 / 2.0),
        "l4": close - (rng * 1.1 / 2.0),
    }


def _confirmed_swings(candles: list[Candle], n: int = 3) -> tuple[list[Candle], list[Candle]]:
    highs: list[Candle] = []
    lows: list[Candle] = []
    if len(candles) < (2 * n) + 1:
        return highs, lows
    for idx in range(n, len(candles) - n):
        cur = candles[idx]
        window = candles[idx - n: idx + n + 1]
        h = float(cur.high)
        l = float(cur.low)
        if h >= max(float(c.high) for c in window):
            highs.append(cur)
        if l <= min(float(c.low) for c in window):
            lows.append(cur)
    return highs, lows


def _volume_avg(candles: list[Candle], period: int) -> float | None:
    values = _series(candles, "volume")
    history = values[:-1]
    if len(history) < 2:
        return None
    window = history[-period:] if len(history) >= period else history
    return sum(window) / float(len(window))


def _price_trend_state(day_rows: list[Candle], side: str) -> bool:
    closes = _series(day_rows, "close")
    if len(closes) < 50:
        return False
    ema20 = _ema(closes, 20)[-1]
    ema50 = _ema(closes, 50)[-1]
    vwap = _vwap(day_rows)
    if vwap is None:
        return False
    close = float(day_rows[-1].close)
    if side == "BUY":
        return close >= vwap and ema20 >= ema50
    return close <= vwap and ema20 <= ema50


def _bullish_rejection(c: Candle) -> bool:
    return float(c.close) > float(c.open) and _lower_wick_pct(c) >= 0.35 and _body_pct(c) <= 0.65


def _bearish_rejection(c: Candle) -> bool:
    return float(c.close) < float(c.open) and _upper_wick_pct(c) >= 0.35 and _body_pct(c) <= 0.65


def _symbol_allowed(symbol: str, allowed: set[str]) -> bool:
    return symbol.upper() in {s.upper() for s in allowed}


def _tick(symbol: str) -> float:
    _ = symbol
    return 0.25


def _atr_floor(symbol: str, atr_value: float | None) -> float:
    if atr_value is None:
        return 0.0
    mult = 1.0 if symbol.upper() == "MNQ" else 0.8
    return atr_value * mult


def _intent(name: str, rr_target: float, symbol: str, side: str, entry: float, stop: float, now, note: str) -> TradeIntent | None:
    if side == "BUY" and entry <= stop:
        return None
    if side == "SELL" and entry >= stop:
        return None
    risk = (entry - stop) if side == "BUY" else (stop - entry)
    if risk <= 0:
        return None
    target = entry + (rr_target * risk) if side == "BUY" else entry - (rr_target * risk)
    return TradeIntent(
        symbol=symbol,
        side=side,
        quantity=0,
        entry_price=float(entry),
        stop_loss=float(stop),
        target=float(target),
        strategy=name,
        signal_time=now,
        signal_note=note,
    )


def _ctx(candles: list[Candle]):
    if not candles:
        return None
    curr = candles[-1]
    day_rows = _day_rows(candles, curr.timestamp)
    if len(day_rows) < 5:
        return None
    return curr, day_rows


def _eval_vwap_pullback(strategy, symbol, candles, allowed_side):
    ctx = _ctx(candles)
    if ctx is None:
        return None
    curr, day_rows = ctx
    if not _passes_selected_strategy_gate(strategy.name, symbol, curr.timestamp):
        return None
    if not _trade_window_ok(curr.timestamp, time(9, 30), time(15, 0)):
        return None
    piv = _daily_pivots(candles, curr.timestamp)
    atr = _atr(day_rows, 14)
    if piv is None or atr is None:
        return None
    note = f"Source=LIVE_FUTURES|Strategy=VWAP_PULLBACK|PP={piv['pp']:.2f}"
    if allowed_side in {"BOTH", "BUY"} and _price_trend_state(day_rows, "BUY") and piv['pp'] <= float(curr.low) <= piv['r1'] and float(curr.close) > piv['pp'] and _bullish_rejection(curr):
        stop = min(float(curr.low), piv['pp']) - max(1.2 * atr, _atr_floor(symbol, atr))
        return _intent(strategy.name, strategy.rr_target, symbol, "BUY", float(curr.close), stop, curr.timestamp, note)
    if allowed_side in {"BOTH", "SELL"} and _price_trend_state(day_rows, "SELL") and piv['s1'] <= float(curr.high) <= piv['pp'] and float(curr.close) < piv['pp'] and _bearish_rejection(curr):
        stop = max(float(curr.high), piv['pp']) + max(1.2 * atr, _atr_floor(symbol, atr))
        return _intent(strategy.name, strategy.rr_target, symbol, "SELL", float(curr.close), stop, curr.timestamp, note)
    return None


def _eval_liquidity_sweep(strategy, symbol, candles, allowed_side):
    ctx = _ctx(candles)
    if ctx is None:
        return None
    curr, day_rows = ctx
    if not _passes_selected_strategy_gate(strategy.name, symbol, curr.timestamp):
        return None
    if not _trade_window_ok(curr.timestamp, time(9, 45), time(15, 30)):
        return None
    highs, lows = _confirmed_swings(day_rows, 2)
    if not highs or not lows:
        return None
    last_high = float(highs[-1].high)
    last_low = float(lows[-1].low)
    note = "Source=LIVE_FUTURES|Strategy=LIQUIDITY_SWEEP"
    if allowed_side in {"BOTH", "SELL"} and float(curr.high) > last_high and float(curr.close) < last_high and _bearish_rejection(curr):
        return _intent(strategy.name, strategy.rr_target, symbol, "SELL", float(curr.close), float(curr.high) + _tick(symbol) * 2, curr.timestamp, note)
    if allowed_side in {"BOTH", "BUY"} and float(curr.low) < last_low and float(curr.close) > last_low and _bullish_rejection(curr):
        return _intent(strategy.name, strategy.rr_target, symbol, "BUY", float(curr.close), float(curr.low) - _tick(symbol) * 2, curr.timestamp, note)
    return None


def _eval_fair_value_gap(strategy, symbol, candles, allowed_side):
    ctx = _ctx(candles)
    if ctx is None:
        return None
    curr, day_rows = ctx
    if not _passes_selected_strategy_gate(strategy.name, symbol, curr.timestamp):
        return None
    if len(day_rows) < 4 or not _trade_window_ok(curr.timestamp, time(9, 40), time(15, 30)):
        return None
    a, b, c, d = day_rows[-4], day_rows[-3], day_rows[-2], day_rows[-1]
    note = "Source=LIVE_FUTURES|Strategy=FAIR_VALUE_GAP"
    bull_gap_low = float(a.high)
    bull_gap_high = float(c.low)
    bear_gap_low = float(c.high)
    bear_gap_high = float(a.low)
    if allowed_side in {"BOTH", "BUY"} and bull_gap_low < bull_gap_high:
        touched_gap = float(d.low) <= bull_gap_high and float(d.low) >= bull_gap_low
        if touched_gap and float(d.close) > bull_gap_high and float(b.close) > float(b.open):
            return _intent(strategy.name, strategy.rr_target, symbol, "BUY", float(d.close), bull_gap_low, d.timestamp, note)
    if allowed_side in {"BOTH", "SELL"} and bear_gap_low < bear_gap_high:
        touched_gap = float(d.high) >= bear_gap_low and float(d.high) <= bear_gap_high
        if touched_gap and float(d.close) < bear_gap_low and float(b.close) < float(b.open):
            return _intent(strategy.name, strategy.rr_target, symbol, "SELL", float(d.close), bear_gap_high, d.timestamp, note)
    return None


def _eval_gap_fill(strategy, symbol, candles, allowed_side):
    ctx = _ctx(candles)
    if ctx is None:
        return None
    curr, day_rows = ctx
    if not _passes_selected_strategy_gate(strategy.name, symbol, curr.timestamp):
        return None
    prev = _prev_day_ohlc(candles, curr.timestamp)
    if prev is None or not _trade_window_ok(curr.timestamp, time(9, 35), time(12, 0)):
        return None
    _, _, _, prev_close = prev
    session_open = float(day_rows[0].open)
    gap = session_open - prev_close
    if abs(gap) < 8:
        return None
    note = f"Source=LIVE_FUTURES|Strategy=GAP_FILL|Gap={gap:.2f}"
    if allowed_side in {"BOTH", "SELL"} and gap > 0 and float(curr.close) < session_open and float(curr.close) > prev_close:
        return _intent(strategy.name, strategy.rr_target, symbol, "SELL", float(curr.close), max(float(curr.high), session_open) + 2 * _tick(symbol), curr.timestamp, note)
    if allowed_side in {"BOTH", "BUY"} and gap < 0 and float(curr.close) > session_open and float(curr.close) < prev_close:
        return _intent(strategy.name, strategy.rr_target, symbol, "BUY", float(curr.close), min(float(curr.low), session_open) - 2 * _tick(symbol), curr.timestamp, note)
    return None


def _eval_fvg_retrace(strategy, symbol, candles, allowed_side):
    return _eval_fair_value_gap(strategy, symbol, candles, allowed_side)


def _eval_pdh_pdl_break_retest(strategy, symbol, candles, allowed_side):
    ctx = _ctx(candles)
    if ctx is None:
        return None
    curr, day_rows = ctx
    if not _passes_selected_strategy_gate(strategy.name, symbol, curr.timestamp):
        return None
    if not _trade_window_ok(curr.timestamp, time(9, 30), time(15, 30)):
        return None
    piv = _daily_pivots(candles, curr.timestamp)
    atr = _atr(day_rows, 14)
    if piv is None or atr is None or len(day_rows) < 4:
        return None
    tol = max(1.0, atr * 0.15)
    note = f"Source=LIVE_FUTURES|Strategy=PDH_PDL_BREAK_RETEST|PDH={piv['pdh']:.2f}|PDL={piv['pdl']:.2f}"
    recent = day_rows[-4:]
    if allowed_side in {"BOTH", "BUY"} and float(recent[-3].close) > piv['pdh'] and min(float(c.low) for c in recent[-2:]) <= piv['pdh'] + tol and float(curr.close) > piv['pdh']:
        stop = min(float(c.low) for c in recent[-2:]) - max(atr, tol)
        return _intent(strategy.name, strategy.rr_target, symbol, "BUY", float(curr.close), stop, curr.timestamp, note)
    if allowed_side in {"BOTH", "SELL"} and float(recent[-3].close) < piv['pdl'] and max(float(c.high) for c in recent[-2:]) >= piv['pdl'] - tol and float(curr.close) < piv['pdl']:
        stop = max(float(c.high) for c in recent[-2:]) + max(atr, tol)
        return _intent(strategy.name, strategy.rr_target, symbol, "SELL", float(curr.close), stop, curr.timestamp, note)
    return None


def _eval_initial_balance_breakout(strategy, symbol, candles, allowed_side):
    ctx = _ctx(candles)
    if ctx is None:
        return None
    curr, day_rows = ctx
    if not _passes_selected_strategy_gate(strategy.name, symbol, curr.timestamp):
        return None
    if not _trade_window_ok(curr.timestamp, time(10, 30), time(14, 0)):
        return None
    opening = _opening_range(day_rows, time(9, 30), time(10, 30))
    if opening is None:
        return None
    ib_high, ib_low, ib_avg_vol = opening
    ib_range = ib_high - ib_low
    if ib_range < (15 if symbol.upper() == "MNQ" else 10) or ib_range > 80:
        return None
    note = "Source=LIVE_FUTURES|Strategy=INITIAL_BALANCE_BREAKOUT"
    if allowed_side in {"BOTH", "BUY"} and float(curr.close) > ib_high and float(curr.volume) > 1.5 * ib_avg_vol:
        return _intent(strategy.name, strategy.rr_target, symbol, "BUY", float(curr.close), ib_high - 8 * _tick(symbol), curr.timestamp, note)
    if allowed_side in {"BOTH", "SELL"} and float(curr.close) < ib_low and float(curr.volume) > 1.5 * ib_avg_vol:
        return _intent(strategy.name, strategy.rr_target, symbol, "SELL", float(curr.close), ib_low + 8 * _tick(symbol), curr.timestamp, note)
    return None


def _eval_classic_pivot_bounce(strategy, symbol, candles, allowed_side):
    ctx = _ctx(candles)
    if ctx is None:
        return None
    curr, day_rows = ctx
    if not _passes_selected_strategy_gate(strategy.name, symbol, curr.timestamp):
        return None
    if not _trade_window_ok(curr.timestamp, time(9, 30), time(15, 0)):
        return None
    piv = _daily_pivots(candles, curr.timestamp)
    vol_avg = _volume_avg(day_rows, 10)
    if piv is None or vol_avg is None:
        return None
    levels = [("s1", piv['s1']), ("s2", piv['s2']), ("pp", piv['pp']), ("r1", piv['r1']), ("r2", piv['r2'])]
    note = "Source=LIVE_FUTURES|Strategy=CLASSIC_PIVOT_BOUNCE"
    for _, level in levels:
        if allowed_side in {"BOTH", "BUY"} and float(curr.low) <= level and float(curr.close) > level and float(curr.volume) > 1.2 * vol_avg and float(day_rows[0].open) >= piv['pp']:
            return _intent(strategy.name, strategy.rr_target, symbol, "BUY", float(curr.close), level - 8 * _tick(symbol), curr.timestamp, note)
        if allowed_side in {"BOTH", "SELL"} and float(curr.high) >= level and float(curr.close) < level and float(curr.volume) > 1.2 * vol_avg and float(day_rows[0].open) <= piv['pp']:
            return _intent(strategy.name, strategy.rr_target, symbol, "SELL", float(curr.close), level + 8 * _tick(symbol), curr.timestamp, note)
    return None


def _eval_camarilla_squeeze_reversal(strategy, symbol, candles, allowed_side):
    ctx = _ctx(candles)
    if ctx is None:
        return None
    curr, day_rows = ctx
    if not _passes_selected_strategy_gate(strategy.name, symbol, curr.timestamp):
        return None
    cam = _camarilla(candles, curr.timestamp)
    if cam is None or not _trade_window_ok(curr.timestamp, time(9, 30), time(15, 30)):
        return None
    day_open = float(day_rows[0].open)
    mode = "fade" if cam['l3'] <= day_open <= cam['h3'] else "breakout"
    note = f"Source=LIVE_FUTURES|Strategy=CAMARILLA_SQUEEZE_REVERSAL|Mode={mode}"
    if mode == "fade":
        if allowed_side in {"BOTH", "BUY"} and float(curr.low) <= cam['l3'] and _bullish_rejection(curr):
            return _intent(strategy.name, strategy.rr_target, symbol, "BUY", float(curr.close), cam['l4'] - 2 * _tick(symbol), curr.timestamp, note)
        if allowed_side in {"BOTH", "SELL"} and float(curr.high) >= cam['h3'] and _bearish_rejection(curr):
            return _intent(strategy.name, strategy.rr_target, symbol, "SELL", float(curr.close), cam['h4'] + 2 * _tick(symbol), curr.timestamp, note)
    else:
        if allowed_side in {"BOTH", "BUY"} and float(curr.close) > cam['h4']:
            return _intent(strategy.name, strategy.rr_target, symbol, "BUY", float(curr.close), cam['h3'] - 2 * _tick(symbol), curr.timestamp, note)
        if allowed_side in {"BOTH", "SELL"} and float(curr.close) < cam['l4']:
            return _intent(strategy.name, strategy.rr_target, symbol, "SELL", float(curr.close), cam['l3'] + 2 * _tick(symbol), curr.timestamp, note)
    return None


def _eval_pivot_rejection(strategy, symbol, candles, allowed_side):
    ctx = _ctx(candles)
    if ctx is None:
        return None
    curr, day_rows = ctx
    if not _passes_selected_strategy_gate(strategy.name, symbol, curr.timestamp):
        return None
    piv = _daily_pivots(candles, curr.timestamp)
    if piv is None or not _trade_window_ok(curr.timestamp, time(9, 30), time(16, 0)):
        return None
    note = "Source=LIVE_FUTURES|Strategy=PIVOT_REJECTION"
    if allowed_side in {"BOTH", "BUY"} and float(curr.low) <= piv['s1'] and float(curr.close) > piv['s1']:
        return _intent(strategy.name, strategy.rr_target, symbol, "BUY", float(curr.close), piv['s1'] - 12.0, curr.timestamp, note)
    if allowed_side in {"BOTH", "SELL"} and float(curr.high) >= piv['r1'] and float(curr.close) < piv['r1']:
        return _intent(strategy.name, strategy.rr_target, symbol, "SELL", float(curr.close), piv['r1'] + 12.0, curr.timestamp, note)
    return None


SELECTED_STRATEGY_BLUEPRINTS: list[tuple[str, int, SignalFn, str]] = [
    ("camarilla_squeeze_reversal", 5, _eval_camarilla_squeeze_reversal, "ema20"),
    ("classic_pivot_bounce", 5, _eval_classic_pivot_bounce, "ema20"),
    ("fair_value_gap", 5, _eval_fair_value_gap, "ema20"),
    ("fvg_retrace", 5, _eval_fvg_retrace, "ema20"),
    ("gap_fill", 5, _eval_gap_fill, "none"),
    ("initial_balance_breakout", 15, _eval_initial_balance_breakout, "atr14_2x"),
    ("liquidity_sweep", 5, _eval_liquidity_sweep, "atr14_2x"),
    ("pdh_pdl_break_retest", 5, _eval_pdh_pdl_break_retest, "ema20"),
    ("pivot_rejection", 5, _eval_pivot_rejection, "ema20"),
    ("vwap_pullback", 5, _eval_vwap_pullback, "ema20"),
]


AVAILABLE_FUTURES_LIVE_STRATEGIES = tuple(name for name, _, _, _ in SELECTED_STRATEGY_BLUEPRINTS)


SELECTED_FUTURES_LIVE_STRATEGIES: dict[str, Callable[[float], SelectedFuturesStrategy]] = {
    name.lower(): (lambda rr_target, n=name, tf=tf, fn=fn, tsl=tsl: SelectedFuturesStrategy(name=n, data_bar_size_minutes=tf, evaluator=fn, rr_target=rr_target, preferred_trailing_stop_mode=tsl))
    for name, tf, fn, tsl in SELECTED_STRATEGY_BLUEPRINTS
}
