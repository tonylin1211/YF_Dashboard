"""
離線回放與測試撮合轉接器 (Replay Broker Adapter & Fault-Injectable Matcher)。

落實 SA 第 2 節、SD 第 1 與 9 節（完整支援 T01–T20）：
1. 完全離線運作，不須任何券商金鑰與網路。
2. 內建標準示範部位（微台多單 1 口、TXO 賣權空單 2 口、以及避險群組微台多單 + TXO Sell Call），
   啟動 REPLAY 模式後網頁即可立即觀察帳務、部位、即時波動估值、規則預覽與自動平倉全流程。
3. 支援細粒度故障注入（供 T01–T20 自動化驗證）：
   - 模擬帳戶不存在、查詢超時、回傳空倉
   - 模擬全成、部分成交 + IOC 取消、拒單、送單逾時 (`uncertain=True`)
   - 模擬成交先於 ACK 亂序回報、重複成交回報、撤單途中成交、斷線
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Callable

from shioaji_guard.adapters.protocol import AccountNotFoundError, BrokerCapabilities
from shioaji_guard.domain.clock import Clock, SystemClock, TZ_TAIPEI, TZ_UTC, taipei_date
from shioaji_guard.domain.enums import DataStatus, OptionRight, Side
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


class ReplayBrokerAdapter:
    """可控離線回放券商與測試撮合器。"""

    def __init__(
        self,
        *,
        account_alias: str = "DEMO",
        broker_id: str = "F002000",
        account_id: str = "9999888",
        available_accounts: list[tuple[str, str]] | None = None,
        clock: Clock | None = None,
        seed_demo_data: bool = True,
    ) -> None:
        self._alias = account_alias
        self._target_broker_id = broker_id
        self._target_account_id = account_id
        self._available_accounts = available_accounts or [(broker_id, account_id)]
        self._clock = clock or SystemClock()

        self._connected = False
        self._account: AccountIdentity | None = None
        self._on_quote: Callable[[BookQuote], None] | None = None
        self._on_order: Callable[[BrokerOrderInfo], None] | None = None
        self._on_fill: Callable[[FillEvent], None] | None = None
        self._on_disconnect: Callable[[str], None] | None = None

        self._instruments: dict[str, InstrumentSpec] = {}
        self._subscribed: set[str] = set()
        self._positions: list[RawBrokerPosition] = []
        self._orders: dict[str, BrokerOrderInfo] = {}
        self._realized: list[RealizedPnlItem] = []
        self._margin_override: MarginSnapshot | None = None

        # 故障注入控制開關（供測試用）
        self.fail_position_query: str | None = None
        self.fail_margin_query: str | None = None
        self.next_order_behavior: str = "FILL"  # FILL / PARTIAL_1 / REJECT / TIMEOUT / FILL_BEFORE_ACK / FILL_ON_CANCEL / NO_FILL
        self.dispatch_call_count: int = 0
        self.cancel_call_count: int = 0
        self._order_seq: int = 0
        self._quote_seq: int = 0

        if seed_demo_data:
            self._seed_default_demo_universe()

    @property
    def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            broker_type="replay",
            broker_label="REPLAY",
            supports_sim_combo_order=True,
            supports_native_spread_key=True,
            sim_trading_hours_only=False,
            sim_hours_note="離線回放模式（全時段可用，零真實網路與委託）",
            min_order_interval_ms=0,
            max_quote_subscriptions=160,
        )

    def verify_ca_signing(self) -> tuple[bool, str]:
        return True, "REPLAY_OFFLINE_SIGNED"

    def _seed_default_demo_universe(self) -> None:
        ref = taipei_date(self._clock.now_utc())
        # 選未來最近的週三與週五作為示範到期日
        d_wed = ref + timedelta(days=1)
        while d_wed.weekday() != 2:
            d_wed += timedelta(days=1)
        d_fri = ref + timedelta(days=1)
        while d_fri.weekday() != 4:
            d_fri += timedelta(days=1)

        exp_wed = datetime.combine(d_wed, time(13, 30), tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
        exp_fri = datetime.combine(d_fri, time(13, 30), tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)

        specs = [
            InstrumentSpec(
                contract_key="TMF-20261216",
                exchange="TAIFEX",
                product_code="TMF",
                broker_code="TMFL6",
                expiry_date=d_wed,
                expiry_ts=exp_wed,
                week_label="M1",
                strike=None,
                right=None,
                multiplier=Decimal("10"),
                tick_schedule="TMF_STD",
                lower_limit=Decimal("20000"),
                upper_limit=Decimal("26000"),
            ),
            InstrumentSpec(
                contract_key="TXO-20261216-23000-P",
                exchange="TAIFEX",
                product_code="TXO",
                broker_code="TXO23000X6",
                expiry_date=d_wed,
                expiry_ts=exp_wed,
                week_label="W3",
                strike=Decimal("23000"),
                right=OptionRight.PUT,
                multiplier=Decimal("50"),
                tick_schedule="TXO_STD",
                lower_limit=Decimal("0.1"),
                upper_limit=Decimal("3000"),
            ),
            InstrumentSpec(
                contract_key="TXO-20261218-23500-C",
                exchange="TAIFEX",
                product_code="TXO",
                broker_code="TXO23500L6",
                expiry_date=d_fri,
                expiry_ts=exp_fri,
                week_label="W5",
                strike=Decimal("23500"),
                right=OptionRight.CALL,
                multiplier=Decimal("50"),
                tick_schedule="TXO_STD",
                lower_limit=Decimal("0.1"),
                upper_limit=Decimal("3000"),
            ),
        ]
        for s in specs:
            self._instruments[s.contract_key] = s

        self._positions = [
            RawBrokerPosition(
                contract_key="TXO-20261216-23000-P",
                broker_code="TXO23000X6",
                side=Side.SHORT,
                qty=2,
                avg_price=Decimal("100"),
                last_price=Decimal("105"),
                broker_pnl=Decimal("-500"),
                position_id_ref="pos-demo-1",
            ),
            RawBrokerPosition(
                contract_key="TMF-20261216",
                broker_code="TMFL6",
                side=Side.LONG,
                qty=1,
                avg_price=Decimal("23000"),
                last_price=Decimal("23020"),
                broker_pnl=Decimal("200"),
                position_id_ref="pos-demo-2",
            ),
            RawBrokerPosition(
                contract_key="TXO-20261218-23500-C",
                broker_code="TXO23500L6",
                side=Side.SHORT,
                qty=1,
                avg_price=Decimal("80"),
                last_price=Decimal("78"),
                broker_pnl=Decimal("100"),
                position_id_ref="pos-demo-3",
            ),
        ]

        self._realized = [
            RealizedPnlItem(
                record_id="real-demo-1",
                trading_day=ref,
                contract_key="TMF-20261216",
                broker_code="TMFL6",
                side=Side.LONG,
                qty=1,
                entry_price=Decimal("22950"),
                exit_price=Decimal("23010"),
                pnl_twd=Decimal("600"),
                fee=Decimal("20"),
                tax=Decimal("4"),
                source="REPLAY",
            )
        ]

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def account(self) -> AccountIdentity | None:
        return self._account

    def set_callbacks(
        self,
        *,
        on_quote: Callable[[BookQuote], None],
        on_order: Callable[[BrokerOrderInfo], None],
        on_fill: Callable[[FillEvent], None],
        on_disconnect: Callable[[str], None],
    ) -> None:
        self._on_quote = on_quote
        self._on_order = on_order
        self._on_fill = on_fill
        self._on_disconnect = on_disconnect

    def add_instrument(self, spec: InstrumentSpec) -> None:
        self._instruments[spec.contract_key] = spec

    def set_positions(self, items: list[RawBrokerPosition]) -> None:
        self._positions = list(items)

    def set_margin(self, snap: MarginSnapshot) -> None:
        self._margin_override = snap

    def inject_external_order(self, order: BrokerOrderInfo) -> None:
        self._orders[order.broker_key] = order

    def connect(self) -> AccountIdentity:
        """精確比對 (broker_id, account_id)，找不到直接失敗，絕不自選第一個（驗收 T01）。"""
        matched = [
            (b, a)
            for b, a in self._available_accounts
            if b == self._target_broker_id and a == self._target_account_id
        ]
        if not matched:
            raise AccountNotFoundError(
                f"找不到指定期貨帳戶 ({self._target_broker_id}/{self._target_account_id[-4:]})，拒絕退回預設帳戶"
            )
        mask = f"****{self._target_account_id[-4:]}"
        self._account = AccountIdentity(
            alias=self._alias,
            broker_id=self._target_broker_id,
            account_id=self._target_account_id,
            account_mask=mask,
            signed=True,
            can_trade=True,
        )
        self._connected = True
        return self._account

    def disconnect(self) -> None:
        self._connected = False

    def simulate_disconnect(self, reason: str = "SIMULATED_DISCONNECT") -> None:
        self._connected = False
        if self._on_disconnect:
            self._on_disconnect(reason)

    def fetch_instruments(self, as_of: datetime) -> list[InstrumentSpec]:
        return list(self._instruments.values())

    def subscribe_contracts(self, contract_keys: set[str]) -> set[str]:
        self._subscribed = set(contract_keys & set(self._instruments.keys()))
        return set(self._subscribed)

    def fetch_margin(self, request_id: str) -> MarginSnapshot:
        if self.fail_margin_query:
            raise RuntimeError(self.fail_margin_query)
        if self._margin_override is not None:
            return self._margin_override
        now = self._clock.now_utc()
        return MarginSnapshot(
            snapshot_id=f"m-{uuid.uuid4().hex[:10]}",
            account_alias=self._alias,
            trading_day=taipei_date(now),
            received_at=now,
            status=DataStatus.OK,
            source="REPLAY",
            request_id=request_id,
            yesterday_balance=Decimal("500000"),
            today_balance=Decimal("500576"),
            deposit_withdrawal=Decimal("0"),
            equity=Decimal("500576"),
            equity_amount=Decimal("500376"),
            initial_margin=Decimal("85000"),
            maintenance_margin=Decimal("65000"),
            available_margin=Decimal("415376"),
            plus_margin=Decimal("0"),
            margin_call=Decimal("0"),
            risk_indicator=Decimal("588.68"),
            risk_indicator_unit_verified=True,
            future_open_position=Decimal("200"),
            future_settle_profitloss=Decimal("600"),
            option_open_position=Decimal("-400"),
            option_settle_profitloss=Decimal("0"),
            fee=Decimal("20"),
            tax=Decimal("4"),
            royalty_revenue_expenditure=Decimal("0"),
        )

    def fetch_positions(self, request_id: str) -> list[RawBrokerPosition]:
        if self.fail_position_query:
            raise TimeoutError(self.fail_position_query)
        return list(self._positions)

    def fetch_realized_pnl(self, start_date: date, end_date: date) -> list[RealizedPnlItem]:
        if (end_date - start_date).days > 31:
            raise ValueError("已實現損益查詢單次區間不得超過 31 日")
        return [r for r in self._realized if start_date <= r.trading_day <= end_date]

    def fetch_orders(self) -> list[BrokerOrderInfo]:
        return list(self._orders.values())

    def emit_quote(
        self,
        contract_key: str,
        *,
        bid: str | Decimal | None,
        ask: str | Decimal | None,
        bid_qty: int = 10,
        ask_qty: int = 10,
        last_price: str | Decimal | None = None,
        is_simtrade: bool = False,
        exchange_ts: datetime | None = None,
        seq: int | None = None,
    ) -> BookQuote:
        """推送一筆可控五檔行情至事件引擎。"""
        now = self._clock.now_utc()
        self._quote_seq += 1
        q = BookQuote(
            quote_id=f"q-{self._quote_seq:08d}",
            contract_key=contract_key,
            bid=Decimal(str(bid)) if bid is not None else None,
            bid_qty=bid_qty,
            ask=Decimal(str(ask)) if ask is not None else None,
            ask_qty=ask_qty,
            last_price=Decimal(str(last_price)) if last_price is not None else None,
            exchange_ts=exchange_ts or now,
            received_at=now,
            received_mono_ms=self._clock.monotonic_ms(),
            seq=seq if seq is not None else self._quote_seq,
            is_simtrade=is_simtrade,
        )
        if self._on_quote:
            self._on_quote(q)
        return q

    def place_close_order(self, req: OrderDispatchRequest) -> OrderDispatchResult:
        """依 `next_order_behavior` 模擬各種撮合與異常結果。"""
        self.dispatch_call_count += 1
        self._order_seq += 1
        bkey = f"RPL-{self._order_seq:06d}"
        now = self._clock.now_utc()
        td = taipei_date(now)

        behavior = self.next_order_behavior

        if behavior == "TIMEOUT":
            return OrderDispatchResult(
                accepted=False,
                broker_key=None,
                status="TIMEOUT",
                error_code="ORDER_TIMEOUT",
                error_message="模擬送單逾時（結果未知）",
                uncertain=True,
            )

        if behavior == "REJECT":
            ord_info = BrokerOrderInfo(
                broker_key=bkey,
                account_alias=req.account_alias,
                contract_key=req.contract_key,
                broker_code=req.broker_code,
                action=req.action,
                octype=req.octype,
                price=req.price,
                qty=req.qty,
                filled_qty=0,
                cancelled_qty=req.qty,
                status="Failed",
                is_owned_by_system=True,
                intent_id=req.intent_id,
                updated_at=now,
            )
            self._orders[bkey] = ord_info
            if self._on_order:
                self._on_order(ord_info)
            return OrderDispatchResult(
                accepted=False,
                broker_key=bkey,
                status="Failed",
                error_code="BROKER_REJECTED",
                error_message="模擬券商拒單",
            )

        if behavior == "NO_FILL":
            ord_info = BrokerOrderInfo(
                broker_key=bkey,
                account_alias=req.account_alias,
                contract_key=req.contract_key,
                broker_code=req.broker_code,
                action=req.action,
                octype=req.octype,
                price=req.price,
                qty=req.qty,
                filled_qty=0,
                cancelled_qty=req.qty,
                status="Cancelled",
                is_owned_by_system=True,
                intent_id=req.intent_id,
                updated_at=now,
            )
            self._orders[bkey] = ord_info
            if self._on_order:
                self._on_order(ord_info)
            return OrderDispatchResult(accepted=True, broker_key=bkey, status="Submitted")

        if behavior == "FILL_ON_CANCEL":
            # 先掛著 Submitted，等待 cancel_order 時觸發撤單途中成交（驗收 T15）
            ord_info = BrokerOrderInfo(
                broker_key=bkey,
                account_alias=req.account_alias,
                contract_key=req.contract_key,
                broker_code=req.broker_code,
                action=req.action,
                octype=req.octype,
                price=req.price,
                qty=req.qty,
                filled_qty=0,
                cancelled_qty=0,
                status="Submitted",
                is_owned_by_system=True,
                intent_id=req.intent_id,
                updated_at=now,
            )
            self._orders[bkey] = ord_info
            return OrderDispatchResult(accepted=True, broker_key=bkey, status="Submitted")

        fill_qty = 1 if (behavior == "PARTIAL_1" and req.qty > 1) else req.qty
        cancel_qty = req.qty - fill_qty
        final_status = "Filled" if cancel_qty == 0 else "Cancelled"

        # 更新模擬券商持倉（扣減已平口數）
        self._reduce_position(req.contract_key, req.action, fill_qty)

        fill_ev = FillEvent(
            account_alias=req.account_alias,
            trading_day=td,
            broker_key=bkey,
            deal_id=f"DEAL-{self._order_seq:06d}-1",
            contract_key=req.contract_key,
            qty=fill_qty,
            price=req.price,
            exchange_ts=now,
            received_at=now,
        )
        ord_final = BrokerOrderInfo(
            broker_key=bkey,
            account_alias=req.account_alias,
            contract_key=req.contract_key,
            broker_code=req.broker_code,
            action=req.action,
            octype=req.octype,
            price=req.price,
            qty=req.qty,
            filled_qty=fill_qty,
            cancelled_qty=cancel_qty,
            status=final_status,
            is_owned_by_system=True,
            intent_id=req.intent_id,
            updated_at=now,
        )
        self._orders[bkey] = ord_final

        if behavior == "FILL_BEFORE_ACK":
            # 驗收 T13：先送成交回報再送晚到 Submitted ACK，最後送終態
            if self._on_fill:
                self._on_fill(fill_ev)
            if self._on_order:
                ack_late = BrokerOrderInfo(
                    broker_key=bkey,
                    account_alias=req.account_alias,
                    contract_key=req.contract_key,
                    broker_code=req.broker_code,
                    action=req.action,
                    octype=req.octype,
                    price=req.price,
                    qty=req.qty,
                    filled_qty=0,
                    cancelled_qty=0,
                    status="Submitted",
                    is_owned_by_system=True,
                    intent_id=req.intent_id,
                    updated_at=now,
                )
                self._on_order(ack_late)
                self._on_order(ord_final)
        else:
            if self._on_fill:
                self._on_fill(fill_ev)
            if self._on_order:
                self._on_order(ord_final)

        return OrderDispatchResult(accepted=True, broker_key=bkey, status="Submitted")

    def cancel_order(self, broker_key: str) -> tuple[bool, str]:
        self.cancel_call_count += 1
        ord_info = self._orders.get(broker_key)
        if ord_info is None:
            return False, "ORDER_NOT_FOUND"
        if ord_info.status in ("Filled", "Cancelled", "Failed"):
            return True, f"ALREADY_TERMINAL:{ord_info.status}"

        now = self._clock.now_utc()
        if self.next_order_behavior == "FILL_ON_CANCEL":
            # 模擬撤單途中成交（驗收 T15）
            self._reduce_position(ord_info.contract_key, ord_info.action, ord_info.qty)
            filled = BrokerOrderInfo(
                broker_key=broker_key,
                account_alias=ord_info.account_alias,
                contract_key=ord_info.contract_key,
                broker_code=ord_info.broker_code,
                action=ord_info.action,
                octype=ord_info.octype,
                price=ord_info.price,
                qty=ord_info.qty,
                filled_qty=ord_info.qty,
                cancelled_qty=0,
                status="Filled",
                is_owned_by_system=True,
                intent_id=ord_info.intent_id,
                updated_at=now,
            )
            self._orders[broker_key] = filled
            if self._on_fill:
                self._on_fill(
                    FillEvent(
                        account_alias=ord_info.account_alias,
                        trading_day=taipei_date(now),
                        broker_key=broker_key,
                        deal_id=f"DEAL-CANCEL-{broker_key}",
                        contract_key=ord_info.contract_key,
                        qty=ord_info.qty,
                        price=ord_info.price,
                        exchange_ts=now,
                        received_at=now,
                    )
                )
            if self._on_order:
                self._on_order(filled)
            return True, "FILLED_DURING_CANCEL"

        cancelled = BrokerOrderInfo(
            broker_key=broker_key,
            account_alias=ord_info.account_alias,
            contract_key=ord_info.contract_key,
            broker_code=ord_info.broker_code,
            action=ord_info.action,
            octype=ord_info.octype,
            price=ord_info.price,
            qty=ord_info.qty,
            filled_qty=ord_info.filled_qty,
            cancelled_qty=ord_info.qty - ord_info.filled_qty,
            status="Cancelled",
            is_owned_by_system=True,
            intent_id=ord_info.intent_id,
            updated_at=now,
        )
        self._orders[broker_key] = cancelled
        if self._on_order:
            self._on_order(cancelled)
        return True, "CANCELLED"

    def _reduce_position(self, contract_key: str, action: str, fill_qty: int) -> None:
        # Sell 平 LONG；Buy 平 SHORT
        target_side = Side.LONG if action == "Sell" else Side.SHORT
        updated: list[RawBrokerPosition] = []
        for pos in self._positions:
            if pos.contract_key == contract_key and pos.side == target_side:
                rem = pos.qty - fill_qty
                if rem > 0:
                    updated.append(
                        RawBrokerPosition(
                            contract_key=pos.contract_key,
                            broker_code=pos.broker_code,
                            side=pos.side,
                            qty=rem,
                            avg_price=pos.avg_price,
                            last_price=pos.last_price,
                            broker_pnl=pos.broker_pnl,
                            position_id_ref=pos.position_id_ref,
                            currency=pos.currency,
                        )
                    )
            else:
                updated.append(pos)
        self._positions = updated
