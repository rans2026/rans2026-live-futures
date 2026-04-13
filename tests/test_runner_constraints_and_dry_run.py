from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from rans.config import Settings
from rans.domain.models import Candle, Position, TradeIntent
from rans.engine.runner import StrategyRunner
from rans.engine.state import JsonStateStore, PendingEntry
from rans.live_constraints import LiveTradingConstraints, StrategyTimeFilter


@dataclass
class _BrokerStub:
    placed: list[TradeIntent]

    def account_equity(self) -> float:
        return 100_000.0

    def buying_power(self) -> float:
        return 100_000.0

    def fetch_recent_candles(self, symbol: str, lookback_bars: int, bar_size_minutes: int | None = None) -> list[Candle]:
        _ = (symbol, lookback_bars, bar_size_minutes)
        return []

    def fetch_daily_candles(self, symbol: str, lookback_days: int) -> list[Candle]:
        _ = (symbol, lookback_days)
        return []

    def place_entry_with_brackets(self, intent: TradeIntent) -> tuple[str, str]:
        self.placed.append(intent)
        return "OID-1", "RANS_5M_LIVE_AAPL_BUY_abc123"

    def cancel_all_orders_for_symbol(self, symbol: str) -> int:
        _ = symbol
        return 0

    def close_position_market(self, symbol: str) -> None:
        _ = symbol

    def open_positions(self) -> list[Position]:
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
        _ = now
        return True

    def should_force_exit(self, now, h, m) -> bool:
        _ = (now, h, m)
        return False

    def is_new_bar_close_window(self, now, bar_size) -> bool:
        _ = (now, bar_size)
        return False

    def can_open_new_positions(self, now, h, m) -> bool:
        _ = (now, h, m)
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


def _runner(tmp_path, dry_run: bool = True) -> tuple[StrategyRunner, _BrokerStub, _NotifierStub]:
    broker = _BrokerStub(placed=[])
    notifier = _NotifierStub(messages=[])
    state = JsonStateStore(tmp_path / "state.json")
    settings = Settings()
    runner = StrategyRunner(
        settings=settings,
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


def test_signal_gate_passes_when_all_constraints_satisfied(tmp_path):
    runner, _, _ = _runner(tmp_path)
    now = datetime(2026, 4, 7, 10, 0)
    signal = TradeIntent(
        symbol="AAPL",
        side="BUY",
        quantity=0,
        entry_price=100.0,
        stop_loss=99.0,
        target=102.0,
        strategy="5m_live",
        signal_time=now,
        signal_note="SPYMovePct=0.3 | StockVsEMA20=ABOVE",
    )
    ok, reason = runner._passes_signal_flow_constraints(
        signal=signal,
        symbol="AAPL",
        now=now,
        open_symbols=set(),
        open_count=0,
    )
    assert ok is True
    assert reason is None


def test_signal_gate_drops_when_strategy_inactive(tmp_path):
    runner, _, _ = _runner(tmp_path)
    runner._constraints.strategy_statuses["5m_live"] = "SUSPENDED"
    now = datetime(2026, 4, 7, 10, 0)
    signal = TradeIntent(
        symbol="AAPL",
        side="BUY",
        quantity=0,
        entry_price=100.0,
        stop_loss=99.0,
        target=102.0,
        strategy="5m_live",
        signal_time=now,
        signal_note="SPYMovePct=0.3 | StockVsEMA20=ABOVE",
    )
    ok, reason = runner._passes_signal_flow_constraints(
        signal=signal,
        symbol="AAPL",
        now=now,
        open_symbols=set(),
        open_count=0,
    )
    assert ok is False
    assert reason == "inactive_strategy"


def test_execute_pending_entries_dry_run_does_not_place_orders(tmp_path):
    runner, broker, notifier = _runner(tmp_path, dry_run=True)
    now = datetime(2026, 4, 7, 10, 0)
    key = "Strat:AAPL"
    runner.state.pending[key] = PendingEntry(
        key=key,
        symbol="AAPL",
        side="BUY",
        execute_at=now - timedelta(minutes=1),
        entry_price=100.0,
        stop_loss=99.0,
        target=102.0,
        strategy="5m_live",
        signal_time=now - timedelta(minutes=2),
        signal_note="SPYMovePct=0.3 | StockVsEMA20=ABOVE",
    )

    runner._execute_pending_entries(now)

    assert key not in runner.state.pending
    assert broker.placed == []
    assert any("Dry Run (No Order)" in m for m in notifier.messages)
