"""
嚴格 YAML v1 設定契約與規則驗證模組 (Strict YAML & Pydantic v2 Validator)。

完全落實 SD 第 4 節與驗收案例 T05：
1. YAML 載入器：
   - 檔案上限 `256 KiB`（262,144 bytes）。
   - 採用客製 `StrictSafeLoader`：禁止重複鍵、禁止自訂標籤 (`!tag`)、禁止 YAML 別名與錨點 (`&anchor` / `*alias`)。
2. Pydantic v2 驗證：
   - 全模型 `extra="forbid"`，所有欄位必填，僅明訂欄位允許 `null`。
   - `DEMO` 帳戶別名僅允許於離線 `REPLAY` 模式使用。
   - `stale_ms > poll_ms + timeout_ms`。
   - `execution` 僅允許 `LMT`、`IOC`、`Cover`、`auto_resubmit=False`。
   - `rules`：ID 唯一、`GROUPED` 僅告警、`stop_loss` 與 `take_profit` 不得同時為 `null`、
     `ALL` 時 `quantity` 必為 `null`、`FIXED` 時 `quantity` 必為正整數且不超過 `max_order_qty`、
     `confirm_events` 限 1–20 筆。
   - `groups`：同一部位 `(contract_key, side)` 不得重複加入群組；有效群組成員不可同時綁定獨立自動平倉規則。
3. 安全匯出：`export_safe_yaml()` 移除所有機敏資訊並強制將所有規則設為 `enabled: false`。
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from shioaji_guard.domain.enums import (
    AlertSeverity,
    Classification,
    EnvironmentMode,
    MetricType,
    QuantityMode,
    SessionKind,
    Side,
    SpreadCostSource,
    SpreadStrategyType,
)

MAX_YAML_BYTES = 256 * 1024  # 256 KiB 上限


class ConfigValidationError(Exception):
    """設定檔或規則匯入驗證失敗例外（含逐欄錯誤清單）。"""

    def __init__(self, message: str, field_errors: list[dict[str, str]] | None = None) -> None:
        super().__init__(message)
        self.field_errors = field_errors or []


class _StrictSafeLoader(yaml.SafeLoader):
    """客製安全 YAML Loader：拒絕重複鍵、拒絕錨點與別名、拒絕自訂標籤。"""

    def compose_node(self, parent: Any, index: Any) -> Any:
        # 禁止 YAML 別名 (*alias) 與錨點 (&anchor)
        if self.check_event(yaml.AliasEvent):
            raise ConfigValidationError("安全原則禁止使用 YAML 別名 (*alias)")
        node = super().compose_node(parent, index)
        if getattr(node, "anchor", None):
            raise ConfigValidationError("安全原則禁止使用 YAML 錨點 (&anchor)")
        return node


def _construct_strict_mapping(loader: _StrictSafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ConfigValidationError(f"YAML 偵測到重複鍵：{key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_strict_mapping,
)


def parse_strict_yaml(raw_text: str) -> dict[str, Any]:
    """嚴格解析 YAML 文字（上限 256 KiB、無重複鍵、無別名／錨點／自訂標籤）。"""
    encoded = raw_text.encode("utf-8")
    if len(encoded) > MAX_YAML_BYTES:
        raise ConfigValidationError(f"YAML 檔案大小 {len(encoded)} bytes 超過上限 {MAX_YAML_BYTES} bytes (256 KiB)")
    # 檢查是否含錨點語法（yaml.SafeLoader 在 compose 階段可能已消掉 anchor 屬性，用事件流雙重檢查）
    try:
        for ev in yaml.parse(raw_text, Loader=yaml.SafeLoader):
            if isinstance(ev, yaml.AliasEvent):
                raise ConfigValidationError("安全原則禁止使用 YAML 別名 (*alias)")
            if getattr(ev, "anchor", None) is not None:
                raise ConfigValidationError("安全原則禁止使用 YAML 錨點 (&anchor)")
            tag = getattr(ev, "tag", None)
            if tag and not str(tag).startswith("tag:yaml.org,2002:"):
                raise ConfigValidationError(f"安全原則禁止自訂 YAML 標籤：{tag}")
        data = yaml.load(raw_text, Loader=_StrictSafeLoader)
    except ConfigValidationError:
        raise
    except yaml.YAMLError as exc:
        raise ConfigValidationError(f"YAML 語法錯誤：{exc}") from exc

    if not isinstance(data, dict):
        raise ConfigValidationError("YAML 根節點必須為物件 (mapping)")
    return data


def _parse_positive_decimal_str(val: Any, field_name: str) -> Decimal | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, str):
        raise ValueError(f"{field_name} 必須為正十進位字串或 null（禁止浮點數）")
    try:
        dec = Decimal(val.strip())
    except InvalidOperation as exc:
        raise ValueError(f"{field_name} 無法解析為十進位數字：{val!r}") from exc
    if not dec.is_finite() or dec <= Decimal("0"):
        raise ValueError(f"{field_name} 必須為嚴格正數：{val!r}")
    return dec


def _parse_non_negative_decimal_str(val: Any, field_name: str) -> Decimal | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, str):
        raise ValueError(f"{field_name} 必須為非負十進位字串或 null（禁止浮點數）")
    try:
        dec = Decimal(val.strip())
    except InvalidOperation as exc:
        raise ValueError(f"{field_name} 無法解析為十進位數字：{val!r}") from exc
    if not dec.is_finite() or dec < Decimal("0"):
        raise ValueError(f"{field_name} 必須為非負數：{val!r}")
    return dec


class _StrictBase(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AccountBinding(_StrictBase):
    """主機白名單帳戶對應（前端與規則匯入不可變更）。"""

    alias: str = Field(min_length=1)
    broker_id: str = Field(min_length=1)
    account_id: str = Field(min_length=1)
    allowed_products: list[str] = Field(min_length=1)


class PollConfig(_StrictBase):
    """帳務、部位與委託輪詢參數（stale 必大於 poll + timeout）。"""

    position_poll_ms: int = Field(gt=0)
    margin_poll_ms: int = Field(gt=0)
    query_timeout_ms: int = Field(gt=0)
    position_stale_ms: int = Field(gt=0)
    margin_stale_ms: int = Field(gt=0)
    read_retry_delays_s: list[int] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_stale(self) -> PollConfig:
        if self.position_stale_ms <= self.position_poll_ms + self.query_timeout_ms:
            raise ValueError("position_stale_ms 必須大於 position_poll_ms + query_timeout_ms")
        if self.margin_stale_ms <= self.margin_poll_ms + self.query_timeout_ms:
            raise ValueError("margin_stale_ms 必須大於 margin_poll_ms + query_timeout_ms")
        if any(d <= 0 for d in self.read_retry_delays_s):
            raise ValueError("read_retry_delays_s 內所有重試秒數必須為正整數")
        return self


class RetentionConfig(_StrictBase):
    """系統日誌、交易稽核與備份保留日數（1–3650）。"""

    system_log_days: int = Field(ge=1, le=3650)
    audit_days: int = Field(ge=1, le=3650)
    backup_days: int = Field(ge=1, le=3650)


class ExecutionConfig(_StrictBase):
    """唯一合法平倉執行契約（強制 LMT / IOC / Cover / auto_resubmit=false）。"""

    price_type: Literal["LMT"]
    order_type: Literal["IOC"]
    octype: Literal["Cover"]
    auto_resubmit: Literal[False]
    max_order_qty: int = Field(gt=0)
    max_session_orders: int = Field(gt=0)
    max_slippage_ticks: int = Field(ge=0)
    max_spread_ticks: int = Field(ge=0)
    max_quote_age_ms: int = Field(gt=0)
    signal_ttl_ms: int = Field(gt=0)
    order_ack_timeout_ms: int = Field(gt=0)
    reconcile_timeout_ms: int = Field(gt=0)
    expiry_cutoff_buffer_s: int = Field(gt=0)


class GroupMemberConfig(_StrictBase):
    contract_key: str = Field(min_length=1)
    side: Side

    @field_validator("side", mode="before")
    @classmethod
    def _coerce_side(cls, v: Any) -> Side:
        if isinstance(v, Side):
            return v
        if isinstance(v, str):
            return Side(v)
        raise ValueError("side 必須為 LONG 或 SHORT")


class ProtectionGroupConfig(_StrictBase):
    id: str = Field(min_length=1)
    purpose: str = Field(min_length=1)
    members: list[GroupMemberConfig] = Field(min_length=1)


class RuleConfigItem(_StrictBase):
    """單一平倉或告警規則設定契約（SD 第 4 節）。"""

    id: str = Field(min_length=1)
    contract_key: str = Field(min_length=1)
    side: Side
    classification: Classification
    session: SessionKind
    metric: MetricType
    stop_loss: str | None
    take_profit: str | None
    quantity_mode: QuantityMode
    quantity: int | None
    confirm_events: int = Field(ge=1, le=20)
    confirm_window_ms: int = Field(gt=0)
    enabled: bool
    # 期貨移動保本與移動停損／停利選填參數（純十進位字串，單位：點）
    breakeven_activate_pts: str | None = None
    breakeven_offset_pts: str | None = None
    trailing_activate_pts: str | None = None
    trailing_drawback_pts: str | None = None

    @field_validator("side", mode="before")
    @classmethod
    def _v_side(cls, v: Any) -> Side:
        return v if isinstance(v, Side) else Side(v)

    @field_validator("classification", mode="before")
    @classmethod
    def _v_cls(cls, v: Any) -> Classification:
        return v if isinstance(v, Classification) else Classification(v)

    @field_validator("session", mode="before")
    @classmethod
    def _v_sess(cls, v: Any) -> SessionKind:
        sess = v if isinstance(v, SessionKind) else SessionKind(v)
        if sess not in (SessionKind.DAY, SessionKind.NIGHT):
            raise ValueError("rules.session 僅允許 DAY 或 NIGHT")
        return sess

    @field_validator("metric", mode="before")
    @classmethod
    def _v_metric(cls, v: Any) -> MetricType:
        return v if isinstance(v, MetricType) else MetricType(v)

    @field_validator("quantity_mode", mode="before")
    @classmethod
    def _v_qmode(cls, v: Any) -> QuantityMode:
        return v if isinstance(v, QuantityMode) else QuantityMode(v)

    @model_validator(mode="after")
    def _validate_rule_logic(self) -> RuleConfigItem:
        if self.classification == Classification.UNCLASSIFIED:
            raise ValueError("規則分類不得為 UNCLASSIFIED，必須明確指定 INDEPENDENT 或 GROUPED")

        sl = _parse_positive_decimal_str(self.stop_loss, "stop_loss")
        tp = _parse_positive_decimal_str(self.take_profit, "take_profit")
        be_act = _parse_positive_decimal_str(self.breakeven_activate_pts, "breakeven_activate_pts")
        be_off = _parse_non_negative_decimal_str(self.breakeven_offset_pts, "breakeven_offset_pts")
        tr_act = _parse_non_negative_decimal_str(self.trailing_activate_pts, "trailing_activate_pts")
        tr_draw = _parse_positive_decimal_str(self.trailing_drawback_pts, "trailing_drawback_pts")

        if sl is None and tp is None and tr_draw is None:
            raise ValueError("stop_loss 與 take_profit 不得同時為 null（除非啟用移動停損停利 trailing_drawback_pts）")
        if be_off is not None and be_act is None:
            raise ValueError("設定 breakeven_offset_pts 時必須同時設定 breakeven_activate_pts")
        if be_act is not None and be_off is not None and be_off >= be_act:
            raise ValueError("breakeven_offset_pts 必須小於 breakeven_activate_pts")
        if tr_act is not None and tr_draw is None:
            raise ValueError("設定 trailing_activate_pts 時必須同時設定 trailing_drawback_pts")
        if tr_draw is not None and tr_act is None:
            # 預設 0 點啟動（立即移動停損）
            self.trailing_activate_pts = "0"
        if be_act is not None and be_off is None:
            self.breakeven_offset_pts = "0"

        if self.quantity_mode == QuantityMode.ALL:
            if self.quantity is not None:
                raise ValueError("quantity_mode 為 ALL 時，quantity 必須為 null")
        else:
            if self.quantity is None or self.quantity <= 0:
                raise ValueError("quantity_mode 為 FIXED 時，quantity 必須為正整數")

        return self


class AlertsConfig(_StrictBase):
    """帳戶風控告警門檻（null 表不啟用；只發告警，不得啟動全帳戶交易）。"""

    min_available_margin_twd: str | None
    min_risk_indicator_pct: str | None
    account_loss_twd: str | None
    notification_channels: list[str]

    @model_validator(mode="after")
    def _validate_decimals(self) -> AlertsConfig:
        _parse_positive_decimal_str(self.min_available_margin_twd, "min_available_margin_twd")
        _parse_positive_decimal_str(self.min_risk_indicator_pct, "min_risk_indicator_pct")
        _parse_positive_decimal_str(self.account_loss_twd, "account_loss_twd")
        return self


class LoggingSection(_StrictBase):
    dir: str = Field(min_length=1)
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"]
    rotate_daily: bool
    compress: bool


class StorageSection(_StrictBase):
    data_dir: str = Field(min_length=1)
    backup_dir: str = Field(min_length=1)
    min_free_mib: int = Field(gt=0)


class ApiSection(_StrictBase):
    host: str = Field(min_length=1)
    port: int = Field(gt=0, le=65535)
    session_ttl_minutes: int = Field(gt=0, le=720)
    require_https_cookie: bool


class ComboExecutionConfig(_StrictBase):
    """v2.0 垂直價差複式執行全域安全上限（A 方案強制零自動拆腿）。"""

    combo_type: Literal["PriceSpread"] = "PriceSpread"
    price_type: Literal["LMT"] = "LMT"
    order_type: Literal["IOC"] = "IOC"
    octype: Literal["Cover"] = "Cover"
    allow_leg_split_fallback: Literal[False] = False
    max_order_qty: int = Field(default=5, gt=0)
    max_retry_attempts: int = Field(default=3, ge=1, le=5)
    retry_interval_ms: int = Field(default=2000, ge=500, le=10000)
    per_attempt_slippage_ticks: int = Field(default=2, ge=0, le=20)
    max_total_slippage_ticks: int = Field(default=6, ge=0, le=50)
    max_leg_spread_ticks: int = Field(default=5, ge=0)
    max_combo_spread_ticks: int = Field(default=8, ge=0)
    max_leg_skew_ms: int = Field(default=1500, gt=0)

    @model_validator(mode="after")
    def _validate_combo_limits(self) -> ComboExecutionConfig:
        if self.max_total_slippage_ticks < self.per_attempt_slippage_ticks:
            raise ValueError("max_total_slippage_ticks 不可小於 per_attempt_slippage_ticks")
        if self.max_combo_spread_ticks < self.max_leg_spread_ticks:
            raise ValueError("max_combo_spread_ticks 不可小於 max_leg_spread_ticks")
        return self


class TelegramConfig(_StrictBase):
    """v2.0 Telegram Bot 即時通知設定（Token 與 chat_id 僅存 .env，嚴禁寫入 YAML）。"""

    enabled: bool = False
    min_severity: AlertSeverity = AlertSeverity.HIGH
    notify_on_observe_trigger: bool = True
    notify_on_combo_filled: bool = True
    rate_limit_per_minute: int = Field(default=15, ge=1, le=120)
    fallback_to_smtp_on_fail: bool = True

    @field_validator("min_severity", mode="before")
    @classmethod
    def _v_sev(cls, v: Any) -> AlertSeverity:
        return v if isinstance(v, AlertSeverity) else AlertSeverity(v)


class SpreadGroupConfigItem(_StrictBase):
    """v2.0 垂直價差群組定義（可供安全匯出／跨機重建硬持久化配對）。"""

    spread_id: str = Field(min_length=1)
    label: str = Field(min_length=1)
    strategy_type: SpreadStrategyType
    short_contract_key: str = Field(min_length=1)
    long_contract_key: str = Field(min_length=1)
    allocated_qty: int = Field(gt=0)
    entry_short_price: str = Field(min_length=1)
    entry_long_price: str = Field(min_length=1)
    cost_source: SpreadCostSource = SpreadCostSource.OPERATOR_CONFIRMED

    @field_validator("strategy_type", mode="before")
    @classmethod
    def _v_st(cls, v: Any) -> SpreadStrategyType:
        return v if isinstance(v, SpreadStrategyType) else SpreadStrategyType(v)

    @field_validator("cost_source", mode="before")
    @classmethod
    def _v_cs(cls, v: Any) -> SpreadCostSource:
        return v if isinstance(v, SpreadCostSource) else SpreadCostSource(v)

    @model_validator(mode="after")
    def _validate_prices(self) -> SpreadGroupConfigItem:
        cs = _parse_positive_decimal_str(self.entry_short_price, "entry_short_price")
        cl = _parse_positive_decimal_str(self.entry_long_price, "entry_long_price")
        assert cs is not None and cl is not None
        if cs - cl <= Decimal("0"):
            raise ValueError("賣近買遠垂直價差之開倉淨收權利金 (entry_short_price - entry_long_price) 必須嚴格為正")
        if self.short_contract_key == self.long_contract_key:
            raise ValueError("賣腳與買腳不可為同一契約")
        return self


class SpreadRuleConfigItem(_StrictBase):
    """v2.0 賣近買遠垂直價差之固定停損／封頂停利／移動保本／移動停利規則契約。"""

    id: str = Field(min_length=1)
    spread_id: str = Field(min_length=1)
    session: SessionKind
    quantity_mode: QuantityMode = QuantityMode.ALL
    quantity: int | None = None
    hard_sl_pct_of_credit: str | None = None
    hard_sl_twd: str | None = None
    hard_tp_pct_of_credit: str | None = None
    breakeven_activate_pct: str | None = None
    breakeven_offset_pts: str | None = None
    trailing_activate_pct: str | None = None
    trailing_drawback_pts: str | None = None
    trailing_drawback_pct: str | None = None
    confirm_events: int = Field(default=2, ge=1, le=20)
    confirm_window_ms: int = Field(default=5000, gt=0)
    enabled: bool = False

    @field_validator("session", mode="before")
    @classmethod
    def _v_sess(cls, v: Any) -> SessionKind:
        sess = v if isinstance(v, SessionKind) else SessionKind(v)
        if sess not in (SessionKind.DAY, SessionKind.NIGHT):
            raise ValueError("spread_rules.session 僅允許 DAY 或 NIGHT")
        return sess

    @field_validator("quantity_mode", mode="before")
    @classmethod
    def _v_qm(cls, v: Any) -> QuantityMode:
        return v if isinstance(v, QuantityMode) else QuantityMode(v)

    @model_validator(mode="after")
    def _validate_spread_rule(self) -> SpreadRuleConfigItem:
        sl_pct = _parse_positive_decimal_str(self.hard_sl_pct_of_credit, "hard_sl_pct_of_credit")
        sl_twd = _parse_positive_decimal_str(self.hard_sl_twd, "hard_sl_twd")
        tp_pct = _parse_positive_decimal_str(self.hard_tp_pct_of_credit, "hard_tp_pct_of_credit")
        be_act = _parse_positive_decimal_str(self.breakeven_activate_pct, "breakeven_activate_pct")
        be_off = _parse_non_negative_decimal_str(self.breakeven_offset_pts, "breakeven_offset_pts")
        tr_act = _parse_positive_decimal_str(self.trailing_activate_pct, "trailing_activate_pct")
        tr_pts = _parse_positive_decimal_str(self.trailing_drawback_pts, "trailing_drawback_pts")
        tr_pct = _parse_positive_decimal_str(self.trailing_drawback_pct, "trailing_drawback_pct")

        if sl_pct is None and sl_twd is None and tp_pct is None and tr_act is None and be_act is None:
            raise ValueError("垂直價差規則至少須設定一項停損、停利、保本或移動停利條件")
        if tp_pct is not None and tp_pct > Decimal("100"):
            raise ValueError("hard_tp_pct_of_credit 不可大於 100%")
        if be_act is not None and be_act >= Decimal("100"):
            raise ValueError("breakeven_activate_pct 必須小於 100%")
        if tr_act is not None:
            if tr_pts is None and tr_pct is None:
                raise ValueError("設定 trailing_activate_pct 時，必須指定 trailing_drawback_pts 或 trailing_drawback_pct")
            if tr_pts is not None and tr_pct is not None:
                raise ValueError("trailing_drawback_pts 與 trailing_drawback_pct 僅能二選一")
            if be_act is not None and tr_act < be_act:
                raise ValueError("trailing_activate_pct 不可小於 breakeven_activate_pct")
        elif tr_pts is not None or tr_pct is not None:
            raise ValueError("設定移動回吐參數時必須同時提供 trailing_activate_pct")
        if be_off is not None and be_act is None:
            raise ValueError("設定 breakeven_offset_pts 時必須同時提供 breakeven_activate_pct")

        if self.quantity_mode == QuantityMode.ALL:
            if self.quantity is not None:
                raise ValueError("quantity_mode 為 ALL 時，quantity 必須為 null")
        else:
            if self.quantity is None or self.quantity <= 0:
                raise ValueError("quantity_mode 為 FIXED 時，quantity 必須為正整數")
        return self


class InstanceConfig(_StrictBase):
    """v3.0 單一實例識別、介面主題與檔案／埠號隔離契約（FR16 / SD v3.0 第 4 節）。"""

    instance_id: str = Field(min_length=1, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
    display_name: str = Field(min_length=1)
    ui_theme_color: str = Field(default="#B91C1C", pattern=r"^#[0-9A-Fa-f]{6}$")
    bind_host: str | None = None
    bind_port: int | None = Field(default=None, gt=0, le=65535)
    db_path: str | None = None
    lock_file: str | None = None


class BrokerSection(_StrictBase):
    """v3.0 券商 Adapter 動態選擇契約（機密與密碼嚴禁寫入 YAML，僅由對應 .env 注入）。"""

    type: Literal["sinopac", "kgi", "replay"]
    account_alias: str | None = None
    env_file: str | None = None
    lib_cg_crypt_path: str | None = None


class GuardConfig(_StrictBase):
    """多券商期權帳務與自動平倉系統完整設定契約（向下相容 v1.0 / v2.0 / v3.0）。"""

    schema_version: Literal["1.0", "3.0"]
    environment: EnvironmentMode
    account_alias: str = Field(min_length=1)
    allow_live: bool
    accounts: list[AccountBinding] = Field(min_length=1)
    poll: PollConfig
    retention: RetentionConfig
    execution: ExecutionConfig
    groups: list[ProtectionGroupConfig]
    rules: list[RuleConfigItem]
    alerts: AlertsConfig
    logging: LoggingSection
    storage: StorageSection
    api: ApiSection
    # v2.0 垂直價差與 Telegram 擴充區塊（維持選用預設值，100% 向下相容 v1.0 設定檔）
    combo_execution: ComboExecutionConfig = Field(default_factory=ComboExecutionConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    spread_groups: list[SpreadGroupConfigItem] = Field(default_factory=list)
    spread_rules: list[SpreadRuleConfigItem] = Field(default_factory=list)
    # v3.0 多實例與多券商擴充區塊（維持選用預設值，100% 向下相容 v1.0/v2.0 設定檔）
    instance: InstanceConfig | None = None
    broker: BrokerSection | None = None

    @field_validator("environment", mode="before")
    @classmethod
    def _v_env(cls, v: Any) -> EnvironmentMode:
        return v if isinstance(v, EnvironmentMode) else EnvironmentMode(v)

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> GuardConfig:
        # 1. DEMO 別名僅允許離線 REPLAY 模式
        if self.account_alias.upper() == "DEMO" and self.environment != EnvironmentMode.REPLAY:
            raise ValueError("DEMO 帳戶別名僅允許於離線 REPLAY 模式使用")

        # 2. 驗證 account_alias 必須存在於主機白名單
        alias_map = {a.alias: a for a in self.accounts}
        if self.account_alias not in alias_map:
            raise ValueError(f"指定的 account_alias={self.account_alias!r} 不在主機 accounts 白名單中")

        # 3. LIVE 環境必須明確開啟 allow_live=True
        if self.environment == EnvironmentMode.LIVE and not self.allow_live:
            raise ValueError("environment=LIVE 需要主機設定明確允許 allow_live=true")

        # 4. 群組成員防重
        seen_members: set[tuple[str, Side]] = set()
        for grp in self.groups:
            for m in grp.members:
                key = (m.contract_key, m.side)
                if key in seen_members:
                    raise ValueError(f"部位 {m.contract_key}/{m.side.value} 不得重複加入多個保護群組")
                seen_members.add(key)

        # 5. 規則 ID 唯一、FIXED 不超單筆上限、群組成員不可同時指定為 INDEPENDENT 自動平倉
        seen_rule_ids: set[str] = set()
        for r in self.rules:
            if r.id in seen_rule_ids:
                raise ValueError(f"規則 id 重複：{r.id!r}")
            seen_rule_ids.add(r.id)
            if r.quantity is not None and r.quantity > self.execution.max_order_qty:
                raise ValueError(
                    f"規則 {r.id} 的固定口數 {r.quantity} 超過系統單筆上限 {self.execution.max_order_qty}"
                )
            if (r.contract_key, r.side) in seen_members and r.classification == Classification.INDEPENDENT:
                raise ValueError(
                    f"部位 {r.contract_key}/{r.side.value} 已屬保護群組，禁止同時設定為 INDEPENDENT 自動平倉規則"
                )

        # 6. v3.0 broker 區塊一致性檢查：禁止單實例跨券商或別名不一致
        if self.broker is not None:
            if self.broker.account_alias is not None and self.broker.account_alias != self.account_alias:
                raise ValueError(
                    f"broker.account_alias={self.broker.account_alias!r} 必須與頂層 account_alias={self.account_alias!r} 一致"
                )
            if self.environment == EnvironmentMode.REPLAY and self.broker.type != "replay":
                raise ValueError("environment=REPLAY 時 broker.type 必須為 'replay'（或省略）")
            if self.environment != EnvironmentMode.REPLAY and self.broker.type == "replay":
                raise ValueError("broker.type='replay' 僅允許於 environment=REPLAY 使用")
        return self

    def resolved_broker_type(self) -> str:
        """回傳有效券商類型：'sinopac' | 'kgi' | 'replay'。"""
        if self.broker is not None:
            return self.broker.type
        return "replay" if self.environment == EnvironmentMode.REPLAY else "sinopac"

    def resolved_instance(self) -> InstanceConfig:
        """回傳有效實例識別資訊（v1/v2 舊設定自動推導預設識別色與代號）。"""
        if self.instance is not None:
            return self.instance
        btype = self.resolved_broker_type()
        safe_alias = "".join(c if c.isalnum() or c in "-_" else "_" for c in self.account_alias.lower())
        default_color = "#B91C1C" if btype == "sinopac" else ("#1D4ED8" if btype == "kgi" else "#334155")
        default_name = {
            "sinopac": f"永豐 {self.account_alias}",
            "kgi": f"凱基 {self.account_alias}",
            "replay": f"回放展示 {self.account_alias}",
        }.get(btype, self.account_alias)
        return InstanceConfig(
            instance_id=f"{btype}_{safe_alias}",
            display_name=default_name,
            ui_theme_color=default_color,
            bind_host=self.api.host,
            bind_port=self.api.port,
        )

    def effective_host(self) -> str:
        if self.instance and self.instance.bind_host:
            return self.instance.bind_host
        return self.api.host

    def effective_port(self) -> int:
        if self.instance and self.instance.bind_port:
            return self.instance.bind_port
        return self.api.port

    def selected_account(self) -> AccountBinding:
        for a in self.accounts:
            if a.alias == self.account_alias:
                return a
        raise ConfigValidationError(f"找不到指定帳戶別名：{self.account_alias}")

    def db_path(self) -> Path:
        """SD 第 3 節 & v3.0 FR16：每個實例、環境與帳戶使用完全獨立之 SQLite WAL 檔案。"""
        if self.instance and self.instance.db_path:
            return Path(self.instance.db_path)
        safe_alias = "".join(c if c.isalnum() or c in "-_" else "_" for c in self.account_alias.lower())
        return Path(self.storage.data_dir) / f"{self.environment.value.lower()}_{safe_alias}.db"

    def lock_path(self) -> Path:
        if self.instance and self.instance.lock_file:
            return Path(self.instance.lock_file)
        safe_alias = "".join(c if c.isalnum() or c in "-_" else "_" for c in self.account_alias.lower())
        return Path(self.storage.data_dir) / f"{self.environment.value.lower()}_{safe_alias}.lock"

    def db_lock_path(self) -> Path:
        """資料庫路徑專屬互斥鎖（FR16 / T34：防止兩實例誤設同一個 SQLite DB）。"""
        dbp = self.db_path().resolve()
        return dbp.with_name(f".{dbp.name}.db.lock")

    def port_lock_path(self) -> Path:
        """本機綁定埠號互斥鎖（FR16 / T34：防止兩實例誤設同一個 Port）。"""
        host_slug = "".join(c if c.isalnum() else "_" for c in self.effective_host())
        return Path(self.storage.data_dir) / f".port_{host_slug}_{self.effective_port()}.lock"

    def config_version_hash(self) -> str:
        canonical = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class RulesImportPayload(_StrictBase):
    """供 P03 / `POST /api/v1/rules/import` 匯入草稿規則與群組之 YAML 契約（不得變更環境／權限）。"""

    schema_version: Literal["1.0"]
    groups: list[ProtectionGroupConfig] = Field(default_factory=list)
    rules: list[RuleConfigItem] = Field(default_factory=list)
    spread_groups: list[SpreadGroupConfigItem] = Field(default_factory=list)
    spread_rules: list[SpreadRuleConfigItem] = Field(default_factory=list)


def load_config_file(path: str | Path) -> GuardConfig:
    """從磁碟載入並嚴格驗證主設定檔。"""
    p = Path(path)
    if not p.exists():
        raise ConfigValidationError(f"找不到設定檔：{p}")
    raw = p.read_text(encoding="utf-8")
    data = parse_strict_yaml(raw)
    try:
        return GuardConfig.model_validate(data)
    except Exception as exc:
        field_errors = _extract_pydantic_errors(exc)
        raise ConfigValidationError(f"設定驗證失敗：{exc}", field_errors=field_errors) from exc


def parse_rules_import_yaml(raw_yaml: str) -> RulesImportPayload:
    """解析規則匯入 YAML（僅產生草稿，絕不提升權限或直接啟用下單）。"""
    data = parse_strict_yaml(raw_yaml)
    try:
        return RulesImportPayload.model_validate(data)
    except Exception as exc:
        field_errors = _extract_pydantic_errors(exc)
        raise ConfigValidationError(f"規則匯入驗證失敗：{exc}", field_errors=field_errors) from exc


def export_safe_rules_yaml(
    rules: list[dict[str, Any]],
    groups: list[dict[str, Any]] | None = None,
    spread_groups: list[dict[str, Any]] | None = None,
    spread_rules: list[dict[str, Any]] | None = None,
) -> str:
    """
    SD 第 4 節安全匯出：不含任何機敏或環境權限欄位，且強制令所有單腳與價差規則 `enabled: false`。
    """
    safe_rules = [{**dict(r), "enabled": False} for r in rules]
    safe_spread_rules = [{**dict(r), "enabled": False} for r in (spread_rules or [])]
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "groups": groups or [],
        "rules": safe_rules,
    }
    if spread_groups:
        payload["spread_groups"] = spread_groups
    if safe_spread_rules:
        payload["spread_rules"] = safe_spread_rules
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)


def _extract_pydantic_errors(exc: Exception) -> list[dict[str, str]]:
    if hasattr(exc, "errors"):
        out = []
        for err in exc.errors():  # type: ignore[attr-defined]
            loc = ".".join(str(x) for x in err.get("loc", ()))
            out.append({"field": loc or "__root__", "message": str(err.get("msg", ""))})
        return out
    return [{"field": "__root__", "message": str(exc)}]
