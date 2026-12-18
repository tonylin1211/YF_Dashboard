"""
領域強型別列舉模組 (Domain Enums)。

對應 SA/SD v1.0 全部狀態機、模式、角色、規則與異常代碼。
"""

from __future__ import annotations

from enum import StrEnum


class EnvironmentMode(StrEnum):
    """系統四大運作模式（預設 REPLAY；OBSERVE 與 LIVE 分開啟動）。"""

    REPLAY = "REPLAY"     # 本機離線測試資料與撮合器
    SIM = "SIM"           # 永豐模擬環境（僅送模擬委託，缺帳務欄標示未提供）
    OBSERVE = "OBSERVE"   # 正式帳戶唯讀觀察（無送單能力，僅記預計交易）
    LIVE = "LIVE"         # 正式帳戶限量實單（須 allow_live + 憑證 + 二次驗證 + 逐筆授權）


class UserRole(StrEnum):
    """本機網頁登入角色權限。"""

    OPERATOR = "OPERATOR"   # 單一操作者：可查詢、編輯、啟用、停止、對帳
    VIEWER = "VIEWER"       # 唯讀角色：僅可查詢，拒絕任何變更或交易操作


class SessionKind(StrEnum):
    """期交所交易盤別。"""

    DAY = "DAY"
    NIGHT = "NIGHT"
    CLOSED = "CLOSED"


class Side(StrEnum):
    """部位原始多空方向。"""

    LONG = "LONG"
    SHORT = "SHORT"


class Classification(StrEnum):
    """部位保護分類（新偵測部位一律為 UNCLASSIFIED，禁止自動交易）。"""

    UNCLASSIFIED = "UNCLASSIFIED"   # 未分類／未保護（僅告警，禁止自動平倉）
    INDEPENDENT = "INDEPENDENT"     # 使用者明確指定之獨立部位（可逐筆授權自動平倉）
    GROUPED = "GROUPED"             # 避險／價差保護群組（第一版只告警，禁止拆腿自動執行）


class OptionRight(StrEnum):
    """選擇權買權／賣權方向。"""

    CALL = "C"
    PUT = "P"


class MetricType(StrEnum):
    """平倉規則四種評估依據（SA 第 3 節 P03 / SD 第 4 節）。"""

    PRICE = "PRICE"         # 絕對價格
    POINTS = "POINTS"       # 相對成本點數
    PERCENT = "PERCENT"     # 成本變動百分比（25 表 25%，非保證金報酬率）
    TWD = "TWD"             # 整筆部位新臺幣估計毛損益


class QuantityMode(StrEnum):
    """平倉數量模式。"""

    ALL = "ALL"             # 全平確認總口數（不超過單筆上限）
    FIXED = "FIXED"         # 指定正整數口數（不超過可平量與上限，禁止無聲縮量）


class RuleState(StrEnum):
    """規則與授權狀態機（SD 第 5 節）。"""

    DRAFT = "DRAFT"
    VALIDATED = "VALIDATED"
    ARMED = "ARMED"
    OBSERVE_ARMED = "OBSERVE_ARMED"  # v2.0 Phase 1：OBSERVE 模擬監控授權（零實單，僅告警與記錄）
    TRIGGERED = "TRIGGERED"
    CONSUMED = "CONSUMED"
    BLOCKED = "BLOCKED"
    EXPIRED = "EXPIRED"
    DISABLED = "DISABLED"


class IntentState(StrEnum):
    """平倉意圖與委託執行狀態機（SD 第 5 節）。"""

    RESERVED = "RESERVED"             # 已於 DB 保留口數，尚未進入外部 SDK 呼叫
    DISPATCHING = "DISPATCHING"       # 已越過送單界線（可能已送達券商），禁止自動重送
    ACK = "ACK"                       # 券商接受委託
    PARTIAL = "PARTIAL"               # 部分成交中
    CANCEL_PENDING = "CANCEL_PENDING" # 已送出撤單要求（仍持續接收成交回報）
    UNKNOWN = "UNKNOWN"               # 網路中斷／逾時／無確切單號／重啟，鎖定待查
    RECONCILING = "RECONCILING"       # 終態回報已至，重查部位核對餘量中
    DONE = "DONE"                     # 三方核對一致完成
    MANUAL = "MANUAL"                 # 逾時或帳務差異，須人工介入確認後解除
    VOID = "VOID"                     # 可證明未送出即停止或作廢


class ExecutionOutcome(StrEnum):
    """DONE 狀態最終執行結果分類（SD 第 5 節）。"""

    FILLED = "FILLED"
    PARTIAL_CANCELLED = "PARTIAL_CANCELLED"
    NO_FILL = "NO_FILL"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    OBSERVE_ONLY = "OBSERVE_ONLY"


class AlertSeverity(StrEnum):
    """告警嚴重度（HIGH / CRITICAL 持續置頂，確認已讀不解除交易鎖）。"""

    INFO = "INFO"
    WARNING = "WARNING"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class DataStatus(StrEnum):
    """帳務、部位與報價查詢狀態（嚴格區分「零口」、「查無資料」與「查詢錯誤」）。"""

    OK = "OK"
    EMPTY = "EMPTY"                 # 最近成功查詢確認無部位
    STALE = "STALE"                 # 資料過期（超時保留前值並停用交易）
    ERROR = "ERROR"                 # 查詢錯誤（絕不可將錯誤當作空倉）
    UNAVAILABLE = "UNAVAILABLE"     # 環境不支援（例如 SIM 模式無 margin）


class SpreadStrategyType(StrEnum):
    """v2.0 鎖定之賣近買遠垂直價差策略類型。"""

    BEAR_CALL_SPREAD = "BEAR_CALL_SPREAD"   # 賣較低履約價 Call + 買較高履約價 Call (K_S < K_L)
    BULL_PUT_SPREAD = "BULL_PUT_SPREAD"     # 賣較高履約價 Put + 買較低履約價 Put (K_S > K_L)


class SpreadStatus(StrEnum):
    """垂直價差硬持久化配對狀態（SA FR15 / SD 3.1）。"""

    ACTIVE = "ACTIVE"               # 雙腳健在且總分配口數 <= 券商確認口數
    BROKEN_PAIR = "BROKEN_PAIR"     # 單腳消失或共用腳口數不足（鎖定待人工確認，絕不猜配）
    CLOSED = "CLOSED"               # 雙腳皆已歸零結算或平倉歸檔


class SpreadTriggerReason(StrEnum):
    """垂直價差觸發原因（優先序：HARD_SL > BREAKEVEN_STOP > HARD_TP > TRAILING_TP）。"""

    HARD_SL = "HARD_SL"
    BREAKEVEN_STOP = "BREAKEVEN_STOP"
    HARD_TP = "HARD_TP"
    TRAILING_TP = "TRAILING_TP"


class SpreadCostSource(StrEnum):
    """垂直價差開倉成本來源標記。"""

    LOT_DSEQ = "LOT_DSEQ"
    BROKER_AVG = "BROKER_AVG"
    OPERATOR_CONFIRMED = "OPERATOR_CONFIRMED"
