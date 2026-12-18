r"""
多組垂直價差硬持久化、斷線重啟自動重綁與 HWM 移動停利／停損協調器 (SpreadManager)。

完全落實 Shioaji_SA_v2.0.md (FR11–FR15) 與 Shioaji_SD_v2.0.md 第 3、3.1、7、8 節（驗收 T21–T25、T33）：
1. **多組垂直價差硬持久化與共用腳位分配 (`bind_spread` / `unbind_spread`)**：
   - 支援帳戶同時持有多組賣近買遠垂直價差（包含多組共用同一履約價多口拆分配對）。
   - 於 `BEGIN IMMEDIATE` 獨占交易內強制檢核總分配口數不變量：
     `sum(active allocated_qty for position_key) <= broker_confirmed_qty(position_key)`。
   - 立即寫入 SQLite WAL (`spread_group` + `spread_leg_allocation`)，斷線、重連或程序重啟絕不遺失配對。
2. **歧義拒猜候選偵測 (`detect_candidates`)**：
   - 同到期日、同 Call/Put 若恰為 1 賣 1 買（1-to-1 無歧義）→ 回傳建議配對 (`unambiguous=True`)，仍須人工確認才生效。
   - 若存在 $\ge 2$ 組未配對同到期同權別部位 → 標記 `ambiguous=True`，絕不自動猜配，列出所有未分配腳位與 `list_position_detail` 開倉資訊供手動配對。
3. **斷線重連與重啟配對還原 (`reconcile_spread_bindings`)**：
   - 查詢失敗 (`DataStatus.ERROR`) 絕不修改或清除既有硬持久化配對。
   - 雙腳皆歸零 → 自動歸檔 `CLOSED`。
   - 單腳消失或共用腳實際口數 `< 總分配口數` → 將所有相關組合標記 `BROKEN_PAIR`、失效授權並發出 `CRITICAL` 告警（含 Telegram 推播）。
   - 雙腳皆健在且口數充足 → 自動復原配對、開倉成本基準與歷史 HWM（重啟維持 `halted=True`）。
4. **規則版本、30 秒預覽試算、Phase 1 `OBSERVE_ARMED` 模擬監控與 HWM 持久化**：
   - Phase 1 在 `OBSERVE` / `REPLAY` 模式下可啟用 `OBSERVE_ARMED` 模擬監控，即時推進並持久化 `SpreadTrailingStateRow` (HWM / 保本 / 移動停利啟動狀態)；命中後記錄 `OBSERVE_ONLY` 稽核並推播 Telegram，保證 **零實單呼叫**！
"""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from shioaji_guard.audit.notifier import AlertService
from shioaji_guard.bootstrap.config import GuardConfig, SpreadRuleConfigItem
from shioaji_guard.bootstrap.logging_setup import GuardLogger
from shioaji_guard.db.models import (
    PreviewTokenRow,
    SpreadActivationRow,
    SpreadGroupRow,
    SpreadLegAllocationRow,
    SpreadRuleVersionRow,
    SpreadTrailingStateRow,
)
from shioaji_guard.db.repository import GuardRepository
from shioaji_guard.domain.clock import Clock, SystemClock, ensure_utc, from_utc_us, taipei_date, to_utc_us
from shioaji_guard.domain.enums import (
    AlertSeverity,
    Classification,
    DataStatus,
    EnvironmentMode,
    OptionRight,
    QuantityMode,
    RuleState,
    SessionKind,
    Side,
    SpreadCostSource,
    SpreadStatus,
    SpreadStrategyType,
)
from shioaji_guard.domain.models import BookQuote, InstrumentSpec, PositionItem, make_position_key
from shioaji_guard.portfolio.calendar import ExchangeCalendar
from shioaji_guard.portfolio.tracker import PortfolioTracker
from shioaji_guard.valuation.spreads import (
    SpreadBasis,
    SpreadConfirmationTracker,
    SpreadEvaluationOutcome,
    SpreadRuleSpec,
    SpreadTrailingSnapshot,
    evaluate_spread_rule,
    step_net_price_ticks,
    validate_credit_spread_pair,
)

_ACTIVE_SPREAD_ACT_STATES = (
    RuleState.ARMED.value,
    RuleState.OBSERVE_ARMED.value,
    RuleState.TRIGGERED.value,
)


class SpreadManager:
    """多組賣近買遠垂直價差硬持久化與 Phase 1 HWM 移動停利／停損協調器。"""

    def __init__(
        self,
        *,
        cfg: GuardConfig,
        repo: GuardRepository,
        tracker: PortfolioTracker,
        calendar: ExchangeCalendar,
        alerts: AlertService,
        clock: Clock | None = None,
        logger: GuardLogger | None = None,
    ) -> None:
        self.cfg = cfg
        self.repo = repo
        self.tracker = tracker
        self.calendar = calendar
        self.alerts = alerts
        self.clock = clock or SystemClock()
        self.logger = logger
        self.confirmer = SpreadConfirmationTracker()
        # 快取每組最新盤中估值（供前端 P02 即時顯示）
        self._latest_eval: dict[str, SpreadEvaluationOutcome] = {}

    # ==================================================================
    # 1. 硬持久化綁定與解綁（強制總分配口數 <= 券商確認口數）
    # ==================================================================
    def bind_spread(
        self,
        *,
        spread_id: str | None,
        label: str,
        short_contract_key: str,
        long_contract_key: str,
        allocated_qty: int,
        entry_short_price: Decimal | None,
        entry_long_price: Decimal | None,
        instruments: dict[str, InstrumentSpec],
        actor: str,
        cost_source: SpreadCostSource = SpreadCostSource.OPERATOR_CONFIRMED,
        binding_source: str = "OPERATOR_MANUAL",
        short_dseqs: list[str] | None = None,
        long_dseqs: list[str] | None = None,
    ) -> SpreadGroupRow:
        """
        綁定並硬持久化一組賣近買遠垂直價差（驗收 T21、T33）。
        於 BEGIN IMMEDIATE 交易內嚴格檢查配對合法性與總分配口數不變量。
        """
        if allocated_qty <= 0:
            raise ValueError("配對口數 allocated_qty 必須為正整數")

        s_inst = instruments.get(short_contract_key)
        l_inst = instruments.get(long_contract_key)
        if s_inst is None or l_inst is None:
            raise ValueError(f"找不到契約規格：{short_contract_key} 或 {long_contract_key}")

        short_pk = make_position_key(self.cfg.account_alias, short_contract_key, Side.SHORT)
        long_pk = make_position_key(self.cfg.account_alias, long_contract_key, Side.LONG)
        s_pos = self.tracker.get_position(short_pk)
        l_pos = self.tracker.get_position(long_pk)
        if s_pos is None or s_pos.qty <= 0:
            raise ValueError(f"目前持倉找不到賣方腳：{short_pk}")
        if l_pos is None or l_pos.qty <= 0:
            raise ValueError(f"目前持倉找不到買方腳：{long_pk}")

        cs = entry_short_price if entry_short_price is not None else s_pos.avg_price
        cl = entry_long_price if entry_long_price is not None else l_pos.avg_price
        strategy, width = validate_credit_spread_pair(s_inst, l_inst, cs, cl)

        sid = spread_id or f"sp-{uuid.uuid4().hex[:10]}"
        now_us = to_utc_us(self.clock.now_utc())
        td = taipei_date(self.clock.now_utc()).isoformat()

        with self.repo.begin_immediate() as sess:
            if sess.get(SpreadGroupRow, sid) is not None:
                raise ValueError(f"價差群組 spread_id={sid} 已存在")

            # 嚴格檢核不變量：sum(allocated_qty) + new_qty <= broker_qty
            for pk, pos_qty, role_label in ((short_pk, s_pos.qty, "賣腳"), (long_pk, l_pos.qty, "買腳")):
                used_rows = sess.scalars(
                    select(SpreadLegAllocationRow).where(
                        SpreadLegAllocationRow.account_alias == self.cfg.account_alias,
                        SpreadLegAllocationRow.position_key == pk,
                        SpreadLegAllocationRow.active == True,  # noqa: E712
                    )
                ).all()
                used_qty = sum(r.allocated_qty for r in used_rows)
                if used_qty + allocated_qty > pos_qty:
                    raise ValueError(
                        f"{role_label} {pk} 剩餘未分配口數不足（持倉={pos_qty}，已分配={used_qty}，本次申請={allocated_qty}）"
                    )

            row = SpreadGroupRow(
                spread_id=sid,
                account_alias=self.cfg.account_alias,
                label=label,
                strategy_type=strategy.value,
                short_position_key=short_pk,
                long_position_key=long_pk,
                short_contract_key=short_contract_key,
                long_contract_key=long_contract_key,
                expiry_date=s_inst.expiry_date.isoformat(),
                strike_width=str(width),
                allocated_qty=allocated_qty,
                entry_short_price=str(cs),
                entry_long_price=str(cl),
                entry_net_credit=str(cs - cl),
                cost_source=cost_source.value,
                short_dseq_json=json.dumps(short_dseqs or [], ensure_ascii=False),
                long_dseq_json=json.dumps(long_dseqs or [], ensure_ascii=False),
                binding_source=binding_source,
                status=SpreadStatus.ACTIVE.value,
                status_reason="BOUND_BY_OPERATOR",
                short_epoch=s_pos.epoch,
                short_revision=s_pos.revision,
                long_epoch=l_pos.epoch,
                long_revision=l_pos.revision,
                created_at_us=now_us,
                updated_at_us=now_us,
            )
            sess.add(row)
            sess.add(
                SpreadLegAllocationRow(
                    alloc_id=f"al-{uuid.uuid4().hex[:12]}",
                    spread_id=sid,
                    account_alias=self.cfg.account_alias,
                    position_key=short_pk,
                    leg_role="SHORT_LEG",
                    allocated_qty=allocated_qty,
                    active=True,
                )
            )
            sess.add(
                SpreadLegAllocationRow(
                    alloc_id=f"al-{uuid.uuid4().hex[:12]}",
                    spread_id=sid,
                    account_alias=self.cfg.account_alias,
                    position_key=long_pk,
                    leg_role="LONG_LEG",
                    allocated_qty=allocated_qty,
                    active=True,
                )
            )
            self.repo.append_audit(
                event_id=f"ev-{uuid.uuid4().hex[:12]}",
                trace_id=f"spbind-{sid}",
                event_type="SPREAD_GROUP_BOUND",
                trading_day=td,
                actor=actor,
                contract_key=f"{short_contract_key}/{long_contract_key}",
                before_after={
                    "spread_id": sid,
                    "strategy": strategy.value,
                    "allocated_qty": allocated_qty,
                    "entry_net_credit": str(cs - cl),
                },
                reason=f"建立垂直價差硬持久化配對：{label}",
                sess=sess,
            )

        # 將雙腳在單腳 tracker 中同步標記為 GROUPED，防止單腳自動平倉誤拆腿
        self.tracker.set_classification(short_pk, Classification.GROUPED)
        self.tracker.set_classification(long_pk, Classification.GROUPED)

        if self.logger:
            self.logger.info(
                "spread",
                "SPREAD_BOUND",
                f"已硬持久化垂直價差 {sid} ({strategy.value}): {short_contract_key}(S)/{long_contract_key}(L) x{allocated_qty}, 淨收={cs - cl}",
            )
        return row

    def unbind_spread(self, spread_id: str, actor: str, reason: str = "OPERATOR_UNBIND") -> bool:
        """解除垂直價差配對（僅於無有效授權時允許）。"""
        now_us = to_utc_us(self.clock.now_utc())
        td = taipei_date(self.clock.now_utc()).isoformat()
        with self.repo.begin_immediate() as sess:
            grp = sess.get(SpreadGroupRow, spread_id)
            if grp is None:
                return False
            active_act = sess.scalars(
                select(SpreadActivationRow).where(
                    SpreadActivationRow.spread_id == spread_id,
                    SpreadActivationRow.state.in_(_ACTIVE_SPREAD_ACT_STATES),
                )
            ).first()
            if active_act is not None:
                raise ValueError(f"價差組 {spread_id} 尚有啟用中之規則授權 {active_act.activation_id}，請先停用再解除配對")

            grp.status = SpreadStatus.CLOSED.value
            grp.status_reason = reason
            grp.updated_at_us = now_us
            grp.archived_at_us = now_us

            allocs = sess.scalars(
                select(SpreadLegAllocationRow).where(
                    SpreadLegAllocationRow.spread_id == spread_id,
                    SpreadLegAllocationRow.active == True,  # noqa: E712
                )
            ).all()
            for a in allocs:
                a.active = False

            self.repo.append_audit(
                event_id=f"ev-{uuid.uuid4().hex[:12]}",
                trace_id=f"spunbind-{spread_id}",
                event_type="SPREAD_GROUP_UNBOUND",
                trading_day=td,
                actor=actor,
                before_after={"spread_id": spread_id, "status": "CLOSED"},
                reason=reason,
                sess=sess,
            )
        self._latest_eval.pop(spread_id, None)
        return True

    # ==================================================================
    # 2. 歧義拒猜候選配對偵測 (SA 1.1.1 / T33)
    # ==================================================================
    def get_allocated_qty_map(self) -> dict[str, int]:
        """回傳目前每個 position_key 已被所有 ACTIVE 垂直價差組分配的總口數。"""
        out: dict[str, int] = {}
        with self.repo.session() as sess:
            rows = sess.scalars(
                select(SpreadLegAllocationRow).where(
                    SpreadLegAllocationRow.account_alias == self.cfg.account_alias,
                    SpreadLegAllocationRow.active == True,  # noqa: E712
                )
            ).all()
        for r in rows:
            out[r.position_key] = out.get(r.position_key, 0) + r.allocated_qty
        return out

    def detect_candidates(
        self,
        positions: dict[str, PositionItem],
        instruments: dict[str, InstrumentSpec],
        position_details: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """
        偵測未分配的賣近買遠垂直價差候選（v2.0 歧義拒猜 + v3.0 FR18 凱基原生 `spKey` 增強）：
        1. 若券商提供原生組合鍵（如凱基 `spKey`），優先依 `native_spread_key` 精準配對兩腳為無歧義候選（`source="BROKER_NATIVE_SPKEY"`）；
           若同一 `spKey` 僅剩單腳，標記於 `broken_native_pairs` 提醒檢查，其餘降級由後續邏輯處理。
        2. 其餘無 `native_spread_key` 的部位依 `(expiry_date, right)` 分組：
           - 恰為 1 賣 1 買且符合賣近買遠條件 -> `suggestions` (`unambiguous=True`)。
           - 同到期同權別存在 >=2 賣或 >=2 買（具配對歧義）-> `ambiguous_buckets`（絕不自動猜配！）。
        """
        alloc_map = self.get_allocated_qty_map()
        details_by_code: dict[str, list[dict[str, Any]]] = {}
        for d in position_details or []:
            details_by_code.setdefault(str(d.get("code", "")), []).append(d)

        suggestions: list[dict[str, Any]] = []
        ambiguous_buckets: list[dict[str, Any]] = []
        broken_native_pairs: list[dict[str, Any]] = []

        # 收集所有尚有未分配口數之 TXO 部位
        rem_qty_map: dict[str, int] = {}
        leg_info_map: dict[str, dict[str, Any]] = {}
        native_groups: dict[str, dict[str, list[str]]] = {}

        for pk, p in positions.items():
            inst = instruments.get(p.contract_key)
            if inst is None or inst.product_code.upper() != "TXO" or inst.right is None or inst.strike is None:
                continue
            used = alloc_map.get(pk, 0)
            rem = max(0, p.qty - used)
            if rem <= 0:
                continue
            rem_qty_map[pk] = rem
            leg_info_map[pk] = {
                "position_key": pk,
                "contract_key": p.contract_key,
                "broker_code": p.broker_code,
                "side": p.side.value,
                "strike": str(inst.strike),
                "total_qty": p.qty,
                "allocated_qty": used,
                "unallocated_qty": rem,
                "avg_price": str(p.avg_price),
                "native_spread_key": p.native_spread_key,
                "lots": details_by_code.get(p.broker_code, []),
            }
            if p.native_spread_key:
                ng = native_groups.setdefault(p.native_spread_key, {"SHORT": [], "LONG": []})
                ng[p.side.value].append(pk)

        # 第一階段：優先處理券商原生 spKey（如凱基 PositionDetail）
        for sp_key, legs in sorted(native_groups.items()):
            s_pks = legs["SHORT"]
            l_pks = legs["LONG"]
            if len(s_pks) == 1 and len(l_pks) == 1:
                s0 = leg_info_map[s_pks[0]]
                l0 = leg_info_map[l_pks[0]]
                s_inst = instruments[s0["contract_key"]]
                l_inst = instruments[l0["contract_key"]]
                try:
                    strat, width = validate_credit_spread_pair(
                        s_inst, l_inst, Decimal(s0["avg_price"]), Decimal(l0["avg_price"])
                    )
                    sug_qty = min(rem_qty_map[s_pks[0]], rem_qty_map[l_pks[0]])
                    if sug_qty > 0:
                        suggestions.append(
                            {
                                "unambiguous": True,
                                "source": "BROKER_NATIVE_SPKEY",
                                "native_spread_key": sp_key,
                                "expiry_date": s_inst.expiry_date.isoformat(),
                                "right": s_inst.right.value if s_inst.right else "",
                                "strategy_type": strat.value,
                                "strike_width": str(width),
                                "suggested_qty": sug_qty,
                                "short_leg": s0,
                                "long_leg": l0,
                                "entry_net_credit": str(Decimal(s0["avg_price"]) - Decimal(l0["avg_price"])),
                            }
                        )
                        rem_qty_map[s_pks[0]] -= sug_qty
                        rem_qty_map[l_pks[0]] -= sug_qty
                except ValueError:
                    pass
            elif (len(s_pks) + len(l_pks)) == 1:
                only_pk = (s_pks + l_pks)[0]
                broken_native_pairs.append(
                    {
                        "native_spread_key": sp_key,
                        "remaining_leg": leg_info_map[only_pk],
                        "reason": f"券商原生組合鍵 {sp_key} 僅偵測到單腳（疑似缺腳或已部分平倉）",
                    }
                )

        # 第二階段：剩餘未配對部位依 (expiry_date, right) 執行嚴格無歧義判定
        buckets: dict[tuple[str, str], dict[str, list[dict[str, Any]]]] = {}
        for pk, rem in rem_qty_map.items():
            if rem <= 0:
                continue
            p = positions[pk]
            inst = instruments[p.contract_key]
            assert inst.right is not None
            bkey = (inst.expiry_date.isoformat(), inst.right.value)
            b = buckets.setdefault(bkey, {"SHORT": [], "LONG": []})
            info = {**leg_info_map[pk], "unallocated_qty": rem}
            b[p.side.value].append(info)

        for (exp_s, right_s), legs in sorted(buckets.items()):
            shorts = legs["SHORT"]
            longs = legs["LONG"]
            if not shorts or not longs:
                continue
            if len(shorts) == 1 and len(longs) == 1:
                s0, l0 = shorts[0], longs[0]
                s_inst = instruments[s0["contract_key"]]
                l_inst = instruments[l0["contract_key"]]
                try:
                    strat, width = validate_credit_spread_pair(
                        s_inst, l_inst, Decimal(s0["avg_price"]), Decimal(l0["avg_price"])
                    )
                    suggestions.append(
                        {
                            "unambiguous": True,
                            "source": "SINGLE_PAIR_BUCKET",
                            "native_spread_key": None,
                            "expiry_date": exp_s,
                            "right": right_s,
                            "strategy_type": strat.value,
                            "strike_width": str(width),
                            "suggested_qty": min(s0["unallocated_qty"], l0["unallocated_qty"]),
                            "short_leg": s0,
                            "long_leg": l0,
                            "entry_net_credit": str(Decimal(s0["avg_price"]) - Decimal(l0["avg_price"])),
                        }
                    )
                except ValueError:
                    # 不符賣近買遠或淨收非正，不建議
                    pass
            else:
                ambiguous_buckets.append(
                    {
                        "ambiguous": True,
                        "expiry_date": exp_s,
                        "right": right_s,
                        "reason": "同到期同權別存在多組未配對腿，系統禁止自動猜配，請手動點選對應兩腳",
                        "short_legs": shorts,
                        "long_legs": longs,
                    }
                )

        return {
            "suggestions": suggestions,
            "ambiguous_buckets": ambiguous_buckets,
            "broken_native_pairs": broken_native_pairs,
        }

    # ==================================================================
    # 3. 斷線重連與重啟配對還原演算法 (SD v2.0 第 3.1 節、驗收 T33)
    # ==================================================================
    def reconcile_spread_bindings(
        self,
        positions: dict[str, PositionItem],
        position_status: DataStatus,
        *,
        is_startup: bool = False,
    ) -> dict[str, Any]:
        """
        確定性多組價差對帳與重啟還原：
        - `ERROR / STALE` 絕不動任何硬持久化配對。
        - 雙腳皆歸零 -> `CLOSED`。
        - 單腳消失或 `sum(allocated_qty) > broker_qty` -> 所有受影響組合標 `BROKEN_PAIR`、失效授權、發 `CRITICAL` Telegram 告警。
        - 正常 -> 自動重綁保留成本與 HWM。
        """
        if position_status in (DataStatus.ERROR, DataStatus.STALE):
            return {"skipped": True, "reason": f"POSITION_STATUS_{position_status.value}"}

        now_us = to_utc_us(self.clock.now_utc())
        td = taipei_date(self.clock.now_utc()).isoformat()
        rebound: list[str] = []
        closed_ids: list[str] = []
        broken_ids: list[str] = []
        invalidated_acts: list[str] = []

        with self.repo.begin_immediate() as sess:
            active_groups = sess.scalars(
                select(SpreadGroupRow).where(
                    SpreadGroupRow.account_alias == self.cfg.account_alias,
                    SpreadGroupRow.status == SpreadStatus.ACTIVE.value,
                )
            ).all()
            if not active_groups:
                return {"skipped": False, "rebound": [], "closed": [], "broken": []}

            # 第一輪：檢查雙腳歸零或單腳消失
            surviving: list[SpreadGroupRow] = []
            for g in active_groups:
                s_pos = positions.get(g.short_position_key)
                l_pos = positions.get(g.long_position_key)
                s_qty = s_pos.qty if s_pos else 0
                l_qty = l_pos.qty if l_pos else 0

                if s_qty == 0 and l_qty == 0:
                    g.status = SpreadStatus.CLOSED.value
                    g.status_reason = "EXPIRED_OR_CLOSED"
                    g.updated_at_us = now_us
                    g.archived_at_us = now_us
                    self._deactivate_group_allocs_and_acts(sess, g.spread_id, "BOTH_LEGS_CLOSED", now_us, invalidated_acts)
                    closed_ids.append(g.spread_id)
                elif s_qty == 0 or l_qty == 0:
                    missing = g.short_contract_key if s_qty == 0 else g.long_contract_key
                    g.status = SpreadStatus.BROKEN_PAIR.value
                    g.status_reason = f"SINGLE_LEG_MISSING:{missing}"
                    g.updated_at_us = now_us
                    self._deactivate_group_allocs_and_acts(sess, g.spread_id, f"BROKEN_PAIR:{missing}", now_us, invalidated_acts)
                    broken_ids.append(g.spread_id)
                else:
                    surviving.append(g)

            # 第二輪：針對仍存續的組合，按 position_key 檢查總分配口數不變量
            alloc_by_pk: dict[str, list[SpreadGroupRow]] = {}
            for g in surviving:
                alloc_by_pk.setdefault(g.short_position_key, []).append(g)
                alloc_by_pk.setdefault(g.long_position_key, []).append(g)

            conflict_group_ids: set[str] = set()
            for pk, grp_list in alloc_by_pk.items():
                total_alloc = sum(g.allocated_qty for g in grp_list)
                actual_qty = positions[pk].qty if pk in positions else 0
                if total_alloc > actual_qty:
                    for g in grp_list:
                        conflict_group_ids.add(g.spread_id)

            for g in surviving:
                if g.spread_id in conflict_group_ids:
                    g.status = SpreadStatus.BROKEN_PAIR.value
                    g.status_reason = "ALLOCATION_EXCEEDS_BROKER_QTY"
                    g.updated_at_us = now_us
                    self._deactivate_group_allocs_and_acts(
                        sess, g.spread_id, "ALLOCATION_EXCEEDS_BROKER_QTY", now_us, invalidated_acts
                    )
                    broken_ids.append(g.spread_id)
                else:
                    s_pos = positions[g.short_position_key]
                    l_pos = positions[g.long_position_key]
                    changed = (
                        (s_pos.epoch != g.short_epoch or s_pos.revision != g.short_revision)
                        or (l_pos.epoch != g.long_epoch or l_pos.revision != g.long_revision)
                    )
                    g.short_epoch = s_pos.epoch
                    g.short_revision = s_pos.revision
                    g.long_epoch = l_pos.epoch
                    g.long_revision = l_pos.revision
                    g.updated_at_us = now_us
                    if changed and not is_startup:
                        # 盤中任一腳口數或均價變動 -> 依 v1.0 鐵則失效舊授權（保留配對本身！）
                        acts = sess.scalars(
                            select(SpreadActivationRow).where(
                                SpreadActivationRow.spread_id == g.spread_id,
                                SpreadActivationRow.state.in_(_ACTIVE_SPREAD_ACT_STATES),
                            )
                        ).all()
                        for a in acts:
                            a.state = RuleState.DISABLED.value
                            a.state_reason = "LEG_REVISION_CHANGED"
                            a.updated_at_us = now_us
                            invalidated_acts.append(a.activation_id)
                    rebound.append(g.spread_id)

            if broken_ids or closed_ids:
                self.repo.append_audit(
                    event_id=f"ev-{uuid.uuid4().hex[:12]}",
                    trace_id=f"sprec-{uuid.uuid4().hex[:10]}",
                    event_type="SPREAD_RECONCILED",
                    trading_day=td,
                    actor="system",
                    before_after={"rebound": rebound, "closed": closed_ids, "broken": broken_ids},
                    reason="多組垂直價差對帳還原完成",
                    sess=sess,
                )

        # 恢復 tracker 內的 GROUPED 標記（防止重啟後單腳誤操作）
        for g_id in rebound:
            with self.repo.session() as sess:
                g = sess.get(SpreadGroupRow, g_id)
                if g is not None:
                    self.tracker.set_classification(g.short_position_key, Classification.GROUPED)
                    self.tracker.set_classification(g.long_position_key, Classification.GROUPED)

        if broken_ids:
            self.alerts.raise_alert(
                severity=AlertSeverity.CRITICAL,
                code="SPREAD_BROKEN_PAIR",
                message=(
                    f"偵測到 {len(broken_ids)} 組垂直價差配對破損或共用腳位口數不足（{', '.join(broken_ids)}），"
                    f"已立即標記 BROKEN_PAIR 並停用所有相關授權，請人工至 P02 重新核對配對！"
                ),
                deduplicate=False,
            )

        return {"skipped": False, "rebound": rebound, "closed": closed_ids, "broken": broken_ids, "invalidated_acts": invalidated_acts}

    def _deactivate_group_allocs_and_acts(
        self, sess: Any, spread_id: str, reason: str, now_us: int, invalidated_acts: list[str]
    ) -> None:
        allocs = sess.scalars(
            select(SpreadLegAllocationRow).where(
                SpreadLegAllocationRow.spread_id == spread_id,
                SpreadLegAllocationRow.active == True,  # noqa: E712
            )
        ).all()
        for a in allocs:
            a.active = False
        acts = sess.scalars(
            select(SpreadActivationRow).where(
                SpreadActivationRow.spread_id == spread_id,
                SpreadActivationRow.state.in_(_ACTIVE_SPREAD_ACT_STATES),
            )
        ).all()
        for act in acts:
            act.state = RuleState.DISABLED.value
            act.state_reason = reason
            act.updated_at_us = now_us
            invalidated_acts.append(act.activation_id)

    # ==================================================================
    # 4. 價差規則版本、30 秒預覽試算與啟用停用 (Phase 1 OBSERVE_ARMED)
    # ==================================================================
    def save_spread_rule_version(
        self,
        rule_dict: dict[str, Any],
        *,
        actor: str,
        expected_version: int | None = None,
    ) -> SpreadRuleVersionRow:
        item = SpreadRuleConfigItem.model_validate({**rule_dict, "enabled": False})
        d = item.model_dump(mode="json")
        canonical = json.dumps(d, sort_keys=True, ensure_ascii=False)
        r_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
        now_us = to_utc_us(self.clock.now_utc())
        td = taipei_date(self.clock.now_utc()).isoformat()

        with self.repo.begin_immediate() as sess:
            grp = sess.get(SpreadGroupRow, item.spread_id)
            if grp is None or grp.status != SpreadStatus.ACTIVE.value:
                raise ValueError(f"找不到有效的垂直價差群組 spread_id={item.spread_id}")
            if item.quantity is not None and item.quantity > grp.allocated_qty:
                raise ValueError(f"固定口數 {item.quantity} 不可超過該價差組配對口數 {grp.allocated_qty}")
            if item.quantity is not None and item.quantity > self.cfg.combo_execution.max_order_qty:
                raise ValueError(
                    f"固定口數 {item.quantity} 超過系統複式單筆上限 {self.cfg.combo_execution.max_order_qty}"
                )

            existing = sess.scalars(
                select(SpreadRuleVersionRow)
                .where(SpreadRuleVersionRow.rule_id == item.id)
                .order_by(SpreadRuleVersionRow.version.desc())
            ).first()
            cur_ver = existing.version if existing else 0
            if expected_version is not None and cur_ver != expected_version:
                raise ValueError(f"VERSION_CONFLICT: 預期版本 {expected_version}，目前版本 {cur_ver}")

            row = SpreadRuleVersionRow(
                rule_id=item.id,
                version=cur_ver + 1,
                spread_id=item.spread_id,
                account_alias=self.cfg.account_alias,
                rule_json=canonical,
                rule_hash=r_hash,
                created_by=actor,
                created_at_us=now_us,
            )
            sess.add(row)
            self.repo.append_audit(
                event_id=f"ev-{uuid.uuid4().hex[:12]}",
                trace_id=f"sprule-{uuid.uuid4().hex[:10]}",
                event_type="SPREAD_RULE_SAVED",
                trading_day=td,
                actor=actor,
                contract_key=f"{grp.short_contract_key}/{grp.long_contract_key}",
                before_after={"rule_id": item.id, "version": row.version, "spread_id": item.spread_id},
                reason="儲存不可變垂直價差規則版本",
                sess=sess,
            )
            return row

    def rule_spec_from_row(self, row: SpreadRuleVersionRow) -> SpreadRuleSpec:
        d = json.loads(row.rule_json)
        ce = self.cfg.combo_execution
        return SpreadRuleSpec(
            rule_id=row.rule_id,
            version=row.version,
            spread_id=row.spread_id,
            session=SessionKind(d["session"]),
            quantity_mode=QuantityMode(d["quantity_mode"]),
            quantity=d.get("quantity"),
            hard_sl_pct_of_credit=Decimal(d["hard_sl_pct_of_credit"]) if d.get("hard_sl_pct_of_credit") is not None else None,
            hard_sl_twd=Decimal(d["hard_sl_twd"]) if d.get("hard_sl_twd") is not None else None,
            hard_tp_pct_of_credit=Decimal(d["hard_tp_pct_of_credit"]) if d.get("hard_tp_pct_of_credit") is not None else None,
            breakeven_activate_pct=Decimal(d["breakeven_activate_pct"]) if d.get("breakeven_activate_pct") is not None else None,
            breakeven_offset_pts=Decimal(d["breakeven_offset_pts"]) if d.get("breakeven_offset_pts") is not None else None,
            trailing_activate_pct=Decimal(d["trailing_activate_pct"]) if d.get("trailing_activate_pct") is not None else None,
            trailing_drawback_pts=Decimal(d["trailing_drawback_pts"]) if d.get("trailing_drawback_pts") is not None else None,
            trailing_drawback_pct=Decimal(d["trailing_drawback_pct"]) if d.get("trailing_drawback_pct") is not None else None,
            confirm_events=int(d["confirm_events"]),
            confirm_window_ms=int(d["confirm_window_ms"]),
            max_quote_age_ms=self.cfg.execution.max_quote_age_ms,
            max_leg_spread_ticks=ce.max_leg_spread_ticks,
            max_combo_spread_ticks=ce.max_combo_spread_ticks,
            max_leg_skew_ms=ce.max_leg_skew_ms,
            per_attempt_slippage_ticks=ce.per_attempt_slippage_ticks,
            max_total_slippage_ticks=ce.max_total_slippage_ticks,
        )

    def basis_from_group(self, g: SpreadGroupRow) -> SpreadBasis:
        return SpreadBasis(
            spread_id=g.spread_id,
            strategy_type=SpreadStrategyType(g.strategy_type),
            short_contract_key=g.short_contract_key,
            long_contract_key=g.long_contract_key,
            allocated_qty=g.allocated_qty,
            entry_short_price=Decimal(g.entry_short_price),
            entry_long_price=Decimal(g.entry_long_price),
            strike_width=Decimal(g.strike_width),
            multiplier=Decimal("50"),
        )

    def preview_spread_rule(
        self,
        *,
        spread_id: str,
        rule_id: str,
        version: int,
        quotes: dict[str, BookQuote],
        instruments: dict[str, InstrumentSpec],
    ) -> dict[str, Any]:
        """P03 垂直價差預覽試算並簽發 30 秒一次性 preview_token（已達門檻拒絕直接啟用）。"""
        now_utc = self.clock.now_utc()
        now_mono = self.clock.monotonic_ms()

        with self.repo.session() as sess:
            g = sess.get(SpreadGroupRow, spread_id)
            if g is None or g.status != SpreadStatus.ACTIVE.value:
                raise KeyError(f"找不到有效的垂直價差群組 {spread_id}")
            r_row = sess.get(SpreadRuleVersionRow, (rule_id, version))
            if r_row is None or r_row.spread_id != spread_id:
                raise KeyError(f"找不到規則版本 {rule_id} v{version}")

        spec = self.rule_spec_from_row(r_row)
        basis = self.basis_from_group(g)
        s_inst = instruments.get(g.short_contract_key)
        l_inst = instruments.get(g.long_contract_key)
        s_book = quotes.get(g.short_contract_key)
        l_book = quotes.get(g.long_contract_key)

        block_reasons: list[str] = []
        warnings: list[str] = []

        if s_inst is None or l_inst is None:
            block_reasons.append("缺少雙腳契約規格")

        outcome: SpreadEvaluationOutcome | None = None
        if s_inst is not None and l_inst is not None:
            outcome = evaluate_spread_rule(
                spec,
                basis,
                SpreadTrailingSnapshot(),
                s_book,
                l_book,
                short_inst=s_inst,
                long_inst=l_inst,
                now_utc=now_utc,
                now_mono_ms=now_mono,
            )
            if not outcome.valid_quote:
                block_reasons.append(f"目前雙腳報價未達有效標準：{outcome.reject_reason}")
            elif outcome.hit_reason is not None:
                block_reasons.append(f"目前市場行情已達觸發門檻 ({outcome.hit_reason.value})，拒絕直接啟用")

            # 防洗盤提醒：若移動回吐 <= 2 倍目前雙腳合計點差，給予醒目黃色警告
            if outcome.combo_spread_ticks is not None:
                drawback_pts = spec.trailing_drawback_pts
                if drawback_pts is None and spec.trailing_drawback_pct is not None:
                    drawback_pts = (basis.entry_net_credit * spec.trailing_drawback_pct) / Decimal("100")
                if drawback_pts is not None and drawback_pts <= Decimal(outcome.combo_spread_ticks * 2):
                    warnings.append(
                        f"移動回吐距離 ({drawback_pts} 點) 偏窄（目前雙腳合計點差 {outcome.combo_spread_ticks} tick），易被正常盤口點差洗盤出場"
                    )

        order_qty = basis.allocated_qty if spec.quantity_mode == QuantityMode.ALL else min(spec.quantity or 0, basis.allocated_qty)
        if order_qty <= 0 or order_qty > self.cfg.combo_execution.max_order_qty:
            block_reasons.append(f"預計平倉口數 {order_qty} 不合法或超過上限")

        est_limit: Decimal | None = None
        max_limit: Decimal | None = None
        if outcome is not None and outcome.eval_net_cost is not None:
            est_limit = step_net_price_ticks(outcome.eval_net_cost, spec.per_attempt_slippage_ticks, +1)
            max_limit = step_net_price_ticks(outcome.eval_net_cost, spec.max_total_slippage_ticks, +1)

        already_triggered = outcome is not None and outcome.hit_reason is not None
        can_arm = len(block_reasons) == 0 and not already_triggered

        tok_val: str | None = None
        tok_exp: datetime | None = None
        if can_arm:
            tok_val = f"sptok-{secrets.token_urlsafe(24)}"
            tok_exp = now_utc + timedelta(seconds=30)
            with self.repo.begin_immediate() as sess:
                sess.add(
                    PreviewTokenRow(
                        token=tok_val,
                        rule_id=rule_id,
                        rule_version=version,
                        position_key=f"SPREAD:{spread_id}",
                        epoch=g.short_epoch * 10000 + g.long_epoch,
                        revision=g.short_revision * 10000 + g.long_revision,
                        expires_at_us=to_utc_us(tok_exp),
                        consumed=False,
                    )
                )

        c_net = basis.entry_net_credit
        sl_cost = (
            c_net + (c_net * spec.hard_sl_pct_of_credit) / Decimal("100")
            if spec.hard_sl_pct_of_credit is not None
            else None
        )
        tp_cost = (
            c_net - (c_net * spec.hard_tp_pct_of_credit) / Decimal("100")
            if spec.hard_tp_pct_of_credit is not None
            else None
        )

        return {
            "spread_id": spread_id,
            "rule_id": rule_id,
            "rule_version": version,
            "strategy_type": g.strategy_type,
            "short_contract_key": g.short_contract_key,
            "long_contract_key": g.long_contract_key,
            "entry_net_credit": str(c_net),
            "max_profit_twd": str(basis.max_profit_twd),
            "max_risk_twd": str(basis.max_risk_twd),
            "eval_net_cost": str(outcome.eval_net_cost) if outcome and outcome.eval_net_cost is not None else None,
            "current_gross_twd": str(outcome.gross_twd) if outcome and outcome.gross_twd is not None else None,
            "hard_sl_net_cost": str(sl_cost) if sl_cost is not None else None,
            "hard_tp_net_cost": str(tp_cost) if tp_cost is not None else None,
            "order_qty": order_qty,
            "estimated_combo_limit_price": str(est_limit) if est_limit is not None else None,
            "max_total_limit_price": str(max_limit) if max_limit is not None else None,
            "max_retry_attempts": self.cfg.combo_execution.max_retry_attempts,
            "retry_interval_ms": self.cfg.combo_execution.retry_interval_ms,
            "already_triggered": already_triggered,
            "can_arm": can_arm,
            "blocking_reasons": block_reasons,
            "warnings": warnings,
            "preview_token": tok_val,
            "token_expires_at": tok_exp.isoformat() if tok_exp else None,
            "mode_note": (
                "目前為 Phase 1 OBSERVE 模式：啟用後僅執行即時模擬監控、HWM 持久化與 Telegram 模擬告警，絕不送出任何實單。"
                if self.cfg.environment == EnvironmentMode.OBSERVE
                else "臺灣期交所選擇權複式委託僅支援限價 IOC，不支援 ROD 掛單。若在核准重試次數與總滑價上限內仍未成交，系統將立即停止且絕不自動拆腿，並即時發送 Telegram 通知由您人工接手。"
            ),
        }

    def arm_spread_rule(
        self,
        *,
        spread_id: str,
        rule_id: str,
        version: int,
        preview_token: str,
        actor: str,
        expires_at: datetime,
    ) -> SpreadActivationRow:
        """使用 30 秒一次性 preview_token 啟用垂直價差規則（Phase 1 OBSERVE 僅啟用 OBSERVE_ARMED 模擬監控）。"""
        now_utc = self.clock.now_utc()
        now_us = to_utc_us(now_utc)
        exp_u = ensure_utc(expires_at)
        if exp_u <= now_utc:
            raise ValueError("授權截止時間必須晚於目前時間")

        # Phase 1：OBSERVE 模式只允許進入 OBSERVE_ARMED（模擬監控零實單）；LIVE Phase 2 前未開放實單
        if self.cfg.environment == EnvironmentMode.LIVE:
            raise PermissionError("v2.0 Phase 1 僅開放 OBSERVE / REPLAY 模擬監控，LIVE 複式實單將於 Phase 2 通過 SIM 關卡後啟用")
        target_state = (
            RuleState.OBSERVE_ARMED.value
            if self.cfg.environment in (EnvironmentMode.OBSERVE, EnvironmentMode.REPLAY)
            else RuleState.OBSERVE_ARMED.value
        )

        with self.repo.begin_immediate() as sess:
            tok = sess.get(PreviewTokenRow, preview_token)
            if tok is None or tok.consumed or tok.expires_at_us < now_us:
                raise PermissionError("preview_token 無效、已過期或已使用（禁止重播）")
            if tok.rule_id != rule_id or tok.rule_version != version or tok.position_key != f"SPREAD:{spread_id}":
                raise PermissionError("preview_token 與垂直價差規則版本不符")

            g = sess.get(SpreadGroupRow, spread_id)
            if g is None or g.status != SpreadStatus.ACTIVE.value:
                raise ValueError(f"垂直價差群組 {spread_id} 不可用或已破損")

            expected_ep = g.short_epoch * 10000 + g.long_epoch
            expected_rev = g.short_revision * 10000 + g.long_revision
            if tok.epoch != expected_ep or tok.revision != expected_rev:
                raise ValueError("價差部位版本已變更，請重新預覽試算")

            tok.consumed = True

            # 若該組已有舊的有效授權，先阻擋避免重複啟用
            existing = sess.scalars(
                select(SpreadActivationRow).where(
                    SpreadActivationRow.spread_id == spread_id,
                    SpreadActivationRow.state.in_(_ACTIVE_SPREAD_ACT_STATES),
                )
            ).first()
            if existing is not None:
                raise ValueError(f"價差組 {spread_id} 已有啟用中規則 {existing.rule_id}，請先停用")

            act = SpreadActivationRow(
                activation_id=f"spact-{uuid.uuid4().hex[:12]}",
                rule_id=rule_id,
                version=version,
                spread_id=spread_id,
                account_alias=self.cfg.account_alias,
                short_epoch=g.short_epoch,
                short_revision=g.short_revision,
                long_epoch=g.long_epoch,
                long_revision=g.long_revision,
                basis_json=json.dumps(
                    {
                        "entry_short_price": g.entry_short_price,
                        "entry_long_price": g.entry_long_price,
                        "entry_net_credit": g.entry_net_credit,
                        "allocated_qty": g.allocated_qty,
                    }
                ),
                expires_at_us=to_utc_us(exp_u),
                state=target_state,
                actor=actor,
                created_at_us=now_us,
                updated_at_us=now_us,
                state_reason="OBSERVE_MONITOR_ARMED",
            )
            sess.add(act)
            sess.add(
                SpreadTrailingStateRow(
                    activation_id=act.activation_id,
                    spread_id=spread_id,
                    hwm_profit_pts=None,
                    lowest_close_cost=None,
                    breakeven_armed=False,
                    trailing_armed=False,
                    updated_at_us=now_us,
                )
            )
            self.repo.append_audit(
                event_id=f"ev-{uuid.uuid4().hex[:12]}",
                trace_id=f"sparm-{act.activation_id}",
                event_type="SPREAD_RULE_ARMED",
                trading_day=taipei_date(now_utc).isoformat(),
                actor=actor,
                contract_key=f"{g.short_contract_key}/{g.long_contract_key}",
                before_after={"activation_id": act.activation_id, "rule_id": rule_id, "state": target_state},
                reason=f"啟用垂直價差規則 ({target_state}) 至 {exp_u.isoformat()}",
                sess=sess,
            )
            return act

    def disable_spread_rule(self, rule_id: str, actor: str, reason: str = "OPERATOR_DISABLED") -> int:
        now_us = to_utc_us(self.clock.now_utc())
        td = taipei_date(self.clock.now_utc()).isoformat()
        cnt = 0
        with self.repo.begin_immediate() as sess:
            rows = sess.scalars(
                select(SpreadActivationRow).where(
                    SpreadActivationRow.rule_id == rule_id,
                    SpreadActivationRow.state.in_(_ACTIVE_SPREAD_ACT_STATES),
                )
            ).all()
            for r in rows:
                r.state = RuleState.DISABLED.value
                r.state_reason = reason
                r.updated_at_us = now_us
                cnt += 1
                self.confirmer.reset(r.activation_id)
                self.repo.append_audit(
                    event_id=f"ev-{uuid.uuid4().hex[:12]}",
                    trace_id=f"spdis-{r.activation_id}",
                    event_type="SPREAD_RULE_DISABLED",
                    trading_day=td,
                    actor=actor,
                    before_after={"activation_id": r.activation_id, "rule_id": rule_id},
                    reason=reason,
                    sess=sess,
                )
        return cnt

    # ==================================================================
    # 5. 盤中行情評估、HWM 持久化與 Phase 1 OBSERVE 模擬觸發告警 (T23-T25)
    # ==================================================================
    def on_quote_update(
        self,
        *,
        contract_key: str,
        quotes: dict[str, BookQuote],
        instruments: dict[str, InstrumentSpec],
        now_utc: datetime,
        now_mono_ms: float,
        pos_stale: bool,
    ) -> list[dict[str, Any]]:
        """
        收到任一腳五檔更新時：
        1. 找出所有關聯到此契約的 `ACTIVE` 垂直價差組。
        2. 執行純 Decimal 雙腳估值並快取最新結果供前端顯示。
        3. 若該組有 `OBSERVE_ARMED` 規則，持久化 HWM／保本／移動停利狀態，並透過防抖確認觸發：
           Phase 1 僅記錄 `OBSERVE_ONLY` 稽核與推播 Telegram，**保證零送單**！
        """
        now_us = to_utc_us(now_utc)
        cal = self.calendar.lookup(now_utc)
        events: list[dict[str, Any]] = []

        with self.repo.session() as sess:
            groups = sess.scalars(
                select(SpreadGroupRow).where(
                    SpreadGroupRow.account_alias == self.cfg.account_alias,
                    SpreadGroupRow.status == SpreadStatus.ACTIVE.value,
                )
            ).all()
            related = [g for g in groups if contract_key in (g.short_contract_key, g.long_contract_key)]
            if not related:
                return []

            acts_by_spread: dict[str, SpreadActivationRow] = {}
            rules_by_act: dict[str, SpreadRuleVersionRow] = {}
            trails_by_act: dict[str, SpreadTrailingStateRow] = {}
            for g in related:
                act = sess.scalars(
                    select(SpreadActivationRow).where(
                        SpreadActivationRow.spread_id == g.spread_id,
                        SpreadActivationRow.state.in_((RuleState.OBSERVE_ARMED.value, RuleState.ARMED.value)),
                    )
                ).first()
                if act is not None:
                    acts_by_spread[g.spread_id] = act
                    r = sess.get(SpreadRuleVersionRow, (act.rule_id, act.version))
                    if r is not None:
                        rules_by_act[act.activation_id] = r
                    t = sess.get(SpreadTrailingStateRow, act.activation_id)
                    if t is not None:
                        trails_by_act[act.activation_id] = t

        for g in related:
            s_inst = instruments.get(g.short_contract_key)
            l_inst = instruments.get(g.long_contract_key)
            if s_inst is None or l_inst is None:
                continue
            s_book = quotes.get(g.short_contract_key)
            l_book = quotes.get(g.long_contract_key)
            basis = self.basis_from_group(g)

            act = acts_by_spread.get(g.spread_id)
            if act is None or act.activation_id not in rules_by_act:
                # 即使尚未啟用規則，仍計算即時組合估值供 P02 卡片顯示
                dummy_rule = SpreadRuleSpec(
                    rule_id="_display_",
                    version=0,
                    spread_id=g.spread_id,
                    session=SessionKind.DAY,
                    quantity_mode=QuantityMode.ALL,
                    quantity=None,
                    hard_sl_pct_of_credit=None,
                    hard_sl_twd=None,
                    hard_tp_pct_of_credit=None,
                    breakeven_activate_pct=None,
                    breakeven_offset_pts=None,
                    trailing_activate_pct=None,
                    trailing_drawback_pts=None,
                    trailing_drawback_pct=None,
                    confirm_events=1,
                    confirm_window_ms=5000,
                    max_quote_age_ms=self.cfg.execution.max_quote_age_ms,
                    max_leg_spread_ticks=self.cfg.combo_execution.max_leg_spread_ticks,
                    max_combo_spread_ticks=self.cfg.combo_execution.max_combo_spread_ticks,
                    max_leg_skew_ms=self.cfg.combo_execution.max_leg_skew_ms,
                )
                out = evaluate_spread_rule(
                    dummy_rule,
                    basis,
                    SpreadTrailingSnapshot(),
                    s_book,
                    l_book,
                    short_inst=s_inst,
                    long_inst=l_inst,
                    now_utc=now_utc,
                    now_mono_ms=now_mono_ms,
                )
                self._latest_eval[g.spread_id] = out
                continue

            spec = self.rule_spec_from_row(rules_by_act[act.activation_id])
            t_row = trails_by_act.get(act.activation_id)
            cur_trailing = SpreadTrailingSnapshot(
                hwm_profit_pts=Decimal(t_row.hwm_profit_pts) if t_row and t_row.hwm_profit_pts is not None else None,
                lowest_close_cost=Decimal(t_row.lowest_close_cost) if t_row and t_row.lowest_close_cost is not None else None,
                breakeven_armed=bool(t_row.breakeven_armed) if t_row else False,
                trailing_armed=bool(t_row.trailing_armed) if t_row else False,
            )

            # 檢查授權到期、盤別與資料新鮮度
            if now_us >= act.expires_at_us:
                with self.repo.begin_immediate() as sess:
                    a_db = sess.get(SpreadActivationRow, act.activation_id)
                    if a_db and a_db.state in _ACTIVE_SPREAD_ACT_STATES:
                        a_db.state = RuleState.EXPIRED.value
                        a_db.state_reason = "AUTH_EXPIRED"
                        a_db.updated_at_us = now_us
                self.confirmer.reset(act.activation_id)
                continue

            out = evaluate_spread_rule(
                spec,
                basis,
                cur_trailing,
                s_book,
                l_book,
                short_inst=s_inst,
                long_inst=l_inst,
                now_utc=now_utc,
                now_mono_ms=now_mono_ms,
            )
            self._latest_eval[g.spread_id] = out

            if pos_stale or not cal.tradable or cal.session_kind != spec.session:
                self.confirmer.reset(act.activation_id)
                continue

            # 若有效報價推進了 HWM 或啟動了保本／移動停利 -> 立刻硬持久化至 SQLite WAL (T24)
            if out.valid_quote and out.next_trailing != cur_trailing:
                with self.repo.begin_immediate() as sess:
                    tr_db = sess.get(SpreadTrailingStateRow, act.activation_id)
                    if tr_db is not None:
                        tr_db.hwm_profit_pts = (
                            str(out.next_trailing.hwm_profit_pts)
                            if out.next_trailing.hwm_profit_pts is not None
                            else None
                        )
                        tr_db.lowest_close_cost = (
                            str(out.next_trailing.lowest_close_cost)
                            if out.next_trailing.lowest_close_cost is not None
                            else None
                        )
                        if out.next_trailing.breakeven_armed and not tr_db.breakeven_armed:
                            tr_db.breakeven_armed = True
                            tr_db.breakeven_armed_at_us = now_us
                        if out.next_trailing.trailing_armed and not tr_db.trailing_armed:
                            tr_db.trailing_armed = True
                            tr_db.trailing_armed_at_us = now_us
                        tr_db.last_valid_eval_us = now_us
                        tr_db.updated_at_us = now_us

            confirmed_reason, _cnt = self.confirmer.push(
                activation_id=act.activation_id,
                rule=spec,
                short_book=s_book,
                long_book=l_book,
                outcome=out,
                event_mono_ms=now_mono_ms,
            )
            if confirmed_reason is not None and out.eval_net_cost is not None:
                # Phase 1：嚴格執行 OBSERVE_ONLY 模擬觸發，絕不送出實單 (T25)
                est_lim = step_net_price_ticks(out.eval_net_cost, spec.per_attempt_slippage_ticks, +1)
                trace_id = f"spobs-{uuid.uuid4().hex[:10]}"
                with self.repo.begin_immediate() as sess:
                    a_db = sess.get(SpreadActivationRow, act.activation_id)
                    if a_db is not None and a_db.state in (RuleState.OBSERVE_ARMED.value, RuleState.ARMED.value):
                        a_db.state = RuleState.CONSUMED.value
                        a_db.state_reason = f"OBSERVE_ONLY:{confirmed_reason.value}"
                        a_db.updated_at_us = now_us
                        self.repo.append_audit(
                            event_id=f"ev-{uuid.uuid4().hex[:12]}",
                            trace_id=trace_id,
                            event_type="SPREAD_OBSERVE_TRIGGERED",
                            trading_day=taipei_date(now_utc).isoformat(),
                            actor="system",
                            contract_key=f"{g.short_contract_key}/{g.long_contract_key}",
                            before_after={
                                "spread_id": g.spread_id,
                                "rule_id": spec.rule_id,
                                "trigger_reason": confirmed_reason.value,
                                "eval_net_cost": str(out.eval_net_cost),
                                "hwm_profit_pts": str(out.next_trailing.hwm_profit_pts),
                                "estimated_combo_limit_price": str(est_lim),
                                "outcome": "OBSERVE_ONLY",
                            },
                            reason=f"[OBSERVE 模擬觸發，未送實單] {confirmed_reason.value}",
                            sess=sess,
                        )
                if self.cfg.telegram.notify_on_observe_trigger:
                    self.alerts.raise_alert(
                        severity=AlertSeverity.HIGH,
                        code=f"SPREAD_OBSERVE_{confirmed_reason.value}",
                        contract_key=f"{g.short_contract_key}/{g.long_contract_key}",
                        trace_id=trace_id,
                        message=(
                            f"[OBSERVE 模擬觸發，未送實單] 組合 {g.label} ({g.strategy_type}) x{g.allocated_qty}口 "
                            f"命中 {confirmed_reason.value}！即時平倉淨價={out.eval_net_cost}、"
                            f"預估複式限價={est_lim}、高水位HWM={out.next_trailing.hwm_profit_pts}點、"
                            f"估計毛損益={out.gross_twd} TWD"
                        ),
                        deduplicate=False,
                    )
                events.append(
                    {
                        "spread_id": g.spread_id,
                        "activation_id": act.activation_id,
                        "trigger_reason": confirmed_reason.value,
                        "outcome": "OBSERVE_ONLY",
                        "trace_id": trace_id,
                        "eval_net_cost": str(out.eval_net_cost),
                        "estimated_combo_limit_price": str(est_lim),
                    }
                )
        return events

    # ==================================================================
    # 6. 查詢投影與安全匯出 (供 P02 / P03 / Export YAML)
    # ==================================================================
    def get_spreads_payload(
        self,
        positions: dict[str, PositionItem],
        instruments: dict[str, InstrumentSpec],
        position_details: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        with self.repo.session() as sess:
            groups = sess.scalars(
                select(SpreadGroupRow)
                .where(SpreadGroupRow.account_alias == self.cfg.account_alias)
                .order_by(SpreadGroupRow.created_at_us.desc())
            ).all()
            acts = sess.scalars(
                select(SpreadActivationRow)
                .where(SpreadActivationRow.account_alias == self.cfg.account_alias)
                .order_by(SpreadActivationRow.created_at_us.desc())
            ).all()
            trails = {
                t.activation_id: t
                for t in sess.scalars(select(SpreadTrailingStateRow)).all()
            }
            rules = sess.scalars(
                select(SpreadRuleVersionRow)
                .where(SpreadRuleVersionRow.account_alias == self.cfg.account_alias)
                .order_by(SpreadRuleVersionRow.rule_id.asc(), SpreadRuleVersionRow.version.desc())
            ).all()

        latest_act_by_spread: dict[str, SpreadActivationRow] = {}
        for a in acts:
            if a.spread_id not in latest_act_by_spread:
                latest_act_by_spread[a.spread_id] = a

        latest_rules_by_spread: dict[str, list[dict[str, Any]]] = {}
        seen_rids: set[str] = set()
        for r in rules:
            if r.rule_id in seen_rids:
                continue
            seen_rids.add(r.rule_id)
            latest_rules_by_spread.setdefault(r.spread_id, []).append(
                {
                    "rule_id": r.rule_id,
                    "version": r.version,
                    "rule_hash": r.rule_hash,
                    "spec": json.loads(r.rule_json),
                    "created_at": from_utc_us(r.created_at_us).isoformat(),
                }
            )

        for g in groups:
            basis = self.basis_from_group(g)
            ev = self._latest_eval.get(g.spread_id)
            act = latest_act_by_spread.get(g.spread_id)
            tr = trails.get(act.activation_id) if act else None
            items.append(
                {
                    "spread_id": g.spread_id,
                    "label": g.label,
                    "strategy_type": g.strategy_type,
                    "status": g.status,
                    "status_reason": g.status_reason,
                    "short_contract_key": g.short_contract_key,
                    "long_contract_key": g.long_contract_key,
                    "expiry_date": g.expiry_date,
                    "strike_width": g.strike_width,
                    "allocated_qty": g.allocated_qty,
                    "entry_short_price": g.entry_short_price,
                    "entry_long_price": g.entry_long_price,
                    "entry_net_credit": g.entry_net_credit,
                    "cost_source": g.cost_source,
                    "max_profit_twd": str(basis.max_profit_twd),
                    "max_risk_twd": str(basis.max_risk_twd),
                    "live": {
                        "valid_quote": ev.valid_quote if ev else False,
                        "reject_reason": ev.reject_reason if ev else "NO_EVAL_YET",
                        "eval_net_cost": str(ev.eval_net_cost) if ev and ev.eval_net_cost is not None else None,
                        "net_profit_pts": str(ev.net_profit_pts) if ev and ev.net_profit_pts is not None else None,
                        "profit_pct": str(round(ev.profit_pct, 2)) if ev and ev.profit_pct is not None else None,
                        "gross_twd": str(ev.gross_twd) if ev and ev.gross_twd is not None else None,
                        "dynamic_trigger_cost": str(ev.dynamic_trigger_cost) if ev and ev.dynamic_trigger_cost is not None else None,
                        "short_spread_ticks": ev.short_spread_ticks if ev else None,
                        "long_spread_ticks": ev.long_spread_ticks if ev else None,
                        "combo_spread_ticks": ev.combo_spread_ticks if ev else None,
                        "leg_skew_ms": round(ev.leg_skew_ms, 1) if ev and ev.leg_skew_ms is not None else None,
                    },
                    "trailing": {
                        "hwm_profit_pts": tr.hwm_profit_pts if tr else None,
                        "lowest_close_cost": tr.lowest_close_cost if tr else None,
                        "breakeven_armed": tr.breakeven_armed if tr else False,
                        "trailing_armed": tr.trailing_armed if tr else False,
                    },
                    "latest_activation": {
                        "activation_id": act.activation_id,
                        "rule_id": act.rule_id,
                        "version": act.version,
                        "state": act.state,
                        "state_reason": act.state_reason,
                        "expires_at": from_utc_us(act.expires_at_us).isoformat(),
                    }
                    if act
                    else None,
                    "rules": latest_rules_by_spread.get(g.spread_id, []),
                }
            )

        candidates = self.detect_candidates(positions, instruments, position_details)
        return {
            "items": items,
            "candidates": candidates,
            "allocated_by_position": self.get_allocated_qty_map(),
        }

    def export_spreads_for_yaml(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """匯出所有 ACTIVE 垂直價差組與規則草稿供安全 YAML 備份／跨機還原。"""
        groups_out: list[dict[str, Any]] = []
        rules_out: list[dict[str, Any]] = []
        with self.repo.session() as sess:
            groups = sess.scalars(
                select(SpreadGroupRow).where(
                    SpreadGroupRow.account_alias == self.cfg.account_alias,
                    SpreadGroupRow.status == SpreadStatus.ACTIVE.value,
                )
            ).all()
            for g in groups:
                groups_out.append(
                    {
                        "spread_id": g.spread_id,
                        "label": g.label,
                        "strategy_type": g.strategy_type,
                        "short_contract_key": g.short_contract_key,
                        "long_contract_key": g.long_contract_key,
                        "allocated_qty": g.allocated_qty,
                        "entry_short_price": g.entry_short_price,
                        "entry_long_price": g.entry_long_price,
                        "cost_source": g.cost_source,
                    }
                )
            rules = sess.scalars(
                select(SpreadRuleVersionRow)
                .where(SpreadRuleVersionRow.account_alias == self.cfg.account_alias)
                .order_by(SpreadRuleVersionRow.rule_id.asc(), SpreadRuleVersionRow.version.desc())
            ).all()
            seen: set[str] = set()
            for r in rules:
                if r.rule_id not in seen:
                    seen.add(r.rule_id)
                    d = json.loads(r.rule_json)
                    d["enabled"] = False
                    rules_out.append(d)
        return groups_out, rules_out
