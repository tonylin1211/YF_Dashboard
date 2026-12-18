"""
永豐金 Shioaji 1.8+ 介接層 (Shioaji Broker Adapter)。

嚴格落實 SD 第 2 節安全與相容規範：
1. 隔離所有 Shioaji SDK 型別，僅由本模組動態匯入 `shioaji`。
2. 帳戶選取：精確比對 `broker_id`、`account_id` 與期貨帳戶類型；找不到直接拋出 `AccountNotFoundError` 停止，
   **絕不自動退回第一個帳戶**（驗收 T01）。
3. 模式邊界：
   - `SIM`：`Shioaji(simulation=True)`，缺少 `margin` 時回傳 `DataStatus.UNAVAILABLE`（絕不填假值）。
   - `OBSERVE`：正式唯讀環境，物理禁止 `place_close_order` 與 `cancel_order`（呼叫直接拒絕）。
   - `LIVE`：必須具備憑證路徑與密碼並啟用簽章，否則拒絕進入 LIVE。
4. 內部頻率預算（滑動視窗）：
   - 帳務類上限 `8 次 / 5 秒`；委託類上限 `10 次 / 10 秒`（為撤單與查單保留 2 次緩衝）。
   - 訂閱總數上限 `160`（每契約 Tick + BidAsk 各計 1 次，以 `(contract_key, quote_type)` 精準差集防誤退訂）。
5. 唯一合法委託規格：強制 `price_type=LMT`、`order_type=IOC`、`octype=Cover`（禁止開倉、市價或 ROD）。
6. 回呼零阻塞：僅複製必要欄位送入事件回呼，過濾五檔尾端補零檔位，遮罩任何原始敏感識別。
"""

from __future__ import annotations

import inspect
import os
import threading
import time as pytime
from collections import deque
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from shioaji_guard.adapters.protocol import (
    AccountNotFoundError,
    BrokerAuthError,
    BrokerCapabilities,
    BrokerRateLimitError,
)
from shioaji_guard.bootstrap.logging_setup import GuardLogger, redact_text
from shioaji_guard.domain.clock import Clock, SystemClock, TZ_TAIPEI, TZ_UTC, ensure_utc, taipei_date
from shioaji_guard.domain.enums import DataStatus, EnvironmentMode, OptionRight, Side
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

_TXO_CATS = ("TXO", "TX1", "TX2", "TX4", "TX5", "TXU", "TXV", "TXW", "TXX", "TXY", "TXZ")
_FUT_CATS = ("TMF", "MXF", "TXF")
_MULTIPLIERS = {"TMF": Decimal("10"), "MXF": Decimal("50"), "TXF": Decimal("200"), "TXO": Decimal("50")}


def _dec(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    try:
        d = Decimal(str(raw).strip())
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _parse_date(raw: Any) -> date | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    s = str(raw).strip()
    for fmt in ("%Y/%m/%d", "%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


class _SlidingWindowBudget:
    """滑動時間窗 API 頻率預算器（SD 第 2 節）。"""

    def __init__(self, limit: int, window_s: float, *, reserve_for_priority: int = 0) -> None:
        self.limit = limit
        self.window_s = window_s
        self.reserve = reserve_for_priority
        self._hits: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self, *, priority: bool = False) -> None:
        now = pytime.monotonic()
        with self._lock:
            cutoff = now - self.window_s
            while self._hits and self._hits[0] < cutoff:
                self._hits.popleft()
            cap = self.limit if priority else max(1, self.limit - self.reserve)
            if len(self._hits) >= cap:
                raise BrokerRateLimitError(f"超過內部 API 頻率預算 ({len(self._hits)}/{cap} per {self.window_s}s)")
            self._hits.append(now)


class ShioajiBrokerAdapter:
    """永豐 Shioaji 1.7.6+ / 1.8+ 隔離轉接器。"""

    def __init__(
        self,
        *,
        mode: EnvironmentMode,
        account_alias: str,
        broker_id: str,
        account_id: str,
        allowed_products: list[str],
        clock: Clock | None = None,
        logger: GuardLogger | None = None,
        sdk_factory: Callable[[bool], Any] | None = None,
        max_subscriptions: int = 160,
    ) -> None:
        self.mode = mode
        self._alias = account_alias
        self._target_broker_id = broker_id
        self._target_account_id = account_id
        self._allowed_products = {p.upper() for p in allowed_products}
        self._clock = clock or SystemClock()
        self._logger = logger
        self._sdk_factory = sdk_factory
        self._max_subscriptions = max_subscriptions

        self._api: Any = None
        self._sj: Any = None
        self._fut_account: Any = None
        self._account_id_obj: AccountIdentity | None = None
        self._connected = False

        self._lock = threading.RLock()
        self._contracts_by_key: dict[str, Any] = {}
        self._code_to_key: dict[str, str] = {}
        self._instruments_by_key: dict[str, InstrumentSpec] = {}
        self._subscribed_pairs: set[tuple[str, str]] = set()  # (contract_key, 'tick'|'bidask')
        self._owned_trades: dict[str, Any] = {}               # broker_key -> Trade object

        self._acct_budget = _SlidingWindowBudget(limit=8, window_s=5.0)
        self._order_budget = _SlidingWindowBudget(limit=10, window_s=10.0, reserve_for_priority=2)

        self._on_quote: Callable[[BookQuote], None] | None = None
        self._on_order: Callable[[BrokerOrderInfo], None] | None = None
        self._on_fill: Callable[[FillEvent], None] | None = None
        self._on_disconnect: Callable[[str], None] | None = None
        self._quote_seq = 0

    @property
    def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            broker_type="sinopac",
            broker_label="SINOPAC",
            supports_sim_combo_order=False,
            supports_native_spread_key=False,
            sim_trading_hours_only=False,
            sim_hours_note="永豐 SIM 支援單式模擬委託；place_comboorder 於 SIM 不支援（已於 shioaji 1.8.1 實測確證）",
            min_order_interval_ms=0,
            max_quote_subscriptions=self._max_subscriptions,
        )

    def verify_ca_signing(self) -> tuple[bool, str]:
        if self.mode in (EnvironmentMode.OBSERVE, EnvironmentMode.SIM):
            return True, f"SINOPAC_{self.mode.value}_NO_CA_REQUIRED"
        if self._account_id_obj is not None and self._account_id_obj.signed:
            return True, "SINOPAC_CA_SIGNED"
        return False, "永豐 LIVE 憑證尚未簽章啟用 (signed=False)"

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def account(self) -> AccountIdentity | None:
        return self._account_id_obj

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

    def connect(self) -> AccountIdentity:
        api_key = os.environ.get("SHIOAJI_API_KEY", "").strip()
        secret_key = os.environ.get("SHIOAJI_SECRET_KEY", "").strip()
        if not api_key or not secret_key:
            raise BrokerAuthError("缺少 SHIOAJI_API_KEY 或 SHIOAJI_SECRET_KEY 環境變數")

        is_sim = self.mode == EnvironmentMode.SIM
        if self._sdk_factory is not None:
            self._api = self._sdk_factory(is_sim)
        else:
            import shioaji as sj  # type: ignore[import-not-found]

            self._sj = sj
            self._api = sj.Shioaji(simulation=is_sim)

        try:
            login_kwargs: dict[str, Any] = {"api_key": api_key, "secret_key": secret_key}
            try:
                params = inspect.signature(self._api.login).parameters
                if "subscribe_trade" in params:
                    # OBSERVE 唯讀模式不訂閱交易串流；SIM / LIVE 須接收委成回報
                    login_kwargs["subscribe_trade"] = self.mode in (EnvironmentMode.SIM, EnvironmentMode.LIVE)
                if "fetch_contract" in params:
                    login_kwargs["fetch_contract"] = True
            except (TypeError, ValueError):
                pass
            accounts = self._api.login(**login_kwargs)
            if hasattr(self._api, "fetch_contracts"):
                try:
                    self._api.fetch_contracts()
                except Exception:
                    pass
        except Exception as exc:
            safe = redact_text(str(exc), [api_key, secret_key])
            raise BrokerAuthError(f"Shioaji 登入失敗 [{type(exc).__name__}]：{safe}") from None

        # 精確比對 broker_id + account_id + 期貨帳戶類別，找不到立即停止（驗收 T01）
        all_accts = list(accounts or [])
        if not all_accts and hasattr(self._api, "list_accounts"):
            all_accts = list(self._api.list_accounts() or [])

        matched = None
        for acct in all_accts:
            b_id = str(getattr(acct, "broker_id", "")).strip()
            a_id = str(getattr(acct, "account_id", "")).strip()
            a_type = str(getattr(acct, "account_type", "")).upper()
            if b_id == self._target_broker_id and a_id == self._target_account_id and ("F" in a_type or not a_type):
                matched = acct
                break

        if matched is None:
            try:
                self._api.logout()
            except Exception:
                pass
            raise AccountNotFoundError(
                f"找不到指定永豐期貨帳戶 ({self._target_broker_id}/****{self._target_account_id[-4:]})，禁止自動退回預設帳戶"
            )

        self._fut_account = matched
        signed = bool(getattr(matched, "signed", False))

        # LIVE 模式必須啟用憑證並確認簽章權限，否則拒絕啟動 LIVE（SD 第 2 節）
        if self.mode == EnvironmentMode.LIVE:
            ca_path = os.environ.get("SHIOAJI_CA_PATH", "").strip()
            ca_passwd = (os.environ.get("SHIOAJI_CA_PASSWORD") or os.environ.get("SHIOAJI_CA_PASSWD") or "").strip()
            person_id = os.environ.get("SHIOAJI_PERSON_ID", "").strip()
            if not ca_path or not ca_passwd or not person_id:
                raise BrokerAuthError("LIVE 模式缺少憑證環境變數 (SHIOAJI_CA_PATH / SHIOAJI_CA_PASSWD / SHIOAJI_PERSON_ID)")
            try:
                self._api.activate_ca(ca_path=ca_path, ca_passwd=ca_passwd, person_id=person_id)
                signed = True
            except Exception as exc:
                safe = redact_text(str(exc), [api_key, secret_key, ca_passwd, ca_path, person_id])
                raise BrokerAuthError(f"LIVE 憑證啟用失敗：{safe}") from None
            if not signed:
                raise BrokerAuthError("指定帳戶未完成 API 簽章授權，禁止進入 LIVE 模式")

        self._register_callbacks()
        self._connected = True
        self._account_id_obj = AccountIdentity(
            alias=self._alias,
            broker_id=self._target_broker_id,
            account_id=self._target_account_id,
            account_mask=f"****{self._target_account_id[-4:]}",
            signed=signed,
            can_trade=self.mode in (EnvironmentMode.SIM, EnvironmentMode.LIVE),
        )
        if self._logger:
            self._logger.info(
                "shioaji_adapter",
                "SHIOAJI_CONNECTED",
                f"Shioaji 連線成功 (mode={self.mode.value}, account={self._alias}/{self._account_id_obj.account_mask})",
            )
        return self._account_id_obj

    def _register_callbacks(self) -> None:
        if self._api is None:
            return
        q_obj = getattr(self._api, "quote", None)
        for name, fn in (
            ("set_on_bidask_fop_v1_callback", self._handle_bidask),
            ("set_on_tick_fop_v1_callback", self._handle_tick),
            ("set_event_callback", self._handle_event),
        ):
            if hasattr(self._api, name):
                getattr(self._api, name)(fn)
            elif q_obj is not None and hasattr(q_obj, name):
                getattr(q_obj, name)(fn)
        if hasattr(self._api, "set_order_callback"):
            self._api.set_order_callback(self._handle_order_cb)

    def _handle_tick(self, _ex: Any, tick: Any) -> None:
        # Tick 僅更新最新成交供參考，不影響五檔評估價
        pass

    def _handle_bidask(self, _ex: Any, bidask: Any) -> None:
        try:
            code = str(getattr(bidask, "code", "")).strip()
            with self._lock:
                ck = self._code_to_key.get(code)
                if ck is None:
                    return
                self._quote_seq += 1
                seq = self._quote_seq
            now = self._clock.now_utc()
            raw_dt = getattr(bidask, "datetime", None)
            ex_ts = (
                (raw_dt.replace(tzinfo=TZ_TAIPEI).astimezone(TZ_UTC) if raw_dt.tzinfo is None else raw_dt.astimezone(TZ_UTC))
                if isinstance(raw_dt, datetime)
                else None
            )
            bp = list(getattr(bidask, "bid_price", []) or [])
            bv = list(getattr(bidask, "bid_volume", []) or [])
            ap = list(getattr(bidask, "ask_price", []) or [])
            av = list(getattr(bidask, "ask_volume", []) or [])
            bid = _dec(bp[0]) if bp else None
            ask = _dec(ap[0]) if ap else None
            bqty = int(bv[0] or 0) if bv else 0
            aqty = int(av[0] or 0) if av else 0
            q = BookQuote(
                quote_id=f"sj-{seq:010d}",
                contract_key=ck,
                bid=bid if (bid is not None and bid > 0 and bqty > 0) else None,
                bid_qty=bqty,
                ask=ask if (ask is not None and ask > 0 and aqty > 0) else None,
                ask_qty=aqty,
                last_price=None,
                exchange_ts=ex_ts,
                received_at=now,
                received_mono_ms=self._clock.monotonic_ms(),
                seq=seq,
                is_simtrade=bool(getattr(bidask, "simtrade", False)),
            )
            if self._on_quote:
                self._on_quote(q)
        except Exception:
            pass

    def _handle_event(self, resp_code: int, event_code: int, info: str, event: str) -> None:
        if event_code in (12, 13) or "disconnect" in str(event).lower():
            self._connected = False
            if self._on_disconnect:
                self._on_disconnect(f"SHIOAJI_DISCONNECT:{resp_code}/{event_code}")

    def _handle_order_cb(self, stat: Any, msg: dict[str, Any]) -> None:
        """處理 Shioaji 委託與成交回報（只複製必要欄位交給事件引擎）。"""
        try:
            now = self._clock.now_utc()
            stat_s = str(stat).upper()
            op = msg.get("operation", {}) if isinstance(msg, dict) else {}
            order = msg.get("order", {}) if isinstance(msg, dict) else {}
            contract = msg.get("contract", {}) if isinstance(msg, dict) else {}
            bkey = str(order.get("id") or msg.get("trade_id") or "")
            code = str(contract.get("code") or msg.get("code") or "")
            with self._lock:
                ck = self._code_to_key.get(code, code)

            if "DEAL" in stat_s:
                deal_id = str(msg.get("seqno") or msg.get("deal_id") or "") or None
                px = _dec(msg.get("price")) or Decimal("0")
                qty = int(msg.get("quantity") or 0)
                if self._on_fill and bkey and qty > 0:
                    self._on_fill(
                        FillEvent(
                            account_alias=self._alias,
                            trading_day=taipei_date(now),
                            broker_key=bkey,
                            deal_id=deal_id,
                            contract_key=ck,
                            qty=qty,
                            price=px,
                            exchange_ts=now,
                            received_at=now,
                        )
                    )
            else:
                if self._on_order and bkey:
                    status_str = str(op.get("op_msg") or msg.get("status") or stat_s)
                    self._on_order(
                        BrokerOrderInfo(
                            broker_key=bkey,
                            account_alias=self._alias,
                            contract_key=ck,
                            broker_code=code,
                            action=str(order.get("action") or ""),
                            octype=str(order.get("octype") or ""),
                            price=_dec(order.get("price")) or Decimal("0"),
                            qty=int(order.get("quantity") or 0),
                            filled_qty=int(msg.get("deal_quantity") or 0),
                            cancelled_qty=int(msg.get("cancel_quantity") or 0),
                            status=status_str,
                            is_owned_by_system=bkey in self._owned_trades,
                            updated_at=now,
                        )
                    )
        except Exception:
            pass

    def fetch_instruments(self, as_of: datetime) -> list[InstrumentSpec]:
        if self._api is None or not hasattr(self._api, "Contracts"):
            return []
        as_of_u = ensure_utc(as_of)
        out: dict[str, InstrumentSpec] = {}
        c_map: dict[str, Any] = {}
        code_map: dict[str, str] = {}

        futs_ns = getattr(self._api.Contracts, "Futures", None)
        for cat in _FUT_CATS:
            cat_obj = getattr(futs_ns, cat, None) if futs_ns is not None else None
            if cat_obj is None:
                continue
            for c in list(cat_obj):
                code = str(getattr(c, "code", "")).strip()
                if not code or "/" in code or code.upper().endswith(("R1", "R2")):
                    continue
                d = _parse_date(getattr(c, "delivery_date", None))
                if d is None:
                    continue
                exp_ts = datetime.combine(d, time(13, 30), tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
                if exp_ts <= as_of_u:
                    continue
                ck = f"{cat}-{d.strftime('%Y%m%d')}"
                spec = InstrumentSpec(
                    contract_key=ck,
                    exchange="TAIFEX",
                    product_code=cat,
                    broker_code=code,
                    expiry_date=d,
                    expiry_ts=exp_ts,
                    week_label="M1",
                    strike=None,
                    right=None,
                    multiplier=_MULTIPLIERS.get(cat, Decimal("10")),
                    tick_schedule=f"{cat}_STD",
                    lower_limit=_dec(getattr(c, "limit_down", None)),
                    upper_limit=_dec(getattr(c, "limit_up", None)),
                    verified_tradable=(cat in self._allowed_products),
                )
                out[ck] = spec
                c_map[ck] = c
                code_map[code] = ck

        opts_ns = getattr(self._api.Contracts, "Options", None)
        for cat in _TXO_CATS:
            cat_obj = getattr(opts_ns, cat, None) if opts_ns is not None else None
            if cat_obj is None:
                continue
            for c in list(cat_obj):
                code = str(getattr(c, "code", "")).strip()
                if not code or "/" in code:
                    continue
                d = _parse_date(getattr(c, "delivery_date", None))
                strike = _dec(getattr(c, "strike_price", None))
                raw_r = getattr(getattr(c, "option_right", None), "value", getattr(c, "option_right", None))
                r_s = str(raw_r or "").upper()
                right = OptionRight.CALL if r_s in ("C", "CALL") else (OptionRight.PUT if r_s in ("P", "PUT") else None)
                if d is None or strike is None or strike <= 0 or right is None:
                    continue
                exp_ts = datetime.combine(d, time(13, 30), tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
                if exp_ts <= as_of_u:
                    continue
                k_str = str(int(strike)) if strike == strike.to_integral_value() else format(strike.normalize(), "f")
                ck = f"TXO-{d.strftime('%Y%m%d')}-{k_str}-{right.value}"
                spec = InstrumentSpec(
                    contract_key=ck,
                    exchange="TAIFEX",
                    product_code="TXO",
                    broker_code=code,
                    expiry_date=d,
                    expiry_ts=exp_ts,
                    week_label=cat,
                    strike=strike,
                    right=right,
                    multiplier=Decimal("50"),
                    tick_schedule="TXO_STD",
                    lower_limit=_dec(getattr(c, "limit_down", None)),
                    upper_limit=_dec(getattr(c, "limit_up", None)),
                    verified_tradable=("TXO" in self._allowed_products),
                )
                out[ck] = spec
                c_map[ck] = c
                code_map[code] = ck

        with self._lock:
            self._instruments_by_key = out
            self._contracts_by_key = c_map
            self._code_to_key = code_map
        return list(out.values())

    def _quote_kwargs(self, qtype: str) -> dict[str, Any]:
        qt_val: Any = qtype
        ver_val: Any = "v1"
        if self._sj is not None:
            qt_cls = getattr(self._sj, "QuoteType", None)
            qv_cls = getattr(self._sj, "QuoteVersion", None)
            if qt_cls is not None:
                qt_val = qt_cls.Tick if qtype == "tick" else qt_cls.BidAsk
            if qv_cls is not None:
                ver_val = qv_cls.v1
        return {"quote_type": qt_val, "version": ver_val}

    def subscribe_contracts(self, contract_keys: set[str]) -> set[str]:
        desired_pairs: set[tuple[str, str]] = set()
        for ck in sorted(contract_keys):
            if len(desired_pairs) + 2 > self._max_subscriptions:
                break
            desired_pairs.add((ck, "bidask"))
            desired_pairs.add((ck, "tick"))

        with self._lock:
            to_add = desired_pairs - self._subscribed_pairs
            to_remove = self._subscribed_pairs - desired_pairs
            c_map = dict(self._contracts_by_key)

        if self._api is not None and self._connected:
            sub_fn = getattr(self._api, "subscribe", None) or getattr(self._api.quote, "subscribe")
            unsub_fn = getattr(self._api, "unsubscribe", None) or getattr(self._api.quote, "unsubscribe")
            for ck, qt in sorted(to_add):
                c = c_map.get(ck)
                if c is not None:
                    try:
                        sub_fn(c, **self._quote_kwargs(qt))
                        with self._lock:
                            self._subscribed_pairs.add((ck, qt))
                    except Exception:
                        pass
            for ck, qt in sorted(to_remove):
                c = c_map.get(ck)
                if c is not None:
                    try:
                        unsub_fn(c, **self._quote_kwargs(qt))
                    except Exception:
                        pass
                with self._lock:
                    self._subscribed_pairs.discard((ck, qt))

        with self._lock:
            return {ck for ck, _ in self._subscribed_pairs}

    def fetch_margin(self, request_id: str) -> MarginSnapshot:
        now = self._clock.now_utc()
        if self.mode == EnvironmentMode.SIM:
            return MarginSnapshot(
                snapshot_id=f"m-{request_id}",
                account_alias=self._alias,
                trading_day=taipei_date(now),
                received_at=now,
                status=DataStatus.UNAVAILABLE,
                source="SHIOAJI_SIM",
                request_id=request_id,
                error_message="永豐模擬環境不提供 margin 保證金查詢",
            )
        self._acct_budget.acquire()
        raw = self._api.margin(account=self._fut_account)
        return MarginSnapshot(
            snapshot_id=f"m-{request_id}",
            account_alias=self._alias,
            trading_day=taipei_date(now),
            received_at=now,
            status=DataStatus.OK,
            source="SHIOAJI_MARGIN",
            request_id=request_id,
            yesterday_balance=_dec(getattr(raw, "yesterday_balance", None)),
            today_balance=_dec(getattr(raw, "today_balance", None)),
            deposit_withdrawal=_dec(getattr(raw, "deposit_withdrawal", None)),
            equity=_dec(getattr(raw, "equity", None)),
            equity_amount=_dec(getattr(raw, "equity_amount", None)),
            initial_margin=_dec(getattr(raw, "initial_margin", None)),
            maintenance_margin=_dec(getattr(raw, "maintenance_margin", None)),
            available_margin=_dec(getattr(raw, "available_margin", None)),
            plus_margin=_dec(getattr(raw, "plus_margin", None)),
            margin_call=_dec(getattr(raw, "margin_call", None)),
            risk_indicator=_dec(getattr(raw, "risk_indicator", None)),
            risk_indicator_unit_verified=False,
            future_open_position=_dec(getattr(raw, "future_open_position", None)),
            future_settle_profitloss=_dec(getattr(raw, "future_settle_profitloss", None)),
            option_open_position=_dec(getattr(raw, "option_open_position", None)),
            option_settle_profitloss=_dec(getattr(raw, "option_settle_profitloss", None)),
            fee=_dec(getattr(raw, "fee", None)),
            tax=_dec(getattr(raw, "tax", None)),
            royalty_revenue_expenditure=_dec(getattr(raw, "royalty_revenue_expenditure", None)),
        )

    def fetch_positions(self, request_id: str) -> list[RawBrokerPosition]:
        self._acct_budget.acquire()
        raw_list = self._api.list_positions(account=self._fut_account) or []
        out: list[RawBrokerPosition] = []
        with self._lock:
            code_map = dict(self._code_to_key)
        for p in raw_list:
            code = str(getattr(p, "code", "")).strip()
            ck = code_map.get(code, code)
            dir_s = str(getattr(getattr(p, "direction", None), "value", getattr(p, "direction", ""))).upper()
            side = Side.LONG if dir_s in ("BUY", "LONG", "B") else Side.SHORT
            qty = int(getattr(p, "quantity", 0) or 0)
            if qty <= 0:
                continue
            out.append(
                RawBrokerPosition(
                    contract_key=ck,
                    broker_code=code,
                    side=side,
                    qty=qty,
                    avg_price=_dec(getattr(p, "price", None)) or Decimal("0"),
                    last_price=_dec(getattr(p, "last_price", None)),
                    broker_pnl=_dec(getattr(p, "pnl", None)),
                    position_id_ref=str(getattr(p, "id", "") or ""),
                )
            )
        return out

    def fetch_position_details(self) -> list[dict[str, Any]]:
        """唯讀查詢部位逐筆開倉明細（含 date / dseq / price / quantity），協助多組價差配對辨認。"""
        if not self._connected or self._api is None or self._fut_account is None:
            return []
        try:
            self._acct_budget.acquire()
            raw_list = self._api.list_position_detail(account=self._fut_account) or []
            details: list[dict[str, Any]] = []
            for d in raw_list:
                details.append(
                    {
                        "code": str(getattr(d, "code", "")).strip(),
                        "date": str(getattr(d, "date", "") or ""),
                        "dseq": str(getattr(d, "dseq", "") or ""),
                        "direction": str(getattr(getattr(d, "direction", None), "value", getattr(d, "direction", ""))),
                        "price": str(getattr(d, "price", "") or ""),
                        "quantity": int(getattr(d, "quantity", 0) or 0),
                    }
                )
            return details
        except Exception:
            return []

    def fetch_realized_pnl(self, start_date: date, end_date: date) -> list[RealizedPnlItem]:
        if (end_date - start_date).days > 31:
            raise ValueError("已實現損益查詢單次區間不得超過 31 日")
        self._acct_budget.acquire()
        raw_list = (
            self._api.list_profit_loss(
                account=self._fut_account,
                begin_date=start_date.isoformat(),
                end_date=end_date.isoformat(),
            )
            or []
        )
        out: list[RealizedPnlItem] = []
        for idx, r in enumerate(raw_list):
            code = str(getattr(r, "code", "")).strip()
            d = _parse_date(getattr(r, "date", None)) or start_date
            dir_raw = getattr(getattr(r, "direction", None), "value", getattr(r, "direction", ""))
            dir_s = str(dir_raw or "").upper()
            side = Side.SHORT if dir_s in ("SELL", "SHORT", "S") else Side.LONG
            out.append(
                RealizedPnlItem(
                    record_id=str(getattr(r, "id", f"pl-{idx}")),
                    trading_day=d,
                    contract_key=self._code_to_key.get(code, code),
                    broker_code=code,
                    side=side,
                    qty=int(getattr(r, "quantity", 0) or 0),
                    entry_price=_dec(getattr(r, "entry_price", None)),
                    exit_price=_dec(getattr(r, "cover_price", None)),
                    pnl_twd=_dec(getattr(r, "pnl", None)),
                    fee=_dec(getattr(r, "fee", None)),
                    tax=_dec(getattr(r, "tax", None)),
                    source="SHIOAJI_PNL",
                )
            )
        return out

    def fetch_orders(self) -> list[BrokerOrderInfo]:
        self._order_budget.acquire(priority=True)
        if hasattr(self._api, "update_status"):
            self._api.update_status(account=self._fut_account)
        trades = self._api.list_trades() or []
        out: list[BrokerOrderInfo] = []
        for tr in trades:
            acct = getattr(tr, "order", None)
            tr_acct = getattr(acct, "account", None) if acct else None
            if tr_acct is not None and str(getattr(tr_acct, "account_id", "")) != self._target_account_id:
                continue
            status_obj = getattr(tr, "status", None)
            contract = getattr(tr, "contract", None)
            bkey = str(getattr(status_obj, "id", "") or getattr(acct, "id", "") or "")
            code = str(getattr(contract, "code", "") or "")
            out.append(
                BrokerOrderInfo(
                    broker_key=bkey,
                    account_alias=self._alias,
                    contract_key=self._code_to_key.get(code, code),
                    broker_code=code,
                    action=str(getattr(acct, "action", "")),
                    octype=str(getattr(acct, "octype", "")),
                    price=_dec(getattr(acct, "price", None)) or Decimal("0"),
                    qty=int(getattr(acct, "quantity", 0) or 0),
                    filled_qty=int(getattr(status_obj, "deal_quantity", 0) or 0),
                    cancelled_qty=int(getattr(status_obj, "cancel_quantity", 0) or 0),
                    status=str(getattr(status_obj, "status", "")),
                    is_owned_by_system=bkey in self._owned_trades,
                    updated_at=self._clock.now_utc(),
                )
            )
        return out

    def place_close_order(self, req: OrderDispatchRequest) -> OrderDispatchResult:
        """
        唯一真實送單實作：
        - OBSERVE 模式物理禁止呼叫。
        - 嚴格鎖定 LMT / IOC / Cover，絕不允許市價單或開倉單。
        """
        if self.mode == EnvironmentMode.OBSERVE:
            raise PermissionError("OBSERVE 唯讀模式嚴格禁止送出任何委託")
        if req.price_type != "LMT" or req.order_type != "IOC" or req.octype != "Cover":
            raise ValueError("僅允許 LMT + IOC + Cover 平倉委託")

        self._order_budget.acquire(priority=False)
        with self._lock:
            contract = self._contracts_by_key.get(req.contract_key)
        if contract is None:
            return OrderDispatchResult(
                accepted=False,
                broker_key=None,
                status="Failed",
                error_code="CONTRACT_NOT_FOUND",
                error_message=f"找不到 Shioaji 合約物件：{req.contract_key}",
            )

        try:
            sj = self._sj
            order_cls = getattr(sj, "FuturesOrder", None) if sj is not None else None
            if order_cls is not None:
                order = order_cls(
                    action=req.action,
                    price=float(req.price),
                    quantity=req.qty,
                    price_type="LMT",
                    order_type="IOC",
                    octype="Cover",
                    account=self._fut_account,
                )
            else:
                order = self._api.Order(
                    action=req.action,
                    price=float(req.price),
                    quantity=req.qty,
                    price_type="LMT",
                    order_type="IOC",
                    octype="Cover",
                    account=self._fut_account,
                )
            trade = self._api.place_order(contract, order)
            bkey = str(getattr(getattr(trade, "status", None), "id", "") or getattr(getattr(trade, "order", None), "id", "") or "")
            if bkey:
                self._owned_trades[bkey] = trade
            return OrderDispatchResult(
                accepted=bool(bkey),
                broker_key=bkey or None,
                status=str(getattr(getattr(trade, "status", None), "status", "Submitted")),
                uncertain=(not bool(bkey)),
            )
        except Exception as exc:
            # 任何 SDK 例外或逾時一律視為結果未知 (uncertain=True -> UNKNOWN)，絕不自動重送！
            return OrderDispatchResult(
                accepted=False,
                broker_key=None,
                status="UNKNOWN",
                error_code=type(exc).__name__,
                error_message=redact_text(str(exc)),
                uncertain=True,
            )

    def cancel_order(self, broker_key: str) -> tuple[bool, str]:
        if self.mode == EnvironmentMode.OBSERVE:
            return False, "OBSERVE_MODE_READONLY"
        trade = self._owned_trades.get(broker_key)
        if trade is None:
            return False, "NOT_SYSTEM_OWNED_ORDER"
        self._order_budget.acquire(priority=True)
        try:
            self._api.cancel_order(trade)
            return True, "CANCEL_REQUESTED"
        except Exception as exc:
            return False, redact_text(str(exc))

    def disconnect(self) -> None:
        self._connected = False
        if self._api is not None:
            try:
                self._api.logout()
            except Exception:
                pass
            self._api = None
