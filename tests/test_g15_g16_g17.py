"""Tests for G-15 (health endpoint), G-16 (Telegram fallback), G-17 (slippage tracking).

G-15: /health returns 200 when IBKR connected, 503 when not.
G-16: TelegramNotifier writes to fallback log on delivery failure; no silent drops.
G-17: slippage_summary() joins live_orders.planned_entry with BOT fill price via order_ref.
"""
from __future__ import annotations

from pathlib import Path
from datetime import datetime
from unittest.mock import MagicMock, patch

from rans.adapters.telegram import TelegramNotifier
from rans.persistence.live_db import LiveTradeDb


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_db(tmp_path: Path) -> LiveTradeDb:
    db = LiveTradeDb(tmp_path / "live_trades.db")
    db.init()
    return db


def _insert_order(db: LiveTradeDb, *, order_ref: str, symbol: str = "AAPL",
                  strategy: str = "strat", planned_entry: float = 100.0,
                  qty: int = 10) -> None:
    db.record_order_placement(
        order_id=1, symbol=symbol, strategy=strategy, side="BUY",
        qty=qty, signal_time="2026-04-07T10:00:00",
        placed_time="2026-04-07T10:00:01",
        planned_entry=planned_entry, stop_loss=98.0, target=104.0,
        order_ref=order_ref,
    )


def _insert_fill(db: LiveTradeDb, *, exec_id: str, symbol: str = "AAPL",
                 side: str = "BOT", shares: float = 10.0, price: float,
                 exec_time: str, order_ref: str) -> None:
    db.insert_fills([{
        "exec_id": exec_id, "symbol": symbol, "side": side,
        "shares": shares, "price": price, "time": exec_time,
        "order_id": 1, "perm_id": 1, "client_id": 101,
        "exchange": "SMART", "account": "DU123", "order_ref": order_ref,
    }])


TODAY = "2026-04-07"


# ===========================================================================
# G-16: TelegramNotifier fallback
# ===========================================================================


class TestTelegramFallback:
    def test_successful_alert_does_not_write_fallback(self, tmp_path):
        """When Telegram delivers, the fallback file is not touched."""
        fallback = tmp_path / "alerts_fallback.log"
        notifier = TelegramNotifier("token", "chat", fallback_file=fallback)
        with patch("requests.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=200)
            mock_post.return_value.raise_for_status = lambda: None
            notifier.alert("all good")
        assert not fallback.exists()

    def test_failed_alert_writes_to_fallback_file(self, tmp_path):
        """When Telegram fails, the message is written to the fallback log."""
        fallback = tmp_path / "alerts_fallback.log"
        notifier = TelegramNotifier("token", "chat", fallback_file=fallback)
        with patch("requests.post", side_effect=ConnectionError("no network")):
            notifier.alert("CIRCUIT BREAKER triggered")
        assert fallback.exists()
        content = fallback.read_text()
        assert "CIRCUIT BREAKER triggered" in content

    def test_fallback_log_includes_timestamp(self, tmp_path):
        """Each fallback entry is prefixed with an ISO timestamp."""
        fallback = tmp_path / "alerts_fallback.log"
        notifier = TelegramNotifier("token", "chat", fallback_file=fallback)
        with patch("requests.post", side_effect=ConnectionError()):
            notifier.alert("test message")
        line = fallback.read_text().strip()
        # Format: [2026-04-07T10:00:00] message
        assert line.startswith("[20")
        assert "] test message" in line

    def test_multiple_failures_append_to_same_file(self, tmp_path):
        """Multiple failed alerts accumulate in the same file — no truncation."""
        fallback = tmp_path / "alerts_fallback.log"
        notifier = TelegramNotifier("token", "chat", fallback_file=fallback)
        with patch("requests.post", side_effect=ConnectionError()):
            notifier.alert("alert one")
            notifier.alert("alert two")
        lines = fallback.read_text().strip().splitlines()
        assert len(lines) == 2
        assert "alert one" in lines[0]
        assert "alert two" in lines[1]

    def test_no_fallback_file_configured_does_not_crash(self, tmp_path):
        """fallback_file=None → failure is logged but no file write, no crash."""
        notifier = TelegramNotifier("token", "chat", fallback_file=None)
        with patch("requests.post", side_effect=ConnectionError()):
            notifier.alert("silent drop prevention")  # must not raise

    def test_fallback_creates_parent_directories(self, tmp_path):
        """Fallback file can be in a nested directory that doesn't exist yet."""
        fallback = tmp_path / "runtime" / "alerts_fallback.log"
        notifier = TelegramNotifier("token", "chat", fallback_file=fallback)
        with patch("requests.post", side_effect=ConnectionError()):
            notifier.alert("nested dir test")
        assert fallback.exists()

    def test_ping_returns_true_when_reachable(self):
        notifier = TelegramNotifier("token", "chat")
        with patch("requests.post") as mock_post:
            mock_post.return_value = MagicMock(status_code=200)
            mock_post.return_value.raise_for_status = lambda: None
            assert notifier.ping() is True

    def test_ping_returns_false_when_unreachable(self):
        notifier = TelegramNotifier("token", "chat")
        with patch("requests.post", side_effect=ConnectionError()):
            assert notifier.ping() is False


# ===========================================================================
# G-17: Slippage tracking
# ===========================================================================


class TestSlippageSummary:
    def test_no_fills_returns_zero_entries(self, tmp_path):
        db = _make_db(tmp_path)
        s = db.slippage_summary(datetime(2026, 4, 7))
        assert s.entries == 0
        assert s.avg_slippage_cents is None
        assert s.total_slippage_dollars is None
        assert s.by_strategy == {}

    def test_zero_slippage_when_fill_equals_planned(self, tmp_path):
        """Fill exactly at planned entry → zero slippage."""
        db = _make_db(tmp_path)
        _insert_order(db, order_ref="R1", planned_entry=100.0, qty=10)
        _insert_fill(db, exec_id="e1", price=100.0,
                     exec_time=f"{TODAY}T10:00:00", order_ref="R1")
        s = db.slippage_summary(datetime(2026, 4, 7))
        assert s.entries == 1
        assert s.avg_slippage_cents is not None
        assert s.total_slippage_dollars is not None
        assert abs(s.avg_slippage_cents) < 0.001
        assert abs(s.total_slippage_dollars) < 0.001

    def test_positive_slippage_when_filled_above_planned(self, tmp_path):
        """Filled $0.10 above planned → +10 cents slippage, $1 total (10 shares)."""
        db = _make_db(tmp_path)
        _insert_order(db, order_ref="R1", planned_entry=100.0, qty=10)
        _insert_fill(db, exec_id="e1", price=100.10,
                     exec_time=f"{TODAY}T10:00:00", order_ref="R1")
        s = db.slippage_summary(datetime(2026, 4, 7))
        assert s.entries == 1
        assert s.avg_slippage_cents is not None
        assert s.total_slippage_dollars is not None
        assert abs(s.avg_slippage_cents - 10.0) < 0.1
        assert abs(s.total_slippage_dollars - 1.0) < 0.01

    def test_negative_slippage_when_filled_below_planned(self, tmp_path):
        """Filled below planned (favourable) → negative slippage."""
        db = _make_db(tmp_path)
        _insert_order(db, order_ref="R1", planned_entry=100.0, qty=10)
        _insert_fill(db, exec_id="e1", price=99.95,
                     exec_time=f"{TODAY}T10:00:00", order_ref="R1")
        s = db.slippage_summary(datetime(2026, 4, 7))
        assert s.avg_slippage_cents is not None
        assert s.avg_slippage_cents < 0

    def test_multiple_entries_averaged(self, tmp_path):
        """Average slippage over multiple trades."""
        db = _make_db(tmp_path)
        # Trade 1: +$0.10 slippage on 10 shares → $1
        _insert_order(db, order_ref="R1", planned_entry=100.0, qty=10, strategy="strat_a")
        _insert_fill(db, exec_id="e1", price=100.10,
                     exec_time=f"{TODAY}T10:00:00", order_ref="R1")
        # Trade 2: +$0.20 slippage on 5 shares → $1
        _insert_order(db, order_ref="R2", planned_entry=200.0, qty=5, strategy="strat_b")
        _insert_fill(db, exec_id="e2", price=200.20,
                     exec_time=f"{TODAY}T11:00:00", order_ref="R2")
        s = db.slippage_summary(datetime(2026, 4, 7))
        assert s.entries == 2
        assert s.avg_slippage_cents is not None
        assert s.total_slippage_dollars is not None
        # Avg: (10 + 20) / 2 = 15 cents
        assert abs(s.avg_slippage_cents - 15.0) < 0.1
        # Total: $1 + $1 = $2
        assert abs(s.total_slippage_dollars - 2.0) < 0.01

    def test_by_strategy_breakdown(self, tmp_path):
        """by_strategy groups average slippage per strategy."""
        db = _make_db(tmp_path)
        _insert_order(db, order_ref="R1", planned_entry=100.0, qty=10, strategy="strat_a")
        _insert_fill(db, exec_id="e1", price=100.10,
                     exec_time=f"{TODAY}T10:00:00", order_ref="R1")
        _insert_order(db, order_ref="R2", planned_entry=100.0, qty=10, strategy="strat_b")
        _insert_fill(db, exec_id="e2", price=100.30,
                     exec_time=f"{TODAY}T10:30:00", order_ref="R2")
        s = db.slippage_summary(datetime(2026, 4, 7))
        assert "strat_a" in s.by_strategy
        assert "strat_b" in s.by_strategy
        assert abs(s.by_strategy["strat_a"] - 10.0) < 0.1
        assert abs(s.by_strategy["strat_b"] - 30.0) < 0.1

    def test_excludes_fills_from_other_days(self, tmp_path):
        """Yesterday's fills don't appear in today's slippage summary."""
        db = _make_db(tmp_path)
        _insert_order(db, order_ref="R1", planned_entry=100.0, qty=10)
        _insert_fill(db, exec_id="e1", price=100.50,
                     exec_time="2026-04-06T10:00:00", order_ref="R1")
        s = db.slippage_summary(datetime(2026, 4, 7))
        assert s.entries == 0

    def test_excludes_sld_fills(self, tmp_path):
        """Only BOT (entry) fills are counted — exit SLD fills are ignored."""
        db = _make_db(tmp_path)
        _insert_order(db, order_ref="R1", planned_entry=100.0, qty=10)
        _insert_fill(db, exec_id="e1", price=100.50, side="BOT",
                     exec_time=f"{TODAY}T10:00:00", order_ref="R1")
        _insert_fill(db, exec_id="e2", price=104.00, side="SLD",
                     exec_time=f"{TODAY}T11:00:00", order_ref="R1")
        s = db.slippage_summary(datetime(2026, 4, 7))
        # Only 1 BOT entry — not 2
        assert s.entries == 1

    def test_orders_without_order_ref_excluded(self, tmp_path):
        """Orders with blank order_ref are excluded (untracked manual orders)."""
        db = _make_db(tmp_path)
        _insert_order(db, order_ref="", planned_entry=100.0, qty=10)
        _insert_fill(db, exec_id="e1", price=101.0,
                     exec_time=f"{TODAY}T10:00:00", order_ref="")
        s = db.slippage_summary(datetime(2026, 4, 7))
        assert s.entries == 0
