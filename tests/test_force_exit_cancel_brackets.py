"""Tests for G-02: Bracket Orders Cancelled Before Force Exit.

Covers:
- cancel_all_orders_for_symbol called before close_position_market for every managed symbol
- Symbols managed but not in open positions are skipped (no cancel, no close)
- pending entries are cleared after force exit
- Notifier alert fires for each force-exited symbol
- cancel → close ordering is preserved (bracket legs can't re-trigger)
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from rans.config import Settings
from rans.domain.models import Position, TradeIntent
from rans.engine.runner import StrategyRunner
from rans.engine.state import JsonStateStore, PendingEntry
from rans.live_constraints import LiveTradingConstraints, StrategyTimeFilter


# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------


@dataclass
class _BrokerStub:
    """Records every broker call in `call_log` for ordering assertions."""
    positions: list[Position] = field(default_factory=list)
    call_log: list[str] = field(default_factory=list)

    def account_equity(self) -> float:
        return 100_000.0

    def buying_power(self) -> float:
        return 100_000.0

    def fetch_recent_candles(self, symbol, lookback_bars, bar_size_minutes=None):
        return []

    def fetch_daily_candles(self, symbol, lookback_days):
        return []

    def place_entry_with_brackets(self, intent: TradeIntent) -> tuple[str, str]:
        return "OID-1", "RANS_REF"

    def cancel_all_orders_for_symbol(self, symbol: str) -> int:
        self.call_log.append(f"cancel:{symbol}")
        return 1

    def close_position_market(self, symbol: str) -> None:
        self.call_log.append(f"close:{symbol}")

    def open_positions(self) -> list[Position]:
        return list(self.positions)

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
    def symbols(self):
        return []


class _ClockStub:
    def in_session(self, now):
        return True

    def should_force_exit(self, now, h, m):
        return False

    def is_new_bar_close_window(self, now, bar_size):
        return False

    def can_open_new_positions(self, now, h, m):
        return True


def _constraints() -> LiveTradingConstraints:
    return LiveTradingConstraints(
        deleted_strategies=set(),
        strategy_statuses={"strat": "ACTIVE"},
        strategy_whitelists={"strat": {"AAPL", "MSFT", "TSLA"}},
        time_filters={
            "strat": StrategyTimeFilter(
                allowed_slots=[(datetime.strptime("09:30", "%H:%M").time(),
                                datetime.strptime("15:30", "%H:%M").time())],
                blocked_slots=[],
            )
        },
        min_stop_loss_pct=0.5,
        min_entry_price=10.0,
        max_open_positions=10,
    )


def _make_runner(tmp_path, positions: list[Position]) -> tuple[StrategyRunner, _BrokerStub, _NotifierStub]:
    broker = _BrokerStub(positions=positions)
    notifier = _NotifierStub()
    state = JsonStateStore(tmp_path / "state.json")
    runner = StrategyRunner(
        settings=Settings(),
        broker=broker,
        notifier=notifier,
        universe=_UniverseStub(),
        strategies=[],
        clock=_ClockStub(),
        state=state,
        live_db=None,
        dry_run=True,
    )
    runner._constraints = _constraints()
    return runner, broker, notifier


def _pos(symbol: str, qty: int = 10) -> Position:
    return Position(symbol=symbol, quantity=qty, avg_price=100.0, opened_at=None)


def _pending(symbol: str, strategy: str = "strat") -> PendingEntry:
    t = datetime(2026, 4, 7, 10, 0)
    key = f"{strategy}:{symbol}"
    return PendingEntry(
        key=key, symbol=symbol, side="BUY",
        execute_at=t, entry_price=100.0,
        stop_loss=99.0, target=102.0,
        strategy=strategy, signal_time=t, signal_note="",
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_cancel_called_before_close_for_each_symbol(tmp_path):
    """cancel_all_orders_for_symbol must precede close_position_market per symbol."""
    runner, broker, _ = _make_runner(tmp_path, [_pos("AAPL"), _pos("MSFT")])
    runner.state.managed_keys = {"strat:AAPL", "strat:MSFT"}

    runner._force_exit_all()

    # Build per-symbol sub-logs and verify order within each
    for symbol in ("AAPL", "MSFT"):
        symbol_ops = [op for op in broker.call_log if op.endswith(f":{symbol}")]
        assert symbol_ops == [f"cancel:{symbol}", f"close:{symbol}"], (
            f"Expected cancel before close for {symbol}, got {symbol_ops}"
        )


def test_cancel_and_close_called_for_every_managed_open_symbol(tmp_path):
    """Every symbol that is both managed and open gets cancelled and closed."""
    runner, broker, _ = _make_runner(tmp_path, [_pos("AAPL"), _pos("MSFT"), _pos("TSLA")])
    runner.state.managed_keys = {"strat:AAPL", "strat:MSFT", "strat:TSLA"}

    runner._force_exit_all()

    cancelled = {op.split(":")[1] for op in broker.call_log if op.startswith("cancel:")}
    closed = {op.split(":")[1] for op in broker.call_log if op.startswith("close:")}
    assert cancelled == {"AAPL", "MSFT", "TSLA"}
    assert closed == {"AAPL", "MSFT", "TSLA"}


def test_no_cancel_or_close_when_managed_symbol_not_in_open_positions(tmp_path):
    """A managed key whose position has already closed must not be touched."""
    runner, broker, _ = _make_runner(tmp_path, [])  # no open positions
    runner.state.managed_keys = {"strat:AAPL"}

    runner._force_exit_all()

    assert broker.call_log == []


def test_only_open_managed_symbols_are_exited(tmp_path):
    """Only the intersection of managed_keys and open_positions gets force-exited."""
    # AAPL is managed and open; MSFT is managed but already flat
    runner, broker, _ = _make_runner(tmp_path, [_pos("AAPL")])
    runner.state.managed_keys = {"strat:AAPL", "strat:MSFT"}

    runner._force_exit_all()

    cancelled = {op.split(":")[1] for op in broker.call_log if op.startswith("cancel:")}
    closed = {op.split(":")[1] for op in broker.call_log if op.startswith("close:")}
    assert cancelled == {"AAPL"}
    assert closed == {"AAPL"}
    assert "MSFT" not in cancelled
    assert "MSFT" not in closed


def test_pending_entries_cleared_after_force_exit(tmp_path):
    """All pending entries are wiped regardless of whether positions exist."""
    runner, _, _ = _make_runner(tmp_path, [_pos("AAPL")])
    runner.state.managed_keys = {"strat:AAPL"}
    runner.state.pending["strat:TSLA"] = _pending("TSLA")
    runner.state.pending["strat:MSFT"] = _pending("MSFT")

    runner._force_exit_all()

    assert runner.state.pending == {}


def test_notifier_alert_sent_for_each_force_exited_symbol(tmp_path):
    """A Telegram alert is sent for every symbol that gets force-closed."""
    runner, _, notifier = _make_runner(tmp_path, [_pos("AAPL"), _pos("MSFT")])
    runner.state.managed_keys = {"strat:AAPL", "strat:MSFT"}

    runner._force_exit_all()

    # Filter to the initial "Force-exit at HH:MM ET: SYMBOL" alerts, not the
    # unconfirmed-closure alerts added by G-09 which also contain "Force-exit".
    alerted_symbols = {m.split(": ")[-1] for m in notifier.messages if "Force-exit at" in m}
    assert alerted_symbols == {"AAPL", "MSFT"}


def test_no_alert_when_no_positions_to_exit(tmp_path):
    """No Telegram alert when all managed symbols are already flat."""
    runner, _, notifier = _make_runner(tmp_path, [])
    runner.state.managed_keys = {"strat:AAPL"}

    runner._force_exit_all()

    assert notifier.messages == []


def test_zero_quantity_positions_not_exited(tmp_path):
    """Positions with quantity=0 (already closed) are treated as not open."""
    runner, broker, _ = _make_runner(tmp_path, [_pos("AAPL", qty=0)])
    runner.state.managed_keys = {"strat:AAPL"}

    runner._force_exit_all()

    assert broker.call_log == []


def test_force_exit_with_no_managed_keys_is_a_noop(tmp_path):
    """If nothing is managed, _force_exit_all should do nothing at all."""
    runner, broker, notifier = _make_runner(tmp_path, [_pos("AAPL")])
    runner.state.managed_keys = set()

    runner._force_exit_all()

    assert broker.call_log == []
    assert notifier.messages == []
