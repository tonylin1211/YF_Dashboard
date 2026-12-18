"""
唯一送單入口、交易鎖、預覽授權與全流程對帳引擎 (Execution Gate & Reconciliation Manager)。

完全對應 SA FR06–FR09、SD 第 4.2 與 5 節，滿足驗收案例 T06–T18、T20：
1. **唯一送單入口**：全系統只有本模組能呼叫 `adapter.place_close_order()`。
2. **停止與送單短鎖交界 (T15)**：
   - `_halt_dispatch_lock` 決定停止與送單先後：一旦 `halt()` 取得短鎖設旗標，
     之後無任何新單可越過界線；已越過界線進入 `DISPATCHING` 者視為在途並完整對帳。
3. **一次性預覽授權 (P03 / T18)**：
   - `preview_rule()` 試算成本、觸發價、對手價、毛損益、可平量、滑價限價，
     若已達門檻則拒絕直接啟用；通過者發放 30 秒一次性 `preview_token`。
   - `arm_rule()` 驗核 `OBSERVE` 禁啟用、帳戶與盤別授權、一次性 `preview_token` 防重播、
     `INDEPENDENT` 分類（拒絕 `UNCLASSIFIED` 與 `GROUPED`）、以及當下快照與 `epoch/revision` 一致。
4. **送單前六道核檢 (SD 4.2)**：
   - 以 `position_key` 序列化鎖保護；重查最新部位與在途委託；計算可平量；
   - 檢核反方向庫存、外部掛單、時段次數上限、資料新鮮度、TTL、最新價未超滑價界限與磁碟可寫；
   - `BEGIN IMMEDIATE` 同交易寫入 `close_intent(RESERVED)` + `activation(CONSUMED)` + 稽核事件；
   - 再檢停止旗標並寫入 `DISPATCHING` 持久化後，最多呼叫 SDK 一次（T09）。
5. **亂序與去重對帳 (T12 / T13 / T14)**：
   - 成交以 `(account, trading_day, broker_key, deal_id)` 唯一去重；缺可靠 `deal_id` 進 `MANUAL`。
   - 成交先於 ACK 或逾時後收到成交絕不倒退狀態、不重複累加。
   - 重啟 `recover_on_startup()` 強制 `halted=True`：`RESERVED` 可證明未送出 -> `VOID`；
     `DISPATCHING` 以後一律標 `UNKNOWN` 保留鎖定待查，絕不自動重送！
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from shioaji_guard.adapters.protocol import BrokerAdapter
from shioaji_guard.audit.notifier import AlertService
from shioaji_guard.bootstrap.config import GuardConfig
from shioaji_guard.bootstrap.logging_setup import GuardLogger
from shioaji_guard.db.models import (
    ActivationRow,
    BrokerOrderRow,
    CloseIntentRow,
    FillRow,
    PreviewTokenRow,
    RuleTrailingStateRow,
    RuleVersionRow,
    RuntimeStateRow,
)
from shioaji_guard.db.repository import GuardRepository
from shioaji_guard.domain.clock import Clock, SystemClock, ensure_utc, from_utc_us, taipei_date, to_utc_us
from shioaji_guard.domain.enums import (
    AlertSeverity,
    Classification,
    DataStatus,
    EnvironmentMode,
    ExecutionOutcome,
    IntentState,
    MetricType,
    QuantityMode,
    RuleState,
    SessionKind,
    Side,
)
from shioaji_guard.domain.models import (
    BookQuote,
    BrokerOrderInfo,
    ClosePreview,
    EvaluationBasis,
    EvaluationOutcome,
    FillEvent,
    InstrumentSpec,
    OrderDispatchRequest,
    PositionItem,
    RuleSpec,
    RuleTrailingSnapshot,
)
from shioaji_guard.portfolio.calendar import ExchangeCalendar
from shioaji_guard.portfolio.tracker import PortfolioTracker
from shioaji_guard.valuation.rules import (
    compute_limit_price,
    compute_trigger_prices,
    evaluate_rule,
    validate_price_rule_against_cost,
)

# 仍佔用保留量或未結算之意圖狀態
_ACTIVE_INTENT_STATES = (
    IntentState.RESERVED.value,
    IntentState.DISPATCHING.value,
    IntentState.ACK.value,
    IntentState.PARTIAL.value,
    IntentState.CANCEL_PENDING.value,
    IntentState.UNKNOWN.value,
    IntentState.RECONCILING.value,
    IntentState.MANUAL.value,
)


class ExecutionGate:
    """單一送單入口與完整生命週期對帳管理器。"""

    def __init__(
        self,
        *,
        cfg: GuardConfig,
        repo: GuardRepository,
        adapter: BrokerAdapter,
        tracker: PortfolioTracker,
        calendar: ExchangeCalendar,
        alerts: AlertService,
        clock: Clock | None = None,
        logger: GuardLogger | None = None,
    ) -> None:
        self.cfg = cfg
        self.repo = repo
        self.adapter = adapter
        self.tracker = tracker
        self.calendar = calendar
        self.alerts = alerts
        self.clock = clock or SystemClock()
        self.logger = logger

        # 停止與送單交界共用的短鎖（SD 第 1 節、驗收 T15）
        self._halt_dispatch_lock = threading.Lock()
        self._halted_flag = True  # 啟動預設停單，須明確解除／授權
        self._position_locks: dict[str, threading.Lock] = {}
        self._position_locks_guard = threading.Lock()
        self._instruments: dict[str, InstrumentSpec] = {}
        self._latest_quotes: dict[str, BookQuote] = {}

        # 供故障注入測試模擬「已送出/收到成交但在寫庫前斷電」(T14)
        self.crash_before_commit_stage: str | None = None

    def set_instruments(self, instruments: list[InstrumentSpec]) -> None:
        self._instruments = {i.contract_key: i for i in instruments}

    def update_quote_cache(self, quote: BookQuote) -> None:
        self._latest_quotes[quote.contract_key] = quote

    def get_instrument(self, contract_key: str) -> InstrumentSpec | None:
        return self._instruments.get(contract_key)

    def get_latest_quote(self, contract_key: str) -> BookQuote | None:
        return self._latest_quotes.get(contract_key)

    @property
    def is_halted(self) -> bool:
        with self._halt_dispatch_lock:
            return self._halted_flag

    def _pos_lock(self, position_key: str) -> threading.Lock:
        with self._position_locks_guard:
            lk = self._position_locks.get(position_key)
            if lk is None:
                lk = threading.Lock()
                self._position_locks[position_key] = lk
            return lk

    # ==================================================================
    # 1. 重啟恢復與時段授權控制
    # ==================================================================
    def recover_on_startup(self) -> dict[str, Any]:
        """
        SD 第 5 節與驗收 T14：
        - 啟動先強制 halted=True。
        - 掃描未結意圖：
          * `RESERVED`（可證明未進入 SDK 呼叫）-> 標記 `VOID` 釋放保留。
          * `DISPATCHING` / `ACK` / `PARTIAL` / `CANCEL_PENDING` / `RECONCILING` ->
            一律轉 `UNKNOWN`（保留鎖定、絕不自動重送），並發出重大置頂告警。
        """
        with self._halt_dispatch_lock:
            self._halted_flag = True
        self.repo.set_halted(True, "STARTUP_RECOVERY_HALTED")

        voided: list[str] = []
        marked_unknown: list[str] = []
        now_us = to_utc_us(self.clock.now_utc())
        td_str = taipei_date(self.clock.now_utc()).isoformat()

        with self.repo.begin_immediate() as sess:
            intents = sess.scalars(
                select(CloseIntentRow).where(CloseIntentRow.state.in_(_ACTIVE_INTENT_STATES))
            ).all()
            for it in intents:
                if it.state == IntentState.RESERVED.value:
                    it.state = IntentState.VOID.value
                    it.detail_message = "重啟恢復：可證明尚未呼叫外部送單，已安全作廢"
                    it.updated_at_us = now_us
                    voided.append(it.intent_id)
                elif it.state in (
                    IntentState.DISPATCHING.value,
                    IntentState.ACK.value,
                    IntentState.PARTIAL.value,
                    IntentState.CANCEL_PENDING.value,
                    IntentState.RECONCILING.value,
                    IntentState.UNKNOWN.value,
                ):
                    it.state = IntentState.UNKNOWN.value
                    it.detail_message = "重啟恢復：原狀態已越過送單界線，維持鎖定待核對（禁止重送）"
                    it.updated_at_us = now_us
                    marked_unknown.append(it.intent_id)
                self.repo.append_audit(
                    event_id=f"ev-{uuid.uuid4().hex[:12]}",
                    trace_id=it.trace_id,
                    event_type="STARTUP_INTENT_RECOVERY",
                    trading_day=td_str,
                    actor="system",
                    contract_key=it.contract_key,
                    before_after={"intent_id": it.intent_id, "new_state": it.state},
                    reason=it.detail_message or "",
                    sess=sess,
                )

        if marked_unknown:
            self.alerts.raise_alert(
                severity=AlertSeverity.CRITICAL,
                code="UNRESOLVED_INTENTS_ON_STARTUP",
                message=f"重啟偵測到 {len(marked_unknown)} 筆未知在途意圖（{', '.join(marked_unknown)}），已鎖定禁送請先對帳",
                deduplicate=False,
            )

        return {"halted": True, "voided": voided, "unknown": marked_unknown}

    def arm_session(
        self,
        *,
        session_kind: SessionKind,
        account_last4: str,
        actor: str,
        expires_at: datetime,
    ) -> dict[str, Any]:
        """
        啟用本次交易時段權限（SA 第 2 節、SD 第 6 節、驗收 T18）：
        - OBSERVE 唯讀模式嚴格拒絕。
        - LIVE 模式必須 `cfg.allow_live == True` 且帳戶已簽章。
        - 必須核對帳戶末四碼一致，否則拒絕（防偽造帳號）。
        """
        if self.cfg.environment == EnvironmentMode.OBSERVE:
            raise PermissionError("OBSERVE 唯讀模式禁止啟用交易時段授權")
        if self.cfg.environment == EnvironmentMode.LIVE and not self.cfg.allow_live:
            raise PermissionError("主機未開啟 allow_live，禁止啟用 LIVE 實單")

        acct = self.adapter.account
        if acct is None or not acct.account_id.endswith(account_last4):
            raise PermissionError("帳戶末碼核對失敗，拒絕啟用交易授權")
        if self.cfg.environment == EnvironmentMode.LIVE and not acct.signed:
            raise PermissionError("帳戶憑證尚未簽章啟用，禁止進入 LIVE 交易")

        disk_ok, free_mib = self.repo.check_disk_space()
        if not disk_ok:
            raise RuntimeError(f"磁碟剩餘空間不足 ({free_mib} MiB < {self.cfg.storage.min_free_mib} MiB)，禁止啟用交易")

        now_utc = self.clock.now_utc()
        exp_u = ensure_utc(expires_at)
        if exp_u <= now_utc:
            raise ValueError("授權截止時間必須晚於目前時間")

        # 檢查是否存在 MANUAL / UNKNOWN 未結案件
        with self.repo.session() as sess:
            blocking = sess.scalars(
                select(CloseIntentRow).where(
                    CloseIntentRow.state.in_((IntentState.UNKNOWN.value, IntentState.MANUAL.value))
                )
            ).all()
            if blocking:
                raise RuntimeError(f"仍有 {len(blocking)} 筆未解案件 (UNKNOWN/MANUAL)，須先對帳解除才可啟用")

        cal_st = self.calendar.lookup(now_utc)
        sess_id = cal_st.session.session_id if cal_st.session else f"{taipei_date(now_utc).strftime('%Y%m%d')}-{session_kind.value}"

        with self.repo.begin_immediate() as sess:
            rt = sess.get(RuntimeStateRow, 1)
            assert rt is not None
            rt.halted = False
            rt.halt_reason = "SESSION_ARMED"
            rt.session_auth_kind = session_kind.value
            rt.session_auth_until_us = to_utc_us(exp_u)
            rt.session_auth_actor = actor
            if rt.session_orders_session_id != sess_id:
                rt.session_orders_session_id = sess_id
                rt.session_orders_used = 0
            self.repo.append_audit(
                event_id=f"ev-{uuid.uuid4().hex[:12]}",
                trace_id=f"arm-{uuid.uuid4().hex[:10]}",
                event_type="SESSION_ARMED",
                trading_day=taipei_date(now_utc).isoformat(),
                actor=actor,
                before_after={"session": session_kind.value, "expires_at": exp_u.isoformat()},
                reason="操作者完成二次驗證並啟用本次時段授權",
                sess=sess,
            )

        with self._halt_dispatch_lock:
            self._halted_flag = False

        if self.logger:
            self.logger.info(
                "execution",
                "SESSION_ARMED",
                f"操作者 {actor} 已啟用 {session_kind.value} 時段授權至 {exp_u.isoformat()}",
            )
        return {
            "halted": False,
            "session_kind": session_kind.value,
            "expires_at": exp_u.isoformat(),
            "actor": actor,
        }

    # ==================================================================
    # 2. 規則版本保存、預覽試算與一次性 Token 啟用
    # ==================================================================
    def save_rule_version(self, rule_dict: dict[str, Any], *, actor: str, expected_version: int | None = None) -> RuleVersionRow:
        """
        新增或更新不可變規則版本（SD 第 3 & 6 節、驗收 T05）：
        - 支援樂觀鎖 `expected_version`（對應 HTTP `If-Match`），同版並行修改回拋 `ValueError("VERSION_CONFLICT")`。
        - 舊版本永遠保留不覆寫。
        """
        rule_id = str(rule_dict["id"])
        canonical = json.dumps(rule_dict, sort_keys=True, ensure_ascii=False)
        r_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        now_us = to_utc_us(self.clock.now_utc())
        td = taipei_date(self.clock.now_utc()).isoformat()

        with self.repo.begin_immediate() as sess:
            existing = sess.scalars(
                select(RuleVersionRow)
                .where(RuleVersionRow.rule_id == rule_id)
                .order_by(RuleVersionRow.version.desc())
            ).first()
            cur_ver = existing.version if existing is not None else 0
            if expected_version is not None and cur_ver != expected_version:
                raise ValueError(f"VERSION_CONFLICT: 預期版本 {expected_version}，目前版本 {cur_ver}")

            new_ver = cur_ver + 1
            row = RuleVersionRow(
                rule_id=rule_id,
                version=new_ver,
                account_alias=self.cfg.account_alias,
                rule_json=canonical,
                rule_hash=r_hash,
                created_by=actor,
                created_at_us=now_us,
                validation_status="VALIDATED",
            )
            sess.add(row)
            self.repo.append_audit(
                event_id=f"ev-{uuid.uuid4().hex[:12]}",
                trace_id=f"rule-{uuid.uuid4().hex[:10]}",
                event_type="RULE_VERSION_SAVED",
                trading_day=td,
                actor=actor,
                contract_key=str(rule_dict.get("contract_key")),
                before_after={"rule_id": rule_id, "version": new_ver, "hash": r_hash},
                reason="儲存不可變規則版本",
                sess=sess,
            )
            return row

    def rule_spec_from_row(self, row: RuleVersionRow) -> RuleSpec:
        d = json.loads(row.rule_json)
        return RuleSpec(
            rule_id=row.rule_id,
            version=row.version,
            contract_key=d["contract_key"],
            side=Side(d["side"]),
            classification=Classification(d["classification"]),
            session=SessionKind(d["session"]),
            metric=MetricType(d["metric"]),
            stop_loss=Decimal(d["stop_loss"]) if d.get("stop_loss") is not None else None,
            take_profit=Decimal(d["take_profit"]) if d.get("take_profit") is not None else None,
            quantity_mode=QuantityMode(d["quantity_mode"]),
            quantity=d.get("quantity"),
            confirm_events=int(d["confirm_events"]),
            confirm_window_ms=int(d["confirm_window_ms"]),
            max_slippage_ticks=self.cfg.execution.max_slippage_ticks,
            max_spread_ticks=self.cfg.execution.max_spread_ticks,
            max_quote_age_ms=self.cfg.execution.max_quote_age_ms,
            max_order_qty=self.cfg.execution.max_order_qty,
            enabled_candidate=bool(d.get("enabled", False)),
            breakeven_activate_pts=Decimal(d["breakeven_activate_pts"]) if d.get("breakeven_activate_pts") is not None else None,
            breakeven_offset_pts=Decimal(d["breakeven_offset_pts"]) if d.get("breakeven_offset_pts") is not None else None,
            trailing_activate_pts=Decimal(d["trailing_activate_pts"]) if d.get("trailing_activate_pts") is not None else None,
            trailing_drawback_pts=Decimal(d["trailing_drawback_pts"]) if d.get("trailing_drawback_pts") is not None else None,
        )

    def compute_closeable_qty(
        self,
        position: PositionItem,
        broker_orders: list[BrokerOrderInfo] | None = None,
    ) -> tuple[int, int, int]:
        """
        依 SD 4.2 節步驟 3 計算可平量：
        `closeable = max(0, 券商確認口數 - 外部有效平倉剩餘量 - 本系統尚未反映於庫存的保留量)`
        回傳 `(closeable_qty, external_open_qty, system_reserved_qty)`。
        """
        if broker_orders is not None:
            orders = broker_orders
        else:
            try:
                orders = self.adapter.fetch_orders()
            except Exception:
                if self.cfg.environment == EnvironmentMode.OBSERVE:
                    orders = []
                else:
                    raise
        close_action = "Sell" if position.side == Side.LONG else "Buy"
        ext_rem = 0
        for o in orders:
            if o.contract_key != position.contract_key:
                continue
            if o.status in ("Filled", "Cancelled", "Failed"):
                continue
            if not o.is_owned_by_system and o.action == close_action:
                ext_rem += o.remaining_qty

        sys_reserved = 0
        with self.repo.session() as sess:
            active_intents = sess.scalars(
                select(CloseIntentRow).where(
                    CloseIntentRow.position_key == position.position_key,
                    CloseIntentRow.state.in_(_ACTIVE_INTENT_STATES),
                )
            ).all()
            for it in active_intents:
                sys_reserved += it.reserved_qty

        closeable = max(0, position.qty - ext_rem - sys_reserved)
        return closeable, ext_rem, sys_reserved

    def preview_rule(self, rule_id: str, version: int, position_key: str) -> ClosePreview:
        """
        P03 規則預覽試算並簽發一次性 30 秒有效 `preview_token`（SA 第 3 節 P03 / SD 第 6 節）。
        若目前行情已達門檻或存在任何阻擋條件，不發放 token（拒絕直接啟用）。
        """
        with self.repo.session() as sess:
            r_row = sess.get(RuleVersionRow, (rule_id, version))
            if r_row is None:
                raise KeyError(f"找不到規則 {rule_id} v{version}")
        rule = self.rule_spec_from_row(r_row)

        pos = self.tracker.get_position(position_key)
        if pos is None:
            raise KeyError(f"找不到部位：{position_key}")

        inst = self._instruments.get(pos.contract_key)
        if inst is None:
            raise KeyError(f"找不到商品規格：{pos.contract_key}")

        now_utc = self.clock.now_utc()
        quote = self._latest_quotes.get(pos.contract_key)
        basis = EvaluationBasis(
            position_key=pos.position_key,
            contract_key=pos.contract_key,
            side=pos.side,
            qty=pos.qty,
            avg=pos.avg_price,
            multiplier=inst.multiplier,
            epoch=pos.epoch,
            revision=pos.revision,
        )

        outcome = evaluate_rule(
            rule,
            basis,
            quote,
            now_utc=now_utc,
            instrument=inst,
            now_mono_ms=self.clock.monotonic_ms(),
        )
        sl_px, tp_px = compute_trigger_prices(rule, basis)
        closeable, ext_rem, sys_res = self.compute_closeable_qty(pos)
        planned_qty = pos.qty if rule.quantity_mode == QuantityMode.ALL else (rule.quantity or 0)

        is_futures = inst.right is None
        is_observe_trailing = self.cfg.environment == EnvironmentMode.OBSERVE and is_futures and rule.has_trailing

        blocks: list[str] = []
        warnings: list[str] = []
        if self.cfg.environment == EnvironmentMode.OBSERVE and not is_observe_trailing:
            blocks.append("OBSERVE_READONLY_MODE")
        if rule.has_trailing and not is_futures:
            blocks.append("TRAILING_ONLY_FOR_FUTURES")
        if pos.classification == Classification.UNCLASSIFIED:
            blocks.append("POSITION_UNCLASSIFIED")
        if pos.classification == Classification.GROUPED or rule.classification == Classification.GROUPED:
            blocks.append("PROTECTED_GROUP_ALERT_ONLY")
        if not inst.verified_tradable:
            blocks.append("UNVERIFIED_INSTRUMENT")
        if pos.currency != "TWD" or pos.is_special_daytrade or pos.is_unrecognized_combo:
            blocks.append("RESTRICTED_POSITION_TYPE")
        if pos.side != rule.side or pos.contract_key != rule.contract_key:
            blocks.append("RULE_POSITION_MISMATCH")

        # 檢核絕對價格規則是否在成本正確一側與合法跳動
        blocks.extend(validate_price_rule_against_cost(rule, pos.avg_price, inst))

        if planned_qty <= 0 or planned_qty > closeable:
            blocks.append(f"INSUFFICIENT_CLOSEABLE_QTY:planned={planned_qty},closeable={closeable}")
        if planned_qty > self.cfg.execution.max_order_qty:
            blocks.append(f"EXCEEDS_MAX_ORDER_QTY:{planned_qty}>{self.cfg.execution.max_order_qty}")
        if ext_rem > 0:
            blocks.append(f"EXTERNAL_OPEN_ORDER_EXISTS:{ext_rem}")
        if sys_res > 0:
            blocks.append(f"SYSTEM_INTENT_IN_FLIGHT:{sys_res}")
        if self.tracker.has_opposite_side_position(pos.contract_key, pos.side):
            blocks.append("OPPOSITE_SIDE_POSITION_EXISTS")

        # 移動停損／停利預覽反推價與防洗盤警示
        d_sign = Decimal("1") if pos.side == Side.LONG else Decimal("-1")
        be_act_px = (
            pos.avg_price + d_sign * rule.breakeven_activate_pts
            if rule.breakeven_activate_pts is not None
            else None
        )
        tr_act_pts = rule.trailing_activate_pts if rule.trailing_activate_pts is not None else Decimal("0")
        tr_act_px = (
            pos.avg_price + d_sign * tr_act_pts
            if rule.trailing_drawback_pts is not None
            else None
        )
        init_tr_stop_px = outcome.dynamic_trigger_price
        if (
            rule.trailing_drawback_pts is not None
            and outcome.spread_ticks is not None
            and rule.trailing_drawback_pts <= Decimal(outcome.spread_ticks * 2)
        ):
            warnings.append(
                f"回吐點數 {rule.trailing_drawback_pts} <= 2 倍當前點差 ({outcome.spread_ticks} ticks)，盤中容易被點差洗盤出場"
            )

        already_triggered = outcome.hit is not None
        if already_triggered:
            blocks.append(f"ALREADY_TRIGGERED_AT_PREVIEW:{outcome.hit}")

        lim_sl = None
        lim_tp = None
        if sl_px is not None:
            lim_sl, _ = compute_limit_price(sl_px, pos.side, self.cfg.execution.max_slippage_ticks, inst)
        elif init_tr_stop_px is not None:
            lim_sl, _ = compute_limit_price(init_tr_stop_px, pos.side, self.cfg.execution.max_slippage_ticks, inst)
        if tp_px is not None:
            lim_tp, _ = compute_limit_price(tp_px, pos.side, self.cfg.execution.max_slippage_ticks, inst)

        rt = self.repo.read_runtime()
        auth_exp = from_utc_us(rt.session_auth_until_us) if rt.session_auth_until_us else None

        token_str: str | None = None
        token_exp: datetime | None = None
        if not blocks:
            token_str = f"ptk-{secrets.token_urlsafe(24)}"
            token_exp = now_utc + timedelta(seconds=30)
            with self.repo.begin_immediate() as sess:
                sess.add(
                    PreviewTokenRow(
                        token=token_str,
                        rule_id=rule_id,
                        rule_version=version,
                        position_key=position_key,
                        epoch=pos.epoch,
                        revision=pos.revision,
                        expires_at_us=to_utc_us(token_exp),
                        consumed=False,
                    )
                )

        return ClosePreview(
            rule_id=rule_id,
            rule_version=version,
            position_key=position_key,
            epoch=pos.epoch,
            revision=pos.revision,
            cost_source="BROKER_POSITION_AVG",
            avg_cost=pos.avg_price,
            eval_price=outcome.eval_price,
            trigger_sl_price=sl_px,
            trigger_tp_price=tp_px,
            gross_twd=outcome.gross_twd,
            closeable_qty=closeable,
            planned_qty=planned_qty,
            limit_price_sl=lim_sl,
            limit_price_tp=lim_tp,
            already_triggered=already_triggered,
            block_reasons=tuple(blocks),
            preview_token=token_str,
            token_expires_at=token_exp,
            auth_expires_at=auth_exp,
            breakeven_activate_price=be_act_px,
            trailing_activate_price=tr_act_px,
            initial_trailing_stop_price=init_tr_stop_px,
            observe_mode=is_observe_trailing,
            warnings=tuple(warnings),
        )

    def arm_rule(
        self,
        *,
        rule_id: str,
        version: int,
        preview_token: str,
        expires_at: datetime,
        actor: str,
    ) -> ActivationRow:
        """
        消耗一次性 `preview_token` 並將規則設為 `ARMED`（或期貨移動規則在 OBSERVE 模式設為 `OBSERVE_ARMED` 零實單模擬監控）。
        """
        with self.repo.session() as sess:
            r_row = sess.get(RuleVersionRow, (rule_id, version))
            if r_row is None:
                raise KeyError(f"找不到規則 {rule_id} v{version}")
        rule = self.rule_spec_from_row(r_row)

        now_utc = self.clock.now_utc()
        now_us = to_utc_us(now_utc)
        exp_u = ensure_utc(expires_at)

        with self.repo.begin_immediate() as sess:
            rt = sess.get(RuntimeStateRow, 1)
            assert rt is not None

            tok = sess.get(PreviewTokenRow, preview_token)
            if tok is None or tok.consumed or tok.expires_at_us < now_us:
                raise PermissionError("preview_token 無效、已過期或已使用（禁止重播）")
            if tok.rule_id != rule_id or tok.rule_version != version:
                raise PermissionError("preview_token 與規則版本不符")

            pos = self.tracker.get_position(tok.position_key)
            if pos is None or pos.epoch != tok.epoch or pos.revision != tok.revision:
                raise ValueError("部位快照版本已變更，請重新預覽試算")
            if pos.classification != Classification.INDEPENDENT:
                raise PermissionError(f"部位分類為 {pos.classification.value}，僅允許 INDEPENDENT 部位啟用自動平倉")

            inst = self._instruments[pos.contract_key]
            is_futures = inst.right is None
            is_observe_trailing = self.cfg.environment == EnvironmentMode.OBSERVE and is_futures and rule.has_trailing

            if self.cfg.environment == EnvironmentMode.OBSERVE and not is_observe_trailing:
                raise PermissionError("OBSERVE 唯讀模式禁止啟用自動平倉規則")
            if rule.has_trailing and not is_futures:
                raise PermissionError("單腳移動停損停利目前僅支援期貨商品（選擇權價差請使用 v2.0 垂直價差模組）")

            if not is_observe_trailing:
                if rt.halted:
                    raise PermissionError("系統處於停單狀態 (halted)，請先完成時段授權")
                if rt.session_auth_until_us is None or rt.session_auth_until_us <= now_us:
                    raise PermissionError("本次交易時段授權已到期或未啟用")

            # 檢查該部位是否已有開啟中授權或未結意圖
            existing_act = sess.scalars(
                select(ActivationRow).where(
                    ActivationRow.position_key == pos.position_key,
                    ActivationRow.state.in_(
                        (RuleState.ARMED.value, RuleState.OBSERVE_ARMED.value, RuleState.TRIGGERED.value)
                    ),
                )
            ).first()
            if existing_act is not None:
                raise ValueError(f"部位已有有效授權 {existing_act.rule_id} ({existing_act.state})，請先停用舊規則")

            in_flight = sess.scalars(
                select(CloseIntentRow).where(
                    CloseIntentRow.position_key == pos.position_key,
                    CloseIntentRow.state.in_(_ACTIVE_INTENT_STATES),
                )
            ).first()
            if in_flight is not None:
                raise ValueError(f"部位尚有未結意圖 {in_flight.intent_id} ({in_flight.state})，禁止切換或啟用新規則")

            # 消耗一次性 token
            tok.consumed = True

            # 授權截止取最早：使用者指定時間、時段授權截止（非 OBSERVE）、契約到期緩衝前
            cutoff_ts = ensure_utc(inst.expiry_ts) - timedelta(seconds=self.cfg.execution.expiry_cutoff_buffer_s)
            if is_observe_trailing:
                effective_exp = min(exp_u, cutoff_ts)
            else:
                assert rt.session_auth_until_us is not None
                sess_auth_dt = from_utc_us(rt.session_auth_until_us)
                effective_exp = min(exp_u, sess_auth_dt, cutoff_ts)
            if effective_exp <= now_utc:
                raise ValueError("有效授權截止時間已過（契約接近結算或時段結束）")

            target_state = RuleState.OBSERVE_ARMED.value if is_observe_trailing else RuleState.ARMED.value
            act = ActivationRow(
                activation_id=f"act-{uuid.uuid4().hex[:12]}",
                rule_id=rule_id,
                version=version,
                account_alias=self.cfg.account_alias,
                position_key=pos.position_key,
                epoch=pos.epoch,
                revision=pos.revision,
                basis_json=json.dumps(
                    {
                        "contract_key": pos.contract_key,
                        "side": pos.side.value,
                        "qty": pos.qty,
                        "avg": str(pos.avg_price),
                        "multiplier": str(inst.multiplier),
                    }
                ),
                expires_at_us=to_utc_us(effective_exp),
                state=target_state,
                actor=actor,
                created_at_us=now_us,
                updated_at_us=now_us,
                state_reason="OBSERVE_MONITOR_ARMED" if is_observe_trailing else "ARMED_BY_OPERATOR",
            )
            sess.add(act)

            if rule.has_trailing:
                sess.add(
                    RuleTrailingStateRow(
                        activation_id=act.activation_id,
                        position_key=pos.position_key,
                        hwm_profit_pts=None,
                        hwm_eval_price=None,
                        breakeven_armed=False,
                        breakeven_armed_at_us=None,
                        trailing_armed=False,
                        trailing_armed_at_us=None,
                        last_valid_eval_us=None,
                        updated_at_us=now_us,
                    )
                )

            self.repo.append_audit(
                event_id=f"ev-{uuid.uuid4().hex[:12]}",
                trace_id=f"arm-{act.activation_id}",
                event_type="RULE_OBSERVE_ARMED" if is_observe_trailing else "RULE_ARMED",
                trading_day=taipei_date(now_utc).isoformat(),
                actor=actor,
                contract_key=pos.contract_key,
                before_after={"activation_id": act.activation_id, "rule_id": rule_id, "version": version, "state": target_state},
                reason=f"啟用{'期貨模擬移動監控' if is_observe_trailing else '自動平倉'}規則至 {effective_exp.isoformat()}",
                sess=sess,
            )
            return act

    def record_observe_trigger(
        self,
        *,
        activation_id: str,
        hit_side: str,
        trigger_quote: BookQuote,
        outcome: EvaluationOutcome,
    ) -> dict[str, Any] | None:
        """
        OBSERVE 模式期貨移動停損停利模擬觸發（嚴格零實單）：
        將授權標記 CONSUMED (OBSERVE_ONLY:<hit>)、寫入稽核並推播 Telegram 告警。
        """
        now_utc = self.clock.now_utc()
        now_us = to_utc_us(now_utc)
        td = taipei_date(now_utc).isoformat()
        trace_id = f"obsfut-{uuid.uuid4().hex[:10]}"

        with self.repo.begin_immediate() as sess:
            act = sess.get(ActivationRow, activation_id)
            if act is None or act.state != RuleState.OBSERVE_ARMED.value:
                return None
            act.state = RuleState.CONSUMED.value
            act.state_reason = f"OBSERVE_ONLY:{hit_side}"
            act.updated_at_us = now_us
            basis_d = json.loads(act.basis_json)
            ck = str(basis_d.get("contract_key", ""))
            side_s = str(basis_d.get("side", ""))
            avg_s = str(basis_d.get("avg", ""))
            hwm_s = str(outcome.next_trailing.hwm_profit_pts) if outcome.next_trailing else "—"
            dyn_s = str(outcome.dynamic_trigger_price) if outcome.dynamic_trigger_price is not None else "—"
            self.repo.append_audit(
                event_id=f"ev-{uuid.uuid4().hex[:12]}",
                trace_id=trace_id,
                event_type="FUTURES_OBSERVE_TRIGGERED",
                trading_day=td,
                actor="system",
                contract_key=ck,
                before_after={
                    "activation_id": activation_id,
                    "rule_id": act.rule_id,
                    "hit_reason": hit_side,
                    "eval_price": str(outcome.eval_price),
                    "points_g": str(outcome.points_g),
                    "gross_twd": str(outcome.gross_twd),
                    "hwm_profit_pts": hwm_s,
                    "dynamic_trigger_price": dyn_s,
                    "quote_id": trigger_quote.quote_id,
                },
                reason=f"OBSERVE 期貨模擬觸發 {hit_side}（零實單）",
                sess=sess,
            )

        msg = (
            f"[OBSERVE 模擬觸發，未送實單] 期貨 {ck} ({side_s}) 命中 {hit_side}｜"
            f"成本={avg_s}、對手評估價={outcome.eval_price}、損益={outcome.points_g}點 ({outcome.gross_twd} TWD)、"
            f"HWM={hwm_s}點、動態觸發線={dyn_s}"
        )
        self.alerts.raise_alert(
            severity=AlertSeverity.HIGH,
            code=f"FUTURES_OBSERVE_{hit_side}",
            contract_key=ck,
            trace_id=trace_id,
            message=msg,
            deduplicate=False,
        )
        return {
            "activation_id": activation_id,
            "action": "OBSERVE_ONLY",
            "hit": hit_side,
            "trace_id": trace_id,
        }

    def disable_rule_activations(self, rule_id: str, actor: str, reason: str) -> int:
        now_us = to_utc_us(self.clock.now_utc())
        td = taipei_date(self.clock.now_utc()).isoformat()
        count = 0
        with self.repo.begin_immediate() as sess:
            rows = sess.scalars(
                select(ActivationRow).where(
                    ActivationRow.rule_id == rule_id,
                    ActivationRow.state.in_((RuleState.ARMED.value, RuleState.OBSERVE_ARMED.value)),
                )
            ).all()
            for r in rows:
                r.state = RuleState.DISABLED.value
                r.state_reason = reason
                r.updated_at_us = now_us
                count += 1
                self.repo.append_audit(
                    event_id=f"ev-{uuid.uuid4().hex[:12]}",
                    trace_id=f"dis-{r.activation_id}",
                    event_type="RULE_DISABLED",
                    trading_day=td,
                    actor=actor,
                    before_after={"activation_id": r.activation_id, "rule_id": rule_id},
                    reason=reason,
                    sess=sess,
                )
        return count

    def invalidate_activations_for_positions(self, position_keys: tuple[str, ...], reason: str) -> int:
        """部位異動／歸零／外部變動時立即使對應 ARMED / OBSERVE_ARMED 授權失效（T03 / T11）。"""
        if not position_keys:
            return 0
        now_us = to_utc_us(self.clock.now_utc())
        td = taipei_date(self.clock.now_utc()).isoformat()
        cnt = 0
        with self.repo.begin_immediate() as sess:
            rows = sess.scalars(
                select(ActivationRow).where(
                    ActivationRow.position_key.in_(position_keys),
                    ActivationRow.state.in_((RuleState.ARMED.value, RuleState.OBSERVE_ARMED.value)),
                )
            ).all()
            for r in rows:
                r.state = RuleState.DISABLED.value
                r.state_reason = reason
                r.updated_at_us = now_us
                cnt += 1
                self.repo.append_audit(
                    event_id=f"ev-{uuid.uuid4().hex[:12]}",
                    trace_id=f"inv-{r.activation_id}",
                    event_type="ACTIVATION_INVALIDATED",
                    trading_day=td,
                    actor="system",
                    before_after={"activation_id": r.activation_id, "position_key": r.position_key},
                    reason=reason,
                    sess=sess,
                )
        return cnt

    # ==================================================================
    # 3. 命中訊號 -> 六道送單前檢查 -> BEGIN IMMEDIATE -> 唯一送單呼叫
    # ==================================================================
    def execute_confirmed_trigger(
        self,
        *,
        activation_id: str,
        hit_side: str,               # "SL" 或 "TP"
        trigger_quote: BookQuote,
    ) -> CloseIntentRow | None:
        """
        執行 SD 4.2 節六道送單前檢核並至多呼叫 `adapter.place_close_order()` 一次（驗收 T07/T09/T11/T14/T15/T16）。
        """
        with self.repo.session() as sess:
            act = sess.get(ActivationRow, activation_id)
            if act is None or act.state != RuleState.ARMED.value:
                return None
            r_row = sess.get(RuleVersionRow, (act.rule_id, act.version))
            if r_row is None:
                return None
            pos_key = act.position_key

        rule = self.rule_spec_from_row(r_row)
        trace_id = f"tr-{uuid.uuid4().hex[:12]}"
        now_utc = self.clock.now_utc()
        td_str = taipei_date(now_utc).isoformat()

        # 依 position_key 序列化處理
        with self._pos_lock(pos_key):
            # 0. 快速檢核磁碟與停止旗標
            disk_ok, free_mib = self.repo.check_disk_space()
            if not disk_ok:
                self.halt(cancel_owned=False, reason=f"DISK_LOW:{free_mib}MiB", actor="system")
                return None

            if self.is_halted:
                self._block_activation(activation_id, "SYSTEM_HALTED", trace_id)
                return None

            # 1. 檢查授權有效期、日曆、盤別與契約到期截止緩衝 (T16)
            inst = self._instruments.get(rule.contract_key)
            if inst is None or not inst.verified_tradable:
                self._block_activation(activation_id, "UNVERIFIED_INSTRUMENT", trace_id)
                return None

            if to_utc_us(now_utc) >= act.expires_at_us:
                self._expire_activation(activation_id, "ACTIVATION_EXPIRED", trace_id)
                return None

            can_trade, cal_reason = self.calendar.can_trade_contract(
                now_utc=now_utc,
                instrument=inst,
                expected_session=rule.session,
                cutoff_buffer_s=self.cfg.execution.expiry_cutoff_buffer_s,
            )
            if not can_trade:
                self._block_activation(activation_id, cal_reason or "CALENDAR_BLOCKED", trace_id)
                return None

            # 2. 檢查群組保護 (T10) —— 群組只發告警，絕不送單
            pos_cached = self.tracker.get_position(pos_key)
            if pos_cached is None or pos_cached.classification != Classification.INDEPENDENT:
                if pos_cached and pos_cached.classification == Classification.GROUPED:
                    self.alerts.raise_alert(
                        severity=AlertSeverity.HIGH,
                        code="GROUP_RULE_ALERT_ONLY",
                        contract_key=rule.contract_key,
                        trace_id=trace_id,
                        message=f"保護群組 {pos_cached.group_id} 的 {rule.contract_key} 觸發 {hit_side}，依第一版規範僅告警不拆腿平倉",
                    )
                self._block_activation(activation_id, "NOT_INDEPENDENT_POSITION", trace_id)
                return None

            # 3. 命中後強制重新查詢完整部位與委託（SD 4.2 步驟 2，驗收 T11）
            try:
                fresh_raw = self.adapter.fetch_positions(request_id=f"pre-{trace_id}")
                fresh_diff = self.tracker.apply_snapshot(
                    batch_id=f"pre-{trace_id}",
                    raw_items=fresh_raw,
                    received_at=now_utc,
                )
                fresh_orders = self.adapter.fetch_orders()
            except Exception as exc:
                self.tracker.mark_query_failed(str(exc), now_utc)
                self._block_activation(activation_id, f"PRE_ORDER_QUERY_FAILED:{exc}", trace_id)
                return None

            fresh_pos = fresh_diff.positions.get(pos_key)
            if fresh_pos is None or fresh_pos.epoch != act.epoch or fresh_pos.revision != act.revision:
                # 訊號後發生人工減倉、換月或成本變動 -> 阻擋並使授權失效 (T11)
                self._block_activation(activation_id, "POSITION_CHANGED_BEFORE_DISPATCH", trace_id)
                self.alerts.raise_alert(
                    severity=AlertSeverity.HIGH,
                    code="POSITION_CHANGED_BLOCKED",
                    contract_key=rule.contract_key,
                    trace_id=trace_id,
                    message=f"{pos_key} 觸發後偵測到部位異動（原 rev={act.revision}），已阻擋送單並失效授權",
                )
                return None

            if self.tracker.has_opposite_side_position(fresh_pos.contract_key, fresh_pos.side):
                self._block_activation(activation_id, "OPPOSITE_SIDE_POSITION_EXISTS", trace_id)
                return None

            # 4. 計算可平量、檢查外部掛單、次數上限、TTL 與滑價限價邊界
            closeable, ext_rem, sys_res = self.compute_closeable_qty(fresh_pos, fresh_orders)
            if ext_rem > 0:
                self._block_activation(activation_id, f"EXTERNAL_OPEN_ORDER:{ext_rem}", trace_id)
                return None
            if sys_res > 0:
                self._block_activation(activation_id, f"EXISTING_RESERVED_INTENT:{sys_res}", trace_id)
                return None

            order_qty = fresh_pos.qty if rule.quantity_mode == QuantityMode.ALL else (rule.quantity or 0)
            if order_qty <= 0 or order_qty > closeable or order_qty > self.cfg.execution.max_order_qty:
                self._block_activation(
                    activation_id,
                    f"QTY_CHECK_FAILED:req={order_qty},closeable={closeable},max={self.cfg.execution.max_order_qty}",
                    trace_id,
                )
                return None

            # 檢查訊號 TTL
            sig_age_ms = (self.clock.monotonic_ms() - trigger_quote.received_mono_ms) if trigger_quote.received_mono_ms > 0 else 0.0
            if sig_age_ms > self.cfg.execution.signal_ttl_ms:
                self._block_activation(activation_id, f"SIGNAL_TTL_EXCEEDED:{sig_age_ms:.0f}ms", trace_id)
                return None

            # 計算保護限價邊界（以觸發對手價為基準，絕不追價重算上限）
            trigger_eval = trigger_quote.bid if fresh_pos.side == Side.LONG else trigger_quote.ask
            if trigger_eval is None:
                self._block_activation(activation_id, "TRIGGER_PRICE_MISSING", trace_id)
                return None
            limit_price, lim_err = compute_limit_price(
                trigger_eval,
                fresh_pos.side,
                self.cfg.execution.max_slippage_ticks,
                inst,
            )
            if limit_price is None:
                self._block_activation(activation_id, lim_err or "ILLEGAL_LIMIT_PRICE", trace_id)
                return None

            # 確認最新行情仍達原條件且未越過保護限價
            latest_q = self._latest_quotes.get(rule.contract_key, trigger_quote)
            basis = EvaluationBasis(
                position_key=fresh_pos.position_key,
                contract_key=fresh_pos.contract_key,
                side=fresh_pos.side,
                qty=fresh_pos.qty,
                avg=fresh_pos.avg_price,
                multiplier=inst.multiplier,
                epoch=fresh_pos.epoch,
                revision=fresh_pos.revision,
            )
            tr_snap: RuleTrailingSnapshot | None = None
            if rule.has_trailing:
                with self.repo.session() as sess:
                    tr_db = sess.get(RuleTrailingStateRow, activation_id)
                    if tr_db is not None:
                        tr_snap = RuleTrailingSnapshot(
                            hwm_profit_pts=Decimal(tr_db.hwm_profit_pts) if tr_db.hwm_profit_pts is not None else None,
                            hwm_eval_price=Decimal(tr_db.hwm_eval_price) if tr_db.hwm_eval_price is not None else None,
                            breakeven_armed=bool(tr_db.breakeven_armed),
                            trailing_armed=bool(tr_db.trailing_armed),
                        )

            re_eval = evaluate_rule(
                rule,
                basis,
                latest_q,
                now_utc=now_utc,
                instrument=inst,
                now_mono_ms=self.clock.monotonic_ms(),
                trailing=tr_snap,
            )
            if not re_eval.valid_quote or re_eval.hit != hit_side or re_eval.eval_price is None:
                self._block_activation(activation_id, "PRICE_LEFT_TRIGGER_CONDITION", trace_id)
                return None

            # 檢查最新對手價是否已超過滑價保護界限
            if fresh_pos.side == Side.LONG and re_eval.eval_price < limit_price:
                self._block_activation(activation_id, "SLIPPAGE_LIMIT_EXCEEDED", trace_id)
                return None
            if fresh_pos.side == Side.SHORT and re_eval.eval_price > limit_price:
                self._block_activation(activation_id, "SLIPPAGE_LIMIT_EXCEEDED", trace_id)
                return None

            # 5. BEGIN IMMEDIATE 原子寫入意圖 (RESERVED) + 消耗授權 (CONSUMED) + 稽核 (SD 4.2 步驟 5)
            intent_id = f"int-{uuid.uuid4().hex[:12]}"
            now_us = to_utc_us(now_utc)
            try:
                with self.repo.begin_immediate() as sess:
                    rt = sess.get(RuntimeStateRow, 1)
                    assert rt is not None
                    if rt.halted:
                        return None
                    if rt.session_orders_used >= self.cfg.execution.max_session_orders:
                        raise RuntimeError("MAX_SESSION_ORDERS_EXCEEDED")

                    act_row = sess.get(ActivationRow, activation_id)
                    if act_row is None or act_row.state != RuleState.ARMED.value:
                        # 已被併發觸發或停用 -> 零重複送單 (T09)
                        return None

                    act_row.state = RuleState.CONSUMED.value
                    act_row.state_reason = f"TRIGGERED_{hit_side}"
                    act_row.updated_at_us = now_us

                    intent = CloseIntentRow(
                        intent_id=intent_id,
                        activation_id=activation_id,
                        account_alias=self.cfg.account_alias,
                        position_key=pos_key,
                        contract_key=rule.contract_key,
                        side=fresh_pos.side.value,
                        reason=hit_side,
                        quote_id=trigger_quote.quote_id,
                        snapshot_id=fresh_diff.batch_id,
                        pre_order_qty=fresh_pos.qty,
                        requested_qty=order_qty,
                        reserved_qty=order_qty,
                        limit_price=str(limit_price),
                        state=IntentState.RESERVED.value,
                        trace_id=trace_id,
                        rule_snapshot_json=r_row.rule_json,
                        detail_message=f"已鎖定可平量 {order_qty} 口，限價 {limit_price}",
                        created_at_us=now_us,
                        updated_at_us=now_us,
                    )
                    sess.add(intent)
                    rt.session_orders_used += 1
                    self.repo.append_audit(
                        event_id=f"ev-{uuid.uuid4().hex[:12]}",
                        trace_id=trace_id,
                        event_type="INTENT_RESERVED",
                        trading_day=td_str,
                        actor="system",
                        contract_key=rule.contract_key,
                        before_after={
                            "intent_id": intent_id,
                            "activation_id": activation_id,
                            "hit": hit_side,
                            "pre_order_qty": fresh_pos.qty,
                            "requested_qty": order_qty,
                            "limit_price": str(limit_price),
                            "eval_price": str(re_eval.eval_price),
                        },
                        reason=f"命中 {hit_side}，保留 {order_qty} 口準備送單",
                        sess=sess,
                    )
            except Exception as exc:
                self._block_activation(activation_id, f"RESERVE_FAILED:{exc}", trace_id)
                return None

            # 測試斷電點 1：RESERVED 後未送單即斷電 (T14)
            if self.crash_before_commit_stage == "AFTER_RESERVED":
                raise RuntimeError("SIMULATED_CRASH_AFTER_RESERVED")

            # OBSERVE 唯讀模式只記預計平倉，絕不呼叫券商
            if self.cfg.environment == EnvironmentMode.OBSERVE:
                with self.repo.begin_immediate() as sess:
                    it_row = sess.get(CloseIntentRow, intent_id)
                    assert it_row is not None
                    it_row.state = IntentState.DONE.value
                    it_row.outcome = ExecutionOutcome.OBSERVE_ONLY.value
                    it_row.reserved_qty = 0
                    it_row.detail_message = f"[OBSERVE 唯讀] 預計平倉 {order_qty} 口 @ {limit_price}"
                    it_row.updated_at_us = to_utc_us(self.clock.now_utc())
                    return it_row

            # 6. 停止與送單交界短鎖：通過即持久化 DISPATCHING，再呼叫 SDK 唯一一次（驗收 T15）
            with self._halt_dispatch_lock:
                if self._halted_flag:
                    with self.repo.begin_immediate() as sess:
                        it_row = sess.get(CloseIntentRow, intent_id)
                        assert it_row is not None
                        it_row.state = IntentState.VOID.value
                        it_row.reserved_qty = 0
                        it_row.detail_message = "送單前短鎖攔截：系統已緊急停止，零送出"
                        it_row.updated_at_us = to_utc_us(self.clock.now_utc())
                        return it_row

                # 先持久化 DISPATCHING，確保若隨後崩潰重啟必視為可能已送、絕不重送 (T14)
                with self.repo.begin_immediate() as sess:
                    it_row = sess.get(CloseIntentRow, intent_id)
                    assert it_row is not None
                    it_row.state = IntentState.DISPATCHING.value
                    it_row.updated_at_us = to_utc_us(self.clock.now_utc())

                if self.crash_before_commit_stage == "AFTER_DISPATCHING":
                    raise RuntimeError("SIMULATED_CRASH_AFTER_DISPATCHING")

                action = "Sell" if fresh_pos.side == Side.LONG else "Buy"
                req = OrderDispatchRequest(
                    intent_id=intent_id,
                    trace_id=trace_id,
                    account_alias=self.cfg.account_alias,
                    contract_key=rule.contract_key,
                    broker_code=fresh_pos.broker_code,
                    action=action,
                    price=limit_price,
                    qty=order_qty,
                )
                dispatch_res = self.adapter.place_close_order(req)

            # 7. 記錄券商送單回覆（不可靠／逾時一律進 UNKNOWN 鎖定待查）
            sent_us = to_utc_us(self.clock.now_utc())
            with self.repo.begin_immediate() as sess:
                it_row = sess.get(CloseIntentRow, intent_id)
                assert it_row is not None
                existing_ord = sess.scalars(
                    select(BrokerOrderRow).where(BrokerOrderRow.intent_id == intent_id)
                ).first()
                if existing_ord is None:
                    sess.add(
                        BrokerOrderRow(
                            intent_id=intent_id,
                            account_alias=self.cfg.account_alias,
                            trading_day=td_str,
                            broker_key=dispatch_res.broker_key,
                            sent_at_us=sent_us,
                            ack_at_us=sent_us if dispatch_res.accepted else None,
                            status=dispatch_res.status,
                            reject_reason=dispatch_res.error_message,
                        )
                    )
                if dispatch_res.uncertain or (dispatch_res.accepted and not dispatch_res.broker_key):
                    it_row.state = IntentState.UNKNOWN.value
                    it_row.detail_message = f"送單結果不確定 ({dispatch_res.error_message or 'NO_BROKER_KEY'})，已鎖定待對帳"
                elif not dispatch_res.accepted:
                    it_row.state = IntentState.RECONCILING.value
                    it_row.outcome = ExecutionOutcome.REJECTED.value
                    it_row.detail_message = f"券商拒單：{dispatch_res.error_message}"
                elif it_row.state == IntentState.DISPATCHING.value:
                    # 僅在尚未被同步回呼推進至 PARTIAL / RECONCILING / DONE 時才標 ACK（防狀態倒退 T13）
                    it_row.state = IntentState.ACK.value
                it_row.updated_at_us = sent_us

                self.repo.append_audit(
                    event_id=f"ev-{uuid.uuid4().hex[:12]}",
                    trace_id=trace_id,
                    event_type="ORDER_DISPATCHED",
                    trading_day=td_str,
                    actor="system",
                    contract_key=rule.contract_key,
                    before_after={
                        "intent_id": intent_id,
                        "broker_key": dispatch_res.broker_key,
                        "accepted": dispatch_res.accepted,
                        "uncertain": dispatch_res.uncertain,
                        "state": it_row.state,
                    },
                    reason=it_row.detail_message or dispatch_res.status,
                    sess=sess,
                )

            if dispatch_res.uncertain:
                self.alerts.raise_alert(
                    severity=AlertSeverity.CRITICAL,
                    code="ORDER_DISPATCH_UNKNOWN",
                    contract_key=rule.contract_key,
                    trace_id=trace_id,
                    message=f"意圖 {intent_id} 送單結果未知，已鎖定部位禁止重送",
                )
            elif not dispatch_res.accepted or self._is_intent_reconciling(intent_id):
                self.reconcile_intent(intent_id)

            with self.repo.session() as sess:
                return sess.get(CloseIntentRow, intent_id)

    def _is_intent_reconciling(self, intent_id: str) -> bool:
        with self.repo.session() as sess:
            it = sess.get(CloseIntentRow, intent_id)
            return it is not None and it.state == IntentState.RECONCILING.value

    # ==================================================================
    # 4. 成交與委託回報處理（去重、防倒退、完整三方對帳）
    # ==================================================================
    def on_fill_event(self, fill: FillEvent) -> None:
        """
        處理單筆成交回報（驗收 T12 / T13）：
        - 依 `(account, trading_day, broker_key, deal_id)` 唯一去重，絕不重複累加。
        - 缺可靠 `deal_id` 直接標為 `MANUAL` 人工核對。
        - 即使先收到成交再收到 ACK，亦不會被後續晚到 ACK 降級。
        """
        if self.crash_before_commit_stage == "BEFORE_FILL_WRITE":
            raise RuntimeError("SIMULATED_CRASH_BEFORE_FILL_WRITE")

        now_us = to_utc_us(self.clock.now_utc())
        td_str = fill.trading_day.isoformat()

        with self.repo.begin_immediate() as sess:
            ord_row = sess.scalars(
                select(BrokerOrderRow).where(
                    BrokerOrderRow.account_alias == fill.account_alias,
                    BrokerOrderRow.trading_day == td_str,
                    BrokerOrderRow.broker_key == fill.broker_key,
                )
            ).first()
            intent = sess.get(CloseIntentRow, ord_row.intent_id) if ord_row else None

            if not fill.deal_id:
                if intent is not None:
                    intent.state = IntentState.MANUAL.value
                    intent.detail_message = "成交回報缺少可靠 deal_id，進入 MANUAL 人工核對"
                    intent.updated_at_us = now_us
                return

            dup = sess.scalars(
                select(FillRow).where(
                    FillRow.account_alias == fill.account_alias,
                    FillRow.trading_day == td_str,
                    FillRow.broker_key == fill.broker_key,
                    FillRow.deal_id == fill.deal_id,
                )
            ).first()
            if dup is not None:
                # 重複成交回報直接忽略（驗收 T12）
                return

            sess.add(
                FillRow(
                    fill_id=f"fl-{uuid.uuid4().hex[:12]}",
                    intent_id=intent.intent_id if intent else None,
                    account_alias=fill.account_alias,
                    trading_day=td_str,
                    broker_key=fill.broker_key,
                    deal_id=fill.deal_id,
                    contract_key=fill.contract_key,
                    qty=fill.qty,
                    price=str(fill.price),
                    exchange_ts_us=to_utc_us(fill.exchange_ts),
                    received_at_us=now_us,
                )
            )

            # 依唯一成交重算累計成交口數與加權均價 (SD 第 5 節對帳不變式)
            all_fills = sess.scalars(
                select(FillRow).where(
                    FillRow.account_alias == fill.account_alias,
                    FillRow.trading_day == td_str,
                    FillRow.broker_key == fill.broker_key,
                )
            ).all()
            total_qty = sum(f.qty for f in all_fills)
            weighted_sum = sum(Decimal(f.price) * Decimal(f.qty) for f in all_fills)
            avg_px = (weighted_sum / Decimal(total_qty)) if total_qty > 0 else None

            if ord_row is not None:
                ord_row.cum_filled = total_qty
                ord_row.avg_fill_price = str(avg_px) if avg_px is not None else None

            if intent is not None:
                if total_qty > intent.requested_qty:
                    intent.state = IntentState.MANUAL.value
                    intent.detail_message = f"成交彙總 {total_qty} 超過委託量 {intent.requested_qty}"
                elif intent.state in (IntentState.DONE.value,):
                    # 晚到的新成交要重開對帳 (SD 第 5 節)
                    intent.state = IntentState.RECONCILING.value
                elif intent.state in (IntentState.DISPATCHING.value, IntentState.ACK.value, IntentState.UNKNOWN.value):
                    intent.state = IntentState.PARTIAL.value
                intent.updated_at_us = now_us

    def on_order_update(self, order: BrokerOrderInfo) -> None:
        """處理券商委託狀態回報；終態不可被晚到 ACK 降級（驗收 T13）。"""
        now_us = to_utc_us(self.clock.now_utc())
        td_str = taipei_date(self.clock.now_utc()).isoformat()
        intent_to_reconcile: str | None = None

        with self.repo.begin_immediate() as sess:
            ord_row = sess.scalars(
                select(BrokerOrderRow).where(
                    BrokerOrderRow.account_alias == order.account_alias,
                    BrokerOrderRow.trading_day == td_str,
                    BrokerOrderRow.broker_key == order.broker_key,
                )
            ).first()
            if ord_row is None and order.intent_id:
                ord_row = sess.scalars(
                    select(BrokerOrderRow).where(BrokerOrderRow.intent_id == order.intent_id)
                ).first()
                if ord_row is not None and ord_row.broker_key is None:
                    ord_row.broker_key = order.broker_key
            if ord_row is None:
                return

            intent = sess.get(CloseIntentRow, ord_row.intent_id)
            is_terminal_incoming = order.status in ("Filled", "Cancelled", "Failed")
            is_terminal_stored = ord_row.status in ("Filled", "Cancelled", "Failed")

            # 終態不得被晚到 Submitted/ACK 降級 (T13)
            if is_terminal_stored and not is_terminal_incoming:
                return

            ord_row.status = order.status
            ord_row.cancelled_qty = max(ord_row.cancelled_qty, order.cancelled_qty)
            if ord_row.ack_at_us is None:
                ord_row.ack_at_us = now_us

            if intent is not None:
                if is_terminal_incoming and intent.state not in (IntentState.DONE.value, IntentState.MANUAL.value):
                    intent.state = IntentState.RECONCILING.value
                    intent.updated_at_us = now_us
                    intent_to_reconcile = intent.intent_id
                elif not is_terminal_incoming and intent.state == IntentState.DISPATCHING.value:
                    intent.state = IntentState.ACK.value
                    intent.updated_at_us = now_us

        if intent_to_reconcile is not None:
            self.reconcile_intent(intent_to_reconcile)

    def reconcile_intent(self, intent_id: str) -> CloseIntentRow | None:
        """
        三方對帳（SD 第 5 節對帳不變式）：
        1. 委託達終態 (`Filled` / `Cancelled` / `Failed`)
        2. 唯一成交彙總與委託相符
        3. 重查券商最新部位確認 `actual_qty == pre_order_qty - filled_qty`
        全部一致進 `DONE` 並釋放保留；若有差異或未完全成交則發出高優先告警／進 `MANUAL`。
        """
        now_utc = self.clock.now_utc()
        now_us = to_utc_us(now_utc)
        td_str = taipei_date(now_utc).isoformat()

        try:
            fresh_raw = self.adapter.fetch_positions(request_id=f"rec-{intent_id}")
            diff = self.tracker.apply_snapshot(
                batch_id=f"rec-{intent_id}",
                raw_items=fresh_raw,
                received_at=now_utc,
            )
        except Exception as exc:
            with self.repo.begin_immediate() as sess:
                it = sess.get(CloseIntentRow, intent_id)
                if it is not None:
                    it.state = IntentState.MANUAL.value
                    it.detail_message = f"對帳重查部位失敗：{exc}"
                    it.updated_at_us = now_us
                return it

        alert_payload: tuple[AlertSeverity, str, str, str] | None = None
        with self.repo.begin_immediate() as sess:
            it = sess.get(CloseIntentRow, intent_id)
            if it is None:
                return None
            ord_row = sess.scalars(
                select(BrokerOrderRow).where(BrokerOrderRow.intent_id == intent_id)
            ).first()
            fills = sess.scalars(select(FillRow).where(FillRow.intent_id == intent_id)).all()
            filled_qty = sum(f.qty for f in fills)
            if ord_row is not None and ord_row.broker_key:
                # 也包含以 broker_key 關聯的成交
                fills_bk = sess.scalars(
                    select(FillRow).where(
                        FillRow.account_alias == it.account_alias,
                        FillRow.broker_key == ord_row.broker_key,
                    )
                ).all()
                filled_qty = max(filled_qty, sum(f.qty for f in fills_bk))
                ord_row.cum_filled = filled_qty

            actual_pos = diff.positions.get(it.position_key)
            actual_qty = actual_pos.qty if actual_pos is not None else 0
            expected_remaining = max(0, it.pre_order_qty - filled_qty)

            if actual_qty != expected_remaining:
                it.state = IntentState.MANUAL.value
                it.detail_message = (
                    f"庫存對帳不符：預期剩餘 {expected_remaining} 口（原 {it.pre_order_qty} - 成交 {filled_qty}），"
                    f"券商實得 {actual_qty} 口，請人工確認"
                )
                it.updated_at_us = now_us
                alert_payload = (AlertSeverity.CRITICAL, "RECONCILE_MISMATCH", it.contract_key, it.detail_message)
            else:
                # 判定終態分類
                ord_st = ord_row.status if ord_row else "Failed"
                if filled_qty == it.requested_qty and filled_qty > 0:
                    outcome = ExecutionOutcome.FILLED
                    msg = f"委託全成 {filled_qty} 口，仍持有 {actual_qty} 口"
                elif 0 < filled_qty < it.requested_qty:
                    outcome = ExecutionOutcome.PARTIAL_CANCELLED
                    msg = f"部分成交 {filled_qty}/{it.requested_qty} 口（IOC 取消 {it.requested_qty - filled_qty} 口），仍持有 {actual_qty} 口，不補送"
                    alert_payload = (AlertSeverity.HIGH, "PARTIAL_FILL_REMAINDER", it.contract_key, msg)
                elif ord_st == "Failed":
                    outcome = ExecutionOutcome.REJECTED
                    msg = f"券商拒單，仍持有 {actual_qty} 口"
                    alert_payload = (AlertSeverity.HIGH, "ORDER_REJECTED", it.contract_key, msg)
                else:
                    outcome = ExecutionOutcome.NO_FILL if filled_qty == 0 else ExecutionOutcome.CANCELLED
                    msg = f"未成交已取消，仍持有 {actual_qty} 口"
                    alert_payload = (AlertSeverity.HIGH, "ORDER_NO_FILL", it.contract_key, msg)

                it.state = IntentState.DONE.value
                it.outcome = outcome.value
                it.reserved_qty = 0
                it.detail_message = msg
                it.updated_at_us = now_us

            self.repo.append_audit(
                event_id=f"ev-{uuid.uuid4().hex[:12]}",
                trace_id=it.trace_id,
                event_type="INTENT_RECONCILED",
                trading_day=td_str,
                actor="system",
                contract_key=it.contract_key,
                before_after={
                    "intent_id": intent_id,
                    "state": it.state,
                    "outcome": it.outcome,
                    "filled_qty": filled_qty,
                    "actual_qty": actual_qty,
                },
                reason=it.detail_message or "",
                sess=sess,
            )
            result_row = it

        if alert_payload is not None:
            sev, code, ck, msg = alert_payload
            self.alerts.raise_alert(severity=sev, code=code, contract_key=ck, trace_id=result_row.trace_id, message=msg, deduplicate=False)
        return result_row

    # ==================================================================
    # 5. 緊急停止與僅撤銷本系統自有掛單 (T15)
    # ==================================================================
    def halt(self, *, cancel_owned: bool, reason: str, actor: str) -> dict[str, Any]:
        """
        緊急停止（SD 第 1、5、6 節、驗收 T15）：
        1. 先於短鎖內立設停止旗標並持久化 `halted=True`，確保之後零新單越界。
        2. 停用所有 `ARMED` 規則。
        3. 若 `cancel_owned=True`，僅針對本系統已知未成交自有委託呼叫 `cancel_order()`，
           **絕不撤銷外部掛單**，並如實回報每張單撤銷狀態（撤單成功／無可撤單／撤單途中成交／待確認）。
        """
        with self._halt_dispatch_lock:
            self._halted_flag = True

        self.repo.set_halted(True, reason)
        now_us = to_utc_us(self.clock.now_utc())
        td = taipei_date(self.clock.now_utc()).isoformat()
        trace_id = f"halt-{uuid.uuid4().hex[:10]}"

        in_flight: list[dict[str, Any]] = []
        cancel_results: list[dict[str, Any]] = []

        with self.repo.begin_immediate() as sess:
            # 停用所有 ARMED 規則
            armed_rows = sess.scalars(
                select(ActivationRow).where(ActivationRow.state == RuleState.ARMED.value)
            ).all()
            for r in armed_rows:
                r.state = RuleState.DISABLED.value
                r.state_reason = f"HALTED:{reason}"
                r.updated_at_us = now_us

            # 找出所有在途自有委託
            active_intents = sess.scalars(
                select(CloseIntentRow).where(
                    CloseIntentRow.state.in_(
                        (
                            IntentState.DISPATCHING.value,
                            IntentState.ACK.value,
                            IntentState.PARTIAL.value,
                            IntentState.CANCEL_PENDING.value,
                            IntentState.UNKNOWN.value,
                        )
                    )
                )
            ).all()
            for it in active_intents:
                ord_row = sess.scalars(
                    select(BrokerOrderRow).where(BrokerOrderRow.intent_id == it.intent_id)
                ).first()
                bkey = ord_row.broker_key if ord_row else None
                in_flight.append({"intent_id": it.intent_id, "broker_key": bkey, "state": it.state})

            self.repo.append_audit(
                event_id=f"ev-{uuid.uuid4().hex[:12]}",
                trace_id=trace_id,
                event_type="EMERGENCY_HALT",
                trading_day=td,
                actor=actor,
                before_after={"cancel_owned": cancel_owned, "in_flight_count": len(in_flight)},
                reason=reason,
                sess=sess,
            )

        if cancel_owned:
            for item in in_flight:
                bkey = item.get("broker_key")
                if not bkey:
                    cancel_results.append({"intent_id": item["intent_id"], "status": "PENDING_CONFIRM_NO_BROKER_KEY"})
                    continue
                ok, detail = self.adapter.cancel_order(bkey)
                cancel_results.append({"intent_id": item["intent_id"], "broker_key": bkey, "ok": ok, "detail": detail})
                if ok and detail == "CANCELLED":
                    self.reconcile_intent(item["intent_id"])

        return {
            "halted": True,
            "reason": reason,
            "trace_id": trace_id,
            "in_flight": in_flight,
            "cancel_results": cancel_results,
            "summary": "無可撤單" if not in_flight else f"處理 {len(in_flight)} 筆在途自有委託",
        }

    def _block_activation(self, activation_id: str, reason: str, trace_id: str) -> None:
        now_us = to_utc_us(self.clock.now_utc())
        td = taipei_date(self.clock.now_utc()).isoformat()
        with self.repo.begin_immediate() as sess:
            act = sess.get(ActivationRow, activation_id)
            if act is not None and act.state == RuleState.ARMED.value:
                act.state = RuleState.BLOCKED.value
                act.state_reason = reason
                act.updated_at_us = now_us
                self.repo.append_audit(
                    event_id=f"ev-{uuid.uuid4().hex[:12]}",
                    trace_id=trace_id,
                    event_type="TRIGGER_BLOCKED",
                    trading_day=td,
                    actor="system",
                    before_after={"activation_id": activation_id, "state": "BLOCKED"},
                    reason=reason,
                    sess=sess,
                )

    def _expire_activation(self, activation_id: str, reason: str, trace_id: str) -> None:
        now_us = to_utc_us(self.clock.now_utc())
        with self.repo.begin_immediate() as sess:
            act = sess.get(ActivationRow, activation_id)
            if act is not None and act.state == RuleState.ARMED.value:
                act.state = RuleState.EXPIRED.value
                act.state_reason = reason
                act.updated_at_us = now_us
