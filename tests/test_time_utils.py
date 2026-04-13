from __future__ import annotations

from datetime import datetime

from rans.utils.time_utils import TradingClock


def test_bar_close_window_matches_any_second_in_close_minute() -> None:
    clock = TradingClock("America/New_York")

    assert clock.is_new_bar_close_window(datetime(2026, 4, 13, 14, 50, 0), 5) is True
    assert clock.is_new_bar_close_window(datetime(2026, 4, 13, 14, 50, 21), 5) is True
    assert clock.is_new_bar_close_window(datetime(2026, 4, 13, 14, 50, 59), 5) is True
    assert clock.is_new_bar_close_window(datetime(2026, 4, 13, 14, 51, 21), 5) is False
