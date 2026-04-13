"""Tests for G-08: Realized P&L Tracking + Rejected Trade (Missed Capital) Recording.

Covers:
- trade_summary(): win/loss counts, totals, largest, avg — from BOT/SLD fill pairs
- rejected_summary(): aggregate of capital-missed trades per day
- rejected_orders_for_day(): raw row retrieval
- record_rejected_order(): persists correct potential_gain for long and short sides
- runner integration: rejected order is written to DB when buying power fails
- trade_summary with no fills → zero/None defaults
- trades closed on a different day are excluded
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from rans.config import Settings
from rans.domain.models import Position, TradeIntent
from rans.engine.runner import StrategyRunner
from rans.engine.state import JsonStateStore, PendingEntry
from rans.live_constraints import LiveTradingConstraints, StrategyTimeFilter
from rans.persistence.live_db import LiveTradeDb


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_db(tmp_path: Path) -> LiveTradeDb:
    db = LiveTradeDb(tmp_path / "live_trades.db")
    db.init()
    return db


def _fill(db: LiveTradeDb, *, exec_id: str, symbol: str, side: str,
          shares: float, price: float, exec_time: str, order_ref: str) -> None:
    db.insert_fills([{
        "exec_id": exec_id, "symbol": symbol, "side": side,
        "shares": shares, "price": price, "time": exec_time,
        "order_id": 1, "perm_id": 1, "client_id": 101,
        "exchange": "SMART", "account": "DU123", "order_ref": order_ref,
    }])


def _today(h: int = 12, m: int = 0) -> datetime:
    return datetime(2026, 4, 7, h, m)


TODAY = "2026-04-07"
YESTERDAY = "2026-04-06"


# ---------------------------------------------------------------------------
# Tests: trade_summary()
# ---------------------------------------------------------------------------


def test_trade_summary_no_fills(tmp_path):
    db = _make_db(tmp_path)
    s = db.trade_summary(_today())
    assert s.session_day == TODAY
    assert s.total_pnl == 0.0
    assert s.trades == 0
    assert s.wins == 0
    assert s.losses == 0
    assert s.largest_win is None
    assert s.largest_loss is None
    assert s.avg_win is None
    assert s.avg_loss is None


def test_trade_summary_single_win(tmp_path):
    """BOT@100, SLD@110, 10 shares → P&L=+$100."""
    db = _make_db(tmp_path)
    _fill(db, exec_id="e1", symbol="AAPL", side="BOT",
          shares=10, price=100.0, exec_time=f"{TODAY}T10:00:00", order_ref="R1")
    _fill(db, exec_id="e2", symbol="AAPL", side="SLD",
          shares=10, price=110.0, exec_time=f"{TODAY}T11:00:00", order_ref="R1")

    s = db.trade_summary(_today())
    assert s.trades == 1
    assert s.wins == 1
    assert s.losses == 0
    assert abs(s.total_pnl - 100.0) < 0.01
    assert s.largest_win == 100.0
    assert s.largest_loss is None
    assert s.avg_win == 100.0


def test_trade_summary_single_loss(tmp_path):
    """BOT@100, SLD@90, 10 shares → P&L=-$100."""
    db = _make_db(tmp_path)
    _fill(db, exec_id="e1", symbol="AAPL", side="BOT",
          shares=10, price=100.0, exec_time=f"{TODAY}T10:00:00", order_ref="R1")
    _fill(db, exec_id="e2", symbol="AAPL", side="SLD",
          shares=10, price=90.0, exec_time=f"{TODAY}T11:00:00", order_ref="R1")

    s = db.trade_summary(_today())
    assert s.trades == 1
    assert s.wins == 0
    assert s.losses == 1
    assert abs(s.total_pnl - (-100.0)) < 0.01
    assert s.largest_loss == -100.0
    assert s.largest_win is None
    assert s.avg_loss == -100.0


def test_trade_summary_multiple_trades(tmp_path):
    """Two wins (+$100, +$50) and one loss (-$30) → total=$120, 2W/1L."""
    db = _make_db(tmp_path)
    for ref, entry, exit_, shares in [("R1", 100.0, 110.0, 10),   # +100
                                       ("R2", 200.0, 210.0, 5),    # +50
                                       ("R3", 50.0,  44.0,  5)]:   # -30
        _fill(db, exec_id=f"b{ref}", symbol="X", side="BOT",
              shares=shares, price=entry, exec_time=f"{TODAY}T10:00:00", order_ref=ref)
        _fill(db, exec_id=f"s{ref}", symbol="X", side="SLD",
              shares=shares, price=exit_, exec_time=f"{TODAY}T11:00:00", order_ref=ref)

    s = db.trade_summary(_today())
    assert s.trades == 3
    assert s.wins == 2
    assert s.losses == 1
    assert abs(s.total_pnl - 120.0) < 0.01
    assert s.largest_win == 100.0
    assert s.largest_loss == -30.0
    assert abs(s.avg_win - 75.0) < 0.01   # (100+50)/2
    assert s.avg_loss == -30.0


def test_trade_summary_excludes_open_positions(tmp_path):
    """Entry fills without a matching exit are excluded."""
    db = _make_db(tmp_path)
    _fill(db, exec_id="e1", symbol="AAPL", side="BOT",
          shares=10, price=100.0, exec_time=f"{TODAY}T10:00:00", order_ref="OPEN")
    s = db.trade_summary(_today())
    assert s.trades == 0


def test_trade_summary_excludes_yesterday_exits(tmp_path):
    """Exit fills from yesterday don't count toward today's summary."""
    db = _make_db(tmp_path)
    _fill(db, exec_id="e1", symbol="AAPL", side="BOT",
          shares=10, price=100.0, exec_time=f"{YESTERDAY}T10:00:00", order_ref="OLD")
    _fill(db, exec_id="e2", symbol="AAPL", side="SLD",
          shares=10, price=120.0, exec_time=f"{YESTERDAY}T14:00:00", order_ref="OLD")

    s = db.trade_summary(_today())   # querying today — yesterday's exit not included
    assert s.trades == 0


# ---------------------------------------------------------------------------
# Tests: record_rejected_order() + rejected_summary() + rejected_orders_for_day()
# ---------------------------------------------------------------------------


def test_record_rejected_order_long_potential_gain(tmp_path):
    """Potential gain for a long = (target - entry) * qty."""
    db = _make_db(tmp_path)
    db.record_rejected_order(
        symbol="AAPL", strategy="strat", side="BUY", qty=100,
        planned_entry=100.0, stop_loss=98.0, target=106.0,
        signal_time=f"{TODAY}T09:30:00",
        rejected_time=f"{TODAY}T09:30:01",
        reject_reason="insufficient_buying_power",
    )
    rows = db.rejected_orders_for_day(_today())
    assert len(rows) == 1
    assert rows[0]["symbol"] == "AAPL"
    assert abs(rows[0]["potential_gain"] - 600.0) < 0.01   # (106-100)*100


def test_record_rejected_order_short_potential_gain(tmp_path):
    """Potential gain for a short = (entry - target) * qty."""
    db = _make_db(tmp_path)
    db.record_rejected_order(
        symbol="TSLA", strategy="strat", side="SELL", qty=50,
        planned_entry=200.0, stop_loss=204.0, target=190.0,
        signal_time=f"{TODAY}T10:00:00",
        rejected_time=f"{TODAY}T10:00:01",
        reject_reason="insufficient_buying_power",
    )
    rows = db.rejected_orders_for_day(_today())
    assert len(rows) == 1
    assert abs(rows[0]["potential_gain"] - 500.0) < 0.01   # (200-190)*50


def test_rejected_summary_empty(tmp_path):
    db = _make_db(tmp_path)
    s = db.rejected_summary(_today())
    assert s.count == 0
    assert s.total_potential_gain == 0.0
    assert s.symbols == []


def test_rejected_summary_multiple_rejections(tmp_path):
    """Aggregates across multiple rejected orders."""
    db = _make_db(tmp_path)
    cases: list[tuple[str, float, float, int]] = [
        ("AAPL", 100.0, 106.0, 100),   # +600
        ("MSFT", 300.0, 315.0, 20),    # +300
        ("AAPL", 101.0, 107.0, 50),    # +300
    ]
    for sym, entry, target, qty in cases:
        db.record_rejected_order(
            symbol=sym, strategy="strat", side="BUY", qty=qty,
            planned_entry=entry, stop_loss=entry - 2.0, target=target,
            signal_time=f"{TODAY}T10:00:00",
            rejected_time=f"{TODAY}T10:00:00",
            reject_reason="insufficient_buying_power",
        )

    s = db.rejected_summary(_today())
    assert s.count == 3
    assert abs(s.total_potential_gain - 1200.0) < 0.01
    assert set(s.symbols) == {"AAPL", "MSFT"}   # deduplicated


def test_rejected_summary_excludes_other_days(tmp_path):
    """Yesterday's rejected orders don't show in today's summary."""
    db = _make_db(tmp_path)
    db.record_rejected_order(
        symbol="AAPL", strategy="strat", side="BUY", qty=100,
        planned_entry=100.0, stop_loss=98.0, target=106.0,
        signal_time=f"{YESTERDAY}T10:00:00",
        rejected_time=f"{YESTERDAY}T10:00:01",
        reject_reason="insufficient_buying_power",
    )
    s = db.rejected_summary(_today())
    assert s.count == 0


# ---------------------------------------------------------------------------
# Runner integration: rejected order written to DB on BP failure
# ---------------------------------------------------------------------------


@dataclass
class _BrokerStub:
    _buying_power: float = 1.0   # tiny so all large orders fail

    def account_equity(self) -> float:
        return 100_000.0

    def buying_power(self) -> float:
        return self._buying_power

    def fetch_recent_candles(self, symbol, lookback_bars, bar_size_minutes=None):
        return []

    def fetch_daily_candles(self, symbol, lookback_days):
        return []

    def place_entry_with_brackets(self, intent: TradeIntent) -> tuple[str, str]:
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
        strategy_whitelists={"strat": {"AAPL"}},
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


def test_runner_records_rejected_order_in_db(tmp_path):
    """When buying power is insufficient, the runner writes to rejected_orders."""
    db = _make_db(tmp_path)
    broker = _BrokerStub(_buying_power=1.0)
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
        live_db=db,
        dry_run=False,
    )
    runner._constraints = _constraints()

    now = datetime(2026, 4, 7, 10, 0)
    key = "strat:AAPL"
    # entry=$1000, stop=$990 → large position, easily exceeds $1 BP
    runner.state.pending[key] = PendingEntry(
        key=key, symbol="AAPL", side="BUY",
        execute_at=now - timedelta(minutes=1),
        entry_price=1000.0, stop_loss=990.0, target=1020.0,
        strategy="strat", signal_time=now, signal_note="",
    )

    runner._execute_pending_entries(now)

    rows = db.rejected_orders_for_day(now)
    assert len(rows) == 1
    r = rows[0]
    assert r["symbol"] == "AAPL"
    assert r["strategy"] == "strat"
    assert r["reject_reason"] == "insufficient_buying_power"
    assert r["planned_entry"] == 1000.0
    assert r["target"] == 1020.0
    # potential_gain = (1020-1000) * qty; qty = floor(1000/10) = 100
    assert r["potential_gain"] > 0


def test_runner_does_not_record_rejection_without_live_db(tmp_path):
    """No crash when live_db=None — rejected order simply isn't persisted."""
    broker = _BrokerStub(_buying_power=1.0)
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
        dry_run=False,
    )
    runner._constraints = _constraints()

    now = datetime(2026, 4, 7, 10, 0)
    key = "strat:AAPL"
    runner.state.pending[key] = PendingEntry(
        key=key, symbol="AAPL", side="BUY",
        execute_at=now - timedelta(minutes=1),
        entry_price=1000.0, stop_loss=990.0, target=1020.0,
        strategy="strat", signal_time=now, signal_note="",
    )

    runner._execute_pending_entries(now)  # must not raise

    assert key not in runner.state.pending
    assert any("buying power" in m.lower() for m in notifier.messages)
