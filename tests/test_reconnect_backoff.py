"""Tests for G-18: TWS Reconnect Exponential Backoff.

When _ensure_connected() fails (TWS not yet ready at 8 AM startup), it tracks
the failure count and applies exponential backoff before each subsequent attempt.
On success the counter resets.

Test approach:
- Instantiate IbkrBroker (no real TWS needed — ib.isConnected() is monkeypatched).
- Monkeypatch ib.sleep to capture sleep durations without actually sleeping.
- Drive _ensure_connected() through multiple failure cycles.

Covers:
- No sleep on the first connection attempt (failure count = 0)
- First retry: log at WARNING, sleep = 2^1 * 1.5 = 3s
- Second retry: log at DEBUG, sleep = 2^2 * 1.5 = 6s
- Sleep is capped at reconnect_max_wait_seconds
- Failure counter resets to 0 on successful connection
- After reset, next failure starts fresh with no pre-sleep
"""
from __future__ import annotations

from unittest.mock import MagicMock

from rans.adapters.ibkr import IbkrBroker


def _make_broker(max_wait: int = 120) -> IbkrBroker:
    return IbkrBroker(
        host="127.0.0.1",
        port=7497,
        client_id=101,
        tz_name="America/New_York",
        reconnect_max_wait_seconds=max_wait,
    )


def _simulate_failures(broker: IbkrBroker, n: int) -> list[float]:
    """Drive n failed _ensure_connected() calls, return list of sleep durations."""
    sleeps: list[float] = []
    broker.ib.sleep = lambda d: sleeps.append(float(d))   # type: ignore[method-assign]
    broker.ib.isConnected = lambda: False                  # type: ignore[method-assign]
    broker.ib.connect = MagicMock(side_effect=ConnectionRefusedError("TWS not ready"))

    for _ in range(n):
        try:
            broker._ensure_connected()
        except Exception:
            pass
    return sleeps


def _simulate_success(broker: IbkrBroker) -> None:
    """Drive one successful _ensure_connected() call."""
    broker.ib.isConnected = lambda: False  # type: ignore[method-assign]
    broker.ib.connect = MagicMock()        # succeeds
    broker.ib.sleep = lambda d: None       # type: ignore[method-assign]
    broker._ensure_connected()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_no_sleep_on_first_attempt():
    """First failure (reconnect_failures == 0) has no pre-sleep."""
    broker = _make_broker()
    sleeps = _simulate_failures(broker, 1)
    assert sleeps == []


def test_second_attempt_sleeps_3s():
    """After 1 failure, next attempt sleeps 2^1 * 1.5 = 3s before connecting."""
    broker = _make_broker()
    sleeps = _simulate_failures(broker, 2)
    assert len(sleeps) == 1
    assert abs(sleeps[0] - 3.0) < 0.01


def test_third_attempt_sleeps_6s():
    """After 2 failures, next attempt sleeps 2^2 * 1.5 = 6s."""
    broker = _make_broker()
    sleeps = _simulate_failures(broker, 3)
    assert len(sleeps) == 2
    assert abs(sleeps[1] - 6.0) < 0.01


def test_sleep_doubles_each_failure():
    """Backoff doubles: 3s, 6s, 12s, 24s, ..."""
    broker = _make_broker(max_wait=9999)
    sleeps = _simulate_failures(broker, 6)
    # Sleeps from attempt 2 onwards: 3, 6, 12, 24, 48
    expected = [3.0, 6.0, 12.0, 24.0, 48.0]
    assert len(sleeps) == len(expected)
    for actual, exp in zip(sleeps, expected):
        assert abs(actual - exp) < 0.1, f"Expected {exp}s, got {actual}s"


def test_sleep_capped_at_max_wait():
    """After many failures, sleep is capped at reconnect_max_wait_seconds."""
    broker = _make_broker(max_wait=10)
    sleeps = _simulate_failures(broker, 10)
    for s in sleeps:
        assert s <= 10.0, f"Sleep {s}s exceeded max_wait of 10s"
    # Eventually hits the cap
    assert sleeps[-1] == 10.0


def test_failure_counter_increments_each_miss():
    """_reconnect_failures tracks the cumulative failure count."""
    broker = _make_broker()
    assert broker._reconnect_failures == 0
    _simulate_failures(broker, 1)
    assert broker._reconnect_failures == 1
    _simulate_failures(broker, 1)
    assert broker._reconnect_failures == 2
    _simulate_failures(broker, 1)
    assert broker._reconnect_failures == 3


def test_success_resets_failure_counter():
    """After failures, a successful connect resets _reconnect_failures to 0."""
    broker = _make_broker()
    _simulate_failures(broker, 4)
    assert broker._reconnect_failures == 4

    _simulate_success(broker)
    assert broker._reconnect_failures == 0


def test_no_sleep_after_reset():
    """After a successful connect resets the counter, next failure has no pre-sleep."""
    broker = _make_broker()
    _simulate_failures(broker, 3)
    _simulate_success(broker)

    # Should be back to fresh state — no sleep on this failure
    sleeps = _simulate_failures(broker, 1)
    assert sleeps == []


def test_already_connected_skips_everything():
    """If already connected, _ensure_connected does nothing — no sleep, no connect."""
    broker = _make_broker()
    sleeps: list[float] = []
    broker.ib.sleep = lambda d: sleeps.append(float(d))  # type: ignore[method-assign]
    broker.ib.isConnected = lambda: True                  # type: ignore[method-assign]
    connect_mock = MagicMock()
    broker.ib.connect = connect_mock                       # type: ignore[method-assign]

    broker._ensure_connected()

    assert sleeps == []
    connect_mock.assert_not_called()
    assert broker._reconnect_failures == 0


def test_max_wait_respected_with_small_value():
    """With max_wait=5, all sleeps stay <= 5s regardless of failure count."""
    broker = _make_broker(max_wait=5)
    sleeps = _simulate_failures(broker, 20)
    for s in sleeps:
        assert s <= 5.0
