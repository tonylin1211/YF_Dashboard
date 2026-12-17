"""驗收測試 T01–T05：帳戶白名單、環境隔離、部位空倉vs故障區分、SA 五大數值範例、嚴格 YAML 與樂觀鎖。"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from shioaji_guard.adapters.protocol import AccountNotFoundError
from shioaji_guard.adapters.replay_adapter import ReplayBrokerAdapter
from shioaji_guard.api.engine import GuardEngine
from shioaji_guard.bootstrap.config import ConfigValidationError, parse_strict_yaml
from shioaji_guard.domain.clock import FixedClock, TZ_TAIPEI, TZ_UTC
from shioaji_guard.domain.enums import (
    Classification,
    DataStatus,
    EnvironmentMode,
    MetricType,
    OptionRight,
    QuantityMode,
    SessionKind,
    Side,
)
from shioaji_guard.domain.models import BookQuote, EvaluationBasis, InstrumentSpec, RuleSpec
from shioaji_guard.valuation.rules import compute_limit_price, evaluate_rule
from shioaji_guard.valuation.tick_rules import count_ticks_between, step_ticks
from tests.conftest import make_test_config


def test_t01_missing_account_refuses_startup_no_fallback(tmp_path: Path, day_clock: FixedClock) -> None:
    """T01：指定帳戶不存在於券商清單時，必須拒絕啟動，絕不可回退至第一個帳戶。"""
    cfg = make_test_config(tmp_path, broker_id="F002000", account_id="1234567")
    adapter = ReplayBrokerAdapter(
        account_alias="DEMO",
        broker_id="F002000",
        account_id="1234567",
        available_accounts=[("F002000", "9999888")],  # 僅有其他帳號
        clock=day_clock,
    )
    eng = GuardEngine(cfg, adapter=adapter, clock=day_clock, use_instance_lock=False)
    with pytest.raises(AccountNotFoundError):
        eng.start(start_background_threads=False)
    assert not adapter.is_connected


def test_t02_observe_and_live_guardrails(tmp_path: Path, day_clock: FixedClock) -> None:
    """T02：OBSERVE 模式嚴禁啟用交易授權；LIVE 模式缺少 allow_live=true 驗證拒絕。"""
    # 1. LIVE 未開啟 allow_live 必須於設定驗證期直接擋下
    with pytest.raises(Exception, match="allow_live"):
        make_test_config(tmp_path, environment=EnvironmentMode.LIVE, account_alias="MAIN_FUT", allow_live=False)

    # 2. DEMO 別名禁止於非 REPLAY 模式使用
    with pytest.raises(Exception, match="DEMO"):
        make_test_config(tmp_path, environment=EnvironmentMode.OBSERVE, account_alias="DEMO", allow_live=False)

    # 3. OBSERVE 模式即使提供正確末碼，arm_session 仍必須回拋 PermissionError
    cfg_obs = make_test_config(tmp_path, environment=EnvironmentMode.OBSERVE, account_alias="MAIN_FUT", allow_live=False)
    adapter = ReplayBrokerAdapter(account_alias="MAIN_FUT", broker_id="F002000", account_id="9999888", clock=day_clock)
    eng = GuardEngine(cfg_obs, adapter=adapter, clock=day_clock, use_instance_lock=False)
    eng.start(start_background_threads=False)
    try:
        with pytest.raises(PermissionError, match="OBSERVE"):
            eng.gate.arm_session(
                session_kind=SessionKind.DAY,
                account_last4="9888",
                actor="operator",
                expires_at=day_clock.now_utc() + timedelta(hours=2),
            )
    finally:
        eng.stop()


def test_t03_position_query_error_never_treated_as_empty(replay_engine: GuardEngine) -> None:
    """T03：部位查詢逾時／失敗保留既有部位並標記 ERROR（絕不當空倉）；真正回傳空陣列才標 EMPTY 並失效授權。"""
    adapter = replay_engine.adapter
    assert isinstance(adapter, ReplayBrokerAdapter)
    assert replay_engine.tracker.status == DataStatus.OK
    initial_count = len(replay_engine.tracker.positions)
    assert initial_count >= 2

    # 模擬查詢超時：必須保留原有部位且狀態轉 ERROR
    adapter.fail_position_query = "QUERY_TIMEOUT_5000MS"
    res = replay_engine.sync_positions(reason="TEST_TIMEOUT")
    assert not res["ok"]
    assert replay_engine.tracker.status == DataStatus.ERROR
    assert len(replay_engine.tracker.positions) == initial_count

    # 恢復查詢並回傳真正空倉：狀態轉 EMPTY 且部位清空
    adapter.fail_position_query = None
    adapter.set_positions([])
    res2 = replay_engine.sync_positions(reason="TEST_TRUE_EMPTY")
    assert res2["ok"]
    assert replay_engine.tracker.status == DataStatus.EMPTY
    assert len(replay_engine.tracker.positions) == 0


def test_t04_sa_five_numerical_examples(day_clock: FixedClock) -> None:
    """T04：完整驗證 SA 規格書 5 組數值驗收範例（含跨級距跳動與 last 價不觸發）。"""
    now = day_clock.now_utc()
    tmf_inst = InstrumentSpec(
        contract_key="TMF-20261216",
        exchange="TAIFEX",
        product_code="TMF",
        broker_code="TMFL6",
        expiry_date=now.date(),
        expiry_ts=now + timedelta(days=5),
        week_label="M1",
        strike=None,
        right=None,
        multiplier=Decimal("10"),
        tick_schedule="TMF_STD",
        lower_limit=Decimal("20000"),
        upper_limit=Decimal("26000"),
    )
    txo_inst = InstrumentSpec(
        contract_key="TXO-20261216-23000-P",
        exchange="TAIFEX",
        product_code="TXO",
        broker_code="TXO23000X6",
        expiry_date=now.date(),
        expiry_ts=now + timedelta(days=5),
        week_label="W3",
        strike=Decimal("23000"),
        right=OptionRight.PUT,
        multiplier=Decimal("50"),
        tick_schedule="TXO_STD",
        lower_limit=Decimal("0.1"),
        upper_limit=Decimal("3000"),
    )

    # 範例 1：微台多單 1 口成本 23000，停損 40 點 -> 買一 22960 觸發 SL，毛損益 -400 TWD
    r1 = RuleSpec(
        rule_id="ex1",
        version=1,
        contract_key=tmf_inst.contract_key,
        side=Side.LONG,
        classification=Classification.INDEPENDENT,
        session=SessionKind.DAY,
        metric=MetricType.POINTS,
        stop_loss=Decimal("40"),
        take_profit=Decimal("80"),
        quantity_mode=QuantityMode.ALL,
        quantity=None,
        confirm_events=1,
        confirm_window_ms=5000,
        max_slippage_ticks=2,
        max_spread_ticks=5,
        max_quote_age_ms=3000,
        max_order_qty=10,
    )
    b1 = EvaluationBasis("DEMO:TMF-20261216:LONG", tmf_inst.contract_key, Side.LONG, 1, Decimal("23000"), Decimal("10"), 1, 1)
    q1 = BookQuote("q1", tmf_inst.contract_key, Decimal("22960"), 10, Decimal("22962"), 10, Decimal("22961"), now, now, 1000.0)
    out1 = evaluate_rule(r1, b1, q1, now_utc=now, instrument=tmf_inst, now_mono_ms=1000.0)
    assert out1.hit == "SL"
    assert out1.eval_price == Decimal("22960")
    assert out1.points_g == Decimal("-40")
    assert out1.gross_twd == Decimal("-400")

    # 範例 2：選擇權空單 2 口均價 100，TWD 停損 3000（以整列 2 口計算：100 -> 130 虧 30*2*50 = 3000）
    r2 = RuleSpec(
        rule_id="ex2",
        version=1,
        contract_key=txo_inst.contract_key,
        side=Side.SHORT,
        classification=Classification.INDEPENDENT,
        session=SessionKind.DAY,
        metric=MetricType.TWD,
        stop_loss=Decimal("3000"),
        take_profit=Decimal("4000"),
        quantity_mode=QuantityMode.FIXED,
        quantity=1,
        confirm_events=1,
        confirm_window_ms=5000,
        max_slippage_ticks=2,
        max_spread_ticks=5,
        max_quote_age_ms=3000,
        max_order_qty=10,
    )
    b2 = EvaluationBasis("DEMO:TXO-20261216-23000-P:SHORT", txo_inst.contract_key, Side.SHORT, 2, Decimal("100"), Decimal("50"), 1, 1)
    q2 = BookQuote("q2", txo_inst.contract_key, Decimal("128"), 10, Decimal("130"), 10, Decimal("129"), now, now, 1000.0)
    out2 = evaluate_rule(r2, b2, q2, now_utc=now, instrument=txo_inst, now_mono_ms=1000.0)
    assert out2.hit == "SL"
    assert out2.eval_price == Decimal("130")  # 空單看賣一 ask
    assert out2.gross_twd == Decimal("-3000")
    assert out2.order_est_twd == Decimal("-1500")  # 平 1 口的估計毛損益

    # 範例 3：TXO 跨級距跳動（49.5 -> 50 -> 51 -> 52 為 +3 tick；50 下移 2 tick 為 49）
    assert step_ticks(Decimal("49.5"), 3, +1, "TXO_STD") == Decimal("52")
    assert step_ticks(Decimal("50"), 2, -1, "TXO_STD") == Decimal("49")
    assert count_ticks_between(Decimal("49.5"), Decimal("52"), "TXO_STD") == 3
    lim, err = compute_limit_price(Decimal("49.5"), Side.SHORT, 3, txo_inst)
    assert err is None and lim == Decimal("52")

    # 範例 4：百分比計算（空單均價 100，ask=150 -> G=-50, R=-50%）
    r4 = RuleSpec(
        rule_id="ex4",
        version=1,
        contract_key=txo_inst.contract_key,
        side=Side.SHORT,
        classification=Classification.INDEPENDENT,
        session=SessionKind.DAY,
        metric=MetricType.PERCENT,
        stop_loss=Decimal("50"),
        take_profit=None,
        quantity_mode=QuantityMode.ALL,
        quantity=None,
        confirm_events=1,
        confirm_window_ms=5000,
        max_slippage_ticks=2,
        max_spread_ticks=5,
        max_quote_age_ms=3000,
        max_order_qty=10,
    )
    q4 = BookQuote("q4", txo_inst.contract_key, Decimal("148"), 10, Decimal("150"), 10, Decimal("149"), now, now, 1000.0)
    out4 = evaluate_rule(r4, b2, q4, now_utc=now, instrument=txo_inst, now_mono_ms=1000.0)
    assert out4.hit == "SL" and out4.percent_r == Decimal("-50")

    # 範例 5：最新成交價已觸及 22950，但多單買一仍為 22980 -> 絕不觸發！
    q5 = BookQuote("q5", tmf_inst.contract_key, Decimal("22980"), 10, Decimal("22982"), 10, Decimal("22950"), now, now, 1000.0)
    out5 = evaluate_rule(r1, b1, q5, now_utc=now, instrument=tmf_inst, now_mono_ms=1000.0)
    assert out5.hit is None
    assert out5.eval_price == Decimal("22980")


def test_t05_strict_yaml_and_optimistic_lock(replay_engine: GuardEngine) -> None:
    """T05：拒絕重複鍵、錨點／別名、自訂標籤、超 256KiB 與樂觀鎖版本衝突。"""
    # 1. 重複鍵
    with pytest.raises(ConfigValidationError, match="重複鍵"):
        parse_strict_yaml("a: 1\na: 2\n")

    # 2. 錨點與別名
    with pytest.raises(ConfigValidationError, match="錨點|別名"):
        parse_strict_yaml("base: &b\n  x: 1\nref: *b\n")

    # 3. 自訂標籤
    with pytest.raises(ConfigValidationError, match="標籤"):
        parse_strict_yaml("x: !custom 123\n")

    # 4. 超 256 KiB
    with pytest.raises(ConfigValidationError, match="256 KiB"):
        parse_strict_yaml("a: '" + ("x" * (260 * 1024)) + "'\n")

    # 5. 樂觀鎖版本衝突
    rule_d = {
        "id": "r_lock",
        "contract_key": "TMF-20261216",
        "side": "LONG",
        "classification": "INDEPENDENT",
        "session": "DAY",
        "metric": "POINTS",
        "stop_loss": "40",
        "take_profit": None,
        "quantity_mode": "ALL",
        "quantity": None,
        "confirm_events": 1,
        "confirm_window_ms": 5000,
        "enabled": False,
    }
    row1 = replay_engine.gate.save_rule_version(rule_d, actor="op")
    assert row1.version == 1
    row2 = replay_engine.gate.save_rule_version({**rule_d, "stop_loss": "50"}, actor="op", expected_version=1)
    assert row2.version == 2
    with pytest.raises(ValueError, match="VERSION_CONFLICT"):
        replay_engine.gate.save_rule_version({**rule_d, "stop_loss": "60"}, actor="op", expected_version=1)
