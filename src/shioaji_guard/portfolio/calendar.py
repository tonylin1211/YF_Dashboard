"""
期交所日夜盤交易日曆、跨午夜歸戶、到期截止緩衝與時鐘偏移檢查模組 (Exchange Calendar)。

嚴格落實 SA 第 5 節、SD 第 4.2 節與驗收案例 T16：
1. 日盤 (DAY)：08:45–13:45 (Asia/Taipei)；夜盤 (NIGHT)：15:00–次日 05:00 (Asia/Taipei)。
2. 夜盤跨午夜（例如 23:59 -> 00:01）沿用同一 `session_id` 與「下一個交易日」`trading_day`，
   絕不於午夜重置時段次數計數（T16）。
3. 支援特殊休市日、提前收盤日與合約最後交易日截止緩衝 (`expiry_cutoff_buffer_s`)，
   於休市或最後交易日緩衝禁送區間內禁止下單（T16）。
4. 提供時鐘偏移檢核，偏移超標時阻擋自動下單。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from shioaji_guard.domain.clock import TZ_TAIPEI, TZ_UTC, ensure_utc
from shioaji_guard.domain.enums import SessionKind
from shioaji_guard.domain.models import InstrumentSpec


@dataclass(frozen=True, slots=True)
class TradingSession:
    session_id: str
    trading_day: date
    session_kind: SessionKind
    start_ts: datetime
    end_ts: datetime
    version: str

    def contains(self, ts_utc: datetime) -> bool:
        return self.start_ts <= ts_utc < self.end_ts

    @property
    def end_utc(self) -> datetime:
        return self.end_ts


@dataclass(frozen=True, slots=True)
class CalendarState:
    known: bool
    session: TradingSession | None
    session_kind: SessionKind
    trading_day: date | None
    version: str
    reason: str | None = None

    @property
    def tradable(self) -> bool:
        return self.known and self.session is not None


class ExchangeCalendar:
    """版本化期交所交易日曆管理器。"""

    def __init__(
        self,
        sessions: list[TradingSession],
        *,
        version: str = "taifex-v1",
        valid_start: datetime | None = None,
        valid_end: datetime | None = None,
        max_clock_skew_ms: float = 3000.0,
    ) -> None:
        self._sessions = tuple(sorted(sessions, key=lambda s: s.start_ts))
        self.version = version
        self._valid_start = ensure_utc(valid_start) if valid_start else (self._sessions[0].start_ts - timedelta(days=1) if self._sessions else None)
        self._valid_end = ensure_utc(valid_end) if valid_end else (self._sessions[-1].end_ts + timedelta(days=1) if self._sessions else None)
        self.max_clock_skew_ms = max_clock_skew_ms
        self._clock_skew_ms: float = 0.0

    def set_observed_clock_skew_ms(self, skew_ms: float) -> None:
        """記錄量測到之本機與標準時間偏移（供測試與健康檢查使用）。"""
        self._clock_skew_ms = float(skew_ms)

    def clock_ok(self) -> tuple[bool, float]:
        return abs(self._clock_skew_ms) <= self.max_clock_skew_ms, self._clock_skew_ms

    def lookup(self, ts: datetime) -> CalendarState:
        ts_u = ensure_utc(ts)
        if self._valid_start is None or self._valid_end is None or ts_u < self._valid_start or ts_u > self._valid_end:
            return CalendarState(
                known=False,
                session=None,
                session_kind=SessionKind.CLOSED,
                trading_day=None,
                version=self.version,
                reason="CALENDAR_UNKNOWN",
            )
        for sess in self._sessions:
            if sess.contains(ts_u):
                return CalendarState(
                    known=True,
                    session=sess,
                    session_kind=sess.session_kind,
                    trading_day=sess.trading_day,
                    version=self.version,
                )
        return CalendarState(
            known=True,
            session=None,
            session_kind=SessionKind.CLOSED,
            trading_day=None,
            version=self.version,
            reason="MARKET_CLOSED",
        )

    def can_trade_contract(
        self,
        *,
        now_utc: datetime,
        instrument: InstrumentSpec,
        expected_session: SessionKind,
        cutoff_buffer_s: int,
    ) -> tuple[bool, str | None]:
        """
        綜合檢查：時鐘偏移、交易日曆已知、盤別相符、未達最後交易日截止緩衝（驗收 T16）。
        """
        clk_ok, skew = self.clock_ok()
        if not clk_ok:
            return False, f"CLOCK_SKEW_EXCEEDED:{skew:.0f}ms"

        st = self.lookup(now_utc)
        if not st.known:
            return False, "CALENDAR_UNKNOWN"
        if st.session is None or st.session_kind == SessionKind.CLOSED:
            return False, "MARKET_CLOSED"
        if st.session_kind != expected_session:
            return False, f"SESSION_MISMATCH:{st.session_kind.value}!={expected_session.value}"

        now_u = ensure_utc(now_utc)
        cutoff_ts = ensure_utc(instrument.expiry_ts) - timedelta(seconds=cutoff_buffer_s)
        if now_u >= ensure_utc(instrument.expiry_ts):
            return False, "CONTRACT_EXPIRED"
        if now_u >= cutoff_ts:
            return False, "IN_EXPIRY_CUTOFF_BUFFER"
        return True, None


def build_taifex_exchange_calendar(
    start_date: date | None = None,
    end_date: date | None = None,
    *,
    holidays: set[date] | None = None,
    early_closes: dict[date, time] | None = None,
    version: str = "taifex-v1",
) -> ExchangeCalendar:
    """建構期交所標準日夜盤日曆（含跨午夜歸戶與特殊休市例外）。"""
    today_tpe = datetime.now(TZ_TAIPEI).date()
    s_date = start_date or (today_tpe - timedelta(days=30))
    e_date = end_date or (today_tpe + timedelta(days=365))
    hol = holidays or set()
    early = early_closes or {}
    trading_days: list[date] = []
    cur = s_date
    while cur <= e_date + timedelta(days=10):
        if cur.weekday() < 5 and cur not in hol:
            trading_days.append(cur)
        cur += timedelta(days=1)

    sessions: list[TradingSession] = []
    for idx, td in enumerate(trading_days):
        if td > e_date:
            break
        day_end_t = early.get(td, time(13, 45, 0))
        d_start = datetime.combine(td, time(8, 45, 0), tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
        d_end = datetime.combine(td, day_end_t, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
        sessions.append(
            TradingSession(
                session_id=f"{td.strftime('%Y%m%d')}-DAY",
                trading_day=td,
                session_kind=SessionKind.DAY,
                start_ts=d_start,
                end_ts=d_end,
                version=version,
            )
        )
        next_td = trading_days[idx + 1] if idx + 1 < len(trading_days) else td + timedelta(days=1)
        n_start = datetime.combine(td, time(15, 0, 0), tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
        n_end = datetime.combine(td + timedelta(days=1), time(5, 0, 0), tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
        sessions.append(
            TradingSession(
                session_id=f"{next_td.strftime('%Y%m%d')}-NIGHT",
                trading_day=next_td,
                session_kind=SessionKind.NIGHT,
                start_ts=n_start,
                end_ts=n_end,
                version=version,
            )
        )

    v_start = datetime.combine(s_date, time(0, 0), tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
    v_end = datetime.combine(e_date + timedelta(days=1), time(23, 59, 59), tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
    return ExchangeCalendar(sessions, version=version, valid_start=v_start, valid_end=v_end)
