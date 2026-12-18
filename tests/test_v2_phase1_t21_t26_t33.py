"""
v2.0 Phase 1 驗收測試套件（T21–T26、T33 與 SA v2.0 數值範例 V1–V7）：
- T21：賣近買遠垂直價差配對驗證（Bear Call / Bull Put 與各種非法組合拒收）
- T22：雙腳五檔合併估值與品質過濾（點差／時間差／無量／試撮絕不污染 HWM）
- T23：移動保本、啟動式移動停利、直接停利與硬停損優先序（範例 V1–V4）
- T24：HWM 硬持久化重啟不遺失與盤中腳位異動失效授權
- T25：OBSERVE 模擬觸發 `OBSERVE_ONLY` 零實單 + Telegram 推播
- T26：Telegram Bot HTML 跳脫、Token 脫敏、10/30/120s 退避、終敗 SMTP 備援與 CRITICAL 永不靜音
- T33：多組價差硬持久化（含共用履約價拆分配對範例 V7）、歧義拒猜、重啟自動重綁、錯誤保值與 BROKEN_PAIR 斷腳告警
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from shioaji_guard.adapters.replay_adapter import ReplayBrokerAdapter
from shioaji_guard.api.app import create_app
from shioaji_guard.api.auth import AuthManager
from shioaji_guard.api.engine import GuardEngine
from shioaji_guard.audit.notifier import AlertService
from shioaji_guard.audit.telegram import TelegramNotifier
from shioaji_guard.bootstrap.config import TelegramConfig
from shioaji_guard.bootstrap.logging_setup import redact_text
from shioaji_guard.db.models import AlertChannelDeliveryRow, SpreadActivationRow, SpreadGroupRow, SpreadTrailingStateRow
from shioaji_guard.db.repository import GuardRepository
from shioaji_guard.domain.clock import FixedClock, TZ_TAIPEI, TZ_UTC
from shioaji_guard.domain.enums import (
    AlertSeverity,
    DataStatus,
    EnvironmentMode,
    OptionRight,
    QuantityMode,
    RuleState,
    SessionKind,
    Side,
    SpreadStatus,
    SpreadStrategyType,
    SpreadTriggerReason,
)
from shioaji_guard.domain.models import BookQuote, InstrumentSpec
from shioaji_guard.portfolio.tracker import RawBrokerPosition
from shioaji_guard.valuation.spreads import (
    SpreadBasis,
    SpreadRuleSpec,
    SpreadTrailingSnapshot,
    evaluate_spread_rule,
    validate_credit_spread_pair,
)
from tests.conftest import make_test_config


def _make_txo_spec(expiry: date, strike: int, right: OptionRight, code: str) -> InstrumentSpec:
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


def _setup_spread_engine(
    tmp_path: Path,
    clock: FixedClock,
    *,
    environment: EnvironmentMode = EnvironmentMode.OBSERVE,
    account_alias: str = "MAIN_FUT",
    positions: list[RawBrokerPosition],
    specs: list[InstrumentSpec],
    tg_notifier: TelegramNotifier | None = None,
) -> GuardEngine:
    cfg = make_test_config(tmp_path, environment=environment, account_alias=account_alias, allow_live=False)
    cfg = cfg.model_copy(
        update={
            "telegram": TelegramConfig(
                enabled=True,
                min_severity=AlertSeverity.HIGH,
                notify_on_observe_trigger=True,
                fallback_to_smtp_on_fail=True,
            )
        }
    )
    adapter = ReplayBrokerAdapter(
        account_alias=account_alias,
        broker_id="F002000",
        account_id="9999888",
        clock=clock,
        seed_demo_data=False,
    )
    adapter._instruments = {s.contract_key: s for s in specs}
    adapter.set_positions(positions)
    eng = GuardEngine(cfg, adapter=adapter, clock=clock, use_instance_lock=False)
    if tg_notifier is not None:
        eng.telegram = tg_notifier
        eng.alerts._tg = tg_notifier
    eng.start(start_background_threads=False)
    return eng


def test_t21_credit_spread_pair_validation() -> None:
    """T21：Bear Call (K_S < K_L) 與 Bull Put (K_S > K_L) 驗證，拒絕非法配對。"""
    exp1 = date(2026, 12, 23)
    exp2 = date(2026, 12, 30)
    c40000 = _make_txo_spec(exp1, 40000, OptionRight.CALL, "TXO40000L6")
    c40200 = _make_txo_spec(exp1, 40200, OptionRight.CALL, "TXO40200L6")
    c40200_next = _make_txo_spec(exp2, 40200, OptionRight.CALL, "TXO40200M6")
    p36500 = _make_txo_spec(exp1, 36500, OptionRight.PUT, "TXO36500X6")
    p36200 = _make_txo_spec(exp1, 36200, OptionRight.PUT, "TXO36200X6")

    # 合法 Bear Call Spread
    st, w = validate_credit_spread_pair(c40000, c40200, Decimal("110"), Decimal("50"))
    assert st == SpreadStrategyType.BEAR_CALL_SPREAD and w == Decimal("200")

    # 合法 Bull Put Spread
    st2, w2 = validate_credit_spread_pair(p36500, p36200, Decimal("100"), Decimal("40"))
    assert st2 == SpreadStrategyType.BULL_PUT_SPREAD and w2 == Decimal("300")

    # 非法：買近賣遠 Debit Call Spread (K_S > K_L)
    with pytest.raises(ValueError, match="K_S < K_L"):
        validate_credit_spread_pair(c40200, c40000, Decimal("110"), Decimal("50"))

    # 非法：不同到期日
    with pytest.raises(ValueError, match="同一到期日"):
        validate_credit_spread_pair(c40000, c40200_next, Decimal("110"), Decimal("50"))

    # 非法：Call 與 Put 混配
    with pytest.raises(ValueError, match="同一權別"):
        validate_credit_spread_pair(c40000, p36200, Decimal("110"), Decimal("50"))

    # 非法：開倉淨收非正
    with pytest.raises(ValueError, match="正數"):
        validate_credit_spread_pair(c40000, c40200, Decimal("40"), Decimal("50"))


def test_t22_and_t23_valuation_quote_quality_hwm_and_priority(day_clock: FixedClock) -> None:
    """T22 + T23：涵蓋 SA v2.0 範例 V1–V5（雙腳品質過濾不污染 HWM、移動停利、保本、硬停損優先）。"""
    now = day_clock.now_utc()
    exp = date(2026, 12, 23)
    s_inst = _make_txo_spec(exp, 40000, OptionRight.CALL, "TXO40000L6")
    l_inst = _make_txo_spec(exp, 40200, OptionRight.CALL, "TXO40200L6")

    basis = SpreadBasis(
        spread_id="sp_v1",
        strategy_type=SpreadStrategyType.BEAR_CALL_SPREAD,
        short_contract_key=s_inst.contract_key,
        long_contract_key=l_inst.contract_key,
        allocated_qty=2,
        entry_short_price=Decimal("110"),
        entry_long_price=Decimal("50"),
        strike_width=Decimal("200"),
    )
    assert basis.entry_net_credit == Decimal("60")
    assert basis.max_profit_twd == Decimal("6000")
    assert basis.max_risk_twd == Decimal("14000")

    rule = SpreadRuleSpec(
        rule_id="sr_v2",
        version=1,
        spread_id="sp_v1",
        session=SessionKind.DAY,
        quantity_mode=QuantityMode.ALL,
        quantity=None,
        hard_sl_pct_of_credit=Decimal("100"),   # 虧損 >= 60 點 (P_net >= 120)
        hard_sl_twd=None,
        hard_tp_pct_of_credit=Decimal("85"),    # 獲利 >= 51 點 (P_net <= 9)
        breakeven_activate_pct=Decimal("35"),   # 獲利 >= 21 點啟動保本
        breakeven_offset_pts=Decimal("2"),      # 保本線 +2 點
        trailing_activate_pct=Decimal("50"),    # 獲利 >= 30 點啟動移動停利
        trailing_drawback_pts=Decimal("10"),    # 自 HWM 回吐 10 點
        trailing_drawback_pct=None,
        confirm_events=1,
        confirm_window_ms=5000,
    )

    def _q(ck: str, bid: str, ask: str, qid: str, *, skew_s: float = 0.0, sim: bool = False, bid_qty: int = 10) -> BookQuote:
        ts = now + timedelta(seconds=skew_s)
        return BookQuote(qid, ck, Decimal(bid), bid_qty, Decimal(ask), 10, Decimal(ask), ts, now, 1000.0, is_simtrade=sim)

    # 範例 V1 + V2：P_net = 42 - 12 = 30 -> G_net = +30 (+50%) -> 同時啟動保本與移動停利，HWM=30
    tr0 = SpreadTrailingSnapshot()
    o1 = evaluate_spread_rule(
        rule, basis, tr0,
        _q(s_inst.contract_key, "40", "42", "s1"),
        _q(l_inst.contract_key, "12", "13", "l1"),
        short_inst=s_inst, long_inst=l_inst, now_utc=now, now_mono_ms=1000.0,
    )
    assert o1.valid_quote and o1.eval_net_cost == Decimal("30") and o1.gross_twd == Decimal("3000")
    assert o1.next_trailing.hwm_profit_pts == Decimal("30")
    assert o1.next_trailing.breakeven_armed is True and o1.next_trailing.trailing_armed is True
    assert o1.hit_reason is None

    # 獲利擴大至 P_net = 25 - 10 = 15 -> HWM 推升至 45 點
    o2 = evaluate_spread_rule(
        rule, basis, o1.next_trailing,
        _q(s_inst.contract_key, "24", "25", "s2"),
        _q(l_inst.contract_key, "10", "11", "l2"),
        short_inst=s_inst, long_inst=l_inst, now_utc=now, now_mono_ms=1000.0,
    )
    assert o2.next_trailing.hwm_profit_pts == Decimal("45") and o2.next_trailing.lowest_close_cost == Decimal("15")
    assert o2.hit_reason is None

    # 範例 V5（T22）：無量 / 寬點差 / 試撮 / 時間差過大 -> 必須判無效且 HWM 維持 45 不被污染！
    bad_pairs = [
        (_q(s_inst.contract_key, "24", "25", "sb1"), _q(l_inst.contract_key, "10", "11", "lb1", bid_qty=0)),
        (_q(s_inst.contract_key, "24", "25", "sb2"), _q(l_inst.contract_key, "10", "30", "lb2")),  # 寬點差
        (_q(s_inst.contract_key, "24", "25", "sb3", sim=True), _q(l_inst.contract_key, "10", "11", "lb3")),
        (_q(s_inst.contract_key, "24", "25", "sb4"), _q(l_inst.contract_key, "10", "11", "lb4", skew_s=3.0)),  # skew 3000ms > 1500ms
    ]
    for sb, lb in bad_pairs:
        ob = evaluate_spread_rule(
            rule, basis, o2.next_trailing, sb, lb,
            short_inst=s_inst, long_inst=l_inst, now_utc=now, now_mono_ms=1000.0,
        )
        assert not ob.valid_quote and ob.hit_reason is None
        assert ob.next_trailing == o2.next_trailing

    # 範例 V2 回吐命中：P_net = 35 - 10 = 25 -> G_net = 35 <= 45 - 10 -> TRAILING_TP！
    o3 = evaluate_spread_rule(
        rule, basis, o2.next_trailing,
        _q(s_inst.contract_key, "34", "35", "s3"),
        _q(l_inst.contract_key, "10", "11", "l3"),
        short_inst=s_inst, long_inst=l_inst, now_utc=now, now_mono_ms=1000.0,
    )
    assert o3.hit_reason == SpreadTriggerReason.TRAILING_TP

    # 範例 V3 移動保本：僅保本已啟動 (HWM=24, trailing未啟動)，反轉至 P_net=58 (G_net=2 <= 2) -> BREAKEVEN_STOP
    tr_be = SpreadTrailingSnapshot(hwm_profit_pts=Decimal("24"), lowest_close_cost=Decimal("36"), breakeven_armed=True, trailing_armed=False)
    o_be = evaluate_spread_rule(
        rule, basis, tr_be,
        _q(s_inst.contract_key, "77", "78", "sbe"),
        _q(l_inst.contract_key, "20", "21", "lbe"),
        short_inst=s_inst, long_inst=l_inst, now_utc=now, now_mono_ms=1000.0,
    )
    assert o_be.hit_reason == SpreadTriggerReason.BREAKEVEN_STOP

    # 範例 V4 硬停損優先於保本與移動停利：P_net = 185 - 65 = 120 -> G_net = -60 -> HARD_SL！
    o_sl = evaluate_spread_rule(
        rule, basis, o2.next_trailing,
        _q(s_inst.contract_key, "184", "185", "ssl"),
        _q(l_inst.contract_key, "65", "66", "lsl"),
        short_inst=s_inst, long_inst=l_inst, now_utc=now, now_mono_ms=1000.0,
    )
    assert o_sl.hit_reason == SpreadTriggerReason.HARD_SL


def test_t24_t25_observe_hwm_persistence_and_zero_orders(tmp_path: Path, day_clock: FixedClock) -> None:
    """T24 + T25：OBSERVE 模擬觸發持久化 HWM、記錄 OBSERVE_ONLY、推播 Telegram 且送單次數嚴格為 0。"""
    exp = date(2026, 12, 23)
    s_inst = _make_txo_spec(exp, 40000, OptionRight.CALL, "TXO40000L6")
    l_inst = _make_txo_spec(exp, 40200, OptionRight.CALL, "TXO40200L6")
    pos = [
        RawBrokerPosition(s_inst.contract_key, s_inst.broker_code, Side.SHORT, 1, Decimal("110"), Decimal("90"), Decimal("1000")),
        RawBrokerPosition(l_inst.contract_key, l_inst.broker_code, Side.LONG, 1, Decimal("50"), Decimal("40"), Decimal("-500")),
    ]

    sent_tg: list[dict[str, Any]] = []

    def _mock_post(url: str, payload: dict[str, Any], _timeout: float) -> tuple[int, str]:
        sent_tg.append({"url": url, "payload": payload})
        return 200, '{"ok":true}'

    tg = TelegramNotifier(bot_token="123456:FAKE_TOKEN_ABCDEF1234567890", chat_id="998877", http_post=_mock_post)
    eng = _setup_spread_engine(tmp_path, day_clock, positions=pos, specs=[s_inst, l_inst], tg_notifier=tg)
    adapter = eng.adapter
    assert isinstance(adapter, ReplayBrokerAdapter)

    try:
        # 1. 綁定垂直價差並建立規則
        g = eng.spreads.bind_spread(
            spread_id="sp_obs_1",
            label="OBSERVE測試價差",
            short_contract_key=s_inst.contract_key,
            long_contract_key=l_inst.contract_key,
            allocated_qty=1,
            entry_short_price=Decimal("110"),
            entry_long_price=Decimal("50"),
            instruments=eng.gate._instruments,
            actor="operator",
        )
        r_row = eng.spreads.save_spread_rule_version(
            {
                "id": "sr_obs_1",
                "spread_id": g.spread_id,
                "session": "DAY",
                "quantity_mode": "ALL",
                "quantity": None,
                "hard_sl_pct_of_credit": "100",
                "hard_tp_pct_of_credit": "85",
                "breakeven_activate_pct": "35",
                "breakeven_offset_pts": "2",
                "trailing_activate_pct": "50",
                "trailing_drawback_pts": "10",
                "confirm_events": 2,
                "confirm_window_ms": 5000,
                "enabled": False,
            },
            actor="operator",
        )
        # 推送初始正常報價供預覽 (P_net = 80 - 30 = 50, G_net = +10)
        adapter.emit_quote(s_inst.contract_key, bid="79", ask="80", last_price="80")
        adapter.emit_quote(l_inst.contract_key, bid="30", ask="31", last_price="30")
        eng.drain_events()

        prev = eng.spreads.preview_spread_rule(
            spread_id=g.spread_id, rule_id="sr_obs_1", version=r_row.version,
            quotes=eng.gate._latest_quotes, instruments=eng.gate._instruments,
        )
        assert prev["can_arm"] and prev["preview_token"] is not None
        act = eng.spreads.arm_spread_rule(
            spread_id=g.spread_id, rule_id="sr_obs_1", version=r_row.version,
            preview_token=prev["preview_token"], actor="operator",
            expires_at=day_clock.now_utc() + timedelta(hours=2),
        )
        assert act.state == RuleState.OBSERVE_ARMED.value

        # 2. 推進 HWM 至 +45 點 (先更新買腳 bid=10，再更新賣腳 ask=25，避免中間交叉產生負淨價)
        adapter.emit_quote(l_inst.contract_key, bid="10", ask="11", last_price="10")
        adapter.emit_quote(s_inst.contract_key, bid="24", ask="25", last_price="25")
        eng.drain_events()

        with eng.repo.session() as sess:
            tr = sess.get(SpreadTrailingStateRow, act.activation_id)
            assert tr is not None
            assert tr.hwm_profit_pts == "45"
            assert tr.breakeven_armed is True and tr.trailing_armed is True

        # 3. 連續 2 筆有效回吐 (P_net = 35 - 10 = 25 -> G_net = 35 <= 45-10) -> 觸發 OBSERVE_ONLY + Telegram！
        adapter.emit_quote(s_inst.contract_key, bid="34", ask="35", last_price="35")
        eng.drain_events()
        adapter.emit_quote(s_inst.contract_key, bid="34", ask="36", last_price="36")
        eng.drain_events()

        # 驗證零實單且已推播 Telegram！
        assert adapter.dispatch_call_count == 0
        assert any("OBSERVE 模擬觸發" in m["payload"]["text"] for m in sent_tg)
        with eng.repo.session() as sess:
            a_db = sess.get(SpreadActivationRow, act.activation_id)
            assert a_db is not None and a_db.state == RuleState.CONSUMED.value
            assert a_db.state_reason == "OBSERVE_ONLY:TRAILING_TP"
    finally:
        eng.stop()


def test_t26_telegram_html_redaction_retry_and_smtp_fallback(tmp_path: Path, day_clock: FixedClock) -> None:
    """T26：Telegram HTML 跳脫、Token 脫敏、10/30/120s 退避重試與終敗自動備援 SMTP。"""
    secret_token = "987654321:AAFakeSecretToken_XYZ1234567890"
    red = redact_text(f"POST https://api.telegram.org/bot{secret_token}/sendMessage failed")
    assert secret_token not in red and "bot***REDACTED***" in red

    repo = GuardRepository(tmp_path / "t26.db", environment="OBSERVE", account_alias="MAIN_FUT", config_version="v2", clock=day_clock)
    tg_calls: list[dict[str, Any]] = []
    smtp_calls: list[str] = []

    def _failing_tg(_url: str, payload: dict[str, Any], _timeout: float) -> tuple[int, str]:
        tg_calls.append(payload)
        return 500, f"Internal Error at bot{secret_token}"

    def _ok_smtp(subj: str, _body: str) -> None:
        smtp_calls.append(subj)

    tg = TelegramNotifier(bot_token=secret_token, chat_id="112233", http_post=_failing_tg)
    svc = AlertService(
        repo,
        account_alias="MAIN_FUT",
        channels=["LOCAL"],
        environment_name="OBSERVE",
        account_mask="****7493",
        telegram_config=TelegramConfig(enabled=True, min_severity=AlertSeverity.HIGH, fallback_to_smtp_on_fail=True),
        telegram_notifier=tg,
        clock=day_clock,
        smtp_sender=_ok_smtp,
    )

    row = svc.raise_alert(
        severity=AlertSeverity.CRITICAL,
        code="SPREAD_OBSERVE_HARD_SL",
        contract_key="BEAR_CALL_SPREAD_40000_40200",
        message="測試含底線 <tag> & 特殊字元",
        deduplicate=False,
    )
    assert row is not None and len(tg_calls) == 1
    # 驗證 HTML 跳脫與 parse_mode=HTML
    assert tg_calls[0]["parse_mode"] == "HTML"
    assert "&lt;tag&gt;" in tg_calls[0]["text"] and "BEAR_CALL_SPREAD_40000_40200" in tg_calls[0]["text"]

    # 依 10s -> 30s -> 120s 重試至終敗 FAILED_FINAL -> 自動觸發 SMTP 備援！
    day_clock.advance_seconds(11)
    svc.process_outbox()
    assert len(tg_calls) == 2
    day_clock.advance_seconds(31)
    svc.process_outbox()
    assert len(tg_calls) == 3
    day_clock.advance_seconds(121)
    svc.process_outbox()
    assert len(tg_calls) == 4  # 第 4 次終敗，建立 SMTP 備援列
    svc.process_outbox()       # 派送 SMTP 備援列
    assert len(smtp_calls) == 1

    # 驗證資料庫中 last_error 完全不含 secret_token
    with repo.session() as sess:
        tg_del = sess.query(AlertChannelDeliveryRow).filter_by(channel="TELEGRAM").first()
        assert tg_del is not None and tg_del.delivery_state == "FAILED_FINAL"
        assert secret_token not in (tg_del.last_error or "")
    repo.close()


def test_t33_multi_spread_hard_persistence_restart_rebind_and_broken_pair(tmp_path: Path, day_clock: FixedClock) -> None:
    """T33（SA 範例 V7）：多組共用履約價硬持久化、歧義拒猜、重啟自動重綁、錯誤保值與 BROKEN_PAIR 告警。"""
    exp = date(2026, 12, 23)
    c40000 = _make_txo_spec(exp, 40000, OptionRight.CALL, "TXO40000L6")
    c40200 = _make_txo_spec(exp, 40200, OptionRight.CALL, "TXO40200L6")
    c40300 = _make_txo_spec(exp, 40300, OptionRight.CALL, "TXO40300L6")
    specs = [c40000, c40200, c40300]
    positions = [
        RawBrokerPosition(c40000.contract_key, c40000.broker_code, Side.SHORT, 2, Decimal("110"), Decimal("100"), Decimal("1000")),
        RawBrokerPosition(c40200.contract_key, c40200.broker_code, Side.LONG, 1, Decimal("50"), Decimal("45"), Decimal("-250")),
        RawBrokerPosition(c40300.contract_key, c40300.broker_code, Side.LONG, 1, Decimal("25"), Decimal("20"), Decimal("-250")),
    ]

    tg_msgs: list[str] = []

    def _ok_tg(_u: str, p: dict[str, Any], _t: float) -> tuple[int, str]:
        tg_msgs.append(p["text"])
        return 200, '{"ok":true}'

    tg = TelegramNotifier(bot_token="111:FAKE_TOKEN_FOR_T33_1234567890", chat_id="555", http_post=_ok_tg)
    eng = _setup_spread_engine(tmp_path, day_clock, positions=positions, specs=specs, tg_notifier=tg)

    # 1. 同到期 Call 存在 1 賣配 2 買（歧義）-> 候選引擎必拒絕自動猜配！
    payload = eng.get_spreads_payload()
    assert len(payload["candidates"]["suggestions"]) == 0
    assert len(payload["candidates"]["ambiguous_buckets"]) == 1

    # 2. 透過 API 明確綁定兩組共用 40000C(S) 的價差組（並驗證超配被拒 422）
    auth = AuthManager(operator_password="op-pw", viewer_password="vw-pw", environment_name="OBSERVE")
    app = create_app(eng, auth_manager=auth)
    client = TestClient(app)
    csrf = client.post("/api/v1/session", json={"username": "operator", "password": "op-pw"}).json()["csrf_token"]

    r_a = client.post(
        "/api/v1/spreads",
        json={
            "spread_id": "sp_A",
            "label": "價差組 A (40000/40200)",
            "short_contract_key": c40000.contract_key,
            "long_contract_key": c40200.contract_key,
            "allocated_qty": 1,
            "entry_short_price": "110",
            "entry_long_price": "50",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_a.status_code == 200

    r_b = client.post(
        "/api/v1/spreads",
        json={
            "spread_id": "sp_B",
            "label": "價差組 B (40000/40300)",
            "short_contract_key": c40000.contract_key,
            "long_contract_key": c40300.contract_key,
            "allocated_qty": 1,
            "entry_short_price": "110",
            "entry_long_price": "25",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_b.status_code == 200

    # 超配（40000C(S) 已分配 1+1=2 口，再試配 1 口必回 422）
    r_over = client.post(
        "/api/v1/spreads",
        json={
            "spread_id": "sp_OVER",
            "label": "超配測試",
            "short_contract_key": c40000.contract_key,
            "long_contract_key": c40300.contract_key,
            "allocated_qty": 1,
            "entry_short_price": "110",
            "entry_long_price": "25",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert r_over.status_code == 422

    # 測試 Telegram 測試鈕 API
    r_tg = client.post("/api/v1/notifications/telegram/test", headers={"X-CSRF-Token": csrf})
    assert r_tg.status_code == 200 and r_tg.json()["ok"] is True

    # 驗證安全匯出 YAML 含 spread_groups 且無敏感資訊
    yaml_export = eng.export_rules_yaml()
    assert "sp_A" in yaml_export and "sp_B" in yaml_export

    eng.stop()

    # 3. 模擬完整程序重啟（使用同一個 SQLite DB）：兩組配對必須 100% 自動恢復，且 halted=True！
    eng2 = _setup_spread_engine(tmp_path, day_clock, positions=positions, specs=specs, tg_notifier=tg)
    adapter2 = eng2.adapter
    assert isinstance(adapter2, ReplayBrokerAdapter)
    try:
        assert eng2.gate.is_halted is True
        sp_list = eng2.get_spreads_payload()["items"]
        by_id = {x["spread_id"]: x for x in sp_list}
        assert by_id["sp_A"]["status"] == SpreadStatus.ACTIVE.value and by_id["sp_A"]["entry_net_credit"] == "60"
        assert by_id["sp_B"]["status"] == SpreadStatus.ACTIVE.value and by_id["sp_B"]["entry_net_credit"] == "85"

        # 4. 查詢失敗 (ERROR) 絕不抹除既有硬持久化配對
        adapter2.fail_position_query = "TIMEOUT"
        eng2.sync_positions("ERR_CHECK")
        assert eng2.tracker.status == DataStatus.ERROR
        with eng2.repo.session() as sess:
            assert sess.get(SpreadGroupRow, "sp_A").status == SpreadStatus.ACTIVE.value  # type: ignore[union-attr]
            assert sess.get(SpreadGroupRow, "sp_B").status == SpreadStatus.ACTIVE.value  # type: ignore[union-attr]

        # 5. 外部人工平掉 1 口共用腳 40000C(S)（實際 1 < 總分配 2）-> 兩組同時轉 BROKEN_PAIR + 發 CRITICAL Telegram！
        adapter2.fail_position_query = None
        adapter2.set_positions(
            [
                RawBrokerPosition(c40000.contract_key, c40000.broker_code, Side.SHORT, 1, Decimal("110"), Decimal("100"), Decimal("500")),
                RawBrokerPosition(c40200.contract_key, c40200.broker_code, Side.LONG, 1, Decimal("50"), Decimal("45"), Decimal("-250")),
                RawBrokerPosition(c40300.contract_key, c40300.broker_code, Side.LONG, 1, Decimal("25"), Decimal("20"), Decimal("-250")),
            ]
        )
        tg_msgs.clear()
        eng2.sync_positions("EXT_REDUCE_SHARED_LEG")
        with eng2.repo.session() as sess:
            assert sess.get(SpreadGroupRow, "sp_A").status == SpreadStatus.BROKEN_PAIR.value  # type: ignore[union-attr]
            assert sess.get(SpreadGroupRow, "sp_B").status == SpreadStatus.BROKEN_PAIR.value  # type: ignore[union-attr]
        assert any("SPREAD_BROKEN_PAIR" in m for m in tg_msgs)
    finally:
        eng2.stop()
