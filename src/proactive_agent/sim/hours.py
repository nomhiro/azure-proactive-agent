"""模擬を進める時間帯。日本時間の平日の勤務時間の外には、起こす予約を入れない（設計書 21.5）。

21.5 は 8:00 から 17:00 と書くが、班長は終業後（17:00 以降）にも返すので、終わりは設定にして
既定を 18:00 にする。祝日は見ない（平日だけ）。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")


def at_jst(day: date, hhmm: str) -> datetime:
    hour, minute = hhmm.split(":")
    return datetime.combine(day, time(int(hour), int(minute)), tzinfo=JST)


@dataclass(frozen=True)
class SimHours:
    start: time = time(8, 0)
    end: time = time(18, 0)

    def contains(self, moment: datetime) -> bool:
        local = moment.astimezone(JST)
        return local.weekday() < 5 and self.start <= local.time() <= self.end

    def clamp(self, moment: datetime) -> datetime:
        """moment 以降で、最初に勤務時間に入る時刻。入っていればそのまま。"""
        local = moment.astimezone(JST)
        while True:
            if local.weekday() >= 5:
                local = datetime.combine(local.date() + timedelta(days=1), self.start, tzinfo=JST)
            elif local.time() < self.start:
                local = datetime.combine(local.date(), self.start, tzinfo=JST)
            elif local.time() > self.end:
                local = datetime.combine(local.date() + timedelta(days=1), self.start, tzinfo=JST)
            else:
                return local

    def day_end(self, day: date) -> datetime:
        return datetime.combine(day, self.end, tzinfo=JST)


DEFAULT_HOURS = SimHours()
