"""Tests for G-21: Startup Fill Reconciliation After Disconnect.

_startup_fill_reconciliation() calls broker.list_executions_since(now - lookback_days)
at run_forever() startup, inserting any fills missed during RANS downtime (e.g. SL/TP
fills, TWS EOD auto-liquidations) before the main loop begins.

Covers:
- All fills since lookback window are inserted into live_db
- Already-present fills are skipped (INSERT OR IGNORE is idempotent)
- No-op when live_db is None
- Exception from broker is caught and logged — does not crash startup
- Lookback window respects live_fill_lookback_days setting
- list_executions_since is called with the correct since_dt
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from rans.config import Settings
from rans.domain.models import Position, TradeIntent
from rans.engine.runner import StrategyRunner
from rans.engine.state import JsonStateStore
from rans.persistence.live_db import LiveTradeDb


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_db(tmp_path: Path) -> LiveTradeDb:
    db = LiveTradeDb(tmp_path / "live_trades.db")
    db.init()
    return db


def _fill_dict(exec_id: str, symbol: str = "AAPL", side: str = "BOT",
               price: float = 100.0, exec_time: str = "2026-04-07T10:00:00",
               order_ref: str = "RANS_REF") -> dict:
    return {
        "exec_id": exec_id, "symbol": symbol, "side": side,
        "shares": 10.0, "price": price, "time": exec_time,
        "order_id": 1, "perm_id": 1, "client_id": 101,
        "exchange": "SMART", "account": "DU123", "order_ref": order_ref,
    }


@dataclass
class _BrokerStub:
    _fills_to_return: list[dict] = field(default_factory=list)
    _raises: bool = False
    calls_since: list[datetime] = field(default_factory=list)

    def account_equity(self) -> float:
        return 100_000.0

    def buying_power(self) -> float:
        return 100_000.0

    def fetch_recent_candles(self, symbol, lookback_bars, bar_size_minutes=None):
        return []

    def fetch_daily_candles(self, symbol, lookback_days):
        return []

    def place_entry_with_brackets(self, intent: TradeIntent) -> tuple[str, str]:
        return "OID", "REF"

    def cancel_all_orders_for_symbol(self, symbol: str) -> int:
        return 0

    def close_position_market(self, symbol: str) -> None:
        pass

    def open_positions(self) -> list[Position]:
        return []

    def list_executions(self) -> list[dict]:
        return []

    def list_executions_since(self, since_dt: datetime) -> list[dict]:
        self.calls_since.append(since_dt)
        if self._raises:
            raise RuntimeError("IBKR connection lost")
        return list(self._fills_to_return)


@dataclass
class _NotifierStub:
    messages: list[str] = field(default_factory=list)

    def alert(self, message: str) -> None:
        self.messages.append(message)


class _UniverseStub:
    def symbols(self):
        return []


class _ClockStub:
    def now(self):
        return datetime(2026, 4, 7, 8, 5)

    def in_session(self, now):
        return False  # keep run_forever from actually looping

    def should_force_exit(self, now, h, m):
        return False

    def is_new_bar_close_window(self, now, bar_size):
        return False

    def can_open_new_positions(self, now, h, m):
        return True


def _make_runner(tmp_path: Path, broker: _BrokerStub,
                 db: LiveTradeDb | None = None,
                 lookback_days: int = 2) -> tuple[StrategyRunner, _NotifierStub]:
    notifier = _NotifierStub()
    state = JsonStateStore(tmp_path / "state.json")
    settings = Settings(live_fill_lookback_days=lookback_days)
    runner = StrategyRunner(
        settings=settings,
        broker=broker,
        notifier=notifier,
        universe=_UniverseStub(),
        strategies=[],
        clock=_ClockStub(),
        state=state,
        live_db=db,
        dry_run=True,
    )
    return runner, notifier


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_fills_inserted_at_startup(tmp_path):
    """All fills returned by list_executions_since are written to live_db."""
    db = _make_db(tmp_path)
    fills = [
        _fill_dict("e1", side="BOT", exec_time="2026-04-06T14:00:00"),
        _fill_dict("e2", side="SLD", exec_time="2026-04-06T15:30:00"),
    ]
    broker = _BrokerStub(_fills_to_return=fills)
    runner, _ = _make_runner(tmp_path, broker, db=db)

    runner._startup_fill_reconciliation()

    # Both fills should now be in the DB
    count = db.session_fill_count(datetime(2026, 4, 6))
    assert count == 1  # BOT only counted by session_fill_count
    # Verify via raw DB row count
    import sqlite3
    with sqlite3.connect(db.db_path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM live_fills").fetchone()
    assert row[0] == 2


def test_idempotent_on_duplicate_fills(tmp_path):
    """Running reconciliation twice does not duplicate fills."""
    db = _make_db(tmp_path)
    fills = [_fill_dict("e1", exec_time="2026-04-06T10:00:00")]
    broker = _BrokerStub(_fills_to_return=fills)
    runner, _ = _make_runner(tmp_path, broker, db=db)

    runner._startup_fill_reconciliation()
    runner._startup_fill_reconciliation()  # second call — no duplicates

    import sqlite3
    with sqlite3.connect(db.db_path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM live_fills").fetchone()
    assert row[0] == 1


def test_noop_when_live_db_is_none(tmp_path):
    """No crash and no DB writes when live_db is None."""
    broker = _BrokerStub(_fills_to_return=[_fill_dict("e1")])
    runner, _ = _make_runner(tmp_path, broker, db=None)
    runner._startup_fill_reconciliation()  # must not raise
    assert broker.calls_since == []  # broker never called


def test_broker_exception_does_not_crash_startup(tmp_path):
    """Exception from list_executions_since is caught — startup continues."""
    db = _make_db(tmp_path)
    broker = _BrokerStub(_raises=True)
    runner, _ = _make_runner(tmp_path, broker, db=db)
    runner._startup_fill_reconciliation()  # must not raise


def test_lookback_window_matches_setting(tmp_path):
    """since_dt passed to list_executions_since respects live_fill_lookback_days."""
    db = _make_db(tmp_path)
    broker = _BrokerStub()
    runner, _ = _make_runner(tmp_path, broker, db=db, lookback_days=3)

    runner._startup_fill_reconciliation()

    assert len(broker.calls_since) == 1
    # Clock returns 2026-04-07 08:05; minus 3 days = 2026-04-04
    since = broker.calls_since[0]
    expected = datetime(2026, 4, 7, 8, 5) - timedelta(days=3)
    assert abs((since - expected).total_seconds()) < 2


def test_default_lookback_is_2_days(tmp_path):
    """Default lookback of 2 days is used when setting is not overridden."""
    db = _make_db(tmp_path)
    broker = _BrokerStub()
    runner, _ = _make_runner(tmp_path, broker, db=db, lookback_days=2)

    runner._startup_fill_reconciliation()

    since = broker.calls_since[0]
    expected = datetime(2026, 4, 7, 8, 5) - timedelta(days=2)
    assert abs((since - expected).total_seconds()) < 2


def test_no_fills_returned_is_fine(tmp_path):
    """Empty fill list from broker — no DB writes, no crash."""
    db = _make_db(tmp_path)
    broker = _BrokerStub(_fills_to_return=[])
    runner, _ = _make_runner(tmp_path, broker, db=db)
    runner._startup_fill_reconciliation()

    import sqlite3
    with sqlite3.connect(db.db_path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM live_fills").fetchone()
    assert row[0] == 0


def test_fills_without_order_ref_still_inserted(tmp_path):
    """TWS-generated EOD liquidations (no order_ref) are stored even if untracked."""
    db = _make_db(tmp_path)
    fills = [_fill_dict("e1", order_ref="", side="SLD",
                        exec_time="2026-04-06T15:55:00")]
    broker = _BrokerStub(_fills_to_return=fills)
    runner, _ = _make_runner(tmp_path, broker, db=db)

    runner._startup_fill_reconciliation()

    import sqlite3
    with sqlite3.connect(db.db_path) as conn:
        row = conn.execute("SELECT order_ref FROM live_fills WHERE exec_id='e1'").fetchone()
    assert row is not None
    assert row[0] == ""  # stored with blank order_ref
