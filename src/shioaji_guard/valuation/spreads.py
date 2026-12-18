"""
賣近買遠垂直價差純函式 Decimal 估值、高水位 (HWM) 與移動停利／停損引擎 (Spread Valuation Engine)。

完全對應 Shioaji_SA_v2.0.md 第 4、6 節與 Shioaji_SD_v2.0.md（驗收 T21、T22、T23）：
1. **嚴格賣近買遠配對驗證 (`validate_credit_spread_pair`)**：
   - 同商品 `TXO`、同真實到期日、同 Call / Put、不同履約價。
   - Bear Call Spread：$K_S < K_L$；Bull Put Spread：$K_S > K_L$。
   - 開倉淨收權利金 $C_{\text{net}} = C_S - C_L > 0$。
2. **雙腳即時五檔品質檢核 (`validate_spread_quotes`)**：
   - 雙腳皆非試撮、新鮮度 `<= max_quote_age_ms`、無交叉盤、合法價梯、正對手量（賣腳 `ask > 0, ask_qty > 0`；買腳 `bid > 0, bid_qty > 0`）。
   - 單腳點差 `<= max_leg_spread_ticks`、雙腳合計點差 `<= max_combo_spread_ticks`、來源時間差 `|ex_ts_S - ex_ts_L| <= max_leg_skew_ms`。
   - **任一腳不合規即判無效：絕不更新 HWM，絕不累加確認次數，絕不使用 `last` 成交價！**
3. **純 Decimal 評估與 HWM 狀態推進 (`evaluate_spread_rule`)**：
   - $P_{\text{net}} = \text{ask}_S - \text{bid}_L$
   - $G_{\text{net}} = C_{\text{net}} - P_{\text{net}}$
   - $R_{\text{profit}} = 100 \times G_{\text{net}} / C_{\text{net}}$
   - $A_{\text{net}} = G_{\text{net}} \times Q \times M$
   - 優先序嚴格鎖定：**`HARD_SL` > `BREAKEVEN_STOP` > `HARD_TP` > `TRAILING_TP`**（皆含等號）。
4. **連續確認防抖 (`SpreadConfirmationTracker`)**：
   - 以 `(short_quote_id, long_quote_id)` 組成唯一組合報價指紋，重複或無效報價絕不重複計次。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from shioaji_guard.domain.clock import ensure_utc
from shioaji_guard.domain.enums import (
    OptionRight,
    QuantityMode,
    SessionKind,
    SpreadStrategyType,
    SpreadTriggerReason,
)
from shioaji_guard.domain.models import BookQuote, InstrumentSpec
from shioaji_guard.valuation.tick_rules import count_ticks_between, is_valid_tick, step_ticks


@dataclass(frozen=True, slots=True)
class SpreadBasis:
    """單組賣近買遠垂直價差之靜態成本與規格基礎。"""

    spread_id: str
    strategy_type: SpreadStrategyType
    short_contract_key: str
    long_contract_key: str
    allocated_qty: int
    entry_short_price: Decimal
    entry_long_price: Decimal
    strike_width: Decimal
    multiplier: Decimal = Decimal("50")

    @property
    def entry_net_credit(self) -> Decimal:
        """開倉淨收權利金 C_net = C_S - C_L。"""
        return self.entry_short_price - self.entry_long_price

    @property
    def max_profit_twd(self) -> Decimal:
        return self.entry_net_credit * Decimal(self.allocated_qty) * self.multiplier

    @property
    def max_risk_twd(self) -> Decimal:
        return (self.strike_width - self.entry_net_credit) * Decimal(self.allocated_qty) * self.multiplier


@dataclass(frozen=True, slots=True)
class SpreadRuleSpec:
    """不可變垂直價差規則規格（對應 spread_rule_version）。"""

    rule_id: str
    version: int
    spread_id: str
    session: SessionKind
    quantity_mode: QuantityMode
    quantity: int | None
    hard_sl_pct_of_credit: Decimal | None
    hard_sl_twd: Decimal | None
    hard_tp_pct_of_credit: Decimal | None
    breakeven_activate_pct: Decimal | None
    breakeven_offset_pts: Decimal | None
    trailing_activate_pct: Decimal | None
    trailing_drawback_pts: Decimal | None
    trailing_drawback_pct: Decimal | None
    confirm_events: int
    confirm_window_ms: int
    max_quote_age_ms: int = 3000
    max_leg_spread_ticks: int = 5
    max_combo_spread_ticks: int = 8
    max_leg_skew_ms: int = 1500
    per_attempt_slippage_ticks: int = 2
    max_total_slippage_ticks: int = 6


@dataclass(frozen=True, slots=True)
class SpreadTrailingSnapshot:
    """高水位 (HWM) 與保本／移動停利啟動狀態之不可變快照。"""

    hwm_profit_pts: Decimal | None = None
    lowest_close_cost: Decimal | None = None
    breakeven_armed: bool = False
    trailing_armed: bool = False


@dataclass(frozen=True, slots=True)
class SpreadQuoteValidation:
    """雙腳五檔合併品質檢核結果。"""

    valid: bool
    reject_reason: str | None
    short_spread_ticks: int | None = None
    long_spread_ticks: int | None = None
    combo_spread_ticks: int | None = None
    leg_skew_ms: float | None = None


@dataclass(frozen=True, slots=True)
class SpreadEvaluationOutcome:
    """垂直價差單次純函式估值與觸發判定結果。"""

    valid_quote: bool
    reject_reason: str | None
    hit_reason: SpreadTriggerReason | None
    eval_net_cost: Decimal | None          # P_net = ask_S - bid_L
    net_profit_pts: Decimal | None         # G_net = C_net - P_net
    profit_pct: Decimal | None             # R_profit = 100 * G_net / C_net
    gross_twd: Decimal | None              # A_net = G_net * Q * M
    next_trailing: SpreadTrailingSnapshot  # 推進後的高水位與啟動狀態（無效報價時原樣保留）
    dynamic_trigger_cost: Decimal | None   # 目前有效動態停利／保本對應平倉淨成本上限
    short_spread_ticks: int | None = None
    long_spread_ticks: int | None = None
    combo_spread_ticks: int | None = None
    leg_skew_ms: float | None = None


def validate_credit_spread_pair(
    short_inst: InstrumentSpec,
    long_inst: InstrumentSpec,
    entry_short_price: Decimal,
    entry_long_price: Decimal,
) -> tuple[SpreadStrategyType, Decimal]:
    """
    嚴格驗證是否為合法「賣近買遠垂直價差」(T21)。
    通過回傳 `(strategy_type, strike_width)`，否則拋出 `ValueError`。
    """
    if short_inst.product_code.upper() != "TXO" or long_inst.product_code.upper() != "TXO":
        raise ValueError("v2.0 垂直價差僅支援臺指選擇權 TXO 商品")
    if short_inst.contract_key == long_inst.contract_key:
        raise ValueError("賣腳與買腳不可為同一契約")
    if short_inst.expiry_date != long_inst.expiry_date:
        raise ValueError(
            f"垂直價差雙腳必須為同一到期日（賣腳={short_inst.expiry_date}，買腳={long_inst.expiry_date}）"
        )
    if short_inst.right is None or long_inst.right is None or short_inst.right != long_inst.right:
        raise ValueError("垂直價差雙腳必須為同一權別（同為 Call 或同為 Put）")
    if short_inst.strike is None or long_inst.strike is None:
        raise ValueError("缺少選擇權履約價規格")

    if short_inst.right == OptionRight.CALL:
        if not (short_inst.strike < long_inst.strike):
            raise ValueError(
                f"Bear Call Spread 須滿足賣近買遠 K_S < K_L（目前賣腳={short_inst.strike}，買腳={long_inst.strike}）"
            )
        strategy = SpreadStrategyType.BEAR_CALL_SPREAD
        width = long_inst.strike - short_inst.strike
    else:
        if not (short_inst.strike > long_inst.strike):
            raise ValueError(
                f"Bull Put Spread 須滿足賣近買遠 K_S > K_L（目前賣腳={short_inst.strike}，買腳={long_inst.strike}）"
            )
        strategy = SpreadStrategyType.BULL_PUT_SPREAD
        width = short_inst.strike - long_inst.strike

    net_credit = entry_short_price - entry_long_price
    if not net_credit.is_finite() or net_credit <= Decimal("0"):
        raise ValueError(
            f"賣近買遠垂直價差之開倉淨收權利金 C_S - C_L 必須為正數（目前 {entry_short_price} - {entry_long_price} = {net_credit}）"
        )
    if net_credit >= width:
        raise ValueError(f"開倉淨收權利金 {net_credit} 不應大於等於履約價寬度 {width}")
    return strategy, width


def step_net_price_ticks(net_price: Decimal, ticks: int, direction: int, schedule: str = "TXO_STD") -> Decimal:
    """
    對複式淨價（可正、零、負）執行合法價梯進位。
    在零點附近以 0.1 最小跳動步進，其餘依絕對值對應 `TXO_STD` 級距。
    """
    if ticks == 0:
        return net_price
    if direction not in (1, -1):
        raise ValueError("direction 僅允許 +1 或 -1")
    cur = net_price
    for _ in range(ticks):
        abs_p = abs(cur)
        if abs_p < Decimal("10"):
            step = Decimal("0.1")
        elif abs_p < Decimal("50"):
            step = Decimal("0.5")
        elif abs_p < Decimal("500"):
            step = Decimal("1")
        elif abs_p < Decimal("1000"):
            step = Decimal("5")
        else:
            step = Decimal("10")
        # 若剛好位於跨級距邊界且往零收斂，採用較小級距
        if direction == -1 and cur > Decimal("0") and cur in (Decimal("10"), Decimal("50"), Decimal("500"), Decimal("1000")):
            cur = step_ticks(cur, 1, -1, schedule)
        elif direction == 1 and cur < Decimal("0") and abs_p in (Decimal("10"), Decimal("50"), Decimal("500"), Decimal("1000")):
            cur = -step_ticks(abs_p, 1, -1, schedule)
        else:
            cur = cur + Decimal(direction) * step
    return cur


def validate_spread_quotes(
    short_book: BookQuote | None,
    long_book: BookQuote | None,
    *,
    short_inst: InstrumentSpec,
    long_inst: InstrumentSpec,
    now_utc: datetime,
    now_mono_ms: float | None,
    max_quote_age_ms: int,
    max_leg_spread_ticks: int,
    max_combo_spread_ticks: int,
    max_leg_skew_ms: int,
) -> SpreadQuoteValidation:
    """
    雙腳五檔品質檢核（SA 4.1 節、驗收 T22）：
    嚴格檢查非試撮、新鮮度、正價正量、無交叉盤、單腳點差、合計點差與兩腳時間差。
    """
    if short_book is None:
        return SpreadQuoteValidation(False, "MISSING_SHORT_QUOTE")
    if long_book is None:
        return SpreadQuoteValidation(False, "MISSING_LONG_QUOTE")
    if short_book.is_simtrade or long_book.is_simtrade:
        return SpreadQuoteValidation(False, "SIMTRADE_QUOTE")

    # 檢查賣腳與買腳雙邊五檔完整性（特別是平倉對手價：賣腳 ask、買腳 bid）
    for tag, bk, inst in (("SHORT", short_book, short_inst), ("LONG", long_book, long_inst)):
        if bk.bid is None or bk.ask is None or bk.bid <= Decimal("0") or bk.ask <= Decimal("0"):
            return SpreadQuoteValidation(False, f"{tag}_MISSING_BOOK_PRICE")
        if bk.bid_qty <= 0 or bk.ask_qty <= 0:
            return SpreadQuoteValidation(False, f"{tag}_ZERO_BOOK_QTY")
        if bk.bid > bk.ask:
            return SpreadQuoteValidation(False, f"{tag}_CROSSED_BOOK")
        if not is_valid_tick(bk.bid, inst.tick_schedule) or not is_valid_tick(bk.ask, inst.tick_schedule):
            return SpreadQuoteValidation(False, f"{tag}_INVALID_TICK")

    now_u = ensure_utc(now_utc)
    for tag, bk in (("SHORT", short_book), ("LONG", long_book)):
        recv_age = (
            (now_mono_ms - bk.received_mono_ms)
            if (now_mono_ms is not None and bk.received_mono_ms > 0)
            else (now_u - ensure_utc(bk.received_at)).total_seconds() * 1000.0
        )
        if recv_age > max_quote_age_ms or recv_age < -5_000.0:
            return SpreadQuoteValidation(False, f"{tag}_QUOTE_STALE_RECV")
        if bk.exchange_ts is not None:
            ex_age = (now_u - ensure_utc(bk.exchange_ts)).total_seconds() * 1000.0
            if ex_age > max_quote_age_ms or ex_age < -5_000.0:
                return SpreadQuoteValidation(False, f"{tag}_QUOTE_STALE_EXCHANGE")

    # 兩腳報價時間差檢查
    ts_s = ensure_utc(short_book.exchange_ts or short_book.received_at)
    ts_l = ensure_utc(long_book.exchange_ts or long_book.received_at)
    skew_ms = abs((ts_s - ts_l).total_seconds() * 1000.0)
    if skew_ms > max_leg_skew_ms:
        return SpreadQuoteValidation(False, "LEG_TIME_SKEW_EXCEEDED", leg_skew_ms=skew_ms)

    assert short_book.bid is not None and short_book.ask is not None
    assert long_book.bid is not None and long_book.ask is not None
    sp_s = count_ticks_between(short_book.bid, short_book.ask, short_inst.tick_schedule)
    sp_l = count_ticks_between(long_book.bid, long_book.ask, long_inst.tick_schedule)
    if sp_s is None or sp_l is None:
        return SpreadQuoteValidation(False, "INVALID_SPREAD_LADDER", leg_skew_ms=skew_ms)
    if sp_s > max_leg_spread_ticks:
        return SpreadQuoteValidation(False, "SHORT_SPREAD_TOO_WIDE", sp_s, sp_l, sp_s + sp_l, skew_ms)
    if sp_l > max_leg_spread_ticks:
        return SpreadQuoteValidation(False, "LONG_SPREAD_TOO_WIDE", sp_s, sp_l, sp_s + sp_l, skew_ms)
    combo_sp = sp_s + sp_l
    if combo_sp > max_combo_spread_ticks:
        return SpreadQuoteValidation(False, "COMBO_SPREAD_TOO_WIDE", sp_s, sp_l, combo_sp, skew_ms)

    return SpreadQuoteValidation(True, None, sp_s, sp_l, combo_sp, skew_ms)


def evaluate_spread_rule(
    rule: SpreadRuleSpec,
    basis: SpreadBasis,
    trailing: SpreadTrailingSnapshot,
    short_book: BookQuote | None,
    long_book: BookQuote | None,
    *,
    short_inst: InstrumentSpec,
    long_inst: InstrumentSpec,
    now_utc: datetime,
    now_mono_ms: float | None = None,
) -> SpreadEvaluationOutcome:
    """
    純函式評估單組賣近買遠垂直價差（SA 4.2–4.3 節、驗收 T22/T23）：
    - 無效報價回傳 `valid_quote=False` 且原樣保留 `trailing`（絕不污染 HWM）。
    - 有效報價依序更新 HWM、保本啟動、移動停利啟動，並按 `HARD_SL > BREAKEVEN_STOP > HARD_TP > TRAILING_TP` 判定命中。
    """
    qv = validate_spread_quotes(
        short_book,
        long_book,
        short_inst=short_inst,
        long_inst=long_inst,
        now_utc=now_utc,
        now_mono_ms=now_mono_ms,
        max_quote_age_ms=rule.max_quote_age_ms,
        max_leg_spread_ticks=rule.max_leg_spread_ticks,
        max_combo_spread_ticks=rule.max_combo_spread_ticks,
        max_leg_skew_ms=rule.max_leg_skew_ms,
    )
    if not qv.valid or short_book is None or long_book is None:
        return SpreadEvaluationOutcome(
            valid_quote=False,
            reject_reason=qv.reject_reason,
            hit_reason=None,
            eval_net_cost=None,
            net_profit_pts=None,
            profit_pct=None,
            gross_twd=None,
            next_trailing=trailing,
            dynamic_trigger_cost=None,
            short_spread_ticks=qv.short_spread_ticks,
            long_spread_ticks=qv.long_spread_ticks,
            combo_spread_ticks=qv.combo_spread_ticks,
            leg_skew_ms=qv.leg_skew_ms,
        )

    assert short_book.ask is not None and long_book.bid is not None
    c_net = basis.entry_net_credit
    p_net = short_book.ask - long_book.bid
    g_net = c_net - p_net
    r_profit = (Decimal("100") * g_net) / c_net
    a_net = g_net * Decimal(basis.allocated_qty) * basis.multiplier

    # 1. 推進單調高水位 (HWM)
    new_hwm = g_net if trailing.hwm_profit_pts is None else max(trailing.hwm_profit_pts, g_net)
    new_lowest_cost = c_net - new_hwm

    # 2. 檢查移動保本啟動（一旦啟動則鎖定為 True）
    be_armed = trailing.breakeven_armed
    if rule.breakeven_activate_pct is not None and not be_armed:
        be_act_pts = (c_net * rule.breakeven_activate_pct) / Decimal("100")
        if new_hwm >= be_act_pts:
            be_armed = True

    # 3. 檢查啟動式移動停利啟動（一旦啟動則鎖定為 True）
    tr_armed = trailing.trailing_armed
    if rule.trailing_activate_pct is not None and not tr_armed:
        tr_act_pts = (c_net * rule.trailing_activate_pct) / Decimal("100")
        if new_hwm >= tr_act_pts:
            tr_armed = True

    next_trailing = SpreadTrailingSnapshot(
        hwm_profit_pts=new_hwm,
        lowest_close_cost=new_lowest_cost,
        breakeven_armed=be_armed,
        trailing_armed=tr_armed,
    )

    # 計算目前動態保護線對應之平倉淨成本上限（供前端 P02/P03 顯示）
    dynamic_trigger_cost: Decimal | None = None
    be_off = rule.breakeven_offset_pts if rule.breakeven_offset_pts is not None else Decimal("0")
    drawback_pts: Decimal | None = None
    if rule.trailing_drawback_pts is not None:
        drawback_pts = rule.trailing_drawback_pts
    elif rule.trailing_drawback_pct is not None:
        drawback_pts = (c_net * rule.trailing_drawback_pct) / Decimal("100")

    if tr_armed and drawback_pts is not None:
        # 移動停利對應的平倉淨成本上限 = P_min + drawback
        dynamic_trigger_cost = new_lowest_cost + drawback_pts
    elif be_armed:
        dynamic_trigger_cost = c_net - be_off

    # 4. 依嚴格優先序判定命中（HARD_SL > BREAKEVEN_STOP > HARD_TP > TRAILING_TP）
    hit: SpreadTriggerReason | None = None

    # 4.1 固定硬停損
    sl_hit = False
    if rule.hard_sl_pct_of_credit is not None:
        sl_pts = (c_net * rule.hard_sl_pct_of_credit) / Decimal("100")
        if g_net <= -sl_pts:
            sl_hit = True
    if rule.hard_sl_twd is not None and a_net <= -rule.hard_sl_twd:
        sl_hit = True
    if sl_hit:
        hit = SpreadTriggerReason.HARD_SL

    # 4.2 移動保本
    if hit is None and be_armed and g_net <= be_off:
        hit = SpreadTriggerReason.BREAKEVEN_STOP

    # 4.3 獲利封頂直接停利
    if hit is None and rule.hard_tp_pct_of_credit is not None:
        tp_pts = (c_net * rule.hard_tp_pct_of_credit) / Decimal("100")
        if g_net >= tp_pts:
            hit = SpreadTriggerReason.HARD_TP

    # 4.4 啟動式移動停利
    if hit is None and tr_armed and drawback_pts is not None:
        trail_line_pts = new_hwm - drawback_pts
        if g_net <= trail_line_pts:
            hit = SpreadTriggerReason.TRAILING_TP

    return SpreadEvaluationOutcome(
        valid_quote=True,
        reject_reason=None,
        hit_reason=hit,
        eval_net_cost=p_net,
        net_profit_pts=g_net,
        profit_pct=r_profit,
        gross_twd=a_net,
        next_trailing=next_trailing,
        dynamic_trigger_cost=dynamic_trigger_cost,
        short_spread_ticks=qv.short_spread_ticks,
        long_spread_ticks=qv.long_spread_ticks,
        combo_spread_ticks=qv.combo_spread_ticks,
        leg_skew_ms=qv.leg_skew_ms,
    )


@dataclass(slots=True)
class _SpreadConfirmMemory:
    last_pair_fingerprint: str = ""
    current_reason: SpreadTriggerReason | None = None
    hits: deque[tuple[float, Decimal]] = field(default_factory=deque)


class SpreadConfirmationTracker:
    """
    垂直價差連續 N 筆「不同且有效」雙腳組合五檔命中追蹤器（防夜盤單筆毛刺洗盤）。
    """

    def __init__(self) -> None:
        self._mem: dict[str, _SpreadConfirmMemory] = {}

    def reset(self, activation_id: str) -> None:
        self._mem.pop(activation_id, None)

    def current_count(self, activation_id: str) -> int:
        m = self._mem.get(activation_id)
        return len(m.hits) if m else 0

    def push(
        self,
        *,
        activation_id: str,
        rule: SpreadRuleSpec,
        short_book: BookQuote | None,
        long_book: BookQuote | None,
        outcome: SpreadEvaluationOutcome,
        event_mono_ms: float,
    ) -> tuple[SpreadTriggerReason | None, int]:
        mem = self._mem.setdefault(activation_id, _SpreadConfirmMemory())
        if not outcome.valid_quote or outcome.hit_reason is None or outcome.eval_net_cost is None:
            # 無效報價或未達門檻：立即清空連續計數
            mem.hits.clear()
            mem.current_reason = None
            return None, 0

        fp = f"{short_book.quote_id if short_book else ''}|{long_book.quote_id if long_book else ''}"
        if fp == mem.last_pair_fingerprint:
            # 同一對五檔重複進入：不重複計次，也不清空
            return None, len(mem.hits)
        mem.last_pair_fingerprint = fp

        # 移除超出確認時間窗的舊事件
        cutoff = event_mono_ms - float(rule.confirm_window_ms)
        while mem.hits and mem.hits[0][0] < cutoff:
            mem.hits.popleft()

        if mem.current_reason != outcome.hit_reason:
            mem.hits.clear()
            mem.current_reason = outcome.hit_reason

        mem.hits.append((event_mono_ms, outcome.eval_net_cost))
        cnt = len(mem.hits)
        if cnt >= rule.confirm_events:
            confirmed = outcome.hit_reason
            mem.hits.clear()
            mem.current_reason = None
            return confirmed, cnt
        return None, cnt
