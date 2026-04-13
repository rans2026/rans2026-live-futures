"""Tests for G-10: IBKR Error Events Not Monitored.

IbkrBroker subscribes to ib.errorEvent and updates _data_farm_ok based on
disconnect/reconnect error codes. Candle fetches are gated on this flag.

Test approach:
- Instantiate IbkrBroker (no real TWS connection needed — IB() just creates the object).
- Call _on_ib_error() directly to simulate events from ib_insync.
- Monkeypatch fetch_historical_candles to verify the guard fires before any fetch attempt.

Covers:
- Disconnect codes (1100, 2110) → _data_farm_ok = False
- Reconnect codes (1101, 1102) → _data_farm_ok = True
- Pacing code (162) → no state change (already handled by rate limiter)
- Suppressed info codes (2104, 2106, 2158) → no state change
- Unknown codes → no state change (just logged)
- fetch_recent_candles returns [] and skips fetch when farm is down
- fetch_daily_candles returns [] and skips fetch when farm is down
- Disconnect → reconnect → fetches resume
"""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from rans.adapters.ibkr import IbkrBroker


# ---------------------------------------------------------------------------
# Fixture
# ---------------------------------------------------------------------------


@pytest.fixture
def broker() -> IbkrBroker:
    """Minimal IbkrBroker — no real TWS connection."""
    return IbkrBroker(
        host="127.0.0.1",
        port=7497,
        client_id=999,
        tz_name="America/New_York",
    )


def _error(broker: IbkrBroker, code: int, msg: str = "test") -> None:
    """Simulate an ib_insync errorEvent callback."""
    broker._on_ib_error(_reqId=-1, errorCode=code, errorString=msg, _contract=None)


# ---------------------------------------------------------------------------
# _on_ib_error: state transitions
# ---------------------------------------------------------------------------


def test_initial_state_is_ok(broker):
    assert broker._data_farm_ok is True


def test_disconnect_1100_sets_farm_not_ok(broker):
    _error(broker, 1100, "Connectivity between IB and TWS has been lost.")
    assert broker._data_farm_ok is False


def test_disconnect_2110_sets_farm_not_ok(broker):
    _error(broker, 2110, "Connectivity between TWS and server is broken.")
    assert broker._data_farm_ok is False


def test_reconnect_1101_restores_farm_ok(broker):
    broker._data_farm_ok = False
    _error(broker, 1101, "Connectivity between IB and TWS has been restored.")
    assert broker._data_farm_ok is True


def test_reconnect_1102_restores_farm_ok(broker):
    broker._data_farm_ok = False
    _error(broker, 1102, "Connectivity between IB and TWS has been restored.")
    assert broker._data_farm_ok is True


def test_pacing_162_does_not_change_state(broker):
    _error(broker, 162, "Historical Market Data Service error.")
    assert broker._data_farm_ok is True


def test_suppressed_info_2104_does_not_change_state(broker):
    _error(broker, 2104, "Market data farm connection is OK.")
    assert broker._data_farm_ok is True


def test_suppressed_info_2106_does_not_change_state(broker):
    _error(broker, 2106, "HMDS data farm connection is OK.")
    assert broker._data_farm_ok is True


def test_suppressed_info_2158_does_not_change_state(broker):
    _error(broker, 2158, "Sec-def data farm connection is OK.")
    assert broker._data_farm_ok is True


def test_unknown_error_does_not_change_state(broker):
    """Unrecognised codes are logged as warnings but don't flip the flag."""
    _error(broker, 9999, "Some unknown error.")
    assert broker._data_farm_ok is True


def test_disconnect_then_reconnect_sequence(broker):
    """Full lifecycle: connected → disconnect → reconnect."""
    assert broker._data_farm_ok is True
    _error(broker, 1100)
    assert broker._data_farm_ok is False
    _error(broker, 1102)
    assert broker._data_farm_ok is True


# ---------------------------------------------------------------------------
# Fetch guards
# ---------------------------------------------------------------------------


def test_fetch_recent_candles_returns_empty_when_farm_down(broker):
    """fetch_recent_candles short-circuits before calling fetch_historical_candles."""
    broker._data_farm_ok = False
    with patch.object(broker, "fetch_historical_candles") as mock_fetch:
        result = broker.fetch_recent_candles("AAPL", 10)
    assert result == []
    mock_fetch.assert_not_called()


def test_fetch_daily_candles_returns_empty_when_farm_down(broker):
    """fetch_daily_candles short-circuits before calling fetch_historical_candles."""
    broker._data_farm_ok = False
    with patch.object(broker, "fetch_historical_candles") as mock_fetch:
        result = broker.fetch_daily_candles("AAPL", 60)
    assert result == []
    mock_fetch.assert_not_called()


def test_fetch_recent_candles_proceeds_when_farm_ok(broker):
    """When farm is up, fetch_recent_candles calls through to fetch_historical_candles."""
    broker._data_farm_ok = True
    fake_candle = MagicMock()
    with patch.object(broker, "fetch_historical_candles", return_value=[fake_candle] * 20) as mock_fetch:
        result = broker.fetch_recent_candles("AAPL", 5)
    mock_fetch.assert_called_once_with(
        symbol="AAPL",
        duration_str=broker.recent_history_duration,
        use_rth=True,
        bar_size_minutes=broker.bar_size_minutes,
        prefer_cache=False,
    )
    assert len(result) == 5


def test_fetch_daily_candles_proceeds_when_farm_ok(broker):
    """When farm is up, fetch_daily_candles calls through to fetch_historical_candles."""
    broker._data_farm_ok = True
    fake_candle = MagicMock()
    with patch.object(broker, "fetch_historical_candles", return_value=[fake_candle] * 30) as mock_fetch:
        result = broker.fetch_daily_candles("AAPL", 20)
    mock_fetch.assert_called_once()
    assert len(result) == 20


def test_fetch_historical_futures_candles_bypasses_cache_when_requested(broker):
    broker.cache_enabled = True
    broker._ensure_connected = MagicMock()
    broker._futures_contract = MagicMock(return_value=MagicMock(symbol="MES"))
    broker._request_historical_data = MagicMock(return_value=[MagicMock()])
    broker._parse_ib_bars = MagicMock(return_value=[MagicMock()])
    broker._store_cached_candles = MagicMock()
    broker._load_cached_candles = MagicMock(return_value=[MagicMock()])

    result = broker.fetch_historical_futures_candles("MES", prefer_cache=False)

    broker._load_cached_candles.assert_not_called()
    broker._request_historical_data.assert_called_once()
    assert len(result) == 1


def test_fetch_resumes_after_reconnect(broker):
    """Disconnect blocks fetches; reconnect restores them."""
    fake_candle = MagicMock()

    with patch.object(broker, "fetch_historical_candles", return_value=[fake_candle] * 10):
        # Farm OK → fetch works
        result_before = broker.fetch_recent_candles("AAPL", 5)
        assert len(result_before) == 5

        # Disconnect → fetch blocked
        _error(broker, 1100)
        result_during = broker.fetch_recent_candles("AAPL", 5)
        assert result_during == []

        # Reconnect → fetch resumes
        _error(broker, 1102)
        result_after = broker.fetch_recent_candles("AAPL", 5)
        assert len(result_after) == 5
