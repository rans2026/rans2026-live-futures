"""Tests for G-07: Buying Power Pre-Check Before Order Placement.

Covers:
- Order skipped with alert when buying power < required * 1.05
- Order placed when buying power >= required * 1.05
- Skipped entry is removed from pending AND never added to managed_keys
- Buying power exception → warning logged, order still placed (fail-open)
- Dry-run path bypasses buying power check entirely
- Multiple pending entries: insufficient-BP entry skipped, others proceed
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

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
    _buying_power: float = 100_000.0
    _buying_power_raises: bool = False
    placed: list[TradeIntent] = field(default_factory=list)

    def account_equity(self) -> float:
        return 100_000.0

    def buying_power(self) -> float:
        if self._buying_power_raises:
            raise RuntimeError("IBKR connection lost")
        return self._buying_power

    def fetch_recent_candles(self, symbol, lookback_bars, bar_size_minutes=None):
        return []

    def fetch_daily_candles(self, symbol, lookback_days):
        return []

    def place_entry_with_brackets(self, intent: TradeIntent) -> tuple[str, str]:
        self.placed.append(intent)
        return "OID-1", "RANS_REF"

    def cancel_all_orders_for_symbol(self, symbol: str) -> int:
        return 0

    def close_position_market(self, symbol: str) -> None:
        pass

    def open_positions(self) -> list[Position]:
        return []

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
        strategy_whitelists={"strat": {"AAPL", "MSFT"}},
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


def _make_runner(tmp_path, buying_power: float = 100_000.0,
                 buying_power_raises: bool = False,
                 dry_run: bool = False) -> tuple[StrategyRunner, _BrokerStub, _NotifierStub]:
    broker = _BrokerStub(_buying_power=buying_power, _buying_power_raises=buying_power_raises)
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
        dry_run=dry_run,
    )
    runner._constraints = _constraints()
    return runner, broker, notifier


def _pending_entry(symbol: str = "AAPL", entry: float = 100.0,
                   stop: float = 99.0) -> PendingEntry:
    now = datetime(2026, 4, 7, 10, 0)
    key = f"strat:{symbol}"
    return PendingEntry(
        key=key, symbol=symbol, side="BUY",
        execute_at=now - timedelta(minutes=1),
        entry_price=entry, stop_loss=stop, target=102.0,
        strategy="strat", signal_time=now, signal_note="",
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_order_placed_when_buying_power_sufficient(tmp_path):
    """BP well above required cost → order is placed.

    Math: risk=$1,000, entry=$100, stop=$50 → qty=20, required=20*$100=$2,000.
    BP=$10,000 >> $2,000*1.05=$2,100 → passes.
    """
    runner, broker, notifier = _make_runner(tmp_path, buying_power=10_000.0)
    now = datetime(2026, 4, 7, 10, 0)
    key = "strat:AAPL"
    runner.state.pending[key] = _pending_entry("AAPL", entry=100.0, stop=50.0)

    runner._execute_pending_entries(now)

    assert len(broker.placed) == 1
    assert key not in runner.state.pending
    assert key in runner.state.managed_keys


def test_order_skipped_when_buying_power_insufficient(tmp_path):
    """Buying power below 1.05x required cost → skip with alert."""
    # entry=$1000, stop=$990, risk=$10/share, 1% of $100k = $1000 → qty=100
    # required = 100 * 1000 = $100,000; required*1.05 = $105,000
    # buying_power = $50,000 → insufficient
    runner, broker, notifier = _make_runner(tmp_path, buying_power=50_000.0)
    now = datetime(2026, 4, 7, 10, 0)
    key = "strat:AAPL"
    runner.state.pending[key] = _pending_entry("AAPL", entry=1000.0, stop=990.0)

    runner._execute_pending_entries(now)

    assert broker.placed == []
    assert key not in runner.state.pending
    assert key not in runner.state.managed_keys
    assert any("insufficient buying power" in m.lower() for m in notifier.messages)


def test_skipped_entry_not_added_to_managed_keys(tmp_path):
    """managed_keys must never contain a symbol whose order was not placed."""
    runner, broker, notifier = _make_runner(tmp_path, buying_power=1.0)
    now = datetime(2026, 4, 7, 10, 0)
    key = "strat:AAPL"
    runner.state.pending[key] = _pending_entry("AAPL", entry=100.0, stop=99.0)

    runner._execute_pending_entries(now)

    assert broker.placed == []
    assert key not in runner.state.managed_keys


def test_alert_message_includes_symbol_and_amounts(tmp_path):
    """Alert message contains the symbol and buying-power figures."""
    runner, broker, notifier = _make_runner(tmp_path, buying_power=500.0)
    now = datetime(2026, 4, 7, 10, 0)
    key = "strat:AAPL"
    runner.state.pending[key] = _pending_entry("AAPL", entry=1000.0, stop=990.0)

    runner._execute_pending_entries(now)

    bp_alerts = [m for m in notifier.messages if "buying power" in m.lower()]
    assert len(bp_alerts) == 1
    assert "AAPL" in bp_alerts[0]


def test_buying_power_exception_is_fail_open(tmp_path):
    """If buying_power() raises, log warning and place the order anyway."""
    runner, broker, notifier = _make_runner(tmp_path, buying_power_raises=True)
    now = datetime(2026, 4, 7, 10, 0)
    key = "strat:AAPL"
    runner.state.pending[key] = _pending_entry("AAPL", entry=100.0, stop=99.0)

    runner._execute_pending_entries(now)

    # Order must still go through — fail-open is safer than halting all trading.
    assert len(broker.placed) == 1
    assert key in runner.state.managed_keys


def test_dry_run_bypasses_buying_power_check(tmp_path):
    """Dry-run mode exits before the buying power check — no rejection even at $0."""
    runner, broker, notifier = _make_runner(tmp_path, buying_power=0.0, dry_run=True)
    now = datetime(2026, 4, 7, 10, 0)
    key = "strat:AAPL"
    runner.state.pending[key] = _pending_entry("AAPL", entry=100.0, stop=99.0)

    runner._execute_pending_entries(now)

    assert broker.placed == []  # dry_run never calls place_entry_with_brackets
    assert key not in runner.state.pending
    assert any("Dry Run" in m for m in notifier.messages)
    # And no "insufficient buying power" alert
    assert not any("buying power" in m.lower() for m in notifier.messages)


def test_order_passes_when_buying_power_exactly_at_threshold(tmp_path):
    """BP exactly equal to required*1.05 is NOT rejected (boundary is inclusive).

    Math: entry=$100, stop=$50 → qty=20, required=$2,000, threshold=$2,100.
    BP=$2,100 → condition is `bp < 2100` which is False → order placed.
    """
    runner, broker, notifier = _make_runner(tmp_path, buying_power=2_100.0)
    now = datetime(2026, 4, 7, 10, 0)
    key = "strat:AAPL"
    runner.state.pending[key] = _pending_entry("AAPL", entry=100.0, stop=50.0)

    runner._execute_pending_entries(now)

    assert len(broker.placed) == 1
    assert not any("buying power" in m.lower() for m in notifier.messages)


def test_order_rejected_when_buying_power_just_below_threshold(tmp_path):
    """BP just below required*1.05 is rejected.

    Math: entry=$100, stop=$50 → qty=20, required=$2,000, threshold=$2,100.
    BP=$2,099 → `2099 < 2100` → rejected.
    """
    runner, broker, notifier = _make_runner(tmp_path, buying_power=2_099.0)
    now = datetime(2026, 4, 7, 10, 0)
    key = "strat:AAPL"
    runner.state.pending[key] = _pending_entry("AAPL", entry=100.0, stop=50.0)

    runner._execute_pending_entries(now)

    assert broker.placed == []
    assert any("buying power" in m.lower() for m in notifier.messages)


def test_multiple_pending_entries_independent_checks(tmp_path):
    """Each entry is checked independently: AAPL (ok) passes, MSFT (too large) skips.

    AAPL: entry=$20, stop=$10 → qty=100, required=100*$20=$2,000, threshold=$2,100. BP=$5k → ok.
    MSFT: entry=$1,000, stop=$990 → qty=100, required=100*$1,000=$100,000, threshold=$105,000. BP=$5k → fail.
    """
    runner, broker, notifier = _make_runner(tmp_path, buying_power=5_000.0)
    now = datetime(2026, 4, 7, 10, 0)

    runner.state.pending["strat:AAPL"] = _pending_entry("AAPL", entry=20.0, stop=10.0)
    runner.state.pending["strat:MSFT"] = _pending_entry("MSFT", entry=1000.0, stop=990.0)

    runner._execute_pending_entries(now)

    placed_symbols = {i.symbol for i in broker.placed}
    assert "AAPL" in placed_symbols
    assert "MSFT" not in placed_symbols
    assert "strat:AAPL" not in runner.state.pending
    assert "strat:MSFT" not in runner.state.pending
    assert "strat:AAPL" in runner.state.managed_keys
    assert "strat:MSFT" not in runner.state.managed_keys
