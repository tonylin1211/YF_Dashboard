"""
時鐘抽象與時間轉換模組 (Clock & Time Helpers)。

落實 SD 第 3 節規範：
- 資料庫與事件一律以 UTC 微秒保存，對外介面輸出帶時區 ISO 8601（Asia/Taipei）。
- 延遲與逾時間隔一律採用 monotonic clock（不受系統牆鐘跳變影響）。
- 提供 `SystemClock`（正式／模擬）與 `FixedClock`（離線 REPLAY 與自動化測試注入）。
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from typing import Protocol
from zoneinfo import ZoneInfo

TZ_UTC = timezone.utc
TZ_TAIPEI = ZoneInfo("Asia/Taipei")


class Clock(Protocol):
    """系統時鐘協議，供所有計算、排程與測試抽換。"""

    def now_utc(self) -> datetime:
        ...

    def now_taipei(self) -> datetime:
        ...

    def monotonic_ms(self) -> float:
        ...


class SystemClock:
    """正式與模擬環境使用之系統時鐘。"""

    def now_utc(self) -> datetime:
        return datetime.now(tz=TZ_UTC)

    def now_taipei(self) -> datetime:
        return datetime.now(tz=TZ_TAIPEI)

    def monotonic_ms(self) -> float:
        return time.monotonic() * 1000.0


class FixedClock:
    """離線回放與單元測試用可控固定時鐘。"""

    def __init__(self, initial: datetime) -> None:
        if initial.tzinfo is None:
            raise ValueError("FixedClock 初始時間必須含時區 (tz-aware)")
        self._utc = initial.astimezone(TZ_UTC)
        self._mono_ms = 0.0

    def now_utc(self) -> datetime:
        return self._utc

    def now_taipei(self) -> datetime:
        return self._utc.astimezone(TZ_TAIPEI)

    def monotonic_ms(self) -> float:
        return self._mono_ms

    def set(self, ts: datetime) -> None:
        if ts.tzinfo is None:
            raise ValueError("目標時間必須含時區")
        target = ts.astimezone(TZ_UTC)
        delta_ms = (target - self._utc).total_seconds() * 1000.0
        self._utc = target
        if delta_ms > 0:
            self._mono_ms += delta_ms

    def advance_ms(self, ms: float) -> datetime:
        if ms < 0:
            raise ValueError("推進毫秒不可為負")
        self._utc = self._utc + timedelta(milliseconds=ms)
        self._mono_ms += ms
        return self._utc

    def advance_seconds(self, seconds: float) -> datetime:
        return self.advance_ms(seconds * 1000.0)


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("時間必須包含明確時區 (ISO 8601 tz-aware)")
    return dt.astimezone(TZ_UTC)


def to_utc_us(dt: datetime) -> int:
    """將 datetime 轉為 UTC 微秒整數供 SQLite 精確排序與索引。"""
    u = ensure_utc(dt)
    epoch = datetime(1970, 1, 1, tzinfo=TZ_UTC)
    delta = u - epoch
    return (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds


def from_utc_us(us: int) -> datetime:
    return datetime(1970, 1, 1, tzinfo=TZ_UTC) + timedelta(microseconds=us)


def to_taipei_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return ensure_utc(dt).astimezone(TZ_TAIPEI).isoformat()


def taipei_date(dt: datetime) -> date:
    return ensure_utc(dt).astimezone(TZ_TAIPEI).date()
