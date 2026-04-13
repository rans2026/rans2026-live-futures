"""Tests for G-09: Force Exit Closure Verification.

After firing market close orders, _force_exit_all() waits then re-queries
open positions. If any managed symbol is still open, it fires a Telegram alert.

Test approach:
- Override runner._FORCE_EXIT_VERIFY_WAIT_SECONDS = 0 to skip the real sleep.
- Control broker.open_positions() with a call-count switch: first call returns
  the pre-exit state (positions exist), second call returns the post-exit state
  (positions closed or still open depending on the test scenario).

Covers:
- All closures confirmed → no unconfirmed alert
- One unconfirmed closure → alert contains symbol name
- Multiple closures, partial fill → alerts only for unclosed symbols
- No exits needed (all managed already flat) → no verification, no alert
- No managed keys at all → no wait, no alert
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from rans.config import Settings
from rans.domain.models import Position, TradeIntent
from rans.engine.runner import StrategyRunner
from rans.engine.state import JsonStateStore


# ---------------------------------------------------------------------------
# Stubs
# ---------------------------------------------------------------------------


@dataclass
class _BrokerStub:
    """Switches open_positions() output after first call to simulate fill/no-fill."""
    pre_exit_positions: list[Position] = field(default_factory=list)
    post_exit_positions: list[Position] = field(default_factory=list)
    _calls: int = field(default=0, init=False)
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
        self._calls += 1
        # First call: initial scan before placing close orders.
        # Second call: verification check after the wait.
        if self._calls <= 1:
            return list(self.pre_exit_positions)
        return list(self.post_exit_positions)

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


def _pos(symbol: str, qty: int = 10) -> Position:
    return Position(symbol=symbol, quantity=qty, avg_price=100.0, opened_at=None)


def _make_runner(tmp_path, broker: _BrokerStub) -> tuple[StrategyRunner, _NotifierStub]:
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
    # Skip the actual 10-second sleep in tests.
    runner._FORCE_EXIT_VERIFY_WAIT_SECONDS = 0
    return runner, notifier


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_no_unconfirmed_alert_when_all_positions_closed(tmp_path):
    """All market orders filled — second open_positions() returns empty → no alert."""
    broker = _BrokerStub(
        pre_exit_positions=[_pos("AAPL"), _pos("MSFT")],
        post_exit_positions=[],   # both filled
    )
    runner, notifier = _make_runner(tmp_path, broker)
    runner.state.managed_keys = {"strat:AAPL", "strat:MSFT"}

    runner._force_exit_all()

    unconfirmed_alerts = [m for m in notifier.messages if "may not have filled" in m]
    assert unconfirmed_alerts == []


def test_alert_fires_when_position_still_open_after_wait(tmp_path):
    """AAPL market order did not fill — alert should name the symbol."""
    broker = _BrokerStub(
        pre_exit_positions=[_pos("AAPL")],
        post_exit_positions=[_pos("AAPL")],   # still open
    )
    runner, notifier = _make_runner(tmp_path, broker)
    runner.state.managed_keys = {"strat:AAPL"}

    runner._force_exit_all()

    unconfirmed = [m for m in notifier.messages if "may not have filled" in m]
    assert len(unconfirmed) == 1
    assert "AAPL" in unconfirmed[0]


def test_alert_message_is_actionable(tmp_path):
    """Alert text tells the operator to check TWS."""
    broker = _BrokerStub(
        pre_exit_positions=[_pos("TSLA")],
        post_exit_positions=[_pos("TSLA")],
    )
    runner, notifier = _make_runner(tmp_path, broker)
    runner.state.managed_keys = {"strat:TSLA"}

    runner._force_exit_all()

    alert = next(m for m in notifier.messages if "may not have filled" in m)
    assert "TSLA" in alert
    assert "TWS" in alert


def test_partial_fill_alerts_only_unclosed_symbols(tmp_path):
    """AAPL closed, MSFT still open → alert only for MSFT."""
    broker = _BrokerStub(
        pre_exit_positions=[_pos("AAPL"), _pos("MSFT")],
        post_exit_positions=[_pos("MSFT")],   # only MSFT still open
    )
    runner, notifier = _make_runner(tmp_path, broker)
    runner.state.managed_keys = {"strat:AAPL", "strat:MSFT"}

    runner._force_exit_all()

    unconfirmed = [m for m in notifier.messages if "may not have filled" in m]
    assert len(unconfirmed) == 1
    assert "MSFT" in unconfirmed[0]
    assert "AAPL" not in unconfirmed[0]


def test_multiple_unconfirmed_get_separate_alerts(tmp_path):
    """Two positions remain open → two separate alerts."""
    broker = _BrokerStub(
        pre_exit_positions=[_pos("AAPL"), _pos("MSFT"), _pos("TSLA")],
        post_exit_positions=[_pos("AAPL"), _pos("TSLA")],   # MSFT closed, two remain
    )
    runner, notifier = _make_runner(tmp_path, broker)
    runner.state.managed_keys = {"strat:AAPL", "strat:MSFT", "strat:TSLA"}

    runner._force_exit_all()

    unconfirmed = [m for m in notifier.messages if "may not have filled" in m]
    assert len(unconfirmed) == 2
    alerted_symbols = {m.split("for ")[1].split(" ")[0] for m in unconfirmed}
    assert alerted_symbols == {"AAPL", "TSLA"}


def test_no_verification_when_nothing_was_exited(tmp_path):
    """If no symbol needed exiting (all already flat), skip wait and check entirely."""
    broker = _BrokerStub(
        pre_exit_positions=[],     # no open positions at force-exit time
        post_exit_positions=[],
    )
    runner, notifier = _make_runner(tmp_path, broker)
    runner.state.managed_keys = {"strat:AAPL"}   # managed but already flat

    runner._force_exit_all()

    # open_positions called once (initial scan), NOT a second time for verification.
    assert broker._calls == 1
    unconfirmed = [m for m in notifier.messages if "may not have filled" in m]
    assert unconfirmed == []


def test_no_verification_when_no_managed_keys(tmp_path):
    """Nothing managed → nothing to exit → no verification scan."""
    broker = _BrokerStub(pre_exit_positions=[], post_exit_positions=[])
    runner, notifier = _make_runner(tmp_path, broker)
    runner.state.managed_keys = set()

    runner._force_exit_all()

    assert broker._calls == 1   # only the initial open_positions scan
    assert notifier.messages == []


def test_non_managed_open_positions_do_not_trigger_alert(tmp_path):
    """A symbol open in IBKR but not in managed_keys is not our trade — ignore it."""
    # AAPL: managed, was open, got closed successfully.
    # GOOG: open in IBKR but never managed by RANS — must not trigger alert.
    broker = _BrokerStub(
        pre_exit_positions=[_pos("AAPL")],
        post_exit_positions=[_pos("GOOG")],   # AAPL filled, GOOG is unrelated/unmanaged
    )
    runner, notifier = _make_runner(tmp_path, broker)
    runner.state.managed_keys = {"strat:AAPL"}

    runner._force_exit_all()

    unconfirmed = [m for m in notifier.messages if "may not have filled" in m]
    # AAPL filled, GOOG is unrelated — no alert
    assert unconfirmed == []


def test_pending_cleared_regardless_of_unconfirmed_positions(tmp_path):
    """Pending entries are always cleared, even if some close orders didn't fill."""
    from rans.engine.state import PendingEntry
    broker = _BrokerStub(
        pre_exit_positions=[_pos("AAPL")],
        post_exit_positions=[_pos("AAPL")],   # didn't fill
    )
    runner, notifier = _make_runner(tmp_path, broker)
    runner.state.managed_keys = {"strat:AAPL"}
    now = datetime(2026, 4, 7, 15, 55)
    runner.state.pending["strat:TSLA"] = PendingEntry(
        key="strat:TSLA", symbol="TSLA", side="BUY",
        execute_at=now, entry_price=100.0, stop_loss=99.0, target=102.0,
        strategy="strat", signal_time=now, signal_note="",
    )

    runner._force_exit_all()

    assert runner.state.pending == {}
    # But the unconfirmed alert still fires
    assert any("may not have filled" in m for m in notifier.messages)
