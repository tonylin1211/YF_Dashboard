"""
期貨部位移動停損／移動停利／移動保本驗收測試套件（T34）：
1. 純 Decimal 估值：多單／空單立即移動停損（0點啟動）、啟動式移動停利、移動保本、固定硬停損優先序、無效報價絕不污染 HWM。
2. REPLAY 端對端流程：P02 部位欄位 (`is_futures`, `trailing.hwm_profit_pts`, `dynamic_trigger_price`)、SQLite HWM 硬持久化與觸發後單腳 LMT/IOC/Cover 平倉。
3. OBSERVE 模式期貨移動監控：`OBSERVE_ARMED` 零實單模擬觸發 + Telegram 推播；非期貨契約套用單腳移動規則被擋 (`TRAILING_ONLY_FOR_FUTURES`)。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from shioaji_guard.adapters.replay_adapter import ReplayBrokerAdapter
from shioaji_guard.api.app import create_app
from shioaji_guard.api.auth import AuthManager
from shioaji_guard.api.engine import GuardEngine
from shioaji_guard.audit.telegram import TelegramNotifier
from shioaji_guard.bootstrap.config import TelegramConfig
from shioaji_guard.db.models import ActivationRow, RuleTrailingStateRow
from shioaji_guard.domain.clock import FixedClock, TZ_TAIPEI, TZ_UTC
from shioaji_guard.domain.enums import (
    AlertSeverity,
    Classification,
    EnvironmentMode,
    MetricType,
    OptionRight,
    QuantityMode,
    RuleState,
    SessionKind,
    Side,
)
from shioaji_guard.domain.models import (
    BookQuote,
    EvaluationBasis,
    InstrumentSpec,
    RuleSpec,
    RuleTrailingSnapshot,
    make_position_key,
)
from shioaji_guard.portfolio.tracker import RawBrokerPosition
from shioaji_guard.valuation.rules import evaluate_rule
from tests.conftest import make_test_config


def _make_fut_inst(contract_key: str = "MXF-20261216", product: str = "MXF", mult: str = "50") -> InstrumentSpec:
    exp = date(2026, 12, 16)
    exp_ts = datetime(2026, 12, 16, 13, 30, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
    return InstrumentSpec(
        contract_key=contract_key,
        exchange="TAIFEX",
        product_code=product,
        broker_code=f"{product}L6",
        expiry_date=exp,
        expiry_ts=exp_ts,
        week_label="M1",
        strike=None,
        right=None,
        multiplier=Decimal(mult),
        tick_schedule="TMF_STD",
        lower_limit=Decimal("20000"),
        upper_limit=Decimal("26000"),
    )


def test_t34_futures_trailing_pure_math_long_short_and_priority(day_clock: FixedClock) -> None:
    """純 Decimal 驗證多空期貨移動停損、保本、啟動式移動停利、硬停損優先序與壞報價不污染 HWM。"""
    now = day_clock.now_utc()
    inst = _make_fut_inst("TMF-20261216", "TMF", "10")

    def _q(bid: str, ask: str, qid: str, *, sim: bool = False) -> BookQuote:
        return BookQuote(qid, inst.contract_key, Decimal(bid), 10, Decimal(ask), 10, Decimal(bid), now, now, 1000.0, is_simtrade=sim)

    # 1. 多單：成本 23000，硬停損 40、保本 30(+2)、移動停利 50 啟動 / 回吐 20
    rule_long = RuleSpec(
        rule_id="fut_long_1",
        version=1,
        contract_key=inst.contract_key,
        side=Side.LONG,
        classification=Classification.INDEPENDENT,
        session=SessionKind.DAY,
        metric=MetricType.POINTS,
        stop_loss=Decimal("40"),
        take_profit=Decimal("150"),
        quantity_mode=QuantityMode.ALL,
        quantity=None,
        confirm_events=1,
        confirm_window_ms=5000,
        max_slippage_ticks=2,
        max_spread_ticks=5,
        max_quote_age_ms=3000,
        max_order_qty=10,
        breakeven_activate_pts=Decimal("30"),
        breakeven_offset_pts=Decimal("2"),
        trailing_activate_pts=Decimal("50"),
        trailing_drawback_pts=Decimal("20"),
    )
    basis_l = EvaluationBasis("DEMO:TMF-20261216:LONG", inst.contract_key, Side.LONG, 1, Decimal("23000"), Decimal("10"), 1, 1)

    # 漲至 23035 (+35點) -> 啟動保本 (動態線 23002)，尚未達 50 點不啟動移動停利
    o1 = evaluate_rule(rule_long, basis_l, _q("23035", "23036", "q1"), now_utc=now, instrument=inst, now_mono_ms=1000.0, trailing=RuleTrailingSnapshot())
    assert o1.valid_quote and o1.hit is None
    assert o1.next_trailing is not None
    assert o1.next_trailing.hwm_profit_pts == Decimal("35")
    assert o1.next_trailing.breakeven_armed is True and o1.next_trailing.trailing_armed is False
    assert o1.dynamic_trigger_price == Decimal("23002")

    # 漲至 23080 (+80點) -> 啟動移動停利，HWM=80，動態線拉高至 23060 (23000 + 80 - 20)
    o2 = evaluate_rule(rule_long, basis_l, _q("23080", "23081", "q2"), now_utc=now, instrument=inst, now_mono_ms=1000.0, trailing=o1.next_trailing)
    assert o2.hit is None and o2.next_trailing is not None
    assert o2.next_trailing.hwm_profit_pts == Decimal("80") and o2.next_trailing.trailing_armed is True
    assert o2.dynamic_trigger_price == Decimal("23060")

    # 試撮壞報價 (23200) -> 絕不污染 HWM，仍維持 80！
    o_bad = evaluate_rule(rule_long, basis_l, _q("23200", "23201", "qb", sim=True), now_utc=now, instrument=inst, now_mono_ms=1000.0, trailing=o2.next_trailing)
    assert not o_bad.valid_quote and o_bad.hit is None
    assert o_bad.next_trailing == o2.next_trailing

    # 回落至 23060 (+60 <= 80-20) -> 命中 TRAILING_STOP！
    o3 = evaluate_rule(rule_long, basis_l, _q("23060", "23061", "q3"), now_utc=now, instrument=inst, now_mono_ms=1000.0, trailing=o2.next_trailing)
    assert o3.hit == "TRAILING_STOP"

    # 若急殺至 22955 (-45 <= -40) -> 硬停損優先於保本與移動停利！
    o_sl = evaluate_rule(rule_long, basis_l, _q("22955", "22956", "qsl"), now_utc=now, instrument=inst, now_mono_ms=1000.0, trailing=o2.next_trailing)
    assert o_sl.hit == "SL"

    # 2. 空單立即移動停損（trailing_activate_pts=0, trailing_drawback_pts=20）
    rule_short = RuleSpec(
        rule_id="fut_short_1",
        version=1,
        contract_key=inst.contract_key,
        side=Side.SHORT,
        classification=Classification.INDEPENDENT,
        session=SessionKind.DAY,
        metric=MetricType.POINTS,
        stop_loss=None,
        take_profit=None,
        quantity_mode=QuantityMode.ALL,
        quantity=None,
        confirm_events=1,
        confirm_window_ms=5000,
        max_slippage_ticks=2,
        max_spread_ticks=5,
        max_quote_age_ms=3000,
        max_order_qty=10,
        trailing_activate_pts=Decimal("0"),
        trailing_drawback_pts=Decimal("20"),
    )
    basis_s = EvaluationBasis("DEMO:TMF-20261216:SHORT", inst.contract_key, Side.SHORT, 1, Decimal("23000"), Decimal("10"), 1, 1)
    # 空單看 ask：跌至 ask=22950 -> G=+50 -> HWM=50，動態止盈價 = 23000 - (50-20) = 22970
    os1 = evaluate_rule(rule_short, basis_s, _q("22949", "22950", "qs1"), now_utc=now, instrument=inst, now_mono_ms=1000.0, trailing=RuleTrailingSnapshot())
    assert os1.hit is None and os1.next_trailing is not None
    assert os1.next_trailing.hwm_profit_pts == Decimal("50") and os1.next_trailing.trailing_armed is True
    assert os1.dynamic_trigger_price == Decimal("22970")

    # 反彈至 ask=22970 -> 命中 TRAILING_STOP！
    os2 = evaluate_rule(rule_short, basis_s, _q("22969", "22970", "qs2"), now_utc=now, instrument=inst, now_mono_ms=1000.0, trailing=os1.next_trailing)
    assert os2.hit == "TRAILING_STOP"


def test_t34_futures_trailing_replay_execution_and_api_payload(replay_engine: GuardEngine, day_clock: FixedClock) -> None:
    """REPLAY 端對端驗證：期貨部位移動停損停利設定、HWM 硬持久化、P02 API 呈現與觸發執行 1 次 LMT/IOC/Cover。"""
    adapter = replay_engine.adapter
    assert isinstance(adapter, ReplayBrokerAdapter)

    auth = AuthManager(operator_password="op-pw", viewer_password="vw-pw", environment_name="REPLAY")
    app = create_app(replay_engine, auth_manager=auth)
    client = TestClient(app)
    csrf = client.post("/api/v1/session", json={"username": "operator", "password": "op-pw"}).json()["csrf_token"]

    # 啟用時段授權並分類期貨部位
    assert (
        client.post(
            "/api/v1/control/arm",
            json={"password": "op-pw", "account_last4": "9888", "session_kind": "DAY", "expires_minutes": 60},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )
    pk = make_position_key("DEMO", "TMF-20261216", Side.LONG)
    assert (
        client.post(
            f"/api/v1/positions/{pk}/classify",
            json={"classification": "INDEPENDENT"},
            headers={"X-CSRF-Token": csrf},
        ).status_code
        == 200
    )

    # 建立期貨移動停損停利規則（立即移動停損 0 點啟動，回吐 20 點）
    r_cr = client.post(
        "/api/v1/rules",
        json={
            "id": "fut_trail_tmf",
            "contract_key": "TMF-20261216",
            "side": "LONG",
            "classification": "INDEPENDENT",
            "session": "DAY",
            "metric": "POINTS",
            "stop_loss": "50",
            "take_profit": None,
            "breakeven_activate_pts": "30",
            "breakeven_offset_pts": "2",
            "trailing_activate_pts": "0",
            "trailing_drawback_pts": "20",
            "quantity_mode": "ALL",
            "quantity": None,
            "confirm_events": 2,
            "confirm_window_ms": 5000,
            "enabled": False,
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_cr.status_code == 200
    ver = r_cr.json()["version"]

    r_prev = client.post(
        "/api/v1/rules/fut_trail_tmf/preview",
        json={"version": ver, "position_key": pk},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_prev.status_code == 200
    prev = r_prev.json()
    assert prev["can_arm"] is True and prev["preview_token"] is not None
    assert prev["breakeven_activate_price"] == "23030"

    r_arm = client.post(
        "/api/v1/rules/fut_trail_tmf/arm",
        json={"version": ver, "preview_token": prev["preview_token"]},
        headers={"X-CSRF-Token": csrf},
    )
    assert r_arm.status_code == 200
    act_id = r_arm.json()["activation_id"]

    # 推升行情至 23060 (+60點) -> 檢查 SQLite HWM 與 /api/v1/positions 呈現
    adapter.emit_quote("TMF-20261216", bid="23060", ask="23061", last_price="23060")
    replay_engine.drain_events()

    with replay_engine.repo.session() as sess:
        tr = sess.get(RuleTrailingStateRow, act_id)
        assert tr is not None and tr.hwm_profit_pts == "60" and tr.trailing_armed is True and tr.breakeven_armed is True

    pos_resp = client.get("/api/v1/positions").json()
    tmf_row = next(x for x in pos_resp["items"] if x["position_key"] == pk)
    assert tmf_row["is_futures"] is True
    assert tmf_row["trailing"]["enabled"] is True
    assert tmf_row["trailing"]["hwm_profit_pts"] == "60"
    assert tmf_row["trailing"]["dynamic_trigger_price"] == "23040"

    # 連續兩筆回吐至 23040 / 23039 -> 觸發 TRAILING_STOP 並送出單筆 LMT/IOC/Cover 平倉單
    adapter.emit_quote("TMF-20261216", bid="23040", ask="23041", last_price="23040")
    replay_engine.drain_events()
    adapter.emit_quote("TMF-20261216", bid="23039", ask="23040", last_price="23039")
    replay_engine.drain_events()
    assert adapter.dispatch_call_count == 1


def test_t34_futures_trailing_observe_mode_zero_orders_and_telegram(tmp_path: Path, day_clock: FixedClock) -> None:
    """OBSERVE 模式期貨移動停損停利：允許 OBSERVE_ARMED 模擬監控 + Telegram 推播，送單次數嚴格為 0；選擇權單腳禁止套用。"""
    cfg = make_test_config(tmp_path, environment=EnvironmentMode.OBSERVE, account_alias="MAIN_FUT", allow_live=False)
    cfg = cfg.model_copy(
        update={
            "telegram": TelegramConfig(
                enabled=True,
                min_severity=AlertSeverity.HIGH,
                notify_on_observe_trigger=True,
                fallback_to_smtp_on_fail=False,
            )
        }
    )
    mxf = _make_fut_inst("MXF-20261216", "MXF", "50")
    txo = InstrumentSpec(
        contract_key="TXO-20261216-23000-C",
        exchange="TAIFEX",
        product_code="TXO",
        broker_code="TXO23000L6",
        expiry_date=date(2026, 12, 16),
        expiry_ts=datetime(2026, 12, 16, 13, 30, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC),
        week_label="W3",
        strike=Decimal("23000"),
        right=OptionRight.CALL,
        multiplier=Decimal("50"),
        tick_schedule="TXO_STD",
        lower_limit=Decimal("0.1"),
        upper_limit=Decimal("3000"),
    )
    adapter = ReplayBrokerAdapter(
        account_alias="MAIN_FUT",
        broker_id="F002000",
        account_id="9999888",
        clock=day_clock,
        seed_demo_data=False,
    )
    adapter._instruments = {mxf.contract_key: mxf, txo.contract_key: txo}
    adapter.set_positions(
        [
            RawBrokerPosition(mxf.contract_key, mxf.broker_code, Side.LONG, 1, Decimal("23000"), Decimal("23010"), Decimal("500")),
            RawBrokerPosition(txo.contract_key, txo.broker_code, Side.LONG, 1, Decimal("100"), Decimal("105"), Decimal("250")),
        ]
    )

    sent_tg: list[str] = []

    def _mock_post(_url: str, payload: dict[str, Any], _timeout: float) -> tuple[int, str]:
        sent_tg.append(payload["text"])
        return 200, '{"ok":true}'

    tg = TelegramNotifier(bot_token="111:FAKE_OBS_TOKEN_1234567890", chat_id="555", http_post=_mock_post)
    eng = GuardEngine(cfg, adapter=adapter, clock=day_clock, use_instance_lock=False)
    eng.telegram = tg
    eng.alerts._tg = tg
    eng.start(start_background_threads=False)
    try:
        pk_mxf = make_position_key("MAIN_FUT", mxf.contract_key, Side.LONG)
        pk_txo = make_position_key("MAIN_FUT", txo.contract_key, Side.LONG)
        eng.tracker.set_classification(pk_mxf, Classification.INDEPENDENT)
        eng.tracker.set_classification(pk_txo, Classification.INDEPENDENT)

        adapter.emit_quote(mxf.contract_key, bid="23010", ask="23011", last_price="23010")
        adapter.emit_quote(txo.contract_key, bid="104", ask="105", last_price="105")
        eng.drain_events()

        # 1. 選擇權單腳嘗試設定移動規則 -> 預覽被擋 TRAILING_ONLY_FOR_FUTURES
        r_opt = eng.gate.save_rule_version(
            {
                "id": "opt_bad_trail",
                "contract_key": txo.contract_key,
                "side": "LONG",
                "classification": "INDEPENDENT",
                "session": "DAY",
                "metric": "POINTS",
                "stop_loss": None,
                "take_profit": None,
                "trailing_activate_pts": "0",
                "trailing_drawback_pts": "10",
                "quantity_mode": "ALL",
                "quantity": None,
                "confirm_events": 1,
                "confirm_window_ms": 5000,
                "enabled": False,
            },
            actor="operator",
        )
        p_opt = eng.gate.preview_rule("opt_bad_trail", r_opt.version, pk_txo)
        assert not p_opt.can_arm and "TRAILING_ONLY_FOR_FUTURES" in p_opt.block_reasons

        # 2. 期貨於 OBSERVE 模式啟用移動停損停利 -> OBSERVE_ARMED，回吐觸發僅告警+Telegram 且送單數=0
        r_fut = eng.gate.save_rule_version(
            {
                "id": "mxf_obs_trail",
                "contract_key": mxf.contract_key,
                "side": "LONG",
                "classification": "INDEPENDENT",
                "session": "DAY",
                "metric": "POINTS",
                "stop_loss": "40",
                "take_profit": None,
                "trailing_activate_pts": "0",
                "trailing_drawback_pts": "15",
                "quantity_mode": "ALL",
                "quantity": None,
                "confirm_events": 1,
                "confirm_window_ms": 5000,
                "enabled": False,
            },
            actor="operator",
        )
        p_fut = eng.gate.preview_rule("mxf_obs_trail", r_fut.version, pk_mxf)
        assert p_fut.can_arm and p_fut.observe_mode and p_fut.preview_token is not None

        act = eng.gate.arm_rule(
            rule_id="mxf_obs_trail",
            version=r_fut.version,
            preview_token=p_fut.preview_token,
            expires_at=day_clock.now_utc() + timedelta(hours=2),
            actor="operator",
        )
        assert act.state == RuleState.OBSERVE_ARMED.value

        # 推升 HWM 至 +40 點 (23040)，再回吐至 23025 (+25 <= 40-15) -> 觸發 OBSERVE_ONLY + Telegram
        adapter.emit_quote(mxf.contract_key, bid="23040", ask="23041", last_price="23040")
        eng.drain_events()
        adapter.emit_quote(mxf.contract_key, bid="23025", ask="23026", last_price="23025")
        eng.drain_events()

        assert adapter.dispatch_call_count == 0
        assert any("OBSERVE 模擬觸發" in m and "TRAILING_STOP" in m for m in sent_tg)
        with eng.repo.session() as sess:
            a_db = sess.get(ActivationRow, act.activation_id)
            assert a_db is not None and a_db.state == RuleState.CONSUMED.value
            assert a_db.state_reason == "OBSERVE_ONLY:TRAILING_STOP"
    finally:
        eng.stop()
