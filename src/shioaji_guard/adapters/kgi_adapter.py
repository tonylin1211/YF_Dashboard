"""
凱基期貨 `kgisuperpy` 介接轉接器 (KGI Broker Adapter — v3.0 FR17 / FR18 / SD 第 3 節)。

核心設計原則：
1. **嚴格延遲匯入與隔離**：僅在 `connect()` 時動態匯入 `kgisuperpy`（或使用注入的 `sdk_factory` 進行測試），
   確保 `.venv-sinopac` 絕不依賴 `kgisuperpy`。
2. **Linux 憑證簽章自檢 (`libCGCrypt.so`，驗收 T39)**：
   - 透過 `find_lib_cg_crypt()` 與 `ctypes.CDLL` 實測動態庫是否可載入。
   - `LIVE` 模式啟動若簽章自檢失敗，立即拋出 `BrokerAuthError` 鎖定停單。
3. **凱基模擬測試時段防呆 (T39)**：
   - 凱基 `SIM` 測試主機僅於**台灣營業日（週一至週五）10:00–22:00** 開放且下單間隔須 `>= 1000 ms`。
   - 非開放時段直接阻擋連線並回傳明確原因，避免無效重試。
4. **原生 `spKey` 整合 (FR18 / T37)**：
   - 從 `FutAccount.PositionDetail` 讀取 `SPREAD` (`Y`/`N`)、`spKey` 與第二腳資訊（`ComID2`、`CP2`、`StrikePrice2`），
     寫入統一 `RawBrokerPosition.native_spread_key` 供多組價差配對增強。
5. **微台／TXO 統一走 `SWQuote` (SD §3.3 / T36)**：
   - `FutQuote` 僅供大台 `TXF`，本 Adapter 對所有期權契約統一經由 `SWQuote.subscribe` 訂閱 `Orderbook`（最佳五檔）與 `MatchInfo`，
     Callback 僅做輕量不可變 `BookQuote` 轉換並推入主引擎佇列。
"""

from __future__ import annotations

import ctypes
import os
import threading
import time as pytime
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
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

_KGI_MULTIPLIERS = {"TMF": Decimal("10"), "MXF": Decimal("50"), "TXF": Decimal("200"), "TXO": Decimal("50")}
_DEFAULT_CGCRYPT_PATHS = (
    "/lib/x86_64-linux-gnu/libCGCrypt.so",
    "/usr/lib/x86_64-linux-gnu/libCGCrypt.so",
    "/usr/local/lib/libCGCrypt.so",
    "/lib64/libCGCrypt.so",
)


def _dec(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, Decimal):
        return raw if raw.is_finite() else None
    s = str(raw).strip().replace(",", "")
    if not s or s.lower() in ("nan", "none", "null"):
        return None
    try:
        d = Decimal(s)
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def _get_field(row: Any, *names: str, default: Any = None) -> Any:
    """相容 dict、pandas.Series 與一般物件屬性之欄位讀取器。"""
    if isinstance(row, dict):
        lower_map = {str(k).lower(): v for k, v in row.items()}
        for n in names:
            if n in row:
                return row[n]
            if n.lower() in lower_map:
                return lower_map[n.lower()]
        return default
    for n in names:
        if hasattr(row, n):
            return getattr(row, n)
    if hasattr(row, "get"):
        for n in names:
            val = row.get(n)
            if val is not None:
                return val
    return default


def _rows_from_sdk_result(raw: Any) -> list[Any]:
    """將凱基 SDK 回傳的 DataFrame / list / dict 統一轉成列串列。"""
    if raw is None:
        return []
    if hasattr(raw, "to_dict"):
        try:
            return list(raw.to_dict(orient="records"))
        except Exception:
            pass
    if isinstance(raw, list):
        return raw
    if isinstance(raw, tuple):
        return list(raw)
    if isinstance(raw, dict):
        return [raw]
    return [raw]


def is_kgi_sim_open(now_utc: datetime) -> tuple[bool, str]:
    """
    SD v3.0 第 3.1 節 & 驗收 T39：
    凱基測試環境（SIM）僅於台灣營業日（週一至週五）10:00–22:00 開放。
    """
    tp = ensure_utc(now_utc).astimezone(TZ_TAIPEI)
    if tp.weekday() >= 5:
        return False, f"凱基測試主機非開放時段（目前為週末 {tp.strftime('%Y-%m-%d %H:%M')} 台北時間，僅營業日 10:00–22:00 開放）"
    t = tp.time()
    if t < time(10, 0) or t >= time(22, 0):
        return False, f"凱基測試主機非開放時段（目前 {tp.strftime('%H:%M')} 台北時間，僅營業日 10:00–22:00 開放）"
    return True, "KGI_SIM_OPEN"


def find_lib_cg_crypt(explicit_path: str | None = None) -> Path | None:
    """依序尋找 Linux `libCGCrypt.so` 憑證簽章動態函式庫路徑。若明確指定 `explicit_path`，僅檢查該路徑絕不靜默退回。"""
    if explicit_path:
        p = Path(explicit_path)
        return p if p.is_file() else None
    candidates: list[Path] = []
    env_p = os.environ.get("KGI_LIBCGCRYPT_PATH", "").strip()
    if env_p:
        candidates.append(Path(env_p))
    ld_paths = os.environ.get("LD_LIBRARY_PATH", "").strip()
    if ld_paths:
        for seg in ld_paths.split(":"):
            if seg.strip():
                candidates.append(Path(seg.strip()) / "libCGCrypt.so")
    for p_str in _DEFAULT_CGCRYPT_PATHS:
        candidates.append(Path(p_str))

    for p in candidates:
        if p.is_file():
            return p
    return None


def verify_lib_cg_crypt_loadable(explicit_path: str | None = None) -> tuple[bool, str]:
    """
    實測驗證 Linux `libCGCrypt.so` 是否存在、具讀取權限且可透過 `ctypes.CDLL` 載入（K0 PoC / T39）。
    """
    lib_path = find_lib_cg_crypt(explicit_path)
    if lib_path is None:
        return False, "找不到凱基 Linux 簽章函式庫 libCGCrypt.so（請放置於 /lib/x86_64-linux-gnu/ 或設定 KGI_LIBCGCRYPT_PATH / LD_LIBRARY_PATH）"
    if not os.access(lib_path, os.R_OK):
        return False, f"libCGCrypt.so 缺少讀取權限：{lib_path}"
    try:
        ctypes.CDLL(str(lib_path))
    except OSError as exc:
        return False, f"無法載入 libCGCrypt.so ({lib_path})：{exc}"
    return True, f"LIBCGCRYPT_LOADED:{lib_path}"


def parse_kgi_margin(
    raw: Any,
    *,
    request_id: str,
    account_alias: str,
    now_utc: datetime,
) -> MarginSnapshot:
    """
    SD v3.0 第 3.2 節：`FutAccount.Margin` 欄位映射：
    `EQUITY -> equity`, `IAMT -> initial_margin`, `MAMT -> maintenance_margin`, `EXCESS -> available_margin`。
    缺值一律保留 `None`，絕不填假 0。
    """
    rows = _rows_from_sdk_result(raw)
    if not rows:
        return MarginSnapshot(
            snapshot_id=f"m-{request_id}",
            account_alias=account_alias,
            trading_day=taipei_date(now_utc),
            received_at=now_utc,
            status=DataStatus.UNAVAILABLE,
            source="KGI_MARGIN",
            request_id=request_id,
            error_message="凱基 FutAccount.Margin 回傳空資料",
        )
    row = rows[0]
    return MarginSnapshot(
        snapshot_id=f"m-{request_id}",
        account_alias=account_alias,
        trading_day=taipei_date(now_utc),
        received_at=now_utc,
        status=DataStatus.OK,
        source="KGI_MARGIN",
        request_id=request_id,
        yesterday_balance=_dec(_get_field(row, "LCTDAB", "YBAL", "YesterdayBalance", "yesterday_balance")),
        today_balance=_dec(_get_field(row, "balance", "TBAL", "TodayBalance", "today_balance")),
        deposit_withdrawal=_dec(_get_field(row, "DWAMT", "INOUT", "DepositWithdrawal", "deposit_withdrawal")),
        equity=_dec(_get_field(row, "EQUITY", "Equity", "equity")),
        equity_amount=_dec(_get_field(row, "ActMarketValue", "EQUITY_AMOUNT", "NetEquity", "EQUITY", "equity")),
        initial_margin=_dec(_get_field(row, "IAMT", "InitialMargin", "initial_margin")),
        maintenance_margin=_dec(_get_field(row, "MAMT", "MaintenanceMargin", "maintenance_margin")),
        available_margin=_dec(_get_field(row, "EXCESS", "ORDEXCESS", "AvailableMargin", "available_margin")),
        plus_margin=_dec(_get_field(row, "AddMargin", "PLUS_MARGIN", "plus_margin")),
        margin_call=_dec(_get_field(row, "MarginCall", "CALL", "margin_call")),
        risk_indicator=_dec(_get_field(row, "FULLRISK", "RISK", "RiskIndicator", "risk_indicator")),
        risk_indicator_unit_verified=False,
        future_open_position=_dec(_get_field(row, "PRTLOS", "FPL", "FutureOpenPL", "future_open_position")),
        future_settle_profitloss=_dec(_get_field(row, "TPRTLOS", "OSPRTLOS")),
        option_open_position=_dec(_get_field(row, "OPL", "OptionOpenPL", "option_open_position")),
        fee=_dec(_get_field(row, "ORIGNFEE", "FEE", "Fee", "fee")),
        tax=_dec(_get_field(row, "CTAXAMT", "TAX", "Tax", "tax")),
    )


def parse_kgi_positions(
    raw: Any,
    *,
    code_to_key: dict[str, str] | None = None,
) -> list[RawBrokerPosition]:
    """
    SD v3.0 第 3.2 節（經 kgisuperpy 2.1.4 K0 PoC 核對）：
    解析 `FutAccount.PositionDetail`（相容單列雙腳合併格式 `Symbol`/`Symbol2` 與逐腳分列格式，含 `SPREAD`/`spKey`）。
    """
    cmap = code_to_key or {}
    out: list[RawBrokerPosition] = []

    def _build_leg(
        row: Any,
        *,
        suffix: str,
        native_sp_key: str | None,
        other_leg_summary: str | None,
    ) -> RawBrokerPosition | None:
        code = str(
            _get_field(
                row,
                f"Symbol{suffix}",
                f"ComID{suffix}",
                f"code{suffix}",
                "contract_code" if not suffix else "",
                default="",
            )
            or ""
        ).strip()
        if not code:
            return None
        qty_raw = _get_field(row, f"Qty{suffix}", f"OpenQty{suffix}", "quantity" if not suffix else "", "qty" if not suffix else "", default=0)
        try:
            qty = int(float(qty_raw or 0))
        except (ValueError, TypeError):
            return None
        if qty <= 0:
            return None

        bs_raw = str(_get_field(row, f"BS{suffix}", f"Side{suffix}", "BuySell" if not suffix else "", "direction" if not suffix else "", default="") or "").strip().upper()
        side = Side.LONG if bs_raw in ("B", "BUY", "LONG", "1") else Side.SHORT
        avg = (
            _dec(_get_field(row, f"TrdPrice{suffix}", f"AvgPrice{suffix}", f"DealPrice{suffix}", f"Price{suffix}", "avg_price" if not suffix else ""))
            or Decimal("0")
        )
        last_px = _dec(_get_field(row, f"MPrice{suffix}", f"LastPrice{suffix}", "MarketPrice" if not suffix else "", "last_price" if not suffix else ""))
        pnl = _dec(_get_field(row, f"PRTLOS{suffix}", f"PL{suffix}", "UnrealizedPL" if not suffix else "", "broker_pnl" if not suffix else ""))
        day_trade = str(_get_field(row, "DayTrade", default="N") or "N").strip().upper() == "Y"

        ck = cmap.get(code, code)
        return RawBrokerPosition(
            contract_key=ck,
            broker_code=code,
            side=side,
            qty=qty,
            avg_price=avg,
            last_price=last_px,
            broker_pnl=pnl,
            position_id_ref=str(_get_field(row, f"OrdNo{suffix}", "SeqNo", "OrderNo", "id", default="") or ""),
            is_special_daytrade=day_trade,
            native_spread_key=native_sp_key,
            native_spread_leg2=other_leg_summary,
        )

    for row in _rows_from_sdk_result(raw):
        is_spread = str(_get_field(row, "SPREAD", "Spread", "is_spread", default="N") or "N").strip().upper() in ("Y", "YES", "1", "TRUE")
        sp_key_raw = _get_field(row, "spKey", "SpKey", "SPKEY", "native_spread_key")
        native_sp_key = str(sp_key_raw).strip() if (is_spread and sp_key_raw is not None and str(sp_key_raw).strip()) else None

        leg2_sym = str(_get_field(row, "Symbol2", "ComID2", default="") or "").strip()
        leg2_bs = str(_get_field(row, "BS2", default="") or "").strip()
        leg2_qty = _get_field(row, "Qty2", default=0)
        leg2_summary = f"{leg2_sym}:{_get_field(row, 'CP2', default='')}:{_get_field(row, 'StrikePrice2', default='')}" if leg2_sym else None

        leg1 = _build_leg(row, suffix="", native_sp_key=native_sp_key, other_leg_summary=leg2_summary)
        if leg1 is not None:
            out.append(leg1)

        # kgisuperpy 2.1.4 PositionDetail 會把 SPREAD='Y' 兩腳合併於同一列（帶 Symbol2/BS2/Qty2/TrdPrice2）
        if is_spread and leg2_sym and leg2_bs and leg2_qty:
            leg1_summary = f"{leg1.broker_code}:{_get_field(row, 'CP', default='')}:{_get_field(row, 'StrikePrice', default='')}" if leg1 else None
            leg2 = _build_leg(row, suffix="2", native_sp_key=native_sp_key, other_leg_summary=leg1_summary)
            if leg2 is not None:
                out.append(leg2)

    return out


def parse_swquote_packet(
    packet: Any,
    *,
    code_to_key: dict[str, str],
    now_utc: datetime,
    now_mono_ms: float,
    quote_seq: int,
) -> BookQuote | None:
    """
    SD v3.0 第 3.3 節 & K0 PoC 核對（`kgisuperpy==2.1.4` `SWMarketData`）：
    - 支援真實 `SWMarketData` 小寫屬性（`symbol`, `data_type`, `bid_prices`, `bid_volumes`, `ask_prices`, `ask_volumes`,
      `close`, `simtrade`, `status_remarks`, `datetime`）與字典測試封包。
    - 非五檔封包（例如 `TotalMatchInfo=3`, `DayHighLow=4`, `OpenInfo=5`）直接略過不污染既有五檔。
    - 試撮同時檢核 `simtrade == 1` 與 `status_remarks` bit7 (`0x80` = 試算揭示)。
    """
    # 若為 SWMarketData 僅攜帶累計量／高低價之非五檔封包，直接略過
    dt_raw = _get_field(packet, "data_type", "DataType")
    if dt_raw is not None:
        try:
            dt_int = int(dt_raw)
            if dt_int in (3, 4, 5):  # TotalMatchInfo / DayHighLow / OpenInfo 不含買賣五檔
                return None
        except (ValueError, TypeError):
            pass

    code = str(_get_field(packet, "symbol", "Symbol", "ComID", "Code", "contract_key", "code", default="") or "").strip()
    if not code:
        return None
    ck = code_to_key.get(code, code)

    bids = _get_field(packet, "bid_prices", "BidPrices", "BidPrice", "bid_price")
    asks = _get_field(packet, "ask_prices", "AskPrices", "AskPrice", "ask_price")
    bid_vols = _get_field(packet, "bid_volumes", "BidVolumes", "BidVolume", "BidQty", "bid_volume")
    ask_vols = _get_field(packet, "ask_volumes", "AskVolumes", "AskVolume", "AskQty", "ask_volume")

    bid = _dec(bids[0]) if isinstance(bids, (list, tuple)) and bids else _dec(_get_field(packet, "Bid1", "BestBid", "bid", "Bid"))
    ask = _dec(asks[0]) if isinstance(asks, (list, tuple)) and asks else _dec(_get_field(packet, "Ask1", "BestAsk", "ask", "Ask"))
    raw_bq = bid_vols[0] if isinstance(bid_vols, (list, tuple)) and bid_vols else _get_field(packet, "BidVol1", "BidQty1", "bid_qty", "BestBidQty", default=0)
    raw_aq = ask_vols[0] if isinstance(ask_vols, (list, tuple)) and ask_vols else _get_field(packet, "AskVol1", "AskQty1", "ask_qty", "BestAskQty", default=0)
    try:
        bid_qty = int(float(raw_bq or 0))
    except (ValueError, TypeError):
        bid_qty = 0
    try:
        ask_qty = int(float(raw_aq or 0))
    except (ValueError, TypeError):
        ask_qty = 0

    last_px = _dec(_get_field(packet, "close", "MatchPrice", "LastPrice", "Close", "last_price", "price"))

    # 雙重試撮判定：simtrade 旗標 OR status_remarks bit7 (0x80 = 試算揭示)
    sim_raw = _get_field(packet, "simtrade", "SimFlag", "IsSimTrade", "is_simtrade", "SimTrade", "TrialFlag", default=False)
    if isinstance(sim_raw, bool):
        is_sim = sim_raw
    else:
        is_sim = str(sim_raw).strip().upper() in ("1", "Y", "YES", "TRUE", "SIM", "T")

    remarks_raw = _get_field(packet, "status_remarks", "StatusRemarks")
    if remarks_raw is not None:
        try:
            if (int(remarks_raw) & 0x80) != 0:
                is_sim = True
        except (ValueError, TypeError):
            pass

    ex_ts_raw = _get_field(packet, "datetime", "ExchangeTime", "MatchTime", "Time", "exchange_ts", "ts")
    ex_ts: datetime | None = now_utc
    if isinstance(ex_ts_raw, datetime):
        ex_ts = ensure_utc(ex_ts_raw)
    elif isinstance(ex_ts_raw, (int, float)) and ex_ts_raw > 1_000_000_000:
        # 支援秒或毫秒 Unix timestamp
        ts_s = float(ex_ts_raw) / 1000.0 if ex_ts_raw > 1e12 else float(ex_ts_raw)
        ex_ts = datetime.fromtimestamp(ts_s, tz=timezone.utc)
    elif isinstance(ex_ts_raw, str) and ex_ts_raw.strip():
        try:
            ex_ts = ensure_utc(datetime.fromisoformat(ex_ts_raw.strip()))
        except ValueError:
            ex_ts = now_utc

    fp = f"{ck}:{bid}:{bid_qty}:{ask}:{ask_qty}:{is_sim}"
    return BookQuote(
        quote_id=f"kgiq-{quote_seq}",
        contract_key=ck,
        bid=bid,
        bid_qty=bid_qty,
        ask=ask,
        ask_qty=ask_qty,
        last_price=last_px,
        exchange_ts=ex_ts,
        received_at=now_utc,
        received_mono_ms=now_mono_ms,
        seq=quote_seq,
        is_simtrade=is_sim,
        fingerprint=fp,
    )


def parse_kgi_exec_report(
    report: Any,
    *,
    account_alias: str,
    code_to_key: dict[str, str],
    now_utc: datetime,
) -> list[FillEvent]:
    """
    SD v3.0 第 3.4 節：將 `FutAccount.ExecReport` 映射為統一 `FillEvent`（支援 `Market=3` 選擇權複式雙腳拆解）。
    """
    fills: list[FillEvent] = []
    for row in _rows_from_sdk_result(report):
        broker_key = str(_get_field(row, "OrderNo", "OrdNo", "SeqNo", "broker_key", default="") or "").strip()
        deal_id = str(_get_field(row, "MatchNo", "DealNo", "ExecID", "deal_id", default="") or "").strip() or None
        market = str(_get_field(row, "Market", "MarketType", default="") or "").strip()

        # 第一腳（單式或複式腳 1）
        code1 = str(_get_field(row, "ComID", "Symbol", "code", default="") or "").strip()
        qty1 = int(float(_get_field(row, "MatchQty", "Qty", "qty", default=0) or 0))
        px1 = _dec(_get_field(row, "MatchPrice", "Price", "price"))
        if code1 and qty1 > 0 and px1 is not None:
            fills.append(
                FillEvent(
                    account_alias=account_alias,
                    trading_day=taipei_date(now_utc),
                    broker_key=broker_key,
                    deal_id=f"{deal_id}:L1" if (deal_id and market == "3") else deal_id,
                    contract_key=code_to_key.get(code1, code1),
                    qty=qty1,
                    price=px1,
                    exchange_ts=now_utc,
                    received_at=now_utc,
                )
            )

        # 選擇權複式（Market=3）第二腳成交明細
        if market == "3":
            code2 = str(_get_field(row, "ComID2", "Symbol2", default="") or "").strip()
            qty2 = int(float(_get_field(row, "MatchQty2", "Qty2", default=qty1) or 0))
            px2 = _dec(_get_field(row, "MatchPrice2", "Price2"))
            if code2 and qty2 > 0 and px2 is not None:
                fills.append(
                    FillEvent(
                        account_alias=account_alias,
                        trading_day=taipei_date(now_utc),
                        broker_key=broker_key,
                        deal_id=f"{deal_id}:L2" if deal_id else None,
                        contract_key=code_to_key.get(code2, code2),
                        qty=qty2,
                        price=px2,
                        exchange_ts=now_utc,
                        received_at=now_utc,
                    )
                )
    return fills


class KgiBrokerAdapter:
    """凱基期貨 `kgisuperpy` 統一轉接器（完整實作 `BrokerAdapter` 協議）。"""

    def __init__(
        self,
        *,
        mode: EnvironmentMode,
        account_alias: str,
        broker_id: str,
        account_id: str,
        allowed_products: list[str],
        lib_cg_crypt_path: str | None = None,
        clock: Clock | None = None,
        logger: GuardLogger | None = None,
        sdk_factory: Callable[[str, str, bool], Any] | None = None,
        max_subscriptions: int = 120,
        min_acct_query_interval_s: float | None = None,
    ) -> None:
        self.mode = mode
        self._alias = account_alias
        self._target_broker_id = broker_id
        self._target_account_id = account_id
        self._allowed_products = {p.upper() for p in allowed_products}
        self._lib_cg_crypt_path = lib_cg_crypt_path
        self._clock = clock or SystemClock()
        self._logger = logger
        self._sdk_factory = sdk_factory
        self._max_subscriptions = max_subscriptions
        # 凱基實測帳務查詢（Margin / PositionDetail / OrderReport / COVER）強制 >= 5 秒冷卻；
        # 單元測試注入 sdk_factory 時預設為 0.0 秒以維持高速執行。
        self._min_acct_query_interval_s = (
            float(min_acct_query_interval_s)
            if min_acct_query_interval_s is not None
            else (0.0 if sdk_factory is not None else 5.2)
        )

        self._api: Any = None
        self._kgi_mod: Any = None
        self._account_id_obj: AccountIdentity | None = None
        self._connected = False

        self._lock = threading.RLock()
        self._acct_query_lock = threading.Lock()
        self._last_acct_query_mono: float = 0.0
        self._instruments_by_key: dict[str, InstrumentSpec] = {}
        self._code_to_key: dict[str, str] = {}
        self._key_to_code: dict[str, str] = {}
        self._subscribed_keys: set[str] = set()
        self._last_order_mono: float = 0.0
        self._quote_seq: int = 0

        self._on_quote: Callable[[BookQuote], None] | None = None
        self._on_order: Callable[[BrokerOrderInfo], None] | None = None
        self._on_fill: Callable[[FillEvent], None] | None = None
        self._on_disconnect: Callable[[str], None] | None = None

    @property
    def capabilities(self) -> BrokerCapabilities:
        return BrokerCapabilities(
            broker_type="kgi",
            broker_label="KGI",
            supports_sim_combo_order=False,
            supports_native_spread_key=True,
            sim_trading_hours_only=True,
            sim_hours_note="凱基測試環境 (SIM) 僅營業日 10:00–22:00（台灣 IP）開放，下單間隔須 >= 1 秒；複式 SIM 待實測",
            min_order_interval_ms=1000,
            max_quote_subscriptions=self._max_subscriptions,
        )

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def account(self) -> AccountIdentity | None:
        return self._account_id_obj

    def verify_ca_signing(self) -> tuple[bool, str]:
        """驗證 Linux `libCGCrypt.so` 憑證簽章環境（OBSERVE/SIM 僅回報狀態，LIVE 強制要求通過）。"""
        ok, detail = verify_lib_cg_crypt_loadable(self._lib_cg_crypt_path)
        if not ok and self.mode == EnvironmentMode.LIVE:
            return False, detail
        return ok, detail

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

    def register_instruments(self, instruments: list[InstrumentSpec]) -> None:
        """預先註冊商品規格對照表（供 `SWQuote` 與測試映射使用）。"""
        with self._lock:
            for inst in instruments:
                self._instruments_by_key[inst.contract_key] = inst
                self._code_to_key[inst.broker_code] = inst.contract_key
                self._key_to_code[inst.contract_key] = inst.broker_code

    def connect(self) -> AccountIdentity:
        """
        登入凱基期貨並綁定指定白名單期貨帳號：
        - `SIM` 模式強制檢查營業日 10:00–22:00 開放時段（T39）。
        - `LIVE` 模式強制通過 `libCGCrypt.so` 簽章自檢（T39）。
        """
        if self.mode == EnvironmentMode.SIM:
            sim_ok, sim_msg = is_kgi_sim_open(self._clock.now_utc())
            if not sim_ok:
                raise BrokerAuthError(sim_msg)

        if self.mode == EnvironmentMode.LIVE:
            ca_ok, ca_msg = self.verify_ca_signing()
            if not ca_ok:
                raise BrokerAuthError(f"凱基 LIVE 啟動前簽章自檢失敗（強制停單）：{ca_msg}")

        person_id = os.environ.get("KGI_PERSON_ID", "").strip()
        password = os.environ.get("KGI_PASSWORD", "").strip()
        if self._sdk_factory is None and (not person_id or not password):
            raise BrokerAuthError("缺少 KGI_PERSON_ID 或 KGI_PASSWORD 環境變數（請設定於 .env.kgi）")

        is_sim = self.mode == EnvironmentMode.SIM
        try:
            if self._sdk_factory is not None:
                self._api = self._sdk_factory(person_id, password, is_sim)
            else:
                import kgisuperpy as kgi  # type: ignore[import-not-found]

                self._kgi_mod = kgi
                self._api = kgi.login(person_id, password, is_sim)
        except Exception as exc:
            safe = redact_text(str(exc), [person_id, password])
            raise BrokerAuthError(f"凱基 kgisuperpy 登入失敗 [{type(exc).__name__}]：{safe}") from None

        if self._api is None or not (
            hasattr(self._api, "show_account")
            or hasattr(self._api, "list_accounts")
            or hasattr(self._api, "FutAccount")
        ):
            raise BrokerAuthError(
                "凱基登入未完成（回傳物件缺少帳務介面；常見原因：CA 簽章失敗或 $HOME/<身分證>.dat 內 PFX 路徑錯誤）"
            )

        # 精確比對並綁定指定期貨帳戶（FR01 / T01 絕不回退至其他帳戶）
        # kgisuperpy 2.1.4 正式方法為 show_account()（欄位鍵為 account / broker_id / account_flag）
        try:
            accts: list[Any] = []
            if hasattr(self._api, "show_account"):
                accts = list(self._api.show_account() or [])
            elif hasattr(self._api, "list_accounts"):
                accts = list(self._api.list_accounts() or [])

            if accts and not any(
                str(_get_field(a, "account", "account_id", "Account", "AcctNo", default="")).strip() == self._target_account_id
                for a in accts
            ):
                raise AccountNotFoundError(
                    f"凱基登入後找不到指定白名單期貨帳戶 ****{self._target_account_id[-4:]}（拒絕退回其他帳戶）"
                )
            if hasattr(self._api, "set_FutAccount"):
                self._api.set_FutAccount(self._target_account_id)
        except AccountNotFoundError:
            self.disconnect()
            raise
        except Exception as exc:
            self.disconnect()
            safe = redact_text(str(exc), [person_id, password, self._target_account_id])
            raise AccountNotFoundError(f"凱基綁定期貨帳號失敗：{safe}") from None

        ca_loaded, _ = verify_lib_cg_crypt_loadable(self._lib_cg_crypt_path)
        masked = f"****{self._target_account_id[-4:]}" if len(self._target_account_id) >= 4 else "****"
        self._account_id_obj = AccountIdentity(
            alias=self._alias,
            broker_id=self._target_broker_id,
            account_id=self._target_account_id,
            account_mask=masked,
            signed=ca_loaded or (self.mode != EnvironmentMode.LIVE),
            can_trade=(self.mode in (EnvironmentMode.SIM, EnvironmentMode.LIVE)),
        )
        self._connected = True
        self._bind_callbacks()
        return self._account_id_obj

    def _bind_callbacks(self) -> None:
        if self._api is None:
            return
        swq = getattr(self._api, "SWQuote", None)
        if swq is not None:
            for attr in ("set_cb", "set_on_orderbook", "on_orderbook", "set_callback"):
                fn = getattr(swq, attr, None)
                if callable(fn):
                    try:
                        fn(self.on_swquote_packet)
                        break
                    except Exception:
                        pass

    def on_swquote_packet(self, packet: Any) -> BookQuote | None:
        """`SWQuote` 推播入口：零計算、零寫庫，僅轉換為不可變 `BookQuote` 並投入事件佇列。"""
        with self._lock:
            self._quote_seq += 1
            seq = self._quote_seq
            cmap = dict(self._code_to_key)
        q = parse_swquote_packet(
            packet,
            code_to_key=cmap,
            now_utc=self._clock.now_utc(),
            now_mono_ms=self._clock.monotonic_ms(),
            quote_seq=seq,
        )
        if q is not None and self._on_quote is not None:
            self._on_quote(q)
        return q

    def disconnect(self) -> None:
        if self._api is not None and hasattr(self._api, "logout"):
            try:
                self._api.logout()
            except Exception:
                pass
        self._connected = False
        self._subscribed_keys.clear()

    def fetch_instruments(self, as_of: datetime) -> list[InstrumentSpec]:
        with self._lock:
            return list(self._instruments_by_key.values())

    def subscribe_contracts(self, contract_keys: set[str]) -> set[str]:
        """統一透過 `SWQuote.subscribe` 訂閱微台／大台／TXO 五檔與成交（SD §3.3）。"""
        desired = set(sorted(contract_keys)[: self._max_subscriptions])
        with self._lock:
            to_add = desired - self._subscribed_keys
            to_remove = self._subscribed_keys - desired
            k2c = dict(self._key_to_code)

        swq = getattr(self._api, "SWQuote", None) if self._api is not None else None
        if swq is not None and self._connected:
            for ck in sorted(to_add):
                sym = k2c.get(ck, ck)
                try:
                    swq.subscribe(sym)
                    with self._lock:
                        self._subscribed_keys.add(ck)
                except Exception:
                    pass
            if hasattr(swq, "unsubscribe"):
                for ck in sorted(to_remove):
                    sym = k2c.get(ck, ck)
                    try:
                        swq.unsubscribe(sym)
                    except Exception:
                        pass
                    with self._lock:
                        self._subscribed_keys.discard(ck)
        else:
            with self._lock:
                self._subscribed_keys = desired

        with self._lock:
            return set(self._subscribed_keys)

    def _pace_acct_query(self) -> None:
        """遵守凱基帳務主機 5 秒查詢冷卻（避免觸發「查詢間隔小於5秒」回傳 None）。"""
        if self._min_acct_query_interval_s <= 0:
            return
        with self._acct_query_lock:
            now_m = pytime.monotonic()
            if self._last_acct_query_mono > 0:
                elapsed = now_m - self._last_acct_query_mono
                wait_s = self._min_acct_query_interval_s - elapsed
                if wait_s > 0:
                    pytime.sleep(wait_s)
            self._last_acct_query_mono = pytime.monotonic()

    def fetch_margin(self, request_id: str) -> MarginSnapshot:
        now = self._clock.now_utc()
        fut_acct = getattr(self._api, "FutAccount", None) if self._api is not None else None
        if fut_acct is None or not hasattr(fut_acct, "Margin"):
            return MarginSnapshot(
                snapshot_id=f"m-{request_id}",
                account_alias=self._alias,
                trading_day=taipei_date(now),
                received_at=now,
                status=DataStatus.UNAVAILABLE,
                source="KGI_MARGIN",
                request_id=request_id,
                error_message="凱基 FutAccount.Margin 介面不可用",
            )
        self._pace_acct_query()
        raw = fut_acct.Margin()
        return parse_kgi_margin(raw, request_id=request_id, account_alias=self._alias, now_utc=self._clock.now_utc())

    def fetch_positions(self, request_id: str) -> list[RawBrokerPosition]:
        fut_acct = getattr(self._api, "FutAccount", None) if self._api is not None else None
        if fut_acct is None or not hasattr(fut_acct, "PositionDetail"):
            return []
        self._pace_acct_query()
        raw = fut_acct.PositionDetail()
        if raw is None:
            raise BrokerRateLimitError(
                "凱基 FutAccount.PositionDetail 回傳 None（可能觸發 5 秒查詢節流或暫時逾時，拒絕誤判為空倉）"
            )
        with self._lock:
            cmap = dict(self._code_to_key)
        return parse_kgi_positions(raw, code_to_key=cmap)

    def fetch_realized_pnl(self, start_date: date, end_date: date) -> list[RealizedPnlItem]:
        return []

    def fetch_orders(self) -> list[BrokerOrderInfo]:
        fut_acct = getattr(self._api, "FutAccount", None) if self._api is not None else None
        if fut_acct is None or not hasattr(fut_acct, "OrderReport"):
            return []
        self._pace_acct_query()
        raw = fut_acct.OrderReport()
        if raw is None:
            raise BrokerRateLimitError("凱基 FutAccount.OrderReport 回傳 None（可能觸發 5 秒查詢節流或暫時逾時）")
        out: list[BrokerOrderInfo] = []
        with self._lock:
            cmap = dict(self._code_to_key)
        for row in _rows_from_sdk_result(raw):
            bkey = str(_get_field(row, "OrderNo", "OrdNo", "SeqNo", default="") or "").strip()
            code = str(_get_field(row, "ComID", "Symbol", default="") or "").strip()
            if not bkey or not code:
                continue
            bs = str(_get_field(row, "BS", "Action", default="") or "").upper()
            out.append(
                BrokerOrderInfo(
                    broker_key=bkey,
                    account_alias=self._alias,
                    contract_key=cmap.get(code, code),
                    broker_code=code,
                    action="Buy" if bs in ("B", "BUY") else "Sell",
                    octype=str(_get_field(row, "OCType", "OpenOffset", default="Cover") or "Cover"),
                    price=_dec(_get_field(row, "Price", "OrderPrice")) or Decimal("0"),
                    qty=int(float(_get_field(row, "Qty", "OrderQty", default=0) or 0)),
                    filled_qty=int(float(_get_field(row, "MatchQty", "FilledQty", default=0) or 0)),
                    cancelled_qty=int(float(_get_field(row, "CancelQty", default=0) or 0)),
                    status=str(_get_field(row, "Status", "OrderStatus", default="Submitted") or "Submitted"),
                    is_owned_by_system=False,
                    updated_at=self._clock.now_utc(),
                )
            )
        return out

    def place_close_order(self, req: OrderDispatchRequest) -> OrderDispatchResult:
        """嚴格鎖定 LMT / IOC / Cover；OBSERVE 物理禁單；SIM 遵守 >= 1 秒下單間隔。"""
        if self.mode == EnvironmentMode.OBSERVE:
            raise PermissionError("OBSERVE 唯讀模式嚴格禁止送出任何凱基委託")
        if req.price_type != "LMT" or req.order_type != "IOC" or req.octype != "Cover":
            raise ValueError("僅允許 LMT + IOC + Cover 平倉委託")

        # 凱基測試環境下單間隔保護（>= 1000 ms）
        now_m = pytime.monotonic()
        if self.mode == EnvironmentMode.SIM and (now_m - self._last_order_mono) * 1000.0 < self.capabilities.min_order_interval_ms:
            raise BrokerRateLimitError("凱基 SIM 下單間隔須大於 1 秒")

        fut_order = getattr(self._api, "FutOrder", None) if self._api is not None else None
        if fut_order is None or not hasattr(fut_order, "create_order"):
            return OrderDispatchResult(
                accepted=False,
                broker_key=None,
                status="Failed",
                error_code="KGI_ORDER_UNAVAILABLE",
                error_message="凱基 FutOrder.create_order 介面不可用",
            )

        self._last_order_mono = now_m
        try:
            res = fut_order.create_order(
                action=req.action,
                symbol=req.broker_code,
                qty=req.qty,
                price=float(req.price),
                price_type="LMT",
                time_in_force="IOC",
                octype="Cover",
            )
            bkey = str(_get_field(res, "OrderNo", "OrdNo", "SeqNo", "id", default="") or "") or f"kgi-{req.intent_id[-8:]}"
            return OrderDispatchResult(
                accepted=True,
                broker_key=bkey,
                status=str(_get_field(res, "Status", default="Submitted") or "Submitted"),
            )
        except Exception as exc:
            return OrderDispatchResult(
                accepted=False,
                broker_key=None,
                status="UNKNOWN",
                error_code="KGI_DISPATCH_EXCEPTION",
                error_message=redact_text(str(exc)),
                uncertain=True,
            )

    def cancel_order(self, broker_key: str) -> tuple[bool, str]:
        if self.mode == EnvironmentMode.OBSERVE:
            raise PermissionError("OBSERVE 唯讀模式禁止撤單")
        fut_order = getattr(self._api, "FutOrder", None) if self._api is not None else None
        if fut_order is None or not hasattr(fut_order, "cancel_order"):
            return False, "KGI_CANCEL_UNAVAILABLE"
        try:
            fut_order.cancel_order(broker_key)
            return True, "CANCEL_REQUESTED"
        except Exception as exc:
            return False, redact_text(str(exc))
