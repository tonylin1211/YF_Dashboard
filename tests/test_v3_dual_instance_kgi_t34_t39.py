"""
v3.0 單一程式碼庫＋雙獨立實例（永豐 + 凱基）驗收測試套件（SD v3.0 T34–T39）：
- T34：雙實例隔離與互斥（不同 DB/Port 並行成功；共用 DB 或共用 Port 啟動即拒；單一實例停止不影響另一實例）
- T35：BrokerAdapter 契約一致性（Replay / Shioaji / KGI 能力宣告、MarginSnapshot、RawBrokerPosition、ExecReport Market=3）
- T36：凱基 SWQuote 封包轉譯與無效報價過濾（試撮、無量、點差過寬絕不污染 HWM）
- T37：凱基原生 spKey 多組價差無歧義配對、硬持久化與單腳消失 BROKEN_PAIR + [KGI] Telegram 告警
- T38：能力宣告、健康端點實例主題色（永豐紅 #B91C1C / 凱基藍 #1D4ED8）與 Telegram 券商前綴區分
- T39：凱基 Linux libCGCrypt.so LIVE 簽章自檢失敗即擋、SIM 非營業日／22:00 後開放時段阻擋
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from shioaji_guard.adapters.kgi_adapter import (
    KgiBrokerAdapter,
    is_kgi_sim_open,
    parse_kgi_exec_report,
    parse_kgi_margin,
    parse_kgi_positions,
)
from shioaji_guard.adapters.protocol import AccountNotFoundError, BrokerAuthError, BrokerRateLimitError
from shioaji_guard.adapters.replay_adapter import ReplayBrokerAdapter
from shioaji_guard.adapters.shioaji_adapter import ShioajiBrokerAdapter
from shioaji_guard.api.app import create_app
from shioaji_guard.api.auth import AuthManager
from shioaji_guard.api.engine import GuardEngine
from shioaji_guard.audit.telegram import TelegramNotifier
from shioaji_guard.bootstrap.config import BrokerSection, InstanceConfig, TelegramConfig
from shioaji_guard.bootstrap.lock import InstanceLockError
from shioaji_guard.db.models import SpreadGroupRow
from shioaji_guard.domain.clock import FixedClock, TZ_TAIPEI, TZ_UTC
from shioaji_guard.domain.enums import (
    AlertSeverity,
    DataStatus,
    EnvironmentMode,
    OptionRight,
    Side,
    SpreadStatus,
)
from shioaji_guard.domain.models import InstrumentSpec
from shioaji_guard.valuation.rules import evaluate_rule
from tests.conftest import make_test_config


class _FakeKgiSdk:
    """可注入之凱基 kgisuperpy 假 SDK（驗證契約一致性、spKey 與 SWQuote，無須網路）。"""

    def __init__(self, positions: list[dict[str, Any]], margin: dict[str, Any]) -> None:
        self._positions = positions
        self._margin = margin
        self.selected_account: str | None = None
        self.subscribed_symbols: list[str] = []
        self.FutAccount = self
        self.SWQuote = self
        self.FutOrder = self

    def list_accounts(self) -> list[dict[str, Any]]:
        return [{"account_id": "7778889"}]

    def set_FutAccount(self, account_id: str) -> None:
        self.selected_account = account_id

    def Margin(self) -> list[dict[str, Any]]:
        return [self._margin]

    def PositionDetail(self) -> list[dict[str, Any]]:
        return list(self._positions)

    def OrderReport(self) -> list[dict[str, Any]]:
        return []

    def subscribe(self, symbol: str) -> None:
        self.subscribed_symbols.append(symbol)

    def logout(self) -> None:
        pass


def _make_txo(expiry: date, strike: int, right: OptionRight, code: str) -> InstrumentSpec:
    exp_ts = datetime(expiry.year, expiry.month, expiry.day, 13, 30, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
    return InstrumentSpec(
        contract_key=f"TXO-{expiry.strftime('%Y%m%d')}-{strike}-{right.value}",
        exchange="TAIFEX",
        product_code="TXO",
        broker_code=code,
        expiry_date=expiry,
        expiry_ts=exp_ts,
        week_label="W4",
        strike=Decimal(str(strike)),
        right=right,
        multiplier=Decimal("50"),
        tick_schedule="TXO_STD",
        lower_limit=Decimal("0.1"),
        upper_limit=Decimal("3000"),
    )


def test_t34_dual_instance_isolation_and_mutex(tmp_path: Path, day_clock: FixedClock) -> None:
    """T34：永豐(8001)與凱基(8002)可並行啟動；共用 DB 或共用 Port 立即拋出 InstanceLockError。"""
    cfg_sino = make_test_config(tmp_path, environment=EnvironmentMode.REPLAY, account_alias="DEMO").model_copy(
        update={
            "instance": InstanceConfig(
                instance_id="sinopac_main",
                display_name="永豐主帳戶",
                ui_theme_color="#B91C1C",
                bind_host="127.0.0.1",
                bind_port=8001,
                db_path=str(tmp_path / "data" / "sinopac.db"),
                lock_file=str(tmp_path / "data" / "sinopac.lock"),
            ),
            "broker": BrokerSection(type="replay", account_alias="DEMO"),
        }
    )
    cfg_kgi = make_test_config(tmp_path, environment=EnvironmentMode.REPLAY, account_alias="DEMO").model_copy(
        update={
            "instance": InstanceConfig(
                instance_id="kgi_main",
                display_name="凱基主帳戶",
                ui_theme_color="#1D4ED8",
                bind_host="127.0.0.1",
                bind_port=8002,
                db_path=str(tmp_path / "data" / "kgi.db"),
                lock_file=str(tmp_path / "data" / "kgi.lock"),
            ),
            "broker": BrokerSection(type="replay", account_alias="DEMO"),
        }
    )

    eng1 = GuardEngine(cfg_sino, clock=day_clock, use_instance_lock=True)
    eng2 = GuardEngine(cfg_kgi, clock=day_clock, use_instance_lock=True)
    eng1.start(start_background_threads=False)
    eng2.start(start_background_threads=False)

    try:
        # 1. 嘗試誤設同一個 SQLite DB（即使 Port 與 instance_id 不同）-> 必須立刻拒絕！
        cfg_dup_db = cfg_kgi.model_copy(
            update={
                "instance": InstanceConfig(
                    instance_id="dup_db_inst",
                    display_name="重複 DB 測試",
                    ui_theme_color="#1D4ED8",
                    bind_host="127.0.0.1",
                    bind_port=8003,
                    db_path=str(tmp_path / "data" / "sinopac.db"),
                    lock_file=str(tmp_path / "data" / "dup_db.lock"),
                )
            }
        )
        eng_dup_db = GuardEngine(cfg_dup_db, clock=day_clock, use_instance_lock=True)
        with pytest.raises(InstanceLockError):
            eng_dup_db.start(start_background_threads=False)

        # 2. 嘗試誤設同一個 Port 8002（即使 DB 與 instance_id 不同）-> 必須立刻拒絕！
        cfg_dup_port = cfg_kgi.model_copy(
            update={
                "instance": InstanceConfig(
                    instance_id="dup_port_inst",
                    display_name="重複 Port 測試",
                    ui_theme_color="#1D4ED8",
                    bind_host="127.0.0.1",
                    bind_port=8002,
                    db_path=str(tmp_path / "data" / "other.db"),
                    lock_file=str(tmp_path / "data" / "dup_port.lock"),
                )
            }
        )
        eng_dup_port = GuardEngine(cfg_dup_port, clock=day_clock, use_instance_lock=True)
        with pytest.raises(InstanceLockError):
            eng_dup_port.start(start_background_threads=False)

        # 3. 停止永豐實例，驗證凱基實例仍完全正常獨立運作
        eng1.stop()
        h2 = eng2.get_health_payload()
        assert h2["status"] == "OK" and h2["instance"]["instance_id"] == "kgi_main"
    finally:
        eng1.stop()
        eng2.stop()


def test_t35_broker_adapter_contract_consistency(day_clock: FixedClock) -> None:
    """T35：Replay / Shioaji / KGI 三者能力宣告與統一 Decimal 帳務／成交模型一致。"""
    now = day_clock.now_utc()
    rep = ReplayBrokerAdapter(clock=day_clock, seed_demo_data=False)
    sino = ShioajiBrokerAdapter(
        mode=EnvironmentMode.OBSERVE,
        account_alias="SINO",
        broker_id="F002000",
        account_id="1234567",
        allowed_products=["TMF", "TXO"],
        clock=day_clock,
    )
    kgi = KgiBrokerAdapter(
        mode=EnvironmentMode.OBSERVE,
        account_alias="KGI",
        broker_id="F004000",
        account_id="7778889",
        allowed_products=["TMF", "TXO"],
        clock=day_clock,
    )

    assert rep.capabilities.broker_label == "REPLAY"
    assert sino.capabilities.broker_label == "SINOPAC" and sino.capabilities.supports_sim_combo_order is False
    assert kgi.capabilities.broker_label == "KGI"
    assert kgi.capabilities.supports_native_spread_key is True
    assert kgi.capabilities.sim_trading_hours_only is True
    assert kgi.capabilities.min_order_interval_ms >= 1000

    # 驗證凱基 Margin 與 ExecReport (Market=3 複式雙腳) 映射純 Decimal
    m = parse_kgi_margin(
        {"EQUITY": "250000.5", "IAMT": "45000", "MAMT": "35000", "EXCESS": "205000.5"},
        request_id="req1",
        account_alias="KGI",
        now_utc=now,
    )
    assert m.status == DataStatus.OK
    assert m.equity == Decimal("250000.5")
    assert m.initial_margin == Decimal("45000")
    assert m.maintenance_margin == Decimal("35000")
    assert m.available_margin == Decimal("205000.5")

    # 驗證 kgisuperpy 2.1.4 真實單列雙腳合併 PositionDetail 格式（Symbol + Symbol2 + TrdPrice + spKey）
    merged_positions = parse_kgi_positions(
        [
            {
                "Symbol": "TXO40000L6",
                "BS": "S",
                "Qty": Decimal("1"),
                "TrdPrice": Decimal("110"),
                "MPrice": Decimal("90"),
                "PRTLOS": Decimal("1000"),
                "SPREAD": "Y",
                "spKey": "SP_MERGED_1",
                "Symbol2": "TXO40200L6",
                "BS2": "B",
                "Qty2": Decimal("1"),
                "TrdPrice2": Decimal("50"),
                "MPrice2": Decimal("40"),
                "PRTLOS2": Decimal("-500"),
            }
        ],
        code_to_key={"TXO40000L6": "TXO-20261223-40000-C", "TXO40200L6": "TXO-20261223-40200-C"},
    )
    assert len(merged_positions) == 2
    assert merged_positions[0].native_spread_key == "SP_MERGED_1" and merged_positions[0].side == Side.SHORT
    assert merged_positions[1].native_spread_key == "SP_MERGED_1" and merged_positions[1].side == Side.LONG
    assert merged_positions[0].avg_price == Decimal("110") and merged_positions[1].avg_price == Decimal("50")

    fills = parse_kgi_exec_report(
        {
            "OrderNo": "ORD999",
            "MatchNo": "M001",
            "Market": "3",
            "ComID": "TXO40000L6",
            "MatchQty": 1,
            "MatchPrice": "45.5",
            "ComID2": "TXO40200L6",
            "MatchQty2": 1,
            "MatchPrice2": "12.0",
        },
        account_alias="KGI",
        code_to_key={"TXO40000L6": "TXO-20261223-40000-C", "TXO40200L6": "TXO-20261223-40200-C"},
        now_utc=now,
    )
    assert len(fills) == 2
    assert fills[0].deal_id == "M001:L1" and fills[0].price == Decimal("45.5")
    assert fills[1].deal_id == "M001:L2" and fills[1].price == Decimal("12.0")


def test_t36_kgi_swquote_translation_and_bad_quote_filtering(day_clock: FixedClock) -> None:
    """T36：SWQuote Orderbook 封包轉譯，正確過濾試撮／無量／寬點差，絕不污染 HWM。"""
    now = day_clock.now_utc()
    tmf = InstrumentSpec(
        contract_key="TMF-20261216",
        exchange="TAIFEX",
        product_code="TMF",
        broker_code="TMFL6",
        expiry_date=date(2026, 12, 16),
        expiry_ts=datetime(2026, 12, 16, 13, 30, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC),
        week_label="M1",
        strike=None,
        right=None,
        multiplier=Decimal("10"),
        tick_schedule="TMF_STD",
        lower_limit=Decimal("20000"),
        upper_limit=Decimal("26000"),
    )
    kgi = KgiBrokerAdapter(
        mode=EnvironmentMode.OBSERVE,
        account_alias="KGI",
        broker_id="F004000",
        account_id="7778889",
        allowed_products=["TMF", "TXO"],
        clock=day_clock,
    )
    kgi.register_instruments([tmf])
    received = []
    kgi.set_callbacks(
        on_quote=received.append,
        on_order=lambda _o: None,
        on_fill=lambda _f: None,
        on_disconnect=lambda _r: None,
    )

    q_ok = kgi.on_swquote_packet({"symbol": "TMFL6", "data_type": 1, "bid_prices": ["23050"], "bid_volumes": [5], "ask_prices": ["23051"], "ask_volumes": [6], "simtrade": 0, "status_remarks": 0})
    q_sim = kgi.on_swquote_packet({"symbol": "TMFL6", "data_type": 1, "bid_prices": ["23999"], "bid_volumes": [5], "ask_prices": ["24000"], "ask_volumes": [6], "simtrade": 0, "status_remarks": 0x80})  # bit7=試算揭示
    q_zero = kgi.on_swquote_packet({"symbol": "TMFL6", "data_type": 1, "bid_prices": ["23999"], "bid_volumes": [0], "ask_prices": ["24000"], "ask_volumes": [6], "simtrade": 0, "status_remarks": 0})
    q_ignored = kgi.on_swquote_packet({"symbol": "TMFL6", "data_type": 4, "high": 24000, "low": 22000})  # DayHighLow 非五檔應略過
    assert q_ignored is None
    assert len(received) == 3 and q_ok is not None and q_sim is not None and q_zero is not None
    assert q_ok.contract_key == "TMF-20261216" and q_ok.is_simtrade is False
    assert q_sim.is_simtrade is True
    assert q_zero.bid_qty == 0

    from shioaji_guard.domain.enums import Classification, MetricType, QuantityMode, SessionKind
    from shioaji_guard.domain.models import EvaluationBasis, RuleSpec, RuleTrailingSnapshot

    rule = RuleSpec(
        rule_id="kgi_tmf_tr",
        version=1,
        contract_key=tmf.contract_key,
        side=Side.LONG,
        classification=Classification.INDEPENDENT,
        session=SessionKind.DAY,
        metric=MetricType.POINTS,
        stop_loss=Decimal("40"),
        take_profit=None,
        quantity_mode=QuantityMode.ALL,
        quantity=None,
        confirm_events=1,
        confirm_window_ms=5000,
        max_slippage_ticks=2,
        max_spread_ticks=5,
        max_quote_age_ms=3000,
        max_order_qty=5,
        trailing_activate_pts=Decimal("0"),
        trailing_drawback_pts=Decimal("15"),
    )
    basis = EvaluationBasis("KGI:TMF-20261216:LONG", tmf.contract_key, Side.LONG, 1, Decimal("23000"), Decimal("10"), 1, 1)
    o1 = evaluate_rule(rule, basis, q_ok, now_utc=now, instrument=tmf, now_mono_ms=day_clock.monotonic_ms(), trailing=RuleTrailingSnapshot())
    assert o1.valid_quote and o1.next_trailing is not None and o1.next_trailing.hwm_profit_pts == Decimal("50")

    # 試撮與無量封包不可污染 HWM
    for bad_q in (q_sim, q_zero):
        ob = evaluate_rule(rule, basis, bad_q, now_utc=now, instrument=tmf, now_mono_ms=day_clock.monotonic_ms(), trailing=o1.next_trailing)
        assert not ob.valid_quote and ob.next_trailing == o1.next_trailing


def test_t37_t38_kgi_native_spkey_broken_pair_and_ui_branding(tmp_path: Path, day_clock: FixedClock) -> None:
    """T37 + T38：凱基原生 spKey 自動產出無歧義配對、斷腳轉 BROKEN_PAIR + [KGI] Telegram，以及前端主題色／能力宣告。"""
    exp = date(2026, 12, 23)
    c400 = _make_txo(exp, 40000, OptionRight.CALL, "TXO40000L6")
    c402 = _make_txo(exp, 40200, OptionRight.CALL, "TXO40200L6")
    c401 = _make_txo(exp, 40100, OptionRight.CALL, "TXO40100L6")
    c403 = _make_txo(exp, 40300, OptionRight.CALL, "TXO40300L6")

    fake_sdk = _FakeKgiSdk(
        positions=[
            {"ComID": "TXO40000L6", "BS": "S", "Qty": 1, "AvgPrice": "110", "SPREAD": "Y", "spKey": "SP001", "ComID2": "TXO40200L6"},
            {"ComID": "TXO40200L6", "BS": "B", "Qty": 1, "AvgPrice": "50", "SPREAD": "Y", "spKey": "SP001", "ComID2": "TXO40000L6"},
            {"ComID": "TXO40100L6", "BS": "S", "Qty": 1, "AvgPrice": "80", "SPREAD": "Y", "spKey": "SP002", "ComID2": "TXO40300L6"},
            {"ComID": "TXO40300L6", "BS": "B", "Qty": 1, "AvgPrice": "30", "SPREAD": "Y", "spKey": "SP002", "ComID2": "TXO40100L6"},
        ],
        margin={"EQUITY": "500000", "IAMT": "40000", "MAMT": "30000", "EXCESS": "460000"},
    )
    kgi_adapter = KgiBrokerAdapter(
        mode=EnvironmentMode.OBSERVE,
        account_alias="KGI_FUT_MAIN",
        broker_id="F004000",
        account_id="7778889",
        allowed_products=["TMF", "TXO"],
        clock=day_clock,
        sdk_factory=lambda _u, _p, _s: fake_sdk,
    )
    kgi_adapter.register_instruments([c400, c402, c401, c403])

    cfg = make_test_config(
        tmp_path,
        environment=EnvironmentMode.OBSERVE,
        account_alias="KGI_FUT_MAIN",
        broker_id="F004000",
        account_id="7778889",
    ).model_copy(
        update={
            "instance": InstanceConfig(
                instance_id="kgi_main",
                display_name="凱基主帳戶",
                ui_theme_color="#1D4ED8",
                bind_host="127.0.0.1",
                bind_port=8002,
            ),
            "broker": BrokerSection(type="kgi", account_alias="KGI_FUT_MAIN"),
            "telegram": TelegramConfig(enabled=True, min_severity=AlertSeverity.HIGH),
        }
    )

    tg_msgs: list[str] = []

    def _ok_tg(_u: str, p: dict[str, Any], _t: float) -> tuple[int, str]:
        tg_msgs.append(p["text"])
        return 200, '{"ok":true}'

    tg = TelegramNotifier(bot_token="111:FAKE_KGI_TOKEN_1234567890", chat_id="555", http_post=_ok_tg)
    eng = GuardEngine(cfg, adapter=kgi_adapter, clock=day_clock, use_instance_lock=False)
    eng.telegram = tg
    eng.alerts._tg = tg
    eng.start(start_background_threads=False)

    try:
        # 1. T38：驗證 /api/v1/health 與 /api/v1/overview 實例識別色、券商前綴與能力宣告
        auth = AuthManager(operator_password="op-pw", viewer_password="vw-pw", environment_name="OBSERVE")
        app = create_app(eng, auth_manager=auth)
        client = TestClient(app)

        h = client.get("/api/v1/health").json()
        assert h["instance"]["broker_label"] == "KGI"
        assert h["instance"]["ui_theme_color"] == "#1D4ED8"
        assert h["instance"]["display_name"] == "凱基主帳戶"

        csrf = client.post("/api/v1/session", json={"username": "operator", "password": "op-pw"}).json()["csrf_token"]
        ov = client.get("/api/v1/overview").json()
        assert ov["instance"]["broker_label"] == "KGI"
        assert ov["capabilities"]["supports_native_spread_key"] is True
        assert ov["capabilities"]["sim_trading_hours_only"] is True

        # 2. T37：即使同到期 Call 有 2 組價差，凱基原生 spKey 仍可精準產出 2 組無歧義建議！
        sp_payload = client.get("/api/v1/spreads").json()
        sugs = sp_payload["candidates"]["suggestions"]
        assert len(sugs) == 2
        assert all(s["source"] == "BROKER_NATIVE_SPKEY" for s in sugs)
        assert {s["native_spread_key"] for s in sugs} == {"SP001", "SP002"}

        # 確認綁定 SP001 並寫入 SQLite 硬持久化
        s1 = next(s for s in sugs if s["native_spread_key"] == "SP001")
        r_bind = client.post(
            "/api/v1/spreads",
            json={
                "spread_id": "kgi_sp_001",
                "label": "凱基 SP001",
                "short_contract_key": s1["short_leg"]["contract_key"],
                "long_contract_key": s1["long_leg"]["contract_key"],
                "allocated_qty": 1,
                "entry_short_price": "110",
                "entry_long_price": "50",
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert r_bind.status_code == 200

        # 模擬外部平掉 SP001 的買腳 (TXO40200L6) -> 立即轉 BROKEN_PAIR + 發 [Guard CRITICAL][KGI] Telegram！
        fake_sdk._positions = [p for p in fake_sdk._positions if p["ComID"] != "TXO40200L6"]
        tg_msgs.clear()
        eng.sync_positions("KGI_BROKEN_LEG_TEST")
        with eng.repo.session() as sess:
            row = sess.get(SpreadGroupRow, "kgi_sp_001")
            assert row is not None and row.status == SpreadStatus.BROKEN_PAIR.value
        assert any("[Guard CRITICAL][KGI][OBSERVE]" in m and "SPREAD_BROKEN_PAIR" in m for m in tg_msgs)
    finally:
        eng.stop()


def test_t39_kgi_ca_signing_guard_and_sim_hours_protection() -> None:
    """T39：凱基 LIVE 缺 libCGCrypt.so 拒絕啟動；SIM 於週末或 22:00 後阻擋連線。"""
    # 1. 營業日 14:00 台北時間 -> SIM 開放
    t_open = datetime(2026, 12, 16, 14, 0, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)  # 週三
    ok_open, _ = is_kgi_sim_open(t_open)
    assert ok_open is True

    # 2. 營業日 22:30 台北時間 -> SIM 關閉
    t_late = datetime(2026, 12, 16, 22, 30, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
    ok_late, msg_late = is_kgi_sim_open(t_late)
    assert ok_late is False and "非開放時段" in msg_late

    # 3. 週六 14:00 台北時間 -> SIM 關閉
    t_sat = datetime(2026, 12, 19, 14, 0, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
    ok_sat, msg_sat = is_kgi_sim_open(t_sat)
    assert ok_sat is False and "週末" in msg_sat

    # 4. SIM 非開放時段呼叫 connect() 必須直接拋出 BrokerAuthError（不發無效連線）
    kgi_sim = KgiBrokerAdapter(
        mode=EnvironmentMode.SIM,
        account_alias="KGI_SIM",
        broker_id="F004000",
        account_id="7778889",
        allowed_products=["TMF", "TXO"],
        clock=FixedClock(t_late),
        sdk_factory=lambda _u, _p, _s: None,
    )
    with pytest.raises(BrokerAuthError, match="非開放時段"):
        kgi_sim.connect()

    # 5. LIVE 缺少 libCGCrypt.so 必須直接拋出 BrokerAuthError 鎖定停單
    kgi_live = KgiBrokerAdapter(
        mode=EnvironmentMode.LIVE,
        account_alias="KGI_LIVE",
        broker_id="F004000",
        account_id="7778889",
        allowed_products=["TMF", "TXO"],
        lib_cg_crypt_path="/nonexistent/path/libCGCrypt.so",
        clock=FixedClock(t_open),
        sdk_factory=lambda _u, _p, _s: None,
    )
    with pytest.raises(BrokerAuthError, match="簽章自檢失敗"):
        kgi_live.connect()


def test_kgi_show_account_failed_login_and_none_throttle_guard() -> None:
    """實測補強：驗證 kgisuperpy 2.1.4 show_account() 帳號比對、登入失敗物件拒登、以及 PositionDetail=None 節流保護。"""
    t_open = datetime(2026, 12, 16, 14, 0, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)

    # 1. kgi.login() 回傳未登入空物件（例如 CA .dat 路徑錯誤 5902）-> 必須立刻拋出 BrokerAuthError
    bad_login = KgiBrokerAdapter(
        mode=EnvironmentMode.OBSERVE,
        account_alias="KGI_OBS",
        broker_id="F004000",
        account_id="1234547",
        allowed_products=["TMF", "TXO"],
        clock=FixedClock(t_open),
        sdk_factory=lambda _u, _p, _s: object(),
    )
    with pytest.raises(BrokerAuthError, match="登入未完成"):
        bad_login.connect()

    # 2. show_account() 回傳真實 kgisuperpy 欄位鍵 {"account": ..., "broker_id": ...}：不符即拒（T01）
    class _ShowAccountSdk:
        class _FutAcct:
            def PositionDetail(self) -> Any:
                return None  # 模擬觸發凱基 5 秒查詢冷卻

        FutAccount = _FutAcct()

        def show_account(self) -> list[dict[str, str]]:
            return [{"broker_id": "F004000", "account": "1234547", "account_flag": "期貨"}]

        def set_FutAccount(self, acct: str) -> None:
            self.bound = acct

        def logout(self) -> None:
            pass

    mismatch = KgiBrokerAdapter(
        mode=EnvironmentMode.OBSERVE,
        account_alias="KGI_OBS",
        broker_id="F004000",
        account_id="9996821",
        allowed_products=["TMF", "TXO"],
        clock=FixedClock(t_open),
        sdk_factory=lambda _u, _p, _s: _ShowAccountSdk(),
    )
    with pytest.raises(AccountNotFoundError, match="6821"):
        mismatch.connect()

    # 3. 帳號相符登入成功，且 PositionDetail() 回傳 None（5 秒冷卻）時必須拋出 BrokerRateLimitError，絕不誤判為空倉
    matched = KgiBrokerAdapter(
        mode=EnvironmentMode.OBSERVE,
        account_alias="KGI_OBS",
        broker_id="F004000",
        account_id="1234547",
        allowed_products=["TMF", "TXO"],
        clock=FixedClock(t_open),
        sdk_factory=lambda _u, _p, _s: _ShowAccountSdk(),
    )
    ident = matched.connect()
    assert ident.account_id == "1234547"
    with pytest.raises(BrokerRateLimitError, match="拒絕誤判為空倉"):
        matched.fetch_positions("req-none-test")
    matched.disconnect()
