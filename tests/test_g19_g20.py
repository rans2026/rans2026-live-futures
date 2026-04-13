"""Tests for G-19 (readiness check) and G-20 (post-session reconciliation report).

G-19: run_readiness_checks() validates IBKR, constraints, state file, and Telegram.
      Critical (P0) failures flip report.ok to False; advisory failures only warn.

G-20: _post_session_report() sends a Telegram summary after force exit.
      Includes order count, fill count, P&L, slippage, and alerts for residuals.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from rans.engine.readiness import FAIL, PASS, WARN, run_readiness_checks
from rans.persistence.live_db import LiveTradeDb


# ===========================================================================
# G-19: Readiness check
# ===========================================================================


def _base_args(tmp_path: Path) -> dict:
    """Common kwargs for run_readiness_checks that use no real external deps."""
    return dict(
        ib_host="127.0.0.1",
        ib_port=7497,
        ib_client_id=101,
        ib_reconnect_max_wait_seconds=5,
        constraints_file=tmp_path / "TRADING_CONSTRAINTS.md",
        state_file=tmp_path / "state.json",
        telegram_bot_token="",
        telegram_chat_id="",
    )


def _write_minimal_constraints(path: Path, active: bool = True) -> None:
    """Write a minimal TRADING_CONSTRAINTS.md that the parser can load.

    Must include the exact section anchors the parser looks for, plus
    proper triple-backtick yaml fences.
    """
    status = "ACTIVE" if active else "SUSPENDED"
    fence = "```"
    path.write_text(
        f"""# RANS2025 Live Trading Constraints

## 2. STRATEGY WHITELIST

{fence}yaml
strategy_whitelists:
  strat_a:
    status: {status}
    whitelist:
      - AAPL
{fence}

## 3. TIME-OF-DAY FILTERS

{fence}yaml
time_filters:
  strat_a:
    allowed_slots:
      - "09:30-15:30"
{fence}

## 3b. DELETED STRATEGIES

{fence}yaml
deleted_strategies: []
{fence}
""",
        encoding="utf-8",
    )


class TestReadinessChecks:
    def test_ibkr_fail_makes_report_not_ok(self, tmp_path):
        """When IBKR is unreachable, report.ok is False (P0 failure)."""
        _write_minimal_constraints(tmp_path / "TRADING_CONSTRAINTS.md")
        args = _base_args(tmp_path)

        with patch("rans.engine.readiness.IbkrBroker") as mock_cls:
            mock_cls.return_value._ensure_connected = MagicMock(
                side_effect=ConnectionRefusedError("TWS not running")
            )
            report = run_readiness_checks(**args)

        ibkr_check = next(c for c in report.checks if c.name == "IBKR connection")
        assert ibkr_check.status == FAIL
        assert not report.ok

    def test_ibkr_pass_registers_correctly(self, tmp_path):
        """When IBKR connects, the check is PASS."""
        _write_minimal_constraints(tmp_path / "TRADING_CONSTRAINTS.md")
        args = _base_args(tmp_path)

        with patch("rans.engine.readiness.IbkrBroker") as mock_cls:
            instance = MagicMock()
            instance.account_equity.return_value = 100_000.0
            mock_cls.return_value = instance
            report = run_readiness_checks(**args)

        ibkr_check = next(c for c in report.checks if c.name == "IBKR connection")
        assert ibkr_check.status == PASS

    def test_missing_constraints_file_fails(self, tmp_path):
        """Missing constraints file is a P0 failure."""
        args = _base_args(tmp_path)
        # Don't write the constraints file

        with patch("rans.engine.readiness.IbkrBroker") as mock_cls:
            instance = MagicMock()
            instance.account_equity.return_value = 100_000.0
            mock_cls.return_value = instance
            report = run_readiness_checks(**args)

        constraints_check = next(c for c in report.checks if c.name == "Constraints file")
        assert constraints_check.status == FAIL
        assert not report.ok

    def test_no_active_strategies_fails(self, tmp_path):
        """Constraints file with no ACTIVE strategies is a P0 failure."""
        _write_minimal_constraints(tmp_path / "TRADING_CONSTRAINTS.md", active=False)
        args = _base_args(tmp_path)

        with patch("rans.engine.readiness.IbkrBroker") as mock_cls:
            instance = MagicMock()
            instance.account_equity.return_value = 100_000.0
            mock_cls.return_value = instance
            report = run_readiness_checks(**args)

        constraints_check = next(c for c in report.checks if c.name == "Constraints file")
        assert constraints_check.status == FAIL

    def test_missing_state_file_is_pass(self, tmp_path):
        """Absent state file is acceptable (new session) — PASS."""
        _write_minimal_constraints(tmp_path / "TRADING_CONSTRAINTS.md")
        args = _base_args(tmp_path)
        # state_file not written

        with patch("rans.engine.readiness.IbkrBroker") as mock_cls:
            instance = MagicMock()
            instance.account_equity.return_value = 100_000.0
            mock_cls.return_value = instance
            report = run_readiness_checks(**args)

        state_check = next(c for c in report.checks if c.name == "State file")
        assert state_check.status == PASS

    def test_state_file_with_managed_keys_warns(self, tmp_path):
        """State file with open managed keys warns operator of carry-over."""
        import json
        _write_minimal_constraints(tmp_path / "TRADING_CONSTRAINTS.md")
        state = tmp_path / "state.json"
        state.write_text(
            json.dumps({"pending": {}, "managed_keys": ["strat:AAPL"]}),
            encoding="utf-8",
        )
        args = _base_args(tmp_path)

        with patch("rans.engine.readiness.IbkrBroker") as mock_cls:
            instance = MagicMock()
            instance.account_equity.return_value = 100_000.0
            mock_cls.return_value = instance
            report = run_readiness_checks(**args)

        state_check = next(c for c in report.checks if c.name == "State file")
        assert state_check.status == WARN

    def test_telegram_not_configured_warns(self, tmp_path):
        """Missing Telegram config is advisory (WARN), not critical."""
        _write_minimal_constraints(tmp_path / "TRADING_CONSTRAINTS.md")
        args = _base_args(tmp_path)  # telegram_bot_token="" by default

        with patch("rans.engine.readiness.IbkrBroker") as mock_cls:
            instance = MagicMock()
            instance.account_equity.return_value = 100_000.0
            mock_cls.return_value = instance
            report = run_readiness_checks(**args)

        tg_check = next(c for c in report.checks if c.name == "Telegram")
        assert tg_check.status == WARN
        assert not tg_check.is_critical

    def test_only_advisory_failures_ok_is_true(self, tmp_path):
        """report.ok is True when only non-critical checks fail."""
        _write_minimal_constraints(tmp_path / "TRADING_CONSTRAINTS.md")
        args = _base_args(tmp_path)

        with patch("rans.engine.readiness.IbkrBroker") as mock_cls:
            instance = MagicMock()
            instance.account_equity.return_value = 100_000.0
            mock_cls.return_value = instance
            report = run_readiness_checks(**args)

        # Telegram is WARN (not configured) — should still be ok overall
        # IBKR and constraints pass
        critical_failures = [c for c in report.checks if c.status == FAIL and c.is_critical]
        assert critical_failures == []
        assert report.ok

    def test_telegram_ping_failure_is_advisory(self, tmp_path):
        """Telegram ping failure is WARN, does not flip report.ok to False."""
        _write_minimal_constraints(tmp_path / "TRADING_CONSTRAINTS.md")
        args = {**_base_args(tmp_path), "telegram_bot_token": "tok", "telegram_chat_id": "chat"}

        with patch("rans.engine.readiness.IbkrBroker") as mock_ib, \
             patch("rans.engine.readiness.TelegramNotifier") as mock_tg:
            instance = MagicMock()
            instance.account_equity.return_value = 100_000.0
            mock_ib.return_value = instance
            mock_tg.return_value.ping.return_value = False
            report = run_readiness_checks(**args)

        tg_check = next(c for c in report.checks if c.name == "Telegram")
        assert tg_check.status == WARN
        assert report.ok


# ===========================================================================
# G-20: Post-session reconciliation report
# ===========================================================================


def _make_db(tmp_path: Path) -> LiveTradeDb:
    db = LiveTradeDb(tmp_path / "live_trades.db")
    db.init()
    return db


def _add_order(db: LiveTradeDb, order_ref: str, day: str = "2026-04-07") -> None:
    db.record_order_placement(
        order_id=1, symbol="AAPL", strategy="strat", side="BUY",
        qty=10, signal_time=f"{day}T10:00:00",
        placed_time=f"{day}T10:00:01",
        planned_entry=100.0, stop_loss=98.0, target=104.0,
        order_ref=order_ref,
    )


def _add_fill(db: LiveTradeDb, exec_id: str, side: str, day: str = "2026-04-07",
              price: float = 100.0, order_ref: str = "R1") -> None:
    db.insert_fills([{
        "exec_id": exec_id, "symbol": "AAPL", "side": side,
        "shares": 10.0, "price": price, "time": f"{day}T11:00:00",
        "order_id": 1, "perm_id": 1, "client_id": 101,
        "exchange": "SMART", "account": "DU123", "order_ref": order_ref,
    }])


class TestSessionOrderAndFillCount:
    def test_session_order_count_empty(self, tmp_path):
        db = _make_db(tmp_path)
        assert db.session_order_count(datetime(2026, 4, 7)) == 0

    def test_session_order_count_today(self, tmp_path):
        db = _make_db(tmp_path)
        _add_order(db, "R1", "2026-04-07")
        _add_order(db, "R2", "2026-04-07")
        assert db.session_order_count(datetime(2026, 4, 7)) == 2

    def test_session_order_count_excludes_yesterday(self, tmp_path):
        db = _make_db(tmp_path)
        _add_order(db, "R1", "2026-04-06")
        assert db.session_order_count(datetime(2026, 4, 7)) == 0

    def test_session_fill_count_bot_only(self, tmp_path):
        db = _make_db(tmp_path)
        _add_order(db, "R1")
        _add_fill(db, "e1", "BOT", order_ref="R1")
        _add_fill(db, "e2", "SLD", order_ref="R1")  # exit fill — not counted
        assert db.session_fill_count(datetime(2026, 4, 7)) == 1

    def test_session_fill_count_excludes_yesterday(self, tmp_path):
        db = _make_db(tmp_path)
        _add_order(db, "R1")
        _add_fill(db, "e1", "BOT", day="2026-04-06", order_ref="R1")
        assert db.session_fill_count(datetime(2026, 4, 7)) == 0


class TestPostSessionReport:
    """Test _post_session_report() through the runner."""

    def _make_runner(self, tmp_path: Path, db: LiveTradeDb,
                     managed_keys: set[str] | None = None,
                     open_positions=None):
        from rans.config import Settings
        from rans.domain.models import Position, TradeIntent
        from rans.engine.runner import StrategyRunner
        from rans.engine.state import JsonStateStore

        @dataclass
        class _Broker:
            _positions: list = field(default_factory=list)

            def account_equity(self):
                return 100_000.0

            def buying_power(self):
                return 100_000.0

            def fetch_recent_candles(self, *a, **kw):
                return []

            def fetch_daily_candles(self, *a, **kw):
                return []

            def place_entry_with_brackets(self, intent):
                return "OID", "REF"

            def cancel_all_orders_for_symbol(self, symbol):
                return 0

            def close_position_market(self, symbol):
                pass

            def open_positions(self):
                return list(self._positions)

            def list_executions(self):
                return []

        @dataclass
        class _Notifier:
            messages: list = field(default_factory=list)

            def alert(self, msg):
                self.messages.append(msg)

        class _Universe:
            def symbols(self):
                return []

        class _Clock:
            def in_session(self, now):
                return True

            def should_force_exit(self, now, h, m):
                return False

            def is_new_bar_close_window(self, now, sz):
                return False

            def can_open_new_positions(self, now, h, m):
                return True

        broker = _Broker(_positions=open_positions or [])
        notifier = _Notifier()
        state = JsonStateStore(tmp_path / "state.json")
        if managed_keys is not None:
            state.managed_keys = managed_keys

        runner = StrategyRunner(
            settings=Settings(),
            broker=broker,
            notifier=notifier,
            universe=_Universe(),
            strategies=[],
            clock=_Clock(),
            state=state,
            live_db=db,
            dry_run=True,
        )
        return runner, notifier

    def test_report_sends_alert_with_session_summary(self, tmp_path):
        db = _make_db(tmp_path)
        _add_order(db, "R1")
        _add_fill(db, "e1", "BOT", order_ref="R1")
        runner, notifier = self._make_runner(tmp_path, db)

        runner._post_session_report(datetime(2026, 4, 7, 16, 0))

        assert len(notifier.messages) == 1
        msg = notifier.messages[0]
        assert "Session Summary" in msg
        assert "Trades placed" in msg
        assert "Fills confirmed" in msg
        assert "Realized P&L" in msg

    def test_report_no_op_without_live_db(self, tmp_path):
        from rans.config import Settings
        from rans.engine.runner import StrategyRunner
        from rans.engine.state import JsonStateStore

        class _MinBroker:
            def account_equity(self):
                return 100_000.0

            def buying_power(self):
                return 100_000.0

            def fetch_recent_candles(self, *a, **kw):
                return []

            def fetch_daily_candles(self, *a, **kw):
                return []

            def place_entry_with_brackets(self, i):
                return "O", "R"

            def cancel_all_orders_for_symbol(self, s):
                return 0

            def close_position_market(self, s):
                pass

            def open_positions(self):
                return []

            def list_executions(self):
                return []

        class _MinNotifier:
            messages = []

            def alert(self, m):
                self.messages.append(m)

        class _Universe:
            def symbols(self):
                return []

        class _Clock:
            def in_session(self, n):
                return True

            def should_force_exit(self, n, h, m):
                return False

            def is_new_bar_close_window(self, n, s):
                return False

            def can_open_new_positions(self, n, h, m):
                return True

        notifier = _MinNotifier()
        runner = StrategyRunner(
            settings=Settings(),
            broker=_MinBroker(),
            notifier=notifier,
            universe=_Universe(),
            strategies=[],
            clock=_Clock(),
            state=JsonStateStore(tmp_path / "state.json"),
            live_db=None,
            dry_run=True,
        )
        runner._post_session_report(datetime(2026, 4, 7, 16, 0))  # must not raise
        assert notifier.messages == []

    def test_alert_flags_unresolved_managed_keys(self, tmp_path):
        db = _make_db(tmp_path)
        runner, notifier = self._make_runner(
            tmp_path, db, managed_keys={"strat:AAPL", "strat:MSFT"}
        )
        runner._post_session_report(datetime(2026, 4, 7, 16, 0))

        msg = notifier.messages[0]
        assert "ALERT" in msg or "Unresolved" in msg.lower() or "2" in msg

    def test_alert_flags_open_positions(self, tmp_path):
        from rans.domain.models import Position
        db = _make_db(tmp_path)
        pos = Position(symbol="AAPL", quantity=10, avg_price=100.0, opened_at=None)
        runner, notifier = self._make_runner(tmp_path, db, open_positions=[pos])
        runner._post_session_report(datetime(2026, 4, 7, 16, 0))

        msg = notifier.messages[0]
        assert "AAPL" in msg or "ALERT" in msg
