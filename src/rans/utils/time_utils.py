from __future__ import annotations

from datetime import datetime

import pytz


class TradingClock:
    def __init__(self, tz_name: str) -> None:
        self.tz = pytz.timezone(tz_name)

    def now(self) -> datetime:
        return datetime.now(tz=self.tz)

    def in_session(self, now: datetime) -> bool:
        if now.weekday() >= 5:
            return False
        return (now.hour > 9 or (now.hour == 9 and now.minute >= 30)) and now.hour < 16

    def can_open_new_positions(self, now: datetime, cutoff_hour: int, cutoff_minute: int = 0) -> bool:
        return (now.hour, now.minute) < (cutoff_hour, cutoff_minute)

    def should_force_exit(self, now: datetime, hour: int, minute: int) -> bool:
        return now.hour > hour or (now.hour == hour and now.minute >= minute)

    def is_new_bar_close_window(self, now: datetime, bar_size_minutes: int) -> bool:
        # The live loop ticks every 30s, so requiring second<10 can skip an entire
        # bar-close minute when the scheduler drifts. last_scan_bucket prevents duplicates.
        return now.minute % bar_size_minutes == 0
