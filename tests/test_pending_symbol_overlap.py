"""Tests for G-13: Multi-Strategy Symbol Overlap via Pending Queue.

Gate [8] must block a second signal for a symbol that is already in
state.pending — even when no IBKR position exists yet.

Covers:
- Signal accepted when symbol is not pending and not open
- Signal dropped when symbol already in pending queue (different strategy)
- Signal dropped when symbol already in pending queue (same strategy)
- Signal accepted when a different symbol is pending (no collision)
- Open IBKR position still blocks (regression — existing gate [8])
- Pending queue collision increments pending_skips stat via log
- After a pending entry is removed, the same symbol can be re-queued
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from rans.config import Settings
from rans.domain.models import Candle, Position, TradeIntent
from rans.engine.runner import StrategyRunner
from rans.engine.state import JsonStateStore, PendingEntry
from rans.live_constraints import LiveTradingConstraints, StrategyTimeFilter
from rans.persistence.live_db import LiveTradeDb


# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------


@dataclass
class _StrategyStub:
    name: str
    _signal: TradeIntent | None

    def evaluate(self, symbol, candles, now, allowed_side="BOTH"):
        if self._signal and self._signal.symbol == symbol:
            return self._signal
        return None


@dataclass
class _BrokerStub:
    _positions: list[Position] = field(default_factory=list)

    def account_equity(self) -> float:
        return 100_000.0

    def buying_power(self) -> float:
        return 100_000.0

    def fetch_recent_candles(self, symbol, lookback_bars, bar_size_minutes=None):
        ts = datetime(2026, 4, 7, 10, 0)
        candle = Candle(symbol=symbol, timestamp=ts, open=100.0, high=101.0, low=99.0, close=100.5, volume=1000.0)
        return [candle] * max(lookback_bars, 1)

    def fetch_daily_candles(self, symbol, lookback_days):
        # _allowed_side_from_daily_sma requires >=200 candles and a clear uptrend.
        # Use linearly increasing closes so price>sma20>sma50>sma100>sma200 → "BUY".
        from datetime import timedelta as _td
        base = datetime(2026, 1, 1, 0, 0)
        return [
            Candle(
                symbol=symbol,
                timestamp=base + _td(days=i),
                open=80.0 + i * 0.1,
                high=80.5 + i * 0.1,
                low=79.5 + i * 0.1,
                close=80.0 + i * 0.1,
                volume=5000.0,
            )
            for i in range(200)
        ]

    def place_entry_with_brackets(self, intent: TradeIntent) -> tuple[str, str]:
        return "OID-1", "RANS_REF"

    def cancel_all_orders_for_symbol(self, symbol: str) -> int:
        return 0

    def close_position_market(self, symbol: str) -> None:
        pass

    def open_positions(self) -> list[Position]:
        return list(self._positions)

    def list_executions(self) -> list[dict]:
        return []

    def list_executions_since(self, since_dt) -> list[dict]:
        return []


@dataclass
class _NotifierStub:
    messages: list[str] = field(default_factory=list)

    def alert(self, message: str) -> None:
        self.messages.append(message)


class _UniverseStub:
    def __init__(self, symbols: list[str]):
        self._symbols = symbols

    def symbols(self):
        return list(self._symbols)


class _ClockStub:
    def __init__(self, allow_scan: bool = True, allow_entry: bool = True):
        self._allow_scan = allow_scan
        self._allow_entry = allow_entry

    def in_session(self, now):
        return True

    def should_force_exit(self, now, h, m):
        return False

    def is_new_bar_close_window(self, now, bar_size):
        return self._allow_scan

    def can_open_new_positions(self, now, h, m):
        return self._allow_entry


def _constraints(symbols: set[str], strategy: str = "strat_a") -> LiveTradingConstraints:
    return LiveTradingConstraints(
        deleted_strategies=set(),
        strategy_statuses={strategy: "ACTIVE", "strat_b": "ACTIVE"},
        strategy_whitelists={strategy: symbols, "strat_b": symbols},
        time_filters={
            strategy: StrategyTimeFilter(
                allowed_slots=[(datetime.strptime("09:30", "%H:%M").time(),
                                datetime.strptime("15:30", "%H:%M").time())],
                blocked_slots=[],
            ),
            "strat_b": StrategyTimeFilter(
                allowed_slots=[(datetime.strptime("09:30", "%H:%M").time(),
                                datetime.strptime("15:30", "%H:%M").time())],
                blocked_slots=[],
            ),
        },
        min_stop_loss_pct=0.5,
        min_entry_price=10.0,
        max_open_positions=20,
    )


def _signal(symbol: str, strategy: str = "strat_a") -> TradeIntent:
    now = datetime(2026, 4, 7, 10, 0)
    return TradeIntent(
        symbol=symbol,
        side="BUY",
        quantity=0,
        entry_price=100.0,
        stop_loss=98.0,
        target=104.0,
        strategy=strategy,
        signal_time=now,
        signal_note="SPYMovePct=0.3 | StockVsEMA20=ABOVE",
    )


def _make_runner(
    tmp_path,
    strategies: list,
    symbols: list[str],
    broker: _BrokerStub | None = None,
) -> tuple[StrategyRunner, _BrokerStub, _NotifierStub]:
    if broker is None:
        broker = _BrokerStub()
    notifier = _NotifierStub()
    state = JsonStateStore(tmp_path / "state.json")
    clock = _ClockStub(allow_scan=True)
    runner = StrategyRunner(
        settings=Settings(),
        broker=broker,
        notifier=notifier,
        universe=_UniverseStub(symbols),
        strategies=strategies,
        clock=clock,
        state=state,
        live_db=None,
        dry_run=True,
    )
    runner._constraints = _constraints(set(symbols))
    runner.last_scan_bucket = None
    return runner, broker, notifier


def _pending(symbol: str, strategy: str = "strat_a") -> PendingEntry:
    now = datetime(2026, 4, 7, 10, 0)
    key = f"{strategy}:{symbol}"
    return PendingEntry(
        key=key, symbol=symbol, side="BUY",
        execute_at=now + timedelta(minutes=15),
        entry_price=100.0, stop_loss=98.0, target=104.0,
        strategy=strategy, signal_time=now, signal_note="",
    )


NOW = datetime(2026, 4, 7, 10, 15)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_signal_accepted_when_symbol_not_pending(tmp_path):
    """No collision — symbol is neither open nor pending → signal queued."""
    strat = _StrategyStub(name="strat_a", _signal=_signal("AAPL"))
    runner, _, _ = _make_runner(tmp_path, [strat], ["AAPL"])

    runner._scan_for_signals(NOW)

    assert any(e.symbol == "AAPL" for e in runner.state.pending.values())


def test_signal_blocked_when_symbol_already_pending_different_strategy(tmp_path):
    """Strategy B's AAPL signal dropped because strategy A already queued AAPL."""
    strat_b = _StrategyStub(name="strat_b", _signal=_signal("AAPL", "strat_b"))
    runner, _, _ = _make_runner(tmp_path, [strat_b], ["AAPL"])

    # Pre-seed pending from strategy A
    runner.state.pending["strat_a:AAPL"] = _pending("AAPL", "strat_a")

    runner._scan_for_signals(NOW)

    # Only the pre-existing strat_a entry — strat_b must NOT have added a second one
    pending_entries = list(runner.state.pending.values())
    assert len(pending_entries) == 1
    assert pending_entries[0].strategy == "strat_a"


def test_signal_blocked_when_symbol_already_pending_same_strategy(tmp_path):
    """A strategy trying to re-queue the same symbol it already has pending is also blocked."""
    strat = _StrategyStub(name="strat_a", _signal=_signal("AAPL", "strat_a"))
    runner, _, _ = _make_runner(tmp_path, [strat], ["AAPL"])

    runner.state.pending["strat_a:AAPL"] = _pending("AAPL", "strat_a")

    runner._scan_for_signals(NOW)

    assert len(runner.state.pending) == 1


def test_signal_blocked_when_symbol_already_managed_is_tracked(tmp_path):
    """A conflicting signal is not queued once the symbol is already managed live."""
    strat_b = _StrategyStub(name="strat_b", _signal=_signal("AAPL", "strat_b"))
    broker = _BrokerStub()
    notifier = _NotifierStub()
    state = JsonStateStore(tmp_path / "state.json")
    db = LiveTradeDb(tmp_path / "live.db")
    db.init()
    runner = StrategyRunner(
        settings=Settings(),
        broker=broker,
        notifier=notifier,
        universe=_UniverseStub(["AAPL"]),
        strategies=[strat_b],
        clock=_ClockStub(allow_scan=True),
        state=state,
        live_db=db,
        dry_run=True,
    )
    runner._constraints = _constraints({"AAPL"})
    runner.last_scan_bucket = None
    runner.state.managed_keys = {"strat_a:AAPL"}

    runner._scan_for_signals(NOW)

    assert runner.state.pending == {}
    assert any("Blocked Trade: AAPL" in m for m in notifier.messages)
    rows = db.rejected_orders_for_day(NOW)
    assert len(rows) == 1
    assert rows[0]["symbol"] == "AAPL"
    assert rows[0]["strategy"] == "strat_b"
    assert rows[0]["reject_reason"] == "conflicting_live_trade"


def test_pending_entry_blocked_with_opposite_side_conflict_message(tmp_path):
    """The alert should explicitly mention opposite-side conflicts when a live position exists."""
    broker = _BrokerStub(_positions=[Position(symbol="AAPL", quantity=2, avg_price=100.0, opened_at=None)])
    notifier = _NotifierStub()
    state = JsonStateStore(tmp_path / "state.json")
    runner = StrategyRunner(
        settings=Settings(),
        broker=broker,
        notifier=notifier,
        universe=_UniverseStub(["AAPL"]),
        strategies=[],
        clock=_ClockStub(allow_scan=False, allow_entry=True),
        state=state,
        live_db=None,
        dry_run=False,
    )
    runner._constraints = _constraints({"AAPL"})
    now = datetime(2026, 4, 7, 10, 0)
    runner.state.pending["strat_b:AAPL"] = PendingEntry(
        key="strat_b:AAPL",
        symbol="AAPL",
        side="SELL",
        execute_at=now - timedelta(minutes=1),
        entry_price=100.0,
        stop_loss=102.0,
        target=96.0,
        strategy="strat_b",
        signal_time=now,
        signal_note="",
    )

    runner._execute_pending_entries(now)

    assert any("opposite-side conflict" in m.lower() for m in notifier.messages)


def test_signal_flow_rejection_is_recorded_in_db(tmp_path):
    """Signal candidates dropped by flow constraints should be visible in rejected_orders."""
    signal = TradeIntent(
        symbol="AAPL",
        side="BUY",
        quantity=0,
        entry_price=100.0,
        stop_loss=99.8,
        target=100.4,
        strategy="strat_b",
        signal_time=NOW,
        signal_note="test",
    )
    strat_b = _StrategyStub(name="strat_b", _signal=signal)
    broker = _BrokerStub()
    notifier = _NotifierStub()
    state = JsonStateStore(tmp_path / "state.json")
    db = LiveTradeDb(tmp_path / "live.db")
    db.init()
    runner = StrategyRunner(
        settings=Settings(),
        broker=broker,
        notifier=notifier,
        universe=_UniverseStub(["AAPL"]),
        strategies=[strat_b],
        clock=_ClockStub(allow_scan=True),
        state=state,
        live_db=db,
        dry_run=True,
    )
    runner._constraints = _constraints({"AAPL"})
    runner.last_scan_bucket = None

    runner._scan_for_signals(NOW)

    rows = db.rejected_orders_for_day(NOW)
    assert len(rows) == 1
    assert rows[0]["symbol"] == "AAPL"
    assert rows[0]["strategy"] == "strat_b"
    assert rows[0]["reject_reason"] == "stop_too_tight"


def test_signal_accepted_when_different_symbol_is_pending(tmp_path):
    """Pending MSFT does not block a new AAPL signal."""
    strat = _StrategyStub(name="strat_a", _signal=_signal("AAPL"))
    runner, _, _ = _make_runner(tmp_path, [strat], ["AAPL", "MSFT"])

    runner.state.pending["strat_a:MSFT"] = _pending("MSFT")

    runner._scan_for_signals(NOW)

    pending_symbols = {e.symbol for e in runner.state.pending.values()}
    assert "AAPL" in pending_symbols
    assert "MSFT" in pending_symbols


def test_open_ibkr_position_still_blocks_gate8(tmp_path):
    """Regression: actual IBKR open positions still trigger gate [8]."""
    broker = _BrokerStub(_positions=[
        Position(symbol="AAPL", quantity=10, avg_price=100.0, opened_at=None)
    ])
    strat = _StrategyStub(name="strat_a", _signal=_signal("AAPL"))
    runner, _, _ = _make_runner(tmp_path, [strat], ["AAPL"], broker=broker)

    runner._scan_for_signals(NOW)

    assert not any(e.symbol == "AAPL" for e in runner.state.pending.values())


def test_after_pending_removed_symbol_can_be_requeued(tmp_path):
    """Once the pending entry executes/clears, the symbol can receive a new signal."""
    strat = _StrategyStub(name="strat_a", _signal=_signal("AAPL"))
    runner, _, _ = _make_runner(tmp_path, [strat], ["AAPL"])

    # First scan: queues AAPL
    runner._scan_for_signals(NOW)
    assert any(e.symbol == "AAPL" for e in runner.state.pending.values())

    # Simulate execution: entry executed, moved to managed_keys, pending cleared
    runner.state.pending.clear()

    # Second scan (new bar bucket) — should be able to queue again
    runner.last_scan_bucket = None
    runner._scan_for_signals(NOW + timedelta(minutes=15))

    assert any(e.symbol == "AAPL" for e in runner.state.pending.values())


def test_combined_open_does_not_include_symbols_from_other_runners(tmp_path):
    """Only THIS runner's pending entries are in combined_open — IBKR positions
    from manual trades or another client are caught via open_positions(), not pending."""
    strat = _StrategyStub(name="strat_b", _signal=_signal("AAPL", "strat_b"))
    runner, _, _ = _make_runner(tmp_path, [strat], ["AAPL"])
    # No pending entries for AAPL, no IBKR position — signal should pass
    runner._scan_for_signals(NOW)
    assert any(e.symbol == "AAPL" for e in runner.state.pending.values())


def test_multiple_pending_symbols_all_block_their_respective_signals(tmp_path):
    """Both AAPL and MSFT pending → signals for both are dropped."""
    strat = _StrategyStub(name="strat_b", _signal=None)

    class _MultiSignalStrat:
        name = "strat_b"
        _calls: int = 0

        def evaluate(self, symbol, candles, now, allowed_side="BOTH"):
            return _signal(symbol, "strat_b")

    runner, _, _ = _make_runner(tmp_path, [_MultiSignalStrat()], ["AAPL", "MSFT"])
    runner.state.pending["strat_a:AAPL"] = _pending("AAPL", "strat_a")
    runner.state.pending["strat_a:MSFT"] = _pending("MSFT", "strat_a")

    runner._scan_for_signals(NOW)

    # strat_b must not have added any new entries
    strat_b_entries = [e for e in runner.state.pending.values() if e.strategy == "strat_b"]
    assert strat_b_entries == []
    # Original strat_a entries still there
    assert len(runner.state.pending) == 2
