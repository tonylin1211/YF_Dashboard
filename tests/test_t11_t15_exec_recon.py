"""驗收測試 T11–T15：部位異動失效、成交去重、亂序與部分成交、崩潰恢復、緊急停止僅撤自有單。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from shioaji_guard.adapters.replay_adapter import ReplayBrokerAdapter
from shioaji_guard.api.engine import GuardEngine
from shioaji_guard.db.models import ActivationRow, CloseIntentRow, FillRow
from shioaji_guard.domain.clock import FixedClock
from shioaji_guard.domain.enums import (
    Classification,
    ExecutionOutcome,
    IntentState,
    RuleState,
    SessionKind,
    Side,
)
from shioaji_guard.domain.models import BrokerOrderInfo, FillEvent, make_position_key
from shioaji_guard.portfolio.tracker import RawBrokerPosition


def _arm_tmf_rule(engine: GuardEngine, clock: FixedClock, rule_id: str = "r_tmf") -> tuple[str, str]:
    pk = make_position_key("DEMO", "TMF-20261216", Side.LONG)
    engine.tracker.set_classification(pk, Classification.INDEPENDENT)
    engine.gate.arm_session(
        session_kind=SessionKind.DAY,
        account_last4="9888",
        actor="operator",
        expires_at=clock.now_utc() + timedelta(hours=2),
    )
    row = engine.gate.save_rule_version(
        {
            "id": rule_id,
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
    prev = engine.gate.preview_rule(rule_id, row.version, pk)
    assert prev.can_arm and prev.preview_token is not None
    act = engine.gate.arm_rule(
        rule_id=rule_id,
        version=row.version,
        preview_token=prev.preview_token,
        actor="operator",
        expires_at=clock.now_utc() + timedelta(hours=2),
    )
    return pk, act.activation_id


def test_t11_position_change_invalidates_and_closeable_deducts_external(replay_engine: GuardEngine, day_clock: FixedClock) -> None:
    """T11：單純價格波動不改版；數量/成本變更遞增 revision 並使舊授權失效；可平量扣除外部掛單。"""
    adapter = replay_engine.adapter
    assert isinstance(adapter, ReplayBrokerAdapter)
    pk, act_id = _arm_tmf_rule(replay_engine, day_clock, "r_t11")
    pos0 = replay_engine.tracker.get_position(pk)
    assert pos0 is not None
    rev0 = pos0.revision

    # 1. 僅 last_price 與 broker_pnl 變動 -> revision 不變，授權維持 ARMED
    adapter.set_positions(
        [
            RawBrokerPosition("TMF-20261216", "TMFL6", Side.LONG, 1, Decimal("23000"), Decimal("23050"), Decimal("500")),
        ]
    )
    replay_engine.sync_positions("PRICE_ONLY")
    pos1 = replay_engine.tracker.get_position(pk)
    assert pos1 is not None and pos1.revision == rev0
    with replay_engine.repo.session() as sess:
        assert sess.get(ActivationRow, act_id).state == RuleState.ARMED.value  # type: ignore[union-attr]

    # 2. 外部手動加碼至 3 口 -> revision+1，舊授權自動 DISABLED
    adapter.set_positions(
        [
            RawBrokerPosition("TMF-20261216", "TMFL6", Side.LONG, 3, Decimal("23010"), Decimal("23050"), Decimal("1200")),
        ]
    )
    replay_engine.sync_positions("EXT_QTY_CHANGE")
    pos2 = replay_engine.tracker.get_position(pk)
    assert pos2 is not None and pos2.revision == rev0 + 1
    with replay_engine.repo.session() as sess:
        assert sess.get(ActivationRow, act_id).state == RuleState.DISABLED.value  # type: ignore[union-attr]

    # 3. 券商存在 2 口外部賣出平倉掛單 -> 3 口多單僅剩 1 口可平量
    ext_order = BrokerOrderInfo(
        broker_key="EXT-999",
        account_alias="DEMO",
        contract_key="TMF-20261216",
        broker_code="TMFL6",
        action="Sell",
        octype="Cover",
        price=Decimal("23100"),
        qty=2,
        filled_qty=0,
        cancelled_qty=0,
        status="Submitted",
        is_owned_by_system=False,
    )
    closeable, ext_open, sys_res = replay_engine.gate.compute_closeable_qty(pos2, [ext_order])
    assert closeable == 1 and ext_open == 2 and sys_res == 0


def test_t12_fill_deduplication_and_missing_deal_id_manual(replay_engine: GuardEngine, day_clock: FixedClock) -> None:
    """T12：同 deal_id 重複回報不重複累加；缺少可靠 deal_id 進 MANUAL。"""
    adapter = replay_engine.adapter
    assert isinstance(adapter, ReplayBrokerAdapter)
    _pk, _act_id = _arm_tmf_rule(replay_engine, day_clock, "r_t12")

    adapter.next_order_behavior = "FILL"
    adapter.emit_quote("TMF-20261216", bid="22950", ask="22951", last_price="22950")
    replay_engine.drain_events()

    with replay_engine.repo.session() as sess:
        fills = sess.query(FillRow).all()
        assert len(fills) == 1
        f0 = fills[0]

    # 重複推送完全相同的成交事件 -> 仍只有 1 筆
    now_u = day_clock.now_utc()
    dup = FillEvent(
        account_alias="DEMO",
        trading_day=now_u.date(),
        broker_key=f0.broker_key,
        deal_id=f0.deal_id,
        contract_key=f0.contract_key,
        qty=f0.qty,
        price=Decimal(f0.price),
        exchange_ts=now_u,
        received_at=now_u,
    )
    assert replay_engine.gate.on_fill_event(dup) is None
    with replay_engine.repo.session() as sess:
        assert sess.query(FillRow).count() == 1

    # 缺少 deal_id -> 標記 MANUAL 待人工核對
    bad_fill = FillEvent(
        account_alias="DEMO",
        trading_day=now_u.date(),
        broker_key=f0.broker_key,
        deal_id="",
        contract_key=f0.contract_key,
        qty=1,
        price=Decimal("22950"),
        exchange_ts=now_u,
        received_at=now_u,
    )
    assert replay_engine.gate.on_fill_event(bad_fill) is None
    with replay_engine.repo.session() as sess:
        it = sess.get(CloseIntentRow, f0.intent_id)
        assert it is not None and it.state == IntentState.MANUAL.value


def test_t13_out_of_order_fill_before_ack_and_partial_ioc(replay_engine: GuardEngine, day_clock: FixedClock) -> None:
    """T13：成交先於 ACK 亂序不倒退狀態；多口部分成交 + IOC 取消收斂為 PARTIAL_EXPIRED。"""
    adapter = replay_engine.adapter
    assert isinstance(adapter, ReplayBrokerAdapter)
    _pk, _act_id = _arm_tmf_rule(replay_engine, day_clock, "r_t13_oo")

    # 1. 成交先於 ACK (FILL_BEFORE_ACK)
    adapter.next_order_behavior = "FILL_BEFORE_ACK"
    adapter.emit_quote("TMF-20261216", bid="22950", ask="22951", last_price="22950")
    replay_engine.drain_events()
    with replay_engine.repo.session() as sess:
        it = sess.query(CloseIntentRow).first()
        assert it is not None
        assert it.state == IntentState.DONE.value
        assert it.outcome == ExecutionOutcome.FILLED.value

    # 2. 2 口部分成交 1 口 + IOC 取消 -> PARTIAL_EXPIRED
    pk_put = make_position_key("DEMO", "TXO-20261216-23000-P", Side.SHORT)
    replay_engine.tracker.set_classification(pk_put, Classification.INDEPENDENT)
    r_put = replay_engine.gate.save_rule_version(
        {
            "id": "r_t13_part",
            "contract_key": "TXO-20261216-23000-P",
            "side": "SHORT",
            "classification": "INDEPENDENT",
            "session": "DAY",
            "metric": "POINTS",
            "stop_loss": "30",
            "take_profit": None,
            "quantity_mode": "ALL",
            "quantity": None,
            "confirm_events": 1,
            "confirm_window_ms": 5000,
            "enabled": False,
        },
        actor="operator",
    )
    prev = replay_engine.gate.preview_rule("r_t13_part", r_put.version, pk_put)
    assert prev.can_arm and prev.preview_token is not None
    replay_engine.gate.arm_rule(
        rule_id="r_t13_part",
        version=r_put.version,
        preview_token=prev.preview_token,
        actor="operator",
        expires_at=day_clock.now_utc() + timedelta(hours=2),
    )
    adapter.next_order_behavior = "PARTIAL_1"
    adapter.emit_quote("TXO-20261216-23000-P", bid="130", ask="132", last_price="131")
    replay_engine.drain_events()
    with replay_engine.repo.session() as sess:
        it2 = sess.query(CloseIntentRow).filter_by(contract_key="TXO-20261216-23000-P").first()
        assert it2 is not None
        assert it2.state == IntentState.DONE.value
        assert it2.outcome == ExecutionOutcome.PARTIAL_CANCELLED.value


def test_t14_timeout_and_crash_recovery_locks_unknown_no_resend(replay_engine: GuardEngine, day_clock: FixedClock) -> None:
    """T14：送單逾時後進入 UNKNOWN 並重啟強制 halted=True，絕不自動重送。"""
    adapter = replay_engine.adapter
    assert isinstance(adapter, ReplayBrokerAdapter)
    _pk, _act_id = _arm_tmf_rule(replay_engine, day_clock, "r_t14")

    adapter.next_order_behavior = "TIMEOUT"
    adapter.emit_quote("TMF-20261216", bid="22950", ask="22951", last_price="22950")
    replay_engine.drain_events()
    assert adapter.dispatch_call_count == 1

    # 模擬程序重啟恢復
    rec = replay_engine.gate.recover_on_startup()
    assert rec["halted"] is True
    assert replay_engine.gate.is_halted is True
    assert len(rec["unknown"]) == 1
    # 恢復過程中絕不再次呼叫送單
    assert adapter.dispatch_call_count == 1


def test_t15_emergency_halt_cancels_owned_only_and_blocks_new_orders(replay_engine: GuardEngine, day_clock: FixedClock) -> None:
    """T15：緊急停止後零新單越界；cancel_owned 僅撤本系統自有單，絕不撤銷外部掛單。"""
    adapter = replay_engine.adapter
    assert isinstance(adapter, ReplayBrokerAdapter)
    _pk, _act_id = _arm_tmf_rule(replay_engine, day_clock, "r_t15")

    # 注入一張外部掛單
    adapter.inject_external_order(
        BrokerOrderInfo(
            broker_key="EXT-USER-001",
            account_alias="DEMO",
            contract_key="TMF-20261216",
            broker_code="TMFL6",
            action="Sell",
            octype="Cover",
            price=Decimal("23200"),
            qty=1,
            filled_qty=0,
            cancelled_qty=0,
            status="Submitted",
            is_owned_by_system=False,
        )
    )

    # 先執行緊急停止（含撤銷自有單）
    res = replay_engine.gate.halt(cancel_owned=True, reason="TEST_HALT", actor="operator")
    assert res["halted"] is True
    assert replay_engine.gate.is_halted is True
    # 外部掛單必須完全未被撤銷
    ext_orders = [o for o in adapter.fetch_orders() if o.broker_key == "EXT-USER-001"]
    assert len(ext_orders) == 1 and ext_orders[0].status == "Submitted"

    # 停止後即使行情暴跌觸及停損，也不得送出任何新單
    adapter.emit_quote("TMF-20261216", bid="22500", ask="22501", last_price="22500")
    replay_engine.drain_events()
    assert adapter.dispatch_call_count == 0
