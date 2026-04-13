from __future__ import annotations

from datetime import datetime

import pytz

from rans.universe.scheduler import DailyUniverseRefreshScheduler


def _scheduler(tmp_path):
    return DailyUniverseRefreshScheduler(
        timezone="America/New_York",
        refresh_hour=7,
        refresh_minute=0,
        poll_seconds=30,
        state_file=tmp_path / "state.json",
        symbols_file=tmp_path / "symbols.txt",
        include_sp500=True,
        include_nasdaq=True,
        incremental=True,
    )


def test_should_run_only_after_time_and_once_per_day(tmp_path):
    s = _scheduler(tmp_path)
    tz = pytz.timezone("America/New_York")

    before = tz.localize(datetime(2026, 3, 5, 6, 59))
    at = tz.localize(datetime(2026, 3, 5, 7, 0))

    assert s.should_run(before) is False
    assert s.should_run(at) is True

    s.state.last_run_date = "2026-03-05"
    later_same_day = tz.localize(datetime(2026, 3, 5, 8, 0))
    assert s.should_run(later_same_day) is False

    next_day = tz.localize(datetime(2026, 3, 6, 7, 0))
    assert s.should_run(next_day) is True
