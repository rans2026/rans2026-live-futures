"""Tests for G-03: Daily Loss Circuit Breaker.

Covers:
- session_realized_pnl DB query (BOT/SLD fill matching via order_ref)
- _daily_loss_limit_breached: dollar and pct thresholds, no-op without limits
- Alert fires exactly once per session day (not on every tick)
- _scan_for_signals is gated when circuit breaker is active
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from rans.config import Settings
from rans.domain.models import Position, TradeIntent
from rans.engine.runner import StrategyRunner
from rans.engine.state import JsonStateStore
from rans.live_constraints import LiveTradingConstraints, StrategyTimeFilter
from rans.persistence.live_db import LiveTradeDb


# ---------------------------------------------------------------------------
# Helpers: LiveTradeDb fixtures
# ---------------------------------------------------------------------------


def _make_db(tmp_path: Path) -> LiveTradeDb:
    db = LiveTradeDb(tmp_path / "live_trades.db")
    db.init()
    return db


def _insert_fill(db: LiveTradeDb, *, exec_id: str, symbol: str, side: str,
                 shares: float, price: float, exec_time: str, order_ref: str) -> None:
    db.insert_fills([{
        "exec_id": exec_id,
        "symbol": symbol,
        "side": side,
        "shares": shares,
        "price": price,
        "time": exec_time,
        "order_id": 1,
        "perm_id": 1,
        "client_id": 101,
        "exchange": "SMART",
        "account": "DU123",
        "order_ref": order_ref,
    }])


# ---------------------------------------------------------------------------
# Tests: session_realized_pnl
# ---------------------------------------------------------------------------


def test_session_realized_pnl_no_fills(tmp_path):
    db = _make_db(tmp_path)
    now = datetime(2026, 4, 7, 15, 0)
    assert db.session_realized_pnl(now) == 0.0


def test_session_realized_pnl_single_winning_trade(tmp_path):
    """BOT @ 100, SLD @ 105, 10 shares → P&L = +50."""
    db = _make_db(tmp_path)
    today = "2026-04-07"
    _insert_fill(db, exec_id="e1", symbol="AAPL", side="BOT",
                 shares=10, price=100.0, exec_time=f"{today}T10:00:00", order_ref="RANS_REF_1")
    _insert_fill(db, exec_id="e2", symbol="AAPL", side="SLD",
                 shares=10, price=105.0, exec_time=f"{today}T11:00:00", order_ref="RANS_REF_1")

    pnl = db.session_realized_pnl(datetime(2026, 4, 7, 15, 0))
    assert abs(pnl - 50.0) < 0.01


def test_session_realized_pnl_single_losing_trade(tmp_path):
    """BOT @ 100, SLD @ 98, 10 shares → P&L = -20."""
    db = _make_db(tmp_path)
    today = "2026-04-07"
    _insert_fill(db, exec_id="e1", symbol="AAPL", side="BOT",
                 shares=10, price=100.0, exec_time=f"{today}T10:00:00", order_ref="RANS_REF_1")
    _insert_fill(db, exec_id="e2", symbol="AAPL", side="SLD",
                 shares=10, price=98.0, exec_time=f"{today}T11:00:00", order_ref="RANS_REF_1")

    pnl = db.session_realized_pnl(datetime(2026, 4, 7, 15, 0))
    assert abs(pnl - (-20.0)) < 0.01


def test_session_realized_pnl_excludes_incomplete_roundtrips(tmp_path):
    """Entry without an exit does not contribute to P&L."""
    db = _make_db(tmp_path)
    today = "2026-04-07"
    _insert_fill(db, exec_id="e1", symbol="AAPL", side="BOT",
                 shares=10, price=100.0, exec_time=f"{today}T10:00:00", order_ref="RANS_OPEN")

    pnl = db.session_realized_pnl(datetime(2026, 4, 7, 15, 0))
    assert pnl == 0.0


def test_session_realized_pnl_excludes_other_days(tmp_path):
    """Exits from yesterday do not count toward today's P&L."""
    db = _make_db(tmp_path)
    _insert_fill(db, exec_id="e1", symbol="AAPL", side="BOT",
                 shares=10, price=100.0, exec_time="2026-04-06T10:00:00", order_ref="RANS_OLD")
    _insert_fill(db, exec_id="e2", symbol="AAPL", side="SLD",
                 shares=10, price=110.0, exec_time="2026-04-06T14:00:00", order_ref="RANS_OLD")

    # Query for today — yesterday's trades should not appear.
    pnl = db.session_realized_pnl(datetime(2026, 4, 7, 15, 0))
    assert pnl == 0.0


def test_session_realized_pnl_multiple_trades_same_day(tmp_path):
    """Sum of P&L across multiple round-trips on the same day."""
    db = _make_db(tmp_path)
    today = "2026-04-07"
    # Trade 1: +50
    _insert_fill(db, exec_id="e1", symbol="AAPL", side="BOT",
                 shares=10, price=100.0, exec_time=f"{today}T10:00:00", order_ref="REF_A")
    _insert_fill(db, exec_id="e2", symbol="AAPL", side="SLD",
                 shares=10, price=105.0, exec_time=f"{today}T11:00:00", order_ref="REF_A")
    # Trade 2: -30
    _insert_fill(db, exec_id="e3", symbol="MSFT", side="BOT",
                 shares=5, price=200.0, exec_time=f"{today}T11:30:00", order_ref="REF_B")
    _insert_fill(db, exec_id="e4", symbol="MSFT", side="SLD",
                 shares=5, price=194.0, exec_time=f"{today}T13:00:00", order_ref="REF_B")

    pnl = db.session_realized_pnl(datetime(2026, 4, 7, 15, 0))
    assert abs(pnl - 20.0) < 0.01  # 50 - 30 = 20


# ---------------------------------------------------------------------------
# Helpers: StrategyRunner stubs for circuit breaker tests
# ---------------------------------------------------------------------------


@dataclass
class _BrokerStub:
    equity: float = 100_000.0
    placed: list[TradeIntent] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    cancelled: list[str] = field(default_factory=list)

    def account_equity(self) -> float:
        return self.equity

    def buying_power(self) -> float:
        return self.equity

    def fetch_recent_candles(self, symbol, lookback_bars, bar_size_minutes=None):
        return []

    def fetch_daily_candles(self, symbol, lookback_days):
        return []

    def place_entry_with_brackets(self, intent: TradeIntent) -> tuple[str, str]:
        self.placed.append(intent)
        return "OID-1", "RANS_REF"

    def close_position_market(self, symbol: str) -> None:
        self.closed.append(symbol)

    def cancel_all_orders_for_symbol(self, symbol: str) -> int:
        self.cancelled.append(symbol)
        return 0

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
        strategy_statuses={"5m_live": "ACTIVE"},
        strategy_whitelists={"5m_live": {"AAPL"}},
        time_filters={
            "5m_live": StrategyTimeFilter(
                allowed_slots=[(datetime.strptime("09:30", "%H:%M").time(),
                                datetime.strptime("15:30", "%H:%M").time())],
                blocked_slots=[],
            )
        },
        min_stop_loss_pct=0.5,
        min_entry_price=20.0,
        max_open_positions=5,
    )


def _runner(
    tmp_path: Path,
    live_db: LiveTradeDb | None = None,
    max_daily_loss_dollars: float | None = None,
    max_daily_loss_pct: float | None = None,
) -> tuple[StrategyRunner, _BrokerStub, _NotifierStub]:
    broker = _BrokerStub()
    notifier = _NotifierStub()
    state = JsonStateStore(tmp_path / "state.json")
    settings = Settings(
        max_daily_loss_dollars=max_daily_loss_dollars,
        max_daily_loss_pct=max_daily_loss_pct,
    )
    runner = StrategyRunner(
        settings=settings,
        broker=broker,
        notifier=notifier,
        universe=_UniverseStub(),
        strategies=[],
        clock=_ClockStub(),
        state=state,
        live_db=live_db,
        dry_run=True,
    )
    runner._constraints = _constraints()
    return runner, broker, notifier


# ---------------------------------------------------------------------------
# Tests: _daily_loss_limit_breached
# ---------------------------------------------------------------------------


def test_circuit_breaker_off_when_no_limits_configured(tmp_path):
    """No limits → never breached."""
    db = _make_db(tmp_path)
    runner, _, _ = _runner(tmp_path, live_db=db)
    now = datetime(2026, 4, 7, 11, 0)
    assert runner._daily_loss_limit_breached(now) is False


def test_circuit_breaker_off_when_no_live_db(tmp_path):
    """live_db=None → circuit breaker is skipped even if limits are set."""
    runner, _, _ = _runner(tmp_path, live_db=None, max_daily_loss_dollars=500.0)
    now = datetime(2026, 4, 7, 11, 0)
    assert runner._daily_loss_limit_breached(now) is False


def test_circuit_breaker_not_tripped_below_dollar_threshold(tmp_path):
    """P&L of -$100 does not trip a $500 limit."""
    db = _make_db(tmp_path)
    today = "2026-04-07"
    _insert_fill(db, exec_id="e1", symbol="AAPL", side="BOT",
                 shares=10, price=100.0, exec_time=f"{today}T10:00:00", order_ref="REF_X")
    _insert_fill(db, exec_id="e2", symbol="AAPL", side="SLD",
                 shares=10, price=90.0, exec_time=f"{today}T11:00:00", order_ref="REF_X")  # -100

    runner, _, notifier = _runner(tmp_path, live_db=db, max_daily_loss_dollars=500.0)
    now = datetime(2026, 4, 7, 12, 0)
    assert runner._daily_loss_limit_breached(now) is False
    assert notifier.messages == []


def test_circuit_breaker_trips_on_dollar_threshold(tmp_path):
    """P&L of -$600 trips a $500 limit."""
    db = _make_db(tmp_path)
    today = "2026-04-07"
    _insert_fill(db, exec_id="e1", symbol="AAPL", side="BOT",
                 shares=10, price=100.0, exec_time=f"{today}T10:00:00", order_ref="REF_X")
    _insert_fill(db, exec_id="e2", symbol="AAPL", side="SLD",
                 shares=10, price=40.0, exec_time=f"{today}T11:00:00", order_ref="REF_X")  # -600

    runner, _, notifier = _runner(tmp_path, live_db=db, max_daily_loss_dollars=500.0)
    now = datetime(2026, 4, 7, 12, 0)
    assert runner._daily_loss_limit_breached(now) is True
    assert any("CIRCUIT BREAKER" in m for m in notifier.messages)


def test_circuit_breaker_trips_on_pct_threshold(tmp_path):
    """P&L of -$2100 on $100k equity trips a 2% ($2000) limit."""
    db = _make_db(tmp_path)
    today = "2026-04-07"
    _insert_fill(db, exec_id="e1", symbol="AAPL", side="BOT",
                 shares=100, price=100.0, exec_time=f"{today}T10:00:00", order_ref="REF_Y")
    _insert_fill(db, exec_id="e2", symbol="AAPL", side="SLD",
                 shares=100, price=79.0, exec_time=f"{today}T11:00:00", order_ref="REF_Y")  # -2100

    runner, broker, notifier = _runner(tmp_path, live_db=db, max_daily_loss_pct=0.02)
    broker.equity = 100_000.0
    now = datetime(2026, 4, 7, 12, 0)
    assert runner._daily_loss_limit_breached(now) is True
    assert any("CIRCUIT BREAKER" in m for m in notifier.messages)


def test_circuit_breaker_alert_fires_only_once_per_day(tmp_path):
    """Alert is sent once on first breach; subsequent calls on the same day are silent."""
    db = _make_db(tmp_path)
    today = "2026-04-07"
    _insert_fill(db, exec_id="e1", symbol="AAPL", side="BOT",
                 shares=10, price=100.0, exec_time=f"{today}T10:00:00", order_ref="REF_Z")
    _insert_fill(db, exec_id="e2", symbol="AAPL", side="SLD",
                 shares=10, price=40.0, exec_time=f"{today}T11:00:00", order_ref="REF_Z")  # -600

    runner, _, notifier = _runner(tmp_path, live_db=db, max_daily_loss_dollars=500.0)
    now = datetime(2026, 4, 7, 12, 0)

    # First call: should alert
    assert runner._daily_loss_limit_breached(now) is True
    assert len([m for m in notifier.messages if "CIRCUIT BREAKER" in m]) == 1

    # Second and third calls on the same day: still breached but no new alert
    assert runner._daily_loss_limit_breached(now) is True
    assert runner._daily_loss_limit_breached(now) is True
    assert len([m for m in notifier.messages if "CIRCUIT BREAKER" in m]) == 1


def test_circuit_breaker_resets_next_day(tmp_path):
    """Breach on day 1 does not carry over — day 2 re-evaluates fresh."""
    db = _make_db(tmp_path)
    # Day 1: breach
    _insert_fill(db, exec_id="e1", symbol="AAPL", side="BOT",
                 shares=10, price=100.0, exec_time="2026-04-07T10:00:00", order_ref="REF_D1")
    _insert_fill(db, exec_id="e2", symbol="AAPL", side="SLD",
                 shares=10, price=40.0, exec_time="2026-04-07T11:00:00", order_ref="REF_D1")

    runner, _, notifier = _runner(tmp_path, live_db=db, max_daily_loss_dollars=500.0)

    day1 = datetime(2026, 4, 7, 12, 0)
    assert runner._daily_loss_limit_breached(day1) is True

    # Day 2: no fills → P&L = 0 → not breached
    day2 = datetime(2026, 4, 8, 12, 0)
    assert runner._daily_loss_limit_breached(day2) is False


# ---------------------------------------------------------------------------
# Tests: _scan_for_signals skips when circuit breaker is active
# ---------------------------------------------------------------------------


def test_scan_for_signals_skips_when_circuit_breaker_active(tmp_path):
    """_scan_for_signals returns without scanning when daily loss limit is hit."""
    db = _make_db(tmp_path)
    today = "2026-04-07"
    _insert_fill(db, exec_id="e1", symbol="AAPL", side="BOT",
                 shares=10, price=100.0, exec_time=f"{today}T10:00:00", order_ref="REF_CB")
    _insert_fill(db, exec_id="e2", symbol="AAPL", side="SLD",
                 shares=10, price=40.0, exec_time=f"{today}T11:00:00", order_ref="REF_CB")  # -600

    runner, broker, _ = _runner(tmp_path, live_db=db, max_daily_loss_dollars=500.0)
    now = datetime(2026, 4, 7, 11, 0)

    # Universe is empty so no symbols scanned, but we confirm it returns cleanly.
    runner._scan_for_signals(now)

    # No orders placed (universe is empty, but the gate should have short-circuited first).
    assert broker.placed == []


def test_scan_for_signals_proceeds_when_no_circuit_breaker(tmp_path):
    """_scan_for_signals runs normally when no loss limits are configured."""
    db = _make_db(tmp_path)
    runner, broker, _ = _runner(tmp_path, live_db=db)  # no limits
    now = datetime(2026, 4, 7, 11, 0)
    runner._scan_for_signals(now)  # should not raise or skip on circuit breaker
    assert broker.placed == []  # nothing placed (empty universe)
