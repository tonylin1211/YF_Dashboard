"""
券商介接抽象協議 (Broker Adapter Protocol)。

嚴格落實 SD 第 1 與 2 節：
系統內其他所有模組皆透過本協議互動，禁止直接引用任何 Shioaji SDK 型別。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Callable, Protocol

from shioaji_guard.domain.models import (
    AccountIdentity,
    BookQuote,
    BrokerOrderInfo,
    FillEvent,
    InstrumentSpec,
    MarginSnapshot,
    OrderDispatchRequest,
    OrderDispatchResult,
    RealizedPnlItem,
)
from shioaji_guard.portfolio.tracker import RawBrokerPosition


class AccountNotFoundError(RuntimeError):
    """找不到指定 broker_id / account_id 期貨帳戶（絕不退回第一個帳戶，驗收 T01）。"""


class BrokerAuthError(RuntimeError):
    """券商認證或憑證簽章失敗（直接停止不重試）。"""


class BrokerRateLimitError(RuntimeError):
    """超過內部或券商 API 呼叫頻率預算。"""


class BrokerAdapter(Protocol):
    """統一券商介接介面（Replay / SIM / OBSERVE / LIVE 皆實作此協議）。"""

    @property
    def is_connected(self) -> bool:
        ...

    @property
    def account(self) -> AccountIdentity | None:
        ...

    def set_callbacks(
        self,
        *,
        on_quote: Callable[[BookQuote], None],
        on_order: Callable[[BrokerOrderInfo], None],
        on_fill: Callable[[FillEvent], None],
        on_disconnect: Callable[[str], None],
    ) -> None:
        ...

    def connect(self) -> AccountIdentity:
        ...

    def disconnect(self) -> None:
        ...

    def fetch_instruments(self, as_of: datetime) -> list[InstrumentSpec]:
        ...

    def subscribe_contracts(self, contract_keys: set[str]) -> set[str]:
        ...

    def fetch_margin(self, request_id: str) -> MarginSnapshot:
        ...

    def fetch_positions(self, request_id: str) -> list[RawBrokerPosition]:
        ...

    def fetch_realized_pnl(self, start_date: date, end_date: date) -> list[RealizedPnlItem]:
        ...

    def fetch_orders(self) -> list[BrokerOrderInfo]:
        ...

    def place_close_order(self, req: OrderDispatchRequest) -> OrderDispatchResult:
        ...

    def cancel_order(self, broker_key: str) -> tuple[bool, str]:
        ...
