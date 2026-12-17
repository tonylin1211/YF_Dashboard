"""
SQLAlchemy 2.0 領域持久化資料表模型 (SQLite WAL Schema)。

嚴格對應 SD 第 3 節 12 張資料表與全部唯一性約束：
- 所有金額與報價以十進位字串保存（由 Python Decimal 運算，絕不做 SQL 字串排序）。
- 所有時間以 UTC 微秒整數 (`_us`) 保存。
- `activation` 對有效狀態 (`ARMED`, `TRIGGERED`) 之 `position_key` 建立唯一部分索引，防止同部位雙重授權。
- `close_intent` 對 `activation_id` 設 UNIQUE 約束，確保一次授權至多產生一個平倉意圖（驗收 T09）。
- `broker_order` 對 `intent_id` 設 UNIQUE，且 `(account_alias, trading_day, broker_key)` 設唯一部分索引。
- `fill` 對 `(account_alias, trading_day, broker_key, deal_id)` 設 UNIQUE 防止成交重複累加（驗收 T12）。
"""

from __future__ import annotations

from sqlalchemy import (
    Boolean,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class InstrumentRow(Base):
    __tablename__ = "instrument"

    contract_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)
    product_code: Mapped[str] = mapped_column(String(16), nullable=False)
    broker_code: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    expiry_date: Mapped[str] = mapped_column(String(16), nullable=False)
    expiry_ts_us: Mapped[int] = mapped_column(Integer, nullable=False)
    week_label: Mapped[str] = mapped_column(String(16), nullable=False)
    strike: Mapped[str | None] = mapped_column(String(32), nullable=True)
    right: Mapped[str | None] = mapped_column(String(4), nullable=True)
    multiplier: Mapped[str] = mapped_column(String(32), nullable=False)
    tick_schedule: Mapped[str] = mapped_column(String(32), nullable=False)
    lower_limit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    upper_limit: Mapped[str | None] = mapped_column(String(32), nullable=True)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="TWD")
    verified_tradable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    calendar_version: Mapped[str] = mapped_column(String(32), nullable=False)


class AccountSnapshotRow(Base):
    __tablename__ = "account_snapshot"
    __table_args__ = (Index("ix_account_snapshot_acc_ts", "account_alias", "received_at_us"),)

    snapshot_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    trading_day: Mapped[str] = mapped_column(String(16), nullable=False)
    received_at_us: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)


class PositionSnapshotRow(Base):
    __tablename__ = "position_snapshot"
    __table_args__ = (Index("ix_position_snapshot_acc_ts", "account_alias", "received_at_us"),)

    batch_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    trading_day: Mapped[str] = mapped_column(String(16), nullable=False)
    complete: Mapped[bool] = mapped_column(Boolean, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    received_at_us: Mapped[int] = mapped_column(Integer, nullable=False)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class PositionItemRow(Base):
    __tablename__ = "position_item"
    __table_args__ = (Index("ix_position_item_batch", "batch_id", "position_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    batch_id: Mapped[str] = mapped_column(String(64), nullable=False)
    position_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    account_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    contract_key: Mapped[str] = mapped_column(String(64), nullable=False)
    broker_code: Mapped[str] = mapped_column(String(32), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    avg_price: Mapped[str] = mapped_column(String(32), nullable=False)
    broker_pnl: Mapped[str | None] = mapped_column(String(32), nullable=True)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    classification: Mapped[str] = mapped_column(String(16), nullable=False, default="UNCLASSIFIED")
    group_id: Mapped[str | None] = mapped_column(String(64), nullable=True)


class ProtectionGroupRow(Base):
    __tablename__ = "protection_group"

    group_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    purpose: Mapped[str] = mapped_column(String(256), nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at_us: Mapped[int] = mapped_column(Integer, nullable=False)


class GroupMemberRow(Base):
    __tablename__ = "group_member"
    __table_args__ = (
        Index(
            "uq_active_group_member_pos",
            "position_key",
            unique=True,
            sqlite_where=text("active = 1"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    position_key: Mapped[str] = mapped_column(String(128), nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class RuleVersionRow(Base):
    """不可變規則版本表：更新或撤回永遠產生新版 (rule_id, version)。"""

    __tablename__ = "rule_version"

    rule_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    rule_json: Mapped[str] = mapped_column(Text, nullable=False)
    rule_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at_us: Mapped[int] = mapped_column(Integer, nullable=False)
    validation_status: Mapped[str] = mapped_column(String(32), nullable=False, default="VALIDATED")


class ActivationRow(Base):
    """
    規則授權啟用紀錄表。
    唯一部分索引確保同一 position_key 同時至多僅有一筆有效 (ARMED/TRIGGERED) 授權。
    """

    __tablename__ = "activation"
    __table_args__ = (
        Index(
            "uq_activation_active_position",
            "position_key",
            unique=True,
            sqlite_where=text("state IN ('ARMED', 'TRIGGERED')"),
        ),
    )

    activation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    rule_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    account_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    position_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    basis_json: Mapped[str] = mapped_column(Text, nullable=False)
    expires_at_us: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at_us: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at_us: Mapped[int] = mapped_column(Integer, nullable=False)
    state_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)


class CloseIntentRow(Base):
    """平倉意圖與口數保留表（activation_id UNIQUE 確保一次授權至多一個意圖）。"""

    __tablename__ = "close_intent"

    intent_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    activation_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    account_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    position_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    contract_key: Mapped[str] = mapped_column(String(64), nullable=False)
    side: Mapped[str] = mapped_column(String(8), nullable=False)
    reason: Mapped[str] = mapped_column(String(64), nullable=False)
    quote_id: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot_id: Mapped[str] = mapped_column(String(64), nullable=False)
    pre_order_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    requested_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    reserved_qty: Mapped[int] = mapped_column(Integer, nullable=False)
    limit_price: Mapped[str] = mapped_column(String(32), nullable=False)
    state: Mapped[str] = mapped_column(String(24), nullable=False, index=True)
    outcome: Mapped[str | None] = mapped_column(String(32), nullable=True)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    rule_snapshot_json: Mapped[str] = mapped_column(Text, nullable=False)
    detail_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at_us: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at_us: Mapped[int] = mapped_column(Integer, nullable=False)


class BrokerOrderRow(Base):
    """券商委託紀錄表（intent_id UNIQUE，已知 broker_key 於帳戶及交易日內唯一）。"""

    __tablename__ = "broker_order"
    __table_args__ = (
        Index(
            "uq_broker_order_acc_day_key",
            "account_alias",
            "trading_day",
            "broker_key",
            unique=True,
            sqlite_where=text("broker_key IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    intent_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    account_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    trading_day: Mapped[str] = mapped_column(String(16), nullable=False)
    broker_key: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    sent_at_us: Mapped[int] = mapped_column(Integer, nullable=False)
    ack_at_us: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    cum_filled: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cancelled_qty: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    avg_fill_price: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reject_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_ref: Mapped[str] = mapped_column(Text, nullable=False, default="")


class FillRow(Base):
    """逐筆成交去重表（account + trading_day + broker_key + deal_id 組合唯一）。"""

    __tablename__ = "fill"
    __table_args__ = (
        UniqueConstraint("account_alias", "trading_day", "broker_key", "deal_id", name="uq_fill_unique"),
    )

    fill_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    intent_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    account_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    trading_day: Mapped[str] = mapped_column(String(16), nullable=False)
    broker_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    deal_id: Mapped[str] = mapped_column(String(64), nullable=False)
    contract_key: Mapped[str] = mapped_column(String(64), nullable=False)
    qty: Mapped[int] = mapped_column(Integer, nullable=False)
    price: Mapped[str] = mapped_column(String(32), nullable=False)
    exchange_ts_us: Mapped[int] = mapped_column(Integer, nullable=False)
    received_at_us: Mapped[int] = mapped_column(Integer, nullable=False)


class AuditEventRow(Base):
    """只增補稽核事件表（嚴禁覆寫既有紀錄）。"""

    __tablename__ = "audit_event"
    __table_args__ = (Index("ix_audit_trace_ts", "trace_id", "ts_us"),)

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    ts_us: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    trading_day: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    contract_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    before_after_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")


class AlertOutboxRow(Base):
    """告警事件與外部通知重試佇列表（確認已讀不解除交易鎖）。"""

    __tablename__ = "alert_outbox"

    alert_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    trace_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    account_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    dedup_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    contract_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    created_at_us: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    acknowledged_at_us: Mapped[int | None] = mapped_column(Integer, nullable=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ack_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivery_state: Mapped[str] = mapped_column(String(24), nullable=False, default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at_us: Mapped[int | None] = mapped_column(Integer, nullable=True)


class CommandLogRow(Base):
    """冪等指令表：重送同 Idempotency-Key + 同內容回原結果，異內容回 409。"""

    __tablename__ = "command_log"

    command_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False, default=200)
    response_json: Mapped[str] = mapped_column(Text, nullable=False)
    created_at_us: Mapped[int] = mapped_column(Integer, nullable=False)


class PreviewTokenRow(Base):
    """一次性規則預覽憑證（有效 30 秒，使用一次即失效，防重播，驗收 T18）。"""

    __tablename__ = "preview_token"

    token: Mapped[str] = mapped_column(String(128), primary_key=True)
    rule_id: Mapped[str] = mapped_column(String(64), nullable=False)
    rule_version: Mapped[int] = mapped_column(Integer, nullable=False)
    position_key: Mapped[str] = mapped_column(String(128), nullable=False)
    epoch: Mapped[int] = mapped_column(Integer, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    expires_at_us: Mapped[int] = mapped_column(Integer, nullable=False)
    consumed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class RuntimeStateRow(Base):
    """單例執行時期狀態與心跳表（供獨立監督程序讀取與重啟強制 halted 控制）。"""

    __tablename__ = "runtime_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    environment: Mapped[str] = mapped_column(String(16), nullable=False)
    account_alias: Mapped[str] = mapped_column(String(64), nullable=False)
    halted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    halt_reason: Mapped[str] = mapped_column(String(256), nullable=False, default="STARTUP_HALTED")
    heartbeat_us: Mapped[int] = mapped_column(Integer, nullable=False)
    config_version: Mapped[str] = mapped_column(String(64), nullable=False)
    session_auth_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    session_auth_until_us: Mapped[int | None] = mapped_column(Integer, nullable=True)
    session_auth_actor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_orders_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_orders_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    audit_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
