"""
領域不可變資料模型 (Frozen Decimal Domain Models)。

嚴格落實 SD 第 3 節規範：
- 價格、成本、金額與損益一律採用 `Decimal`（由字串建立，絕不使用浮點數四捨五入誤差計算平倉條件）。
- 口數一律為整數 `int`。
- 缺值欄位維持 `None`，絕不轉成零。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from shioaji_guard.domain.enums import (
    AlertSeverity,
    Classification,
    DataStatus,
    EnvironmentMode,
    ExecutionOutcome,
    IntentState,
    MetricType,
    OptionRight,
    QuantityMode,
    RuleState,
    SessionKind,
    Side,
)


def make_position_key(account_alias: str, contract_key: str, side: Side) -> str:
    """
    SD 第 3 節：`position_key = 帳戶 + 真實契約 + 原始多空方向`。
    """
    return f"{account_alias}:{contract_key}:{side.value}"


@dataclass(frozen=True, slots=True)
class AccountIdentity:
    """驗證過後的指定永豐期貨帳戶資訊（敏感帳號對外僅顯示末碼與別名）。"""

    alias: str
    broker_id: str
    account_id: str
    account_mask: str          # 例如 ****1234
    signed: bool = False       # 是否具備有效憑證／簽章權限
    can_trade: bool = False    # 是否允許交易

    @property
    def masked_account_id(self) -> str:
        return self.account_mask


@dataclass(frozen=True, slots=True)
class InstrumentSpec:
    """真實到期商品規格（禁止使用連續月代碼如 TXFR1 / TMFR1）。"""

    contract_key: str               # 唯一鍵，例如 TMF-20261216 或 TXO-20261216-23000-C
    exchange: str                   # TAIFEX
    product_code: str               # TMF / TXO / TXF / MXF ...
    broker_code: str                # 券商代碼，例如 TMFL6 / TXO23000L6
    expiry_date: date               # 實際結算日
    expiry_ts: datetime             # 最後可交易時間 (UTC)
    week_label: str                 # W1/W2/W3/W4/W5/F1..F5/M1
    strike: Decimal | None          # 選擇權履約價；期貨為 None
    right: OptionRight | None       # 選擇權 C/P；期貨為 None
    multiplier: Decimal             # 每點價值 (TMF=10, TXO=50, MXF=50, TXF=200)
    tick_schedule: str              # TMF_STD / TXO_STD / TXF_STD
    lower_limit: Decimal | None = None
    upper_limit: Decimal | None = None
    currency: str = "TWD"
    verified_tradable: bool = True  # 是否通過白名單商品驗證（未驗證僅列示，禁止送單）
    calendar_version: str = "taifex-v1"


@dataclass(frozen=True, slots=True)
class MarginSnapshot:
    """
    帳務與保證金快照（對應 SD 第 2 節帳務欄位字典）。
    所有欄位均保留券商原始值與 `None`（缺值不轉零、不推導替換、不重複扣費稅）。
    """

    snapshot_id: str
    account_alias: str
    trading_day: date
    received_at: datetime
    status: DataStatus
    source: str
    request_id: str
    yesterday_balance: Decimal | None = None
    today_balance: Decimal | None = None
    deposit_withdrawal: Decimal | None = None
    equity: Decimal | None = None                    # 權益數
    equity_amount: Decimal | None = None             # 權益總值（與權益數分開呈現）
    initial_margin: Decimal | None = None            # 原始保證金
    maintenance_margin: Decimal | None = None        # 維持保證金
    available_margin: Decimal | None = None          # 可動用保證金（註明券商出金口徑）
    plus_margin: Decimal | None = None               # 加收保證金
    margin_call: Decimal | None = None               # 追繳金額
    risk_indicator: Decimal | None = None            # 風險指標原值
    risk_indicator_unit_verified: bool = False       # 未確認單位前不套用百分比警示
    future_open_position: Decimal | None = None      # 期貨未平倉損益（券商值）
    future_settle_profitloss: Decimal | None = None  # 期貨平倉損益
    option_open_position: Decimal | None = None      # 選擇權參考未平倉
    option_settle_profitloss: Decimal | None = None  # 選擇權已實現平倉
    fee: Decimal | None = None
    tax: Decimal | None = None
    royalty_revenue_expenditure: Decimal | None = None
    error_message: str | None = None


@dataclass(frozen=True, slots=True)
class PositionItem:
    """
    單一部位列（帳戶 + 真實契約 + 原始多空方向）。
    epoch：從零開新倉、反向或重啟時遞增；revision：僅數量或均價變更時遞增。
    """

    position_key: str
    account_alias: str
    contract_key: str
    broker_code: str
    side: Side
    qty: int
    avg_price: Decimal
    last_price: Decimal | None
    broker_pnl: Decimal | None
    epoch: int
    revision: int
    updated_at: datetime
    position_id_ref: str | None = None        # 券商回傳 id（僅輔助查明細）
    currency: str = "TWD"
    is_special_daytrade: bool = False         # 當沖特殊倉別（僅列示，禁止自動平倉）
    is_unrecognized_combo: bool = False       # 無法辨識組合（僅列示，禁止混加或送單）
    classification: Classification = Classification.UNCLASSIFIED
    group_id: str | None = None
    native_spread_key: str | None = None      # v3.0 FR18：券商原生複式組合鍵（如凱基 spKey）
    native_spread_leg2: str | None = None     # v3.0 FR18：券商原生第二腳資訊摘要


@dataclass(frozen=True, slots=True)
class BookQuote:
    """單筆逐筆五檔與最新成交行情（供純函式評估使用，禁止合併畫面行情計算確認筆數）。"""

    quote_id: str
    contract_key: str
    bid: Decimal | None
    bid_qty: int
    ask: Decimal | None
    ask_qty: int
    last_price: Decimal | None
    exchange_ts: datetime | None
    received_at: datetime
    received_mono_ms: float
    seq: int | None = None
    is_simtrade: bool = False        # 試撮標記（無效，不計入確認筆數）
    fingerprint: str = ""            # 無可靠序號時之內容指紋去重


@dataclass(frozen=True, slots=True)
class RealizedPnlItem:
    """已實現損益明細（FR02 / P01 歷史查詢）。"""

    record_id: str
    trading_day: date
    contract_key: str
    broker_code: str
    side: Side
    qty: int
    entry_price: Decimal | None
    exit_price: Decimal | None
    pnl_twd: Decimal | None
    fee: Decimal | None
    tax: Decimal | None
    source: str
    note: str = ""


@dataclass(frozen=True, slots=True)
class RuleTrailingSnapshot:
    """期貨單腳規則之高水位 (HWM) 與保本／移動停損停利狀態不可變快照。"""

    hwm_profit_pts: Decimal | None = None
    hwm_eval_price: Decimal | None = None
    breakeven_armed: bool = False
    trailing_armed: bool = False


@dataclass(frozen=True, slots=True)
class RuleSpec:
    """不可變規則版本規格（對應 YAML rules 項目與 rule_version 表）。"""

    rule_id: str
    version: int
    contract_key: str
    side: Side
    classification: Classification
    session: SessionKind
    metric: MetricType
    stop_loss: Decimal | None
    take_profit: Decimal | None
    quantity_mode: QuantityMode
    quantity: int | None
    confirm_events: int
    confirm_window_ms: int
    max_slippage_ticks: int
    max_spread_ticks: int
    max_quote_age_ms: int
    max_order_qty: int
    enabled_candidate: bool = False    # 僅表達草稿／候選狀態，絕不能代替授權
    group_id: str | None = None
    # 期貨移動保本與移動停損／停利參數（選填，點數制純 Decimal）
    breakeven_activate_pts: Decimal | None = None
    breakeven_offset_pts: Decimal | None = None
    trailing_activate_pts: Decimal | None = None
    trailing_drawback_pts: Decimal | None = None

    @property
    def has_trailing(self) -> bool:
        return self.breakeven_activate_pts is not None or self.trailing_drawback_pts is not None


@dataclass(frozen=True, slots=True)
class EvaluationBasis:
    """供純函式 evaluate() 使用之部位成本基礎。"""

    position_key: str
    contract_key: str
    side: Side
    qty: int
    avg: Decimal
    multiplier: Decimal
    epoch: int
    revision: int


@dataclass(frozen=True, slots=True)
class EvaluationOutcome:
    """純函式規則估值與單次命中結果。"""

    hit: str | None                    # "SL" / "BREAKEVEN_STOP" / "TP" / "TRAILING_STOP" / None（停損優先）
    eval_price: Decimal | None         # 多單=bid，空單=ask
    points_g: Decimal | None           # d * (P - C)
    percent_r: Decimal | None          # 100 * G / C（成本非正為 None）
    gross_twd: Decimal | None          # G * Q * M（整列估計毛損益）
    order_est_twd: Decimal | None      # 預計平倉部分估計毛損益
    valid_quote: bool
    reject_reason: str | None = None
    spread_ticks: int | None = None
    next_trailing: RuleTrailingSnapshot | None = None
    dynamic_trigger_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class BrokerOrderInfo:
    """券商端委託狀態快照（供在途核對與外部掛單檢查）。"""

    broker_key: str
    account_alias: str
    contract_key: str
    broker_code: str
    action: str                        # "Buy" / "Sell"
    octype: str                        # "Cover" / "New" / "Auto" / ...
    price: Decimal
    qty: int
    filled_qty: int
    cancelled_qty: int
    status: str                        # Submitted / Filled / PartFilled / Cancelled / Failed / ...
    is_owned_by_system: bool
    intent_id: str | None = None
    updated_at: datetime | None = None
    raw_ref: str = ""

    @property
    def remaining_qty(self) -> int:
        return max(0, self.qty - self.filled_qty - self.cancelled_qty)


@dataclass(frozen=True, slots=True)
class FillEvent:
    """單筆成交回報（以 account + trading_day + broker_key + deal_id 唯一去重）。"""

    account_alias: str
    trading_day: date
    broker_key: str
    deal_id: str | None                # 若缺可靠成交識別，進疑義/MANUAL 流程
    contract_key: str
    qty: int
    price: Decimal
    exchange_ts: datetime
    received_at: datetime


@dataclass(frozen=True, slots=True)
class OrderDispatchRequest:
    """唯一送單入口傳給 Adapter 的標準平倉請求（強制 LMT / IOC / Cover）。"""

    intent_id: str
    trace_id: str
    account_alias: str
    contract_key: str
    broker_code: str
    action: str                        # LONG 平倉="Sell", SHORT 平倉="Buy"
    price: Decimal
    qty: int
    price_type: str = "LMT"
    order_type: str = "IOC"
    octype: str = "Cover"


@dataclass(frozen=True, slots=True)
class OrderDispatchResult:
    """Adapter 呼叫券商送單後的立即回傳結果。"""

    accepted: bool
    broker_key: str | None
    status: str
    error_code: str | None = None
    error_message: str | None = None
    uncertain: bool = False            # True 表示網路中斷／逾時／例外，可能已送達券商 -> 進 UNKNOWN


@dataclass(frozen=True, slots=True)
class ClosePreview:
    """P03 規則預覽試算結果（含一次性 30 秒有效 preview_token）。"""

    rule_id: str
    rule_version: int
    position_key: str
    epoch: int
    revision: int
    cost_source: str
    avg_cost: Decimal
    eval_price: Decimal | None
    trigger_sl_price: Decimal | None
    trigger_tp_price: Decimal | None
    gross_twd: Decimal | None
    closeable_qty: int
    planned_qty: int
    limit_price_sl: Decimal | None
    limit_price_tp: Decimal | None
    already_triggered: bool
    block_reasons: tuple[str, ...]
    preview_token: str | None
    token_expires_at: datetime | None
    auth_expires_at: datetime | None
    breakeven_activate_price: Decimal | None = None
    trailing_activate_price: Decimal | None = None
    initial_trailing_stop_price: Decimal | None = None
    observe_mode: bool = False
    warnings: tuple[str, ...] = ()

    @property
    def can_arm(self) -> bool:
        return (not self.already_triggered) and len(self.block_reasons) == 0 and (self.preview_token is not None)

    @property
    def blocking_reasons(self) -> tuple[str, ...]:
        return self.block_reasons


@dataclass(frozen=True, slots=True)
class AlertRecord:
    """系統告警與事件紀錄。"""

    alert_id: str
    trace_id: str
    account_alias: str
    severity: AlertSeverity
    code: str
    contract_key: str | None
    message: str
    created_at: datetime
    acknowledged_at: datetime | None = None
    acknowledged_by: str | None = None
    ack_note: str | None = None
    delivery_state: str = "LOCAL_ONLY"
    attempts: int = 0
