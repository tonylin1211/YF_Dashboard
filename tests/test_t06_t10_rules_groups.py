"""驗收測試 T06–T10：規則邊界、行情有效性、防抖計數、單一授權至多送單一次、未分類與群組禁平倉。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from shioaji_guard.adapters.replay_adapter import ReplayBrokerAdapter
from shioaji_guard.api.engine import GuardEngine
from shioaji_guard.domain.clock import FixedClock
from shioaji_guard.domain.enums import (
    Classification,
    MetricType,
    QuantityMode,
    SessionKind,
    Side,
)
from shioaji_guard.domain.models import BookQuote, EvaluationBasis, RuleSpec, make_position_key
from shioaji_guard.valuation.rules import RuleConfirmationTracker, evaluate_rule, validate_price_rule_against_cost


def test_t06_price_rule_direction_and_sl_priority(replay_engine: GuardEngine, day_clock: FixedClock) -> None:
    """T06：PRICE 規則停損／停利相對於成本方向檢核；同時命中時停損優先。"""
    inst = replay_engine.gate.get_instrument("TMF-20261216")
    assert inst is not None

    bad_rule = RuleSpec(
        rule_id="bad_px",
        version=1,
        contract_key=inst.contract_key,
        side=Side.LONG,
        classification=Classification.INDEPENDENT,
        session=SessionKind.DAY,
        metric=MetricType.PRICE,
        stop_loss=Decimal("23100"),  # 多單停損高於成本 23000 -> 應拒絕
        take_profit=Decimal("23200"),
        quantity_mode=QuantityMode.ALL,
        quantity=None,
        confirm_events=1,
        confirm_window_ms=5000,
        max_slippage_ticks=2,
        max_spread_ticks=5,
        max_quote_age_ms=3000,
        max_order_qty=10,
    )
    errs = validate_price_rule_against_cost(bad_rule, Decimal("23000"), inst)
    assert len(errs) >= 1

    # SL 與 TP 同時命中（極端相交設定）時停損永遠優先
    now = day_clock.now_utc()
    both_rule = RuleSpec(
        rule_id="sl_prio",
        version=1,
        contract_key=inst.contract_key,
        side=Side.LONG,
        classification=Classification.INDEPENDENT,
        session=SessionKind.DAY,
        metric=MetricType.PRICE,
        stop_loss=Decimal("22950"),
        take_profit=Decimal("22950"),
        quantity_mode=QuantityMode.ALL,
        quantity=None,
        confirm_events=1,
        confirm_window_ms=5000,
        max_slippage_ticks=2,
        max_spread_ticks=5,
        max_quote_age_ms=3000,
        max_order_qty=10,
    )
    basis = EvaluationBasis("DEMO:TMF-20261216:LONG", inst.contract_key, Side.LONG, 1, Decimal("23000"), Decimal("10"), 1, 1)
    q = BookQuote("q", inst.contract_key, Decimal("22950"), 10, Decimal("22951"), 10, Decimal("22950"), now, now, 1000.0)
    out = evaluate_rule(both_rule, basis, q, now_utc=now, instrument=inst, now_mono_ms=1000.0)
    assert out.hit == "SL"


def test_t07_invalid_quotes_rejected(replay_engine: GuardEngine, day_clock: FixedClock) -> None:
    """T07：試撮、缺對手價、交叉盤、過期報價、點差過寬皆不得觸發。"""
    now = day_clock.now_utc()
    inst = replay_engine.gate.get_instrument("TMF-20261216")
    assert inst is not None
    rule = RuleSpec(
        rule_id="r7",
        version=1,
        contract_key=inst.contract_key,
        side=Side.LONG,
        classification=Classification.INDEPENDENT,
        session=SessionKind.DAY,
        metric=MetricType.POINTS,
        stop_loss=Decimal("10"),
        take_profit=None,
        quantity_mode=QuantityMode.ALL,
        quantity=None,
        confirm_events=1,
        confirm_window_ms=5000,
        max_slippage_ticks=2,
        max_spread_ticks=3,
        max_quote_age_ms=2000,
        max_order_qty=10,
    )
    basis = EvaluationBasis("DEMO:TMF-20261216:LONG", inst.contract_key, Side.LONG, 1, Decimal("23000"), Decimal("10"), 1, 1)

    cases = [
        # 試撮
        BookQuote("q1", inst.contract_key, Decimal("22900"), 10, Decimal("22901"), 10, Decimal("22900"), now, now, 1000.0, is_simtrade=True),
        # 缺買一
        BookQuote("q2", inst.contract_key, None, 0, Decimal("22901"), 10, Decimal("22900"), now, now, 1000.0),
        # 交叉盤 bid > ask
        BookQuote("q3", inst.contract_key, Decimal("22905"), 10, Decimal("22901"), 10, Decimal("22900"), now, now, 1000.0),
        # 過期報價 (>2000ms)
        BookQuote("q4", inst.contract_key, Decimal("22900"), 10, Decimal("22901"), 10, Decimal("22900"), now - timedelta(seconds=5), now - timedelta(seconds=5), 0.0),
        # 買賣價差 10 tick > max_spread_ticks=3
        BookQuote("q5", inst.contract_key, Decimal("22900"), 10, Decimal("22910"), 10, Decimal("22900"), now, now, 1000.0),
    ]
    for q in cases:
        out = evaluate_rule(rule, basis, q, now_utc=now, instrument=inst, now_mono_ms=1000.0)
        assert not out.valid_quote and out.hit is None


def test_t08_confirmation_tracker_debounce_rules(replay_engine: GuardEngine, day_clock: FixedClock) -> None:
    """T08：連續確認防抖（重複序號不計次、亂序忽略、未命中清空、超時窗淘汰、滿 N 筆確認）。"""
    now = day_clock.now_utc()
    inst = replay_engine.gate.get_instrument("TMF-20261216")
    assert inst is not None
    rule = RuleSpec(
        rule_id="r8",
        version=1,
        contract_key=inst.contract_key,
        side=Side.LONG,
        classification=Classification.INDEPENDENT,
        session=SessionKind.DAY,
        metric=MetricType.POINTS,
        stop_loss=Decimal("20"),
        take_profit=None,
        quantity_mode=QuantityMode.ALL,
        quantity=None,
        confirm_events=3,
        confirm_window_ms=3000,
        max_slippage_ticks=2,
        max_spread_ticks=5,
        max_quote_age_ms=3000,
        max_order_qty=10,
    )
    basis = EvaluationBasis("DEMO:TMF-20261216:LONG", inst.contract_key, Side.LONG, 1, Decimal("23000"), Decimal("10"), 1, 1)
    tracker = RuleConfirmationTracker()

    # 第 1 筆命中 (seq=10)
    q1 = BookQuote("q1", inst.contract_key, Decimal("22975"), 5, Decimal("22976"), 5, Decimal("22975"), now, now, 1000.0, seq=10)
    out1 = evaluate_rule(rule, basis, q1, now_utc=now, instrument=inst, now_mono_ms=1000.0)
    hit, _, cnt = tracker.push(rule=rule, book=q1, outcome=out1, event_mono_ms=1000.0)
    assert hit is None and cnt == 1

    # 重複序號 seq=10 -> 忽略不計次，仍為 1
    hit, _, cnt = tracker.push(rule=rule, book=q1, outcome=out1, event_mono_ms=1200.0)
    assert hit is None and cnt == 1

    # 亂序舊 seq=9 -> 忽略不計次，仍為 1
    q_old = BookQuote("qo", inst.contract_key, Decimal("22970"), 5, Decimal("22971"), 5, Decimal("22970"), now, now, 1300.0, seq=9)
    out_old = evaluate_rule(rule, basis, q_old, now_utc=now, instrument=inst, now_mono_ms=1300.0)
    hit, _, cnt = tracker.push(rule=rule, book=q_old, outcome=out_old, event_mono_ms=1300.0)
    assert hit is None and cnt == 1

    # 第 2 筆命中 (seq=11)
    q2 = BookQuote("q2", inst.contract_key, Decimal("22974"), 5, Decimal("22975"), 5, Decimal("22974"), now, now, 1500.0, seq=11)
    out2 = evaluate_rule(rule, basis, q2, now_utc=now, instrument=inst, now_mono_ms=1500.0)
    hit, _, cnt = tracker.push(rule=rule, book=q2, outcome=out2, event_mono_ms=1500.0)
    assert hit is None and cnt == 2

    # 中間穿插一筆未命中 -> 立即清空歸 0
    q_miss = BookQuote("qm", inst.contract_key, Decimal("22995"), 5, Decimal("22996"), 5, Decimal("22995"), now, now, 1700.0, seq=12)
    out_miss = evaluate_rule(rule, basis, q_miss, now_utc=now, instrument=inst, now_mono_ms=1700.0)
    hit, _, cnt = tracker.push(rule=rule, book=q_miss, outcome=out_miss, event_mono_ms=1700.0)
    assert hit is None and cnt == 0

    # 連續 3 筆在 3000ms 內 -> 正式觸發！
    for i, seq in enumerate((13, 14, 15), start=1):
        t_ms = 2000.0 + i * 200.0
        qi = BookQuote(f"qf{i}", inst.contract_key, Decimal("22970"), 5, Decimal("22971"), 5, Decimal("22970"), now, now, t_ms, seq=seq)
        oi = evaluate_rule(rule, basis, qi, now_utc=now, instrument=inst, now_mono_ms=t_ms)
        hit, locked, cnt = tracker.push(rule=rule, book=qi, outcome=oi, event_mono_ms=t_ms)
        if i < 3:
            assert hit is None and cnt == i
        else:
            assert hit == "SL" and locked is not None and locked.quote_id == "qf3"


def test_t09_single_activation_at_most_one_order(replay_engine: GuardEngine, day_clock: FixedClock) -> None:
    """T09：單一授權觸發後即轉 CONSUMED，重複觸發絕不送出第二筆委託。"""
    adapter = replay_engine.adapter
    assert isinstance(adapter, ReplayBrokerAdapter)
    pk = make_position_key("DEMO", "TMF-20261216", Side.LONG)
    replay_engine.tracker.set_classification(pk, Classification.INDEPENDENT)
    replay_engine.gate.arm_session(
        session_kind=SessionKind.DAY,
        account_last4="9888",
        actor="operator",
        expires_at=day_clock.now_utc() + timedelta(hours=2),
    )
    row = replay_engine.gate.save_rule_version(
        {
            "id": "r_once",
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
        },
        actor="operator",
    )
    prev = replay_engine.gate.preview_rule("r_once", row.version, pk)
    assert prev.can_arm and prev.preview_token is not None
    act = replay_engine.gate.arm_rule(
        rule_id="r_once",
        version=row.version,
        preview_token=prev.preview_token,
        actor="operator",
        expires_at=day_clock.now_utc() + timedelta(hours=2),
    )

    # 連續推送兩筆達標報價，adapter 送單次數嚴格等於 1
    q1 = adapter.emit_quote("TMF-20261216", bid="22950", ask="22951", last_price="22950")
    q2 = adapter.emit_quote("TMF-20261216", bid="22940", ask="22941", last_price="22940")
    replay_engine.drain_events()
    assert adapter.dispatch_call_count == 1
    # 再次直接呼叫 execute_confirmed_trigger 也不得再送單
    second = replay_engine.gate.execute_confirmed_trigger(activation_id=act.activation_id, hit_side="SL", trigger_quote=q2)
    assert second is None
    assert adapter.dispatch_call_count == 1


def test_t10_unclassified_and_grouped_forbidden_auto_close(replay_engine: GuardEngine, day_clock: FixedClock) -> None:
    """T10：UNCLASSIFIED 與 GROUPED 部位均不可啟用自動平倉；群組成員禁止轉為 INDEPENDENT。"""
    pk_tmf = make_position_key("DEMO", "TMF-20261216", Side.LONG)
    pk_call = make_position_key("DEMO", "TXO-20261218-23500-C", Side.SHORT)

    # 預設 UNCLASSIFIED -> 預覽不可啟用 (can_arm=False)
    row = replay_engine.gate.save_rule_version(
        {
            "id": "r_uncls",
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
        },
        actor="operator",
    )
    prev = replay_engine.gate.preview_rule("r_uncls", row.version, pk_tmf)
    assert not prev.can_arm
    assert any("UNCLASSIFIED" in r or "未分類" in r for r in prev.blocking_reasons)

    # 加入保護群組後，禁止改設為 INDEPENDENT
    replay_engine.tracker.register_group("grp_hedge", "避險測試", [("TXO-20261218-23500-C", Side.SHORT)])
    with pytest.raises(ValueError, match="保護群組"):
        replay_engine.tracker.set_classification(pk_call, Classification.INDEPENDENT)
