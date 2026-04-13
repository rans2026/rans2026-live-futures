"""Tests for G-05: order_ref is captured from broker and saved in live_db."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from rans.config import Settings
from rans.domain.models import Candle, Position, TradeIntent
from rans.engine.runner import StrategyRunner
from rans.engine.state import JsonStateStore, PendingEntry
from rans.live_constraints import LiveTradingConstraints, StrategyTimeFilter
from rans.persistence.live_db import LiveTradeDb

_EXPECTED_ORDER_REF = "RANS_5M_LIVE_AAPL_BUY_abc123"


@dataclass
class _BrokerStub:
    placed: list[TradeIntent]

    def account_equity(self) -> float:
        return 100_000.0

    def fetch_recent_candles(self, symbol: str, lookback_bars: int, bar_size_minutes: int | None = None) -> list[Candle]:
        _ = (symbol, lookback_bars, bar_size_minutes)
        return []

    def fetch_daily_candles(self, symbol: str, lookback_days: int) -> list[Candle]:
        _ = (symbol, lookback_days)
        return []

    def place_entry_with_brackets(self, intent: TradeIntent) -> tuple[str, str]:
        self.placed.append(intent)
        return "42", _EXPECTED_ORDER_REF

    def close_position_market(self, symbol: str) -> None:
        _ = symbol

    def open_positions(self) -> list[Position]:
        return []

    def list_open_orders(self) -> list[dict]:
        return []

    def list_executions(self) -> list[dict]:
        return []

    def list_executions_since(self, since_dt) -> list[dict]:
        return []


@dataclass
class _NotifierStub:
    messages: list[str]

    def alert(self, message: str) -> None:
        self.messages.append(message)


class _UniverseStub:
    def symbols(self) -> list[str]:
        return []


class _ClockStub:
    def in_session(self, now) -> bool:
        return True

    def should_force_exit(self, now, h, m) -> bool:
        return False

    def is_new_bar_close_window(self, now, bar_size) -> bool:
        return False

    def can_open_new_positions(self, now, h, m) -> bool:
        return True


def _constraints() -> LiveTradingConstraints:
    return LiveTradingConstraints(
        deleted_strategies=set(),
        strategy_statuses={"5m_live": "ACTIVE"},
        strategy_whitelists={"5m_live": {"AAPL"}},
        time_filters={
            "5m_live": StrategyTimeFilter(
                allowed_slots=[(datetime.strptime("09:30", "%H:%M").time(), datetime.strptime("15:30", "%H:%M").time())],
                blocked_slots=[],
            )
        },
        min_stop_loss_pct=0.5,
        min_entry_price=20.0,
        max_open_positions=5,
    )


def _make_runner(tmp_path: Path, live_db: LiveTradeDb) -> tuple[StrategyRunner, _BrokerStub]:
    broker = _BrokerStub(placed=[])
    state = JsonStateStore(tmp_path / "state.json")
    runner = StrategyRunner(
        settings=Settings(),
        broker=broker,  # type: ignore[arg-type]
        notifier=_NotifierStub(messages=[]),  # type: ignore[arg-type]
        universe=_UniverseStub(),  # type: ignore[arg-type]
        strategies=[],
        clock=_ClockStub(),  # type: ignore[arg-type]
        state=state,
        live_db=live_db,
        dry_run=False,
    )
    runner._constraints = _constraints()
    return runner, broker


def _seed_pending(runner: StrategyRunner, now: datetime) -> str:
    key = "Strat:AAPL"
    runner.state.pending[key] = PendingEntry(
        key=key,
        symbol="AAPL",
        side="BUY",
        execute_at=now - timedelta(minutes=1),
        entry_price=180.0,
        stop_loss=177.0,
        target=186.0,
        strategy="5m_live",
        signal_time=now - timedelta(minutes=2),
        signal_note="SPYMovePct=0.3|StockVsEMA20=ABOVE",
    )
    return key


# ---------------------------------------------------------------------------
# G-05: order_ref captured from broker and persisted in live_orders
# ---------------------------------------------------------------------------

def test_order_ref_saved_to_live_db(tmp_path: Path) -> None:
    db_path = tmp_path / "live.db"
    live_db = LiveTradeDb(db_path)
    live_db.init()

    runner, broker = _make_runner(tmp_path, live_db)
    now = datetime(2026, 4, 7, 10, 30)
    _seed_pending(runner, now)

    runner._execute_pending_entries(now)

    assert len(broker.placed) == 1, "broker should have received one order"

    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT order_ref, order_id FROM live_orders").fetchone()

    assert row is not None, "live_orders should have one record"
    saved_order_ref, saved_order_id = row
    assert saved_order_ref == _EXPECTED_ORDER_REF, f"expected {_EXPECTED_ORDER_REF!r}, got {saved_order_ref!r}"
    assert saved_order_id == 42


def test_order_ref_not_empty_string(tmp_path: Path) -> None:
    """Regression: before G-05 the row always had order_ref=''."""
    db_path = tmp_path / "live.db"
    live_db = LiveTradeDb(db_path)
    live_db.init()

    runner, _ = _make_runner(tmp_path, live_db)
    now = datetime(2026, 4, 7, 10, 30)
    _seed_pending(runner, now)
    runner._execute_pending_entries(now)

    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT order_ref FROM live_orders").fetchone()

    assert row is not None
    assert row[0] != "", "order_ref must not be empty string after G-05 fix"


def test_pending_entry_removed_after_placement(tmp_path: Path) -> None:
    db_path = tmp_path / "live.db"
    live_db = LiveTradeDb(db_path)
    live_db.init()

    runner, _ = _make_runner(tmp_path, live_db)
    now = datetime(2026, 4, 7, 10, 30)
    key = _seed_pending(runner, now)
    runner._execute_pending_entries(now)

    assert key not in runner.state.pending
    assert key in runner.state.managed_keys


def test_orphaned_managed_order_is_recorded_as_rejected(tmp_path: Path) -> None:
    db_path = tmp_path / "live.db"
    live_db = LiveTradeDb(db_path)
    live_db.init()

    runner, _ = _make_runner(tmp_path, live_db)
    now = datetime(2026, 4, 7, 10, 30)
    key = _seed_pending(runner, now)
    runner._execute_pending_entries(now)

    assert key in runner.state.managed_keys

    runner._close_orphaned_managed_positions()

    assert key not in runner.state.managed_keys
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT symbol, strategy, reject_reason FROM rejected_orders ORDER BY id DESC LIMIT 1"
        ).fetchone()

    assert row is not None
    assert row[0] == "AAPL"
    assert row[1] == "5m_live"
    assert row[2] == "ib_order_cancelled"
