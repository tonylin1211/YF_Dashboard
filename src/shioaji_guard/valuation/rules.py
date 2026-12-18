"""
純函式 Decimal 估值、平倉條件判定與連續確認追蹤模組 (Valuation & Rules Engine)。

完全對應 SA 第 4 節與 SD 第 4.1 節規格（驗收 T04、T06、T07、T08）：
1. 純函式 `evaluate_rule(rule, basis, book, ...)`：不寫資料庫、不讀系統牆鐘。
2. 評估價規則：多單 (`d=1`) 一律取買一價 `bid`，空單 (`d=-1`) 一律取賣一價 `ask`，
   最新成交價僅供畫面參考，絕不觸發平倉（SA 範例 5）。
3. 指標公式：
   - 點數 `G = d * (P - C)`
   - 百分比 `R = 100 * G / C`（成本非正回 None 並禁用）
   - 整筆估計毛損益 `A = G * Q * M`（金額門檻永遠以整列 Q 評估，另算預計平倉部分估值）
   - 停損優先 (`SL` > `TP`)，所有門檻皆包含等號。
4. 確認筆數追蹤器 (`RuleConfirmationTracker`)：
   - 僅累計連續 N 筆「不同且有效」的五檔更新，且須全部落在 `confirm_window_ms` 毫秒內。
   - 亂序、重複序號／指紋不計次；無效行情或未命中立即重置；反向命中只保留新方向首筆。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from shioaji_guard.domain.clock import ensure_utc
from shioaji_guard.domain.enums import MetricType, QuantityMode, Side
from shioaji_guard.domain.models import (
    BookQuote,
    EvaluationBasis,
    EvaluationOutcome,
    InstrumentSpec,
    RuleSpec,
    RuleTrailingSnapshot,
)
from shioaji_guard.valuation.tick_rules import count_ticks_between, is_valid_tick, step_ticks


def validate_quote_for_rule(
    book: BookQuote | None,
    *,
    now_utc: datetime,
    now_mono_ms: float | None,
    instrument: InstrumentSpec,
    max_quote_age_ms: int,
    max_spread_ticks: int,
) -> tuple[bool, str | None, int | None]:
    """
    依 SD 第 4.1 節驗證單筆五檔報價是否有效：
    - 非空、非試撮 (`is_simtrade=False`)
    - 雙邊買一／賣一正價正量、`bid <= ask`、符合合法價梯
    - 同時檢查本機接收間隔與來源時間年齡均 `<= max_quote_age_ms`
    - 跨級距計算買賣價差跳數 `<= max_spread_ticks`
    """
    if book is None:
        return False, "NO_QUOTE", None
    if book.is_simtrade:
        return False, "SIMTRADE_QUOTE", None
    if book.bid is None or book.ask is None or book.bid <= Decimal("0") or book.ask <= Decimal("0"):
        return False, "MISSING_OPPOSITE_SIDE", None
    if book.bid_qty <= 0 or book.ask_qty <= 0:
        return False, "ZERO_BOOK_QTY", None
    if book.bid > book.ask:
        return False, "CROSSED_BOOK", None

    if not is_valid_tick(book.bid, instrument.tick_schedule) or not is_valid_tick(
        book.ask, instrument.tick_schedule
    ):
        return False, "INVALID_TICK_PRICE", None

    # 同時檢核本機接收年齡（monotonic 或 wall clock）與交易所來源時間年齡
    now_u = ensure_utc(now_utc)
    recv_age_ms = (
        (now_mono_ms - book.received_mono_ms)
        if (now_mono_ms is not None and book.received_mono_ms > 0)
        else (now_u - ensure_utc(book.received_at)).total_seconds() * 1000.0
    )
    if recv_age_ms > max_quote_age_ms or recv_age_ms < -5_000.0:
        return False, "QUOTE_STALE_RECV", None

    if book.exchange_ts is not None:
        ex_age_ms = (now_u - ensure_utc(book.exchange_ts)).total_seconds() * 1000.0
        if ex_age_ms > max_quote_age_ms or ex_age_ms < -5_000.0:
            return False, "QUOTE_STALE_EXCHANGE", None

    spread_ticks = count_ticks_between(book.bid, book.ask, instrument.tick_schedule)
    if spread_ticks is None:
        return False, "INVALID_SPREAD_LADDER", None
    if spread_ticks > max_spread_ticks:
        return False, "SPREAD_TOO_WIDE", spread_ticks

    return True, None, spread_ticks


def evaluate_rule(
    rule: RuleSpec,
    basis: EvaluationBasis,
    book: BookQuote | None,
    *,
    now_utc: datetime,
    instrument: InstrumentSpec,
    now_mono_ms: float | None = None,
    trailing: RuleTrailingSnapshot | None = None,
) -> EvaluationOutcome:
    """
    純函式規則估值與單次條件判斷（完全對應 SD 第 4.1 節 `evaluate(rule, basis, book)`）。
    若規則含期貨移動保本／移動停損停利參數，同步推進高水位 (HWM) 並計算動態觸發價；
    無效五檔絕不污染 HWM 亦不觸發。
    """
    prev_tr = trailing or RuleTrailingSnapshot()
    ok, reject_reason, spread_ticks = validate_quote_for_rule(
        book,
        now_utc=now_utc,
        now_mono_ms=now_mono_ms,
        instrument=instrument,
        max_quote_age_ms=rule.max_quote_age_ms,
        max_spread_ticks=rule.max_spread_ticks,
    )
    if not ok or book is None:
        return EvaluationOutcome(
            hit=None,
            eval_price=None,
            points_g=None,
            percent_r=None,
            gross_twd=None,
            order_est_twd=None,
            valid_quote=False,
            reject_reason=reject_reason,
            spread_ticks=spread_ticks,
            next_trailing=prev_tr if rule.has_trailing else None,
            dynamic_trigger_price=None,
        )

    assert book.bid is not None and book.ask is not None
    d = Decimal("1") if basis.side == Side.LONG else Decimal("-1")
    p = book.bid if basis.side == Side.LONG else book.ask
    g = d * (p - basis.avg)

    percent_r: Decimal | None = None
    if basis.avg > Decimal("0"):
        percent_r = (Decimal("100") * g) / basis.avg

    gross_twd = g * Decimal(basis.qty) * basis.multiplier
    planned_qty = basis.qty if rule.quantity_mode == QuantityMode.ALL else (rule.quantity or 0)
    order_est_twd = g * Decimal(planned_qty) * basis.multiplier

    # 依四種 metric 判定固定停損 (SL) 與固定停利 (TP)
    if rule.metric == MetricType.PRICE:
        sl = rule.stop_loss is not None and (d * (p - rule.stop_loss)) <= Decimal("0")
        tp = rule.take_profit is not None and (d * (p - rule.take_profit)) >= Decimal("0")
    elif rule.metric == MetricType.POINTS:
        sl = rule.stop_loss is not None and g <= -rule.stop_loss
        tp = rule.take_profit is not None and g >= rule.take_profit
    elif rule.metric == MetricType.PERCENT:
        if percent_r is None:
            return EvaluationOutcome(
                hit=None,
                eval_price=p,
                points_g=g,
                percent_r=None,
                gross_twd=gross_twd,
                order_est_twd=order_est_twd,
                valid_quote=False,
                reject_reason="NON_POSITIVE_COST_FOR_PERCENT",
                spread_ticks=spread_ticks,
                next_trailing=prev_tr if rule.has_trailing else None,
                dynamic_trigger_price=None,
            )
        sl = rule.stop_loss is not None and percent_r <= -rule.stop_loss
        tp = rule.take_profit is not None and percent_r >= rule.take_profit
    elif rule.metric == MetricType.TWD:
        # 金額門檻永遠用整列部位毛損益 A，即使只指定平一口也不改分母（SA 第 4 節、T07）
        sl = rule.stop_loss is not None and gross_twd <= -rule.stop_loss
        tp = rule.take_profit is not None and gross_twd >= rule.take_profit
    else:
        raise ValueError(f"不支援的 metric：{rule.metric}")

    # 期貨移動保本與移動停損／停利（HWM 僅在有效五檔下單調推進）
    next_tr: RuleTrailingSnapshot | None = None
    dyn_trigger_px: Decimal | None = None
    be_hit = False
    tr_hit = False

    if rule.has_trailing:
        if prev_tr.hwm_profit_pts is None or g > prev_tr.hwm_profit_pts:
            hwm_pts = g
            hwm_px = p
        else:
            hwm_pts = prev_tr.hwm_profit_pts
            hwm_px = prev_tr.hwm_eval_price

        be_armed = prev_tr.breakeven_armed or (
            rule.breakeven_activate_pts is not None and hwm_pts >= rule.breakeven_activate_pts
        )
        tr_activate = rule.trailing_activate_pts if rule.trailing_activate_pts is not None else Decimal("0")
        tr_armed = prev_tr.trailing_armed or (
            rule.trailing_drawback_pts is not None and hwm_pts >= tr_activate
        )

        next_tr = RuleTrailingSnapshot(
            hwm_profit_pts=hwm_pts,
            hwm_eval_price=hwm_px,
            breakeven_armed=be_armed,
            trailing_armed=tr_armed,
        )

        floors: list[Decimal] = []
        if be_armed:
            be_off = rule.breakeven_offset_pts if rule.breakeven_offset_pts is not None else Decimal("0")
            floors.append(be_off)
            be_hit = g <= be_off
        if tr_armed and rule.trailing_drawback_pts is not None:
            tr_floor = hwm_pts - rule.trailing_drawback_pts
            floors.append(tr_floor)
            tr_hit = g <= tr_floor
        if floors:
            tightest_floor = max(floors)
            dyn_trigger_px = basis.avg + d * tightest_floor

    # 嚴格觸發優先序：固定硬停損 (SL) > 移動保本 (BREAKEVEN_STOP) > 固定封頂停利 (TP) > 移動停損停利 (TRAILING_STOP)
    hit: str | None = None
    if sl:
        hit = "SL"
    elif be_hit:
        hit = "BREAKEVEN_STOP"
    elif tp:
        hit = "TP"
    elif tr_hit:
        hit = "TRAILING_STOP"

    return EvaluationOutcome(
        hit=hit,
        eval_price=p,
        points_g=g,
        percent_r=percent_r,
        gross_twd=gross_twd,
        order_est_twd=order_est_twd,
        valid_quote=True,
        reject_reason=None,
        spread_ticks=spread_ticks,
        next_trailing=next_tr,
        dynamic_trigger_price=dyn_trigger_px,
    )


def validate_price_rule_against_cost(
    rule: RuleSpec,
    avg_cost: Decimal,
    instrument: InstrumentSpec,
) -> list[str]:
    """
    針對 `metric == PRICE` 的規則，依多空方向檢查停損／停利是否位於成本正確一側且符合合法價梯（驗收 T05）。
    - LONG ：stop_loss < avg_cost < take_profit
    - SHORT：take_profit < avg_cost < stop_loss
    """
    errors: list[str] = []
    if rule.metric != MetricType.PRICE:
        return errors

    if rule.stop_loss is not None:
        if not is_valid_tick(rule.stop_loss, instrument.tick_schedule):
            errors.append(f"stop_loss={rule.stop_loss} 不符合 {instrument.tick_schedule} 合法跳動單位")
        if rule.side == Side.LONG and rule.stop_loss >= avg_cost:
            errors.append(f"多單絕對價停損 {rule.stop_loss} 必須低於平均成本 {avg_cost}")
        if rule.side == Side.SHORT and rule.stop_loss <= avg_cost:
            errors.append(f"空單絕對價停損 {rule.stop_loss} 必須高於平均成本 {avg_cost}")

    if rule.take_profit is not None:
        if not is_valid_tick(rule.take_profit, instrument.tick_schedule):
            errors.append(f"take_profit={rule.take_profit} 不符合 {instrument.tick_schedule} 合法跳動單位")
        if rule.side == Side.LONG and rule.take_profit <= avg_cost:
            errors.append(f"多單絕對價停利 {rule.take_profit} 必須高於平均成本 {avg_cost}")
        if rule.side == Side.SHORT and rule.take_profit >= avg_cost:
            errors.append(f"空單絕對價停利 {rule.take_profit} 必須低於平均成本 {avg_cost}")

    return errors


def compute_limit_price(
    trigger_eval_price: Decimal,
    side: Side,
    max_slippage_ticks: int,
    instrument: InstrumentSpec,
) -> tuple[Decimal | None, str | None]:
    """
    依 SD 第 4.2 節步驟 4 計算保護限價邊界：
    - 多單賣出平倉：從觸發買一向下移 k 跳 (direction = -1)
    - 空單買回平倉：從觸發賣一向上移 k 跳 (direction = +1)
    - 同時檢核不超過漲跌停範圍 (lower_limit / upper_limit) 與正價限制。
    """
    direction = -1 if side == Side.LONG else 1
    try:
        limit_px = step_ticks(trigger_eval_price, max_slippage_ticks, direction, instrument.tick_schedule)
    except ValueError as exc:
        return None, f"ILLEGAL_LIMIT_PRICE:{exc}"

    if instrument.lower_limit is not None and limit_px < instrument.lower_limit:
        return None, f"EXCEEDS_LOWER_LIMIT:{limit_px}<{instrument.lower_limit}"
    if instrument.upper_limit is not None and limit_px > instrument.upper_limit:
        return None, f"EXCEEDS_UPPER_LIMIT:{limit_px}>{instrument.upper_limit}"
    return limit_px, None


def compute_trigger_prices(
    rule: RuleSpec,
    basis: EvaluationBasis,
) -> tuple[Decimal | None, Decimal | None]:
    """反推並顯示 P03 預覽頁所需之停損／停利觸發評估價。"""
    d = Decimal("1") if basis.side == Side.LONG else Decimal("-1")

    def _calc(dist: Decimal | None, sign: int) -> Decimal | None:
        if dist is None:
            return None
        if rule.metric == MetricType.PRICE:
            return dist
        if rule.metric == MetricType.POINTS:
            return basis.avg + d * Decimal(sign) * dist
        if rule.metric == MetricType.PERCENT:
            if basis.avg <= Decimal("0"):
                return None
            pts = (dist * basis.avg) / Decimal("100")
            return basis.avg + d * Decimal(sign) * pts
        if rule.metric == MetricType.TWD:
            denom = Decimal(basis.qty) * basis.multiplier
            if denom <= Decimal("0"):
                return None
            pts = dist / denom
            return basis.avg + d * Decimal(sign) * pts
        return None

    return _calc(rule.stop_loss, -1), _calc(rule.take_profit, +1)


@dataclass(slots=True)
class _ConfirmMemory:
    last_seq: int | None = None
    last_ex_ts: datetime | None = None
    last_fingerprint: str = ""
    current_side: str | None = None  # "SL" 或 "TP"
    hits: deque[tuple[float, BookQuote]] = field(default_factory=deque)


class RuleConfirmationTracker:
    """
    每條規則獨立維護連續 N 筆「不同且有效」之五檔命中時間序列（驗收 T08）。

    嚴格行為：
    - 重複序號或無序號時重複指紋 -> 忽略不計次，也不清空。
    - 亂序舊資料 (seq < last_seq 或 exchange_ts < last_ex_ts) -> 忽略不計次。
    - 行情無效或未達門檻 -> 立即清空連續計數。
    - 方向改變 (SL <-> TP) -> 僅保留新方向的第一筆。
    - 先移除早於 `confirm_window_ms` 的過期事件；滿 `confirm_events` 筆即回傳鎖定之最末筆報價。
    """

    def __init__(self) -> None:
        self._mem: dict[str, _ConfirmMemory] = {}

    def reset(self, rule_id: str) -> None:
        self._mem.pop(rule_id, None)

    def reset_all(self) -> None:
        self._mem.clear()

    def current_count(self, rule_id: str) -> int:
        m = self._mem.get(rule_id)
        return len(m.hits) if m is not None else 0

    def push(
        self,
        *,
        rule: RuleSpec,
        book: BookQuote | None,
        outcome: EvaluationOutcome,
        event_mono_ms: float,
    ) -> tuple[str | None, BookQuote | None, int]:
        """
        輸入一筆最新五檔與其評估結果，回傳 `(confirmed_hit, locked_quote, current_hit_count)`。
        """
        m = self._mem.setdefault(rule.rule_id, _ConfirmMemory())

        # 行情無效 -> 立即清空連續計數（T04 / T08）
        if not outcome.valid_quote or book is None:
            m.hits.clear()
            m.current_side = None
            return None, None, 0

        # 亂序與重複檢核（不計次）
        if book.seq is not None and m.last_seq is not None:
            if book.seq <= m.last_seq:
                return None, None, len(m.hits)
        else:
            fp = book.fingerprint or f"{book.exchange_ts}:{book.bid}:{book.bid_qty}:{book.ask}:{book.ask_qty}"
            if book.exchange_ts is not None and m.last_ex_ts is not None:
                if ensure_utc(book.exchange_ts) < ensure_utc(m.last_ex_ts):
                    return None, None, len(m.hits)
                if ensure_utc(book.exchange_ts) == ensure_utc(m.last_ex_ts) and fp == m.last_fingerprint:
                    return None, None, len(m.hits)
            elif fp == m.last_fingerprint:
                return None, None, len(m.hits)
            m.last_fingerprint = fp

        if book.seq is not None:
            m.last_seq = book.seq
        if book.exchange_ts is not None:
            m.last_ex_ts = ensure_utc(book.exchange_ts)

        # 未命中門檻 -> 立即清空（T08）
        if outcome.hit is None:
            m.hits.clear()
            m.current_side = None
            return None, None, 0

        # 方向改變 -> 只保留新方向的第一筆（SD 4.1 節）
        if m.current_side is not None and m.current_side != outcome.hit:
            m.hits.clear()
        m.current_side = outcome.hit

        # 先加入本筆，再移除時間窗外事件
        m.hits.append((event_mono_ms, book))
        cutoff = event_mono_ms - float(rule.confirm_window_ms)
        while m.hits and m.hits[0][0] < cutoff:
            m.hits.popleft()

        if len(m.hits) >= rule.confirm_events:
            locked_hit = m.current_side
            locked_book = m.hits[-1][1]
            count = len(m.hits)
            # 命中鎖定後清空，防止未消費前重複回報
            m.hits.clear()
            m.current_side = None
            return locked_hit, locked_book, count

        return None, None, len(m.hits)
