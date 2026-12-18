"""
單一事件處理引擎與背景同步協調器 (GuardEngine — Single Event Processor)。

完全落實 SD 第 1、2、4、5、7 節與驗收案例 T01–T20：
1. **單一事件處理器 + 有界佇列**：
   - 一般事件佇列（行情／定時對帳，上限 5,000）與高優先佇列（委託／成交／停止）。
   - 行情更新採最新值合併 (`latest-by-contract`)；若佇列滿載立即觸發 `halt()` 並發送 `CRITICAL` 告警，絕不靜默丟棄委託或成交事件（T20）。
2. **啟動流程**：
   - 依序：載入驗證設定 -> 單實例鎖（可選） -> 結構化 JSONL 日誌 -> SQLite WAL 與完整性檢查 -> `ExecutionGate.recover_on_startup()` 強制 `halted=True` -> 載入保護群組與規則草稿（不自動啟用！）-> 連線 BrokerAdapter -> 初次全量拉取契約、部位、保證金、委託 -> 啟動背景事件迴圈與輪詢執行緒。
3. **盤中核心循環**：
   - 收到行情更新 -> 更新快取 -> 評估所有 `ARMED` 規則 -> 通過防抖 (`RuleConfirmationTracker`) 後依分類決定告警或呼叫 `ExecutionGate.execute_confirmed_trigger()` -> 推送 WebSocket 事件。
   - 收到委託／成交回報 -> 高優先進入事件處理器 -> `ExecutionGate.on_order_update()` / `on_fill_event()` -> 推送 WebSocket 事件。
   - 定期輪詢部位 (`position_poll_ms`)、保證金 (`margin_poll_ms`)、寫入心跳 (`2s`)、處理告警外送重試，以及 REPLAY 展示行情跳動。
4. **帳戶風控告警 (SA FR01 & FR04)**：
   - 檢查最低可用保證金、風險指標下限（僅 verified 時評估）、單日帳戶累計虧損 `E_now - E0 - (D_now - D0)`（僅 E0/D0 可驗時評估）；只發告警、絕不啟動全帳戶平倉。
"""

from __future__ import annotations

import asyncio
import json
import math
import queue
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from shioaji_guard.adapters.factory import create_broker_adapter
from shioaji_guard.adapters.protocol import BrokerAdapter
from shioaji_guard.adapters.replay_adapter import ReplayBrokerAdapter
from shioaji_guard.audit.notifier import AlertService
from shioaji_guard.audit.telegram import TelegramNotifier
from shioaji_guard.bootstrap.config import GuardConfig, export_safe_rules_yaml
from shioaji_guard.bootstrap.lock import MultiInstanceGuardLock
from shioaji_guard.bootstrap.logging_setup import GuardLogger, setup_guard_logging
from shioaji_guard.db.models import (
    ActivationRow,
    AlertOutboxRow,
    AuditEventRow,
    BrokerOrderRow,
    CloseIntentRow,
    FillRow,
    GroupMemberRow,
    ProtectionGroupRow,
    RuleTrailingStateRow,
    RuleVersionRow,
)
from shioaji_guard.db.repository import GuardRepository
from shioaji_guard.domain.clock import Clock, SystemClock, from_utc_us, taipei_date, to_utc_us
from shioaji_guard.domain.enums import (
    AlertSeverity,
    Classification,
    DataStatus,
    EnvironmentMode,
    IntentState,
    RuleState,
    Side,
)
from shioaji_guard.domain.models import (
    BookQuote,
    BrokerOrderInfo,
    EvaluationBasis,
    FillEvent,
    MarginSnapshot,
    RealizedPnlItem,
    RuleTrailingSnapshot,
    make_position_key,
)
from shioaji_guard.execution.manager import ExecutionGate
from shioaji_guard.portfolio.calendar import ExchangeCalendar, build_taifex_exchange_calendar
from shioaji_guard.portfolio.spread_manager import SpreadManager
from shioaji_guard.portfolio.tracker import PortfolioTracker
from shioaji_guard.valuation.rules import RuleConfirmationTracker, evaluate_rule


@dataclass(slots=True)
class _EngineEvent:
    kind: str  # QUOTE | ORDER | FILL | DISCONNECT | POLL_POSITIONS | POLL_MARGIN | RECONCILE
    payload: Any
    enqueued_monotonic: float


class WebSocketHub:
    """管理所有已連線之 WebSocket 客戶端，負責發送單調遞增 `seq` 事件與 2 秒心跳。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._subscribers: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = {}

    def register(self, loop: asyncio.AbstractEventLoop) -> tuple[str, asyncio.Queue[dict[str, Any]]]:
        sub_id = f"ws-{uuid.uuid4().hex[:10]}"
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        with self._lock:
            self._subscribers[sub_id] = (loop, q)
        return sub_id, q

    def unregister(self, sub_id: str) -> None:
        with self._lock:
            self._subscribers.pop(sub_id, None)

    def broadcast(self, event_type: str, data: dict[str, Any]) -> int:
        with self._lock:
            self._seq += 1
            seq = self._seq
            msg = {
                "seq": seq,
                "type": event_type,
                "ts": datetime.now(timezone.utc).isoformat(),
                "data": data,
            }
            targets = list(self._subscribers.items())

        for sub_id, (loop, q) in targets:
            def _put(target_q: asyncio.Queue[dict[str, Any]] = q, payload: dict[str, Any] = msg) -> None:
                if target_q.full():
                    try:
                        target_q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    target_q.put_nowait(payload)
                except asyncio.QueueFull:
                    pass

            try:
                if not loop.is_closed():
                    loop.call_soon_threadsafe(_put)
            except Exception:
                self.unregister(sub_id)
        return seq


class GuardEngine:
    """永豐期權帳務與自動平倉系統核心引擎。"""

    def __init__(
        self,
        cfg: GuardConfig,
        *,
        adapter: BrokerAdapter | None = None,
        clock: Clock | None = None,
        calendar: ExchangeCalendar | None = None,
        use_instance_lock: bool = True,
        enable_replay_ticker: bool = False,
        max_queue_size: int = 5000,
    ) -> None:
        self.cfg = cfg
        self.clock = clock or SystemClock()
        self.calendar = calendar or build_taifex_exchange_calendar()
        self.enable_replay_ticker = enable_replay_ticker and cfg.environment == EnvironmentMode.REPLAY

        self._inst_cfg = cfg.resolved_instance()
        service_log_name = f"app_{self._inst_cfg.instance_id}" if cfg.instance is not None else "app"

        # 1. 結構化 JSONL 日誌（依 ./LOGS/YYYY-MM-DD/<service>.jsonl 整理）
        self.logger: GuardLogger = setup_guard_logging(
            log_dir=cfg.logging.dir,
            service=service_log_name,
            mode=cfg.environment.value,
            level=cfg.logging.level,
            rotate_daily=cfg.logging.rotate_daily,
            compress=cfg.logging.compress,
            clock=self.clock,
        )

        # 2. v3.0 多實例三層互斥鎖（實例鎖 + SQLite DB 鎖 + 本機綁定 Port 鎖，防共用衝突 T34）
        self._instance_lock: MultiInstanceGuardLock | None = (
            MultiInstanceGuardLock(
                instance_lock_path=cfg.lock_path(),
                db_lock_path=cfg.db_lock_path(),
                port_lock_path=cfg.port_lock_path(),
            )
            if use_instance_lock
            else None
        )

        # 3. 資料庫與完整性檢查
        self.repo = GuardRepository(
            db_path=cfg.db_path(),
            environment=cfg.environment.value,
            account_alias=cfg.account_alias,
            config_version=cfg.config_version_hash(),
            min_free_mib=cfg.storage.min_free_mib,
            clock=self.clock,
        )

        # 4. Broker Adapter 延遲匯入工廠（sinopac / kgi / replay 依設定隔離載入）
        if adapter is not None:
            self.adapter = adapter
        else:
            self.adapter = create_broker_adapter(cfg, clock=self.clock, logger=self.logger)

        caps = self.adapter.capabilities
        # 5. 領域管理器
        self.tracker = PortfolioTracker(account_alias=cfg.account_alias)
        self.telegram = TelegramNotifier()
        self.alerts = AlertService(
            repo=self.repo,
            account_alias=cfg.account_alias,
            channels=cfg.alerts.notification_channels,
            environment_name=cfg.environment.value,
            broker_label=caps.broker_label,
            instance_name=f"{self._inst_cfg.display_name} ({self._inst_cfg.instance_id})",
            telegram_config=cfg.telegram,
            telegram_notifier=self.telegram,
            clock=self.clock,
            logger=self.logger,
        )
        self.gate = ExecutionGate(
            cfg=cfg,
            repo=self.repo,
            adapter=self.adapter,
            tracker=self.tracker,
            calendar=self.calendar,
            alerts=self.alerts,
            clock=self.clock,
            logger=self.logger,
        )
        self.spreads = SpreadManager(
            cfg=cfg,
            repo=self.repo,
            tracker=self.tracker,
            calendar=self.calendar,
            alerts=self.alerts,
            clock=self.clock,
            logger=self.logger,
        )
        self.confirmer = RuleConfirmationTracker()
        self.ws_hub = WebSocketHub()

        # 6. 單一事件處理器佇列（高優先給委託／成交，一般給行情／輪詢）
        self._max_queue_size = max_queue_size
        self._high_q: queue.Queue[_EngineEvent] = queue.Queue(maxsize=max_queue_size)
        self._normal_q: queue.Queue[_EngineEvent] = queue.Queue(maxsize=max_queue_size)
        self._latest_pending_quotes: dict[str, BookQuote] = {}
        self._quote_merge_lock = threading.Lock()
        self._wake_event = threading.Event()

        # 7. 帳務與延遲遙測狀態
        self._margin_status: DataStatus = DataStatus.STALE
        self._margin_snapshot: MarginSnapshot | None = None
        self._margin_error: str | None = None
        self._realized_cache: list[RealizedPnlItem] = []
        self._realized_status: DataStatus = DataStatus.STALE
        self._broker_orders_cache: list[BrokerOrderInfo] = []
        self._e0_equity: Decimal | None = None
        self._d0_net_transfer: Decimal | None = None
        self._baseline_trading_day: str | None = None
        self._eval_latencies_ms: list[float] = []
        self._started_at: datetime | None = None

        # 8. 背景執行緒管理
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []
        self._running = False

    # ==================================================================
    # 生命週期：啟動與安全停止
    # ==================================================================
    def start(self, *, start_background_threads: bool = True) -> dict[str, Any]:
        """完整啟動流程：互斥鎖 -> DB 完整性 -> 強制 halted -> 連線並全量對帳。"""
        if self._running:
            return {"status": "already_running"}

        if self._instance_lock is not None:
            self._instance_lock.acquire()

        ok, msg = self.repo.check_integrity()
        if not ok:
            self.logger.error("engine", "DB_INTEGRITY_FAILED", f"SQLite 完整性檢查失敗：{msg}")
            raise RuntimeError(f"SQLite 資料庫損毀，禁止啟動：{msg}")

        # 啟動預設停單與未結意圖恢復 (T14)
        recovery = self.gate.recover_on_startup()
        self.repo.update_heartbeat(self.clock.now_utc())
        self._started_at = self.clock.now_utc()

        # 載入設定檔內之保護群組與初始規則草稿（絕不自動啟用！）
        self._seed_config_groups_and_rules()

        # 綁定回呼並連線券商
        self.adapter.set_callbacks(
            on_quote=self._on_adapter_quote,
            on_order=self._on_adapter_order,
            on_fill=self._on_adapter_fill,
            on_disconnect=self._on_adapter_disconnect,
        )
        acct = self.adapter.connect()
        self.alerts.set_account_mask(acct.masked_account_id)
        self.logger.info(
            "engine",
            "ENGINE_CONNECTED",
            f"已連線環境 {self.cfg.environment.value}，帳戶 {acct.alias} ({acct.masked_account_id})，signed={acct.signed}",
            details={"environment": self.cfg.environment.value, "account_alias": acct.alias},
        )

        # 初次拉取契約規格、部位、保證金、委託與已實現損益
        instruments = self.adapter.fetch_instruments(self.clock.now_utc())
        self.gate.set_instruments(instruments)
        self.sync_positions(reason="STARTUP_SYNC")
        self.sync_margin()
        self.sync_orders_and_realized()

        # 若為 REPLAY 展示模式，先推送一組初始報價讓畫面即時顯示估值
        if isinstance(self.adapter, ReplayBrokerAdapter) and self.cfg.environment == EnvironmentMode.REPLAY:
            self._seed_replay_initial_quotes()

        # 訂閱目前部位契約行情
        self._refresh_subscriptions()

        self._running = True
        self._stop_event.clear()

        if start_background_threads:
            self._spawn_threads()

        return {
            "status": "started",
            "environment": self.cfg.environment.value,
            "account_alias": acct.alias,
            "masked_account_id": acct.masked_account_id,
            "recovery": recovery,
        }

    def _seed_replay_initial_quotes(self) -> None:
        now = self.clock.now_utc()
        mono = self.clock.monotonic_ms()
        for idx, p in enumerate(self.tracker.positions.values(), start=1):
            ref_px = p.last_price or p.avg_price
            spread = Decimal("1") if ref_px >= Decimal("500") else Decimal("2")
            q = BookQuote(
                quote_id=f"init-q-{idx}",
                contract_key=p.contract_key,
                bid=max(Decimal("1"), ref_px - spread),
                bid_qty=10,
                ask=ref_px + spread,
                ask_qty=10,
                last_price=ref_px,
                exchange_ts=now,
                received_at=now,
                received_mono_ms=mono,
                seq=0,
            )
            self.gate.update_quote_cache(q)

    def stop(self) -> None:
        """優雅停機：停止背景執行緒、停訂並登出券商、釋放單實例鎖。"""
        if not self._running:
            return
        self._stop_event.set()
        self._wake_event.set()
        for t in self._threads:
            t.join(timeout=3.0)
        self._threads.clear()
        try:
            self.adapter.disconnect()
        except Exception as exc:
            self.logger.warning("engine", "DISCONNECT_ERROR", f"斷線時發生非致命錯誤：{exc}")
        if self._instance_lock is not None:
            self._instance_lock.release()
        self._running = False
        self.logger.info("engine", "ENGINE_STOPPED", "系統核心引擎已安全停止")

    def _seed_config_groups_and_rules(self) -> None:
        """將設定檔內的保護群組與規則版本寫入 DB（已存在則略過，且絕不自動啟用）。"""
        now_us = to_utc_us(self.clock.now_utc())
        for grp in self.cfg.groups:
            members = [(m.contract_key, m.side) for m in grp.members]
            self.tracker.register_group(grp.id, grp.purpose, members)
            with self.repo.begin_immediate() as sess:
                existing = sess.get(ProtectionGroupRow, grp.id)
                if existing is None:
                    sess.add(
                        ProtectionGroupRow(
                            group_id=grp.id,
                            account_alias=self.cfg.account_alias,
                            purpose=grp.purpose,
                            active=True,
                            created_at_us=now_us,
                        )
                    )
                    for ck, sd in members:
                        pk = make_position_key(self.cfg.account_alias, ck, sd)
                        sess.add(
                            GroupMemberRow(
                                group_id=grp.id,
                                position_key=pk,
                                epoch=1,
                                active=True,
                            )
                        )

        for r in self.cfg.rules:
            with self.repo.session() as sess:
                exists = sess.scalars(
                    select(RuleVersionRow).where(RuleVersionRow.rule_id == r.id)
                ).first()
            if exists is None:
                d = r.model_dump(mode="json")
                d["enabled"] = False  # 啟動載入永遠只存草稿，絕不自動啟用
                self.gate.save_rule_version(d, actor="config_loader")

    def _spawn_threads(self) -> None:
        workers = [
            threading.Thread(target=self._event_loop, name="guard-event-loop", daemon=True),
            threading.Thread(target=self._poll_loop, name="guard-poll-loop", daemon=True),
            threading.Thread(target=self._heartbeat_loop, name="guard-heartbeat-loop", daemon=True),
        ]
        if self.enable_replay_ticker and isinstance(self.adapter, ReplayBrokerAdapter):
            workers.append(
                threading.Thread(target=self._replay_ticker_loop, name="guard-replay-ticker", daemon=True)
            )
        for t in workers:
            t.start()
        self._threads = workers

    # ==================================================================
    # 佇列投遞與背壓保護 (T20)
    # ==================================================================
    def enqueue_event(self, kind: str, payload: Any, *, high_priority: bool = False) -> bool:
        """
        投遞事件至單一事件處理器：
        - 行情事件採 `latest-by-contract` 合併（避免舊報價堆積）。
        - 若佇列滿載立即觸發停單並發送 CRITICAL 告警，絕不靜默丟棄委託／成交。
        """
        if kind == "QUOTE" and isinstance(payload, BookQuote):
            with self._quote_merge_lock:
                already_queued = payload.contract_key in self._latest_pending_quotes
                self._latest_pending_quotes[payload.contract_key] = payload
            if already_queued:
                self._wake_event.set()
                return True

        ev = _EngineEvent(kind=kind, payload=payload, enqueued_monotonic=time.monotonic())
        target_q = self._high_q if high_priority else self._normal_q
        try:
            target_q.put_nowait(ev)
            self._wake_event.set()
            return True
        except queue.Full:
            self.logger.error(
                "engine",
                "EVENT_QUEUE_OVERFLOW",
                f"事件佇列滿載（kind={kind}, high={high_priority}），立即停單保護！",
            )
            self.alerts.raise_alert(
                severity=AlertSeverity.CRITICAL,
                code="EVENT_QUEUE_OVERFLOW",
                message=f"事件佇列滿載 ({kind})，已觸發緊急停單以防靜默漏事件",
                deduplicate=False,
            )
            self.gate.halt(cancel_owned=False, reason=f"EVENT_QUEUE_OVERFLOW:{kind}", actor="system")
            return False

    def _on_adapter_quote(self, quote: BookQuote) -> None:
        self.enqueue_event("QUOTE", quote, high_priority=False)

    def _on_adapter_order(self, info: BrokerOrderInfo) -> None:
        self.enqueue_event("ORDER", info, high_priority=True)

    def _on_adapter_fill(self, fill: FillEvent) -> None:
        self.enqueue_event("FILL", fill, high_priority=True)

    def _on_adapter_disconnect(self, reason: str) -> None:
        self.enqueue_event("DISCONNECT", reason, high_priority=True)

    # ==================================================================
    # 單一事件處理器主迴圈
    # ==================================================================
    def _event_loop(self) -> None:
        while not self._stop_event.is_set():
            processed = self.process_next_event()
            if not processed:
                self._wake_event.wait(timeout=0.1)
                self._wake_event.clear()

    def process_next_event(self) -> bool:
        """同步處理佇列中的下一筆事件（高優先優先於一般事件）；供背景執行緒與測試使用。"""
        ev: _EngineEvent | None = None
        try:
            ev = self._high_q.get_nowait()
        except queue.Empty:
            try:
                ev = self._normal_q.get_nowait()
            except queue.Empty:
                return False

        try:
            if ev.kind == "QUOTE":
                ck = ev.payload.contract_key
                with self._quote_merge_lock:
                    latest = self._latest_pending_quotes.pop(ck, ev.payload)
                self.handle_quote(latest)
            elif ev.kind == "ORDER":
                self.handle_order_update(ev.payload)
            elif ev.kind == "FILL":
                self.handle_fill_event(ev.payload)
            elif ev.kind == "DISCONNECT":
                self.handle_disconnect(str(ev.payload))
            elif ev.kind == "POLL_POSITIONS":
                self.sync_positions(reason="PERIODIC_POLL")
            elif ev.kind == "POLL_MARGIN":
                self.sync_margin()
            elif ev.kind == "POLL_REALIZED":
                self.sync_orders_and_realized()
            elif ev.kind == "RECONCILE":
                self.reconcile_all(trace_id=str(ev.payload))
        except Exception as exc:
            self.logger.error("engine", "EVENT_PROCESS_ERROR", f"處理事件 {ev.kind} 例外：{exc}")
        return True

    def drain_events(self) -> int:
        """供測試或離線重播一次把所有已入列事件處理完畢。"""
        cnt = 0
        while self.process_next_event():
            cnt += 1
        return cnt

    # ==================================================================
    # 核心事件處理邏輯
    # ==================================================================
    def handle_quote(self, quote: BookQuote) -> list[dict[str, Any]]:
        """
        處理單筆行情更新：
        1. 更新快取並檢查所有對應此契約的 `ARMED` 規則。
        2. 執行純 Decimal 規則評估 (`evaluate_rule`) + 防抖確認 (`RuleConfirmationTracker.push`)。
        3. 若通過防抖：
           - `INDEPENDENT` -> 進入 `ExecutionGate.execute_confirmed_trigger()`。
           - `GROUPED` -> 僅發出告警，絕不送單！
        4. 記錄評估延遲並廣播 WebSocket 行情事件。
        """
        t0 = time.perf_counter()
        self.gate.update_quote_cache(quote)
        now_utc = self.clock.now_utc()
        now_mono_ms = self.clock.monotonic_ms()
        results: list[dict[str, Any]] = []

        # 若部位資料過期或異常，或非正常交易時段，則暫停自動平倉觸發
        cal = self.calendar.lookup(now_utc)
        pos_stale = self.tracker.status != DataStatus.OK or self.tracker.is_stale(now_utc, self.cfg.poll.position_stale_ms)

        with self.repo.session() as sess:
            armed_acts = sess.scalars(
                select(ActivationRow).where(
                    ActivationRow.state.in_((RuleState.ARMED.value, RuleState.OBSERVE_ARMED.value))
                )
            ).all()
            rule_rows: dict[tuple[str, int], RuleVersionRow] = {}
            tr_rows: dict[str, RuleTrailingSnapshot] = {}
            for act in armed_acts:
                r = sess.get(RuleVersionRow, (act.rule_id, act.version))
                if r is not None:
                    rule_rows[(act.rule_id, act.version)] = r
                tr = sess.get(RuleTrailingStateRow, act.activation_id)
                if tr is not None:
                    tr_rows[act.activation_id] = RuleTrailingSnapshot(
                        hwm_profit_pts=Decimal(tr.hwm_profit_pts) if tr.hwm_profit_pts is not None else None,
                        hwm_eval_price=Decimal(tr.hwm_eval_price) if tr.hwm_eval_price is not None else None,
                        breakeven_armed=bool(tr.breakeven_armed),
                        trailing_armed=bool(tr.trailing_armed),
                    )

        for act in armed_acts:
            r_row = rule_rows.get((act.rule_id, act.version))
            if r_row is None:
                continue
            spec = self.gate.rule_spec_from_row(r_row)
            if spec.contract_key != quote.contract_key:
                continue
            pos = self.tracker.get_position(act.position_key)
            inst = self.gate.get_instrument(quote.contract_key)
            if pos is None or inst is None:
                continue
            if pos_stale or not cal.tradable or cal.session_kind != spec.session:
                self.confirmer.reset(spec.rule_id)
                continue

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
            prev_tr = tr_rows.get(act.activation_id, RuleTrailingSnapshot())
            outcome = evaluate_rule(
                spec,
                basis,
                quote,
                now_utc=now_utc,
                instrument=inst,
                now_mono_ms=now_mono_ms,
                trailing=prev_tr if spec.has_trailing else None,
            )

            # 期貨移動停損停利：僅於有效五檔報價時將新 HWM 與啟動旗標硬持久化至 SQLite
            if spec.has_trailing and outcome.valid_quote and outcome.next_trailing is not None:
                nt = outcome.next_trailing
                if nt != prev_tr:
                    now_us = to_utc_us(now_utc)
                    with self.repo.begin_immediate() as sess:
                        tr_db = sess.get(RuleTrailingStateRow, act.activation_id)
                        if tr_db is None:
                            tr_db = RuleTrailingStateRow(
                                activation_id=act.activation_id,
                                position_key=act.position_key,
                                updated_at_us=now_us,
                            )
                            sess.add(tr_db)
                        tr_db.hwm_profit_pts = str(nt.hwm_profit_pts) if nt.hwm_profit_pts is not None else None
                        tr_db.hwm_eval_price = str(nt.hwm_eval_price) if nt.hwm_eval_price is not None else None
                        if nt.breakeven_armed and not tr_db.breakeven_armed:
                            tr_db.breakeven_armed = True
                            tr_db.breakeven_armed_at_us = now_us
                        if nt.trailing_armed and not tr_db.trailing_armed:
                            tr_db.trailing_armed = True
                            tr_db.trailing_armed_at_us = now_us
                        tr_db.last_valid_eval_us = now_us
                        tr_db.updated_at_us = now_us

            confirmed_hit, locked_quote, _cnt = self.confirmer.push(
                rule=spec,
                book=quote,
                outcome=outcome,
                event_mono_ms=now_mono_ms,
            )

            if confirmed_hit is not None and locked_quote is not None:
                if act.state == RuleState.OBSERVE_ARMED.value or self.cfg.environment == EnvironmentMode.OBSERVE:
                    obs_res = self.gate.record_observe_trigger(
                        activation_id=act.activation_id,
                        hit_side=confirmed_hit,
                        trigger_quote=locked_quote,
                        outcome=outcome,
                    )
                    if obs_res:
                        results.append(obs_res)
                elif pos.classification == Classification.GROUPED or spec.classification == Classification.GROUPED:
                    self.alerts.raise_alert(
                        severity=AlertSeverity.HIGH,
                        code="GROUPED_RULE_ALERT",
                        contract_key=pos.contract_key,
                        message=(
                            f"保護群組部位 {pos.contract_key} 觸及 {confirmed_hit} 告警門檻（只告警不自動平倉）"
                        ),
                    )
                    results.append({"activation_id": act.activation_id, "action": "GROUP_ALERT_ONLY", "hit": confirmed_hit})
                else:
                    intent = self.gate.execute_confirmed_trigger(
                        activation_id=act.activation_id,
                        hit_side=confirmed_hit,
                        trigger_quote=locked_quote,
                    )
                    results.append(
                        {
                            "activation_id": act.activation_id,
                            "action": "TRIGGER_EXECUTED",
                            "hit": confirmed_hit,
                            "intent_id": intent.intent_id if intent else None,
                            "intent_state": intent.state if intent else None,
                        }
                    )

        # v2.0 Phase 1：垂直價差雙腳即時評估、HWM 持久化與 OBSERVE 模擬觸發
        spread_events = self.spreads.on_quote_update(
            contract_key=quote.contract_key,
            quotes=self.gate._latest_quotes,
            instruments=self.gate._instruments,
            now_utc=now_utc,
            now_mono_ms=now_mono_ms,
            pos_stale=pos_stale,
        )
        for sev in spread_events:
            self.ws_hub.broadcast("SPREAD_TRIGGERED", sev)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self._eval_latencies_ms.append(elapsed_ms)
        if len(self._eval_latencies_ms) > 2000:
            self._eval_latencies_ms = self._eval_latencies_ms[-1000:]

        self.ws_hub.broadcast(
            "QUOTE_UPDATE",
            {
                "contract_key": quote.contract_key,
                "bid": str(quote.bid) if quote.bid is not None else None,
                "ask": str(quote.ask) if quote.ask is not None else None,
                "last_price": str(quote.last_price) if quote.last_price is not None else None,
                "triggers": results,
            },
        )
        return results

    def handle_order_update(self, info: BrokerOrderInfo) -> None:
        self.gate.on_order_update(info)
        self.ws_hub.broadcast(
            "ORDER_UPDATE",
            {
                "broker_key": info.broker_key,
                "contract_key": info.contract_key,
                "status": info.status,
                "filled_qty": info.filled_qty,
                "remaining_qty": info.remaining_qty,
            },
        )

    def handle_fill_event(self, fill: FillEvent) -> None:
        self.gate.on_fill_event(fill)
        self.ws_hub.broadcast(
            "FILL_EVENT",
            {
                "broker_key": fill.broker_key,
                "deal_id": fill.deal_id,
                "qty": fill.qty,
                "price": str(fill.price),
            },
        )

    def handle_disconnect(self, reason: str) -> None:
        now_utc = self.clock.now_utc()
        self.logger.warning("engine", "BROKER_DISCONNECTED", f"偵測到券商行情／交易連線中斷：{reason}")
        self.alerts.raise_alert(
            severity=AlertSeverity.HIGH,
            code="BROKER_DISCONNECTED",
            message=f"券商連線中斷（{reason}），資料將標示過期並暫停自動平倉，等待重連與全量對帳",
        )
        self.tracker.mark_query_failed(f"DISCONNECTED:{reason}", now_utc)
        self._margin_status = DataStatus.ERROR
        self._margin_error = f"DISCONNECTED:{reason}"
        self.ws_hub.broadcast("BROKER_DISCONNECTED", {"reason": reason})

    # ==================================================================
    # 全量同步：部位、保證金、委託與已實現損益
    # ==================================================================
    def sync_positions(self, reason: str = "POLL") -> dict[str, Any]:
        """全量查詢部位，嚴格區分 EMPTY 與 ERROR/STALE (T03)，異動即時失效舊授權 (T11)。"""
        now_utc = self.clock.now_utc()
        req_id = f"pos-{uuid.uuid4().hex[:10]}"
        try:
            raw_positions = self.adapter.fetch_positions(req_id)
            diff = self.tracker.apply_snapshot(
                batch_id=req_id,
                raw_items=raw_positions,
                received_at=now_utc,
            )

            if diff.invalidated_keys:
                cnt = self.gate.invalidate_activations_for_positions(
                    diff.invalidated_keys,
                    reason=f"POSITION_CHANGED:{reason}",
                )
                self.logger.warning(
                    "portfolio",
                    "POSITION_CHANGED_INVALIDATED",
                    f"部位異動使 {cnt} 筆規則授權自動失效：{diff.external_changes}",
                )
                self.alerts.raise_alert(
                    severity=AlertSeverity.HIGH,
                    code="EXTERNAL_POSITION_CHANGE",
                    message=f"偵測到部位變動（{'; '.join(diff.external_changes)}），相關規則授權已自動失效",
                    deduplicate=False,
                )
                # 部位減少或歸零平倉時，自動排入已實現損益與委託重整
                if self._threads:
                    self.enqueue_event("POLL_REALIZED", None)

            if diff.newly_detected_keys:
                self.alerts.raise_alert(
                    severity=AlertSeverity.WARNING,
                    code="UNCLASSIFIED_POSITION_DETECTED",
                    message=f"偵測到 {len(diff.newly_detected_keys)} 筆新開倉部位（預設未分類／未保護，需先分類）",
                    deduplicate=True,
                )

            # v2.0 Phase 1：多組垂直價差硬持久化重綁與斷腳／口數衝突核對 (T33)
            self.spreads.reconcile_spread_bindings(
                self.tracker.positions,
                self.tracker.status,
                is_startup=(reason == "STARTUP_SYNC"),
            )

            self._refresh_subscriptions()
            self.ws_hub.broadcast(
                "POSITIONS_SYNCED",
                {"status": diff.status.value, "count": len(diff.positions), "batch_id": req_id},
            )
            return {"ok": True, "status": diff.status.value, "count": len(diff.positions)}
        except Exception as exc:
            self.tracker.mark_query_failed(str(exc), now_utc)
            self.logger.error("portfolio", "POSITION_SYNC_ERROR", f"部位查詢失敗（保留前值並標記錯誤）：{exc}")
            self.alerts.raise_alert(
                severity=AlertSeverity.HIGH,
                code="POSITION_QUERY_FAILED",
                message=f"部位查詢逾時或失敗（絕不視為空倉）：{exc}",
            )
            return {"ok": False, "status": self.tracker.status.value, "error": str(exc)}

    def sync_margin(self) -> dict[str, Any]:
        """查詢保證金並檢查帳戶風控門檻 (SA FR01 / FR04)。"""
        req_id = f"mgn-{uuid.uuid4().hex[:10]}"
        try:
            snap = self.adapter.fetch_margin(req_id)
            self._margin_snapshot = snap
            self._margin_status = snap.status
            self._margin_error = None
            self._evaluate_account_risk_alerts(snap)
            self.ws_hub.broadcast(
                "MARGIN_SYNCED",
                {
                    "status": snap.status.value,
                    "equity": str(snap.equity) if snap.equity is not None else None,
                    "available_margin": str(snap.available_margin) if snap.available_margin is not None else None,
                    "risk_indicator": str(snap.risk_indicator) if snap.risk_indicator is not None else None,
                },
            )
            return {"ok": True, "status": snap.status.value}
        except Exception as exc:
            self._margin_status = DataStatus.ERROR
            self._margin_error = str(exc)
            self.logger.error("portfolio", "MARGIN_SYNC_ERROR", f"保證金查詢失敗：{exc}")
            return {"ok": False, "status": "ERROR", "error": str(exc)}

    def _evaluate_account_risk_alerts(self, snap: MarginSnapshot) -> None:
        """
        依 SA FR01 & FR04 評估帳戶層級風控門檻：
        - 最低可用保證金
        - 風險指標下限（僅 verified 時評估）
        - 單日帳戶累計虧損：`E_now - E0 - (D_now - D0)`（僅 E0/D0 可驗證時評估）
        僅發告警，絕不觸發全帳戶平倉。
        """
        td = (
            cal_td.isoformat()
            if (cal_td := self.calendar.lookup(self.clock.now_utc()).trading_day) is not None
            else taipei_date(self.clock.now_utc()).isoformat()
        )
        if self._baseline_trading_day != td:
            self._baseline_trading_day = td
            self._e0_equity = snap.equity
            self._d0_net_transfer = snap.deposit_withdrawal

        a_cfg = self.cfg.alerts
        if a_cfg.min_available_margin_twd and snap.available_margin is not None:
            th = Decimal(a_cfg.min_available_margin_twd)
            if snap.available_margin < th:
                self.alerts.raise_alert(
                    severity=AlertSeverity.HIGH,
                    code="LOW_AVAILABLE_MARGIN",
                    message=f"可用保證金 {snap.available_margin} TWD 低於門檻 {th} TWD（僅告警）",
                )

        if a_cfg.min_risk_indicator_pct and snap.risk_indicator_unit_verified and snap.risk_indicator is not None:
            th = Decimal(a_cfg.min_risk_indicator_pct)
            if snap.risk_indicator < th:
                self.alerts.raise_alert(
                    severity=AlertSeverity.CRITICAL,
                    code="LOW_RISK_INDICATOR",
                    message=f"維持率／風險指標 {snap.risk_indicator}% 低於門檻 {th}%（僅告警）",
                )

        if (
            a_cfg.account_loss_twd
            and snap.equity is not None
            and self._e0_equity is not None
            and snap.deposit_withdrawal is not None
            and self._d0_net_transfer is not None
        ):
            net_pnl = snap.equity - self._e0_equity - (snap.deposit_withdrawal - self._d0_net_transfer)
            loss_limit = Decimal(a_cfg.account_loss_twd)
            if net_pnl <= -loss_limit:
                self.alerts.raise_alert(
                    severity=AlertSeverity.CRITICAL,
                    code="ACCOUNT_DAILY_LOSS_ALERT",
                    message=f"單日帳戶累計虧損達 {net_pnl} TWD（超過門檻 -{loss_limit} TWD，僅告警）",
                )

    def sync_orders_and_realized(self) -> None:
        try:
            self._broker_orders_cache = self.adapter.fetch_orders()
        except Exception as exc:
            self.logger.warning("portfolio", "ORDERS_SYNC_ERROR", f"委託清單查詢失敗：{exc}")
        try:
            today = taipei_date(self.clock.now_utc())
            self._realized_cache = self.adapter.fetch_realized_pnl(today - timedelta(days=30), today)
            self._realized_status = DataStatus.OK
        except Exception as exc:
            self._realized_status = DataStatus.ERROR
            self.logger.warning("portfolio", "REALIZED_SYNC_ERROR", f"已實現損益查詢失敗：{exc}")

    def reconcile_all(self, trace_id: str | None = None) -> dict[str, Any]:
        """唯讀對帳入口（對應 `POST /api/v1/reconcile`）：拉取最新部位、保證金、委託並核對未結意圖。"""
        tid = trace_id or f"rec-{uuid.uuid4().hex[:10]}"
        pos_res = self.sync_positions(reason=f"RECONCILE:{tid}")
        mgn_res = self.sync_margin()
        self.sync_orders_and_realized()

        reconciled_ids: list[str] = []
        with self.repo.session() as sess:
            pending = sess.scalars(
                select(CloseIntentRow).where(
                    CloseIntentRow.state.in_(
                        (
                            IntentState.DISPATCHING.value,
                            IntentState.ACK.value,
                            IntentState.PARTIAL.value,
                            IntentState.CANCEL_PENDING.value,
                            IntentState.UNKNOWN.value,
                            IntentState.RECONCILING.value,
                        )
                    )
                )
            ).all()
            pending_ids = [it.intent_id for it in pending]

        for iid in pending_ids:
            self.gate.reconcile_intent(iid)
            reconciled_ids.append(iid)

        self.logger.info(
            "engine",
            "RECONCILE_COMPLETED",
            f"完成全量唯讀對帳 trace_id={tid}，核對未結意圖 {len(reconciled_ids)} 筆",
            trace_id=tid,
        )
        return {
            "trace_id": tid,
            "positions": pos_res,
            "margin": mgn_res,
            "reconciled_intents": reconciled_ids,
        }

    def _refresh_subscriptions(self) -> None:
        contract_keys = {p.contract_key for p in self.tracker.positions.values()}
        if contract_keys:
            try:
                self.adapter.subscribe_contracts(contract_keys)
            except Exception as exc:
                self.logger.warning("engine", "SUBSCRIPTION_SYNC_ERROR", f"行情訂閱同步失敗：{exc}")

    # ==================================================================
    # 背景執行緒：定時輪詢、心跳寫入與 REPLAY 模擬跳動
    # ==================================================================
    def _poll_loop(self) -> None:
        last_pos = 0.0
        last_mgn = 0.0
        last_realized = 0.0
        last_alert_retry = 0.0
        pos_interval = self.cfg.poll.position_poll_ms / 1000.0
        mgn_interval = self.cfg.poll.margin_poll_ms / 1000.0

        while not self._stop_event.is_set():
            now = time.monotonic()
            if now - last_pos >= pos_interval:
                last_pos = now
                self.enqueue_event("POLL_POSITIONS", None)
            if now - last_mgn >= mgn_interval:
                last_mgn = now
                self.enqueue_event("POLL_MARGIN", None)
            if now - last_realized >= 60.0:
                last_realized = now
                self.enqueue_event("POLL_REALIZED", None)
            if now - last_alert_retry >= 10.0:
                last_alert_retry = now
                try:
                    self.alerts.process_outbox(self.clock.now_utc())
                except Exception:
                    pass
            self._stop_event.wait(timeout=0.5)

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.is_set():
            now_utc = self.clock.now_utc()
            try:
                self.repo.update_heartbeat(now_utc)
            except Exception as exc:
                self.logger.error("engine", "HEARTBEAT_WRITE_FAILED", f"心跳寫入失敗：{exc}")
            self.ws_hub.broadcast(
                "HEARTBEAT",
                {
                    "halted": self.gate.is_halted,
                    "environment": self.cfg.environment.value,
                    "queue_depth": self._high_q.qsize() + self._normal_q.qsize(),
                },
            )
            self._stop_event.wait(timeout=2.0)

    def _replay_ticker_loop(self) -> None:
        """REPLAY 展示專用：定期微幅波動 DEMO 合約五檔報價，讓儀表板即時跳動。"""
        assert isinstance(self.adapter, ReplayBrokerAdapter)
        step = 0
        while not self._stop_event.is_set():
            step += 1
            for idx, p in enumerate(list(self.tracker.positions.values())):
                base_px = p.last_price or p.avg_price
                wave = Decimal(str(round(math.sin((step + idx * 2) * 0.45) * (6 if base_px > Decimal("500") else 4))))
                mid = max(Decimal("5"), base_px + wave)
                spread = Decimal("1") if base_px > Decimal("500") else Decimal("2")
                self.adapter.emit_quote(
                    p.contract_key,
                    bid=max(Decimal("1"), mid - spread),
                    ask=mid + spread,
                    last_price=mid,
                )
            self._stop_event.wait(timeout=1.5)

    # ==================================================================
    # 給 API / 前端儀表板 P01–P04 讀取之彙整查詢介面
    # ==================================================================
    def get_overview_payload(self) -> dict[str, Any]:
        now_utc = self.clock.now_utc()
        cal = self.calendar.lookup(now_utc)
        rt = self.repo.read_runtime()
        acct = self.adapter.account

        positions = list(self.tracker.positions.values())
        unclassified_cnt = sum(1 for p in positions if p.classification == Classification.UNCLASSIFIED)
        grouped_cnt = sum(1 for p in positions if p.classification == Classification.GROUPED)
        independent_cnt = sum(1 for p in positions if p.classification == Classification.INDEPENDENT)

        sys_unrealized = Decimal("0")
        sys_unrealized_complete = True
        broker_unrealized = Decimal("0")
        has_broker_pnl = False
        for p in positions:
            if p.broker_pnl is not None:
                broker_unrealized += p.broker_pnl
                has_broker_pnl = True
            q = self.gate.get_latest_quote(p.contract_key)
            inst = self.gate.get_instrument(p.contract_key)
            if q is None or inst is None:
                sys_unrealized_complete = False
                continue
            opp = q.bid if p.side == Side.LONG else q.ask
            if opp is None:
                sys_unrealized_complete = False
                continue
            pts = (opp - p.avg_price) if p.side == Side.LONG else (p.avg_price - opp)
            sys_unrealized += pts * inst.multiplier * Decimal(p.qty)

        realized_today = sum(
            (
                (r.pnl_twd - (r.fee or Decimal("0")) - (r.tax or Decimal("0")))
                for r in self._realized_cache
                if r.pnl_twd is not None
            ),
            Decimal("0"),
        )

        with self.repo.session() as sess:
            armed_count = len(
                sess.scalars(
                    select(ActivationRow).where(
                        ActivationRow.state.in_((RuleState.ARMED.value, RuleState.OBSERVE_ARMED.value))
                    )
                ).all()
            )
            unresolved_intents = len(
                sess.scalars(
                    select(CloseIntentRow).where(
                        CloseIntentRow.state.in_((IntentState.UNKNOWN.value, IntentState.MANUAL.value))
                    )
                ).all()
            )
            high_alerts = sess.scalars(
                select(AlertOutboxRow)
                .where(
                    AlertOutboxRow.acknowledged_at_us.is_(None),
                    AlertOutboxRow.severity.in_((AlertSeverity.HIGH.value, AlertSeverity.CRITICAL.value)),
                )
                .order_by(AlertOutboxRow.created_at_us.desc())
                .limit(20)
            ).all()

        pos_stale = self.tracker.is_stale(now_utc, self.cfg.poll.position_stale_ms)
        mgn_stale = (
            self._margin_snapshot is None
            or (now_utc - self._margin_snapshot.received_at).total_seconds() * 1000.0 > self.cfg.poll.margin_stale_ms
        )

        daily_net_change = None
        if (
            self._margin_snapshot is not None
            and self._margin_snapshot.equity is not None
            and self._e0_equity is not None
            and self._margin_snapshot.deposit_withdrawal is not None
            and self._d0_net_transfer is not None
        ):
            daily_net_change = str(
                self._margin_snapshot.equity
                - self._e0_equity
                - (self._margin_snapshot.deposit_withdrawal - self._d0_net_transfer)
            )

        auth_until_iso = from_utc_us(rt.session_auth_until_us).isoformat() if rt.session_auth_until_us else None
        auth_remaining_s = (
            max(0, int((from_utc_us(rt.session_auth_until_us) - now_utc).total_seconds()))
            if rt.session_auth_until_us
            else 0
        )

        disk_ok, free_mib = self.repo.check_disk_space()

        caps = self.adapter.capabilities
        ca_ok, ca_detail = self.adapter.verify_ca_signing()
        return {
            "server_time_utc": now_utc.isoformat(),
            "environment": self.cfg.environment.value,
            "allow_live": self.cfg.allow_live,
            "instance": {
                "instance_id": self._inst_cfg.instance_id,
                "display_name": self._inst_cfg.display_name,
                "ui_theme_color": self._inst_cfg.ui_theme_color,
                "broker_type": caps.broker_type,
                "broker_label": caps.broker_label,
                "bind_host": self.cfg.effective_host(),
                "bind_port": self.cfg.effective_port(),
            },
            "capabilities": {
                "broker_type": caps.broker_type,
                "broker_label": caps.broker_label,
                "supports_sim_combo_order": caps.supports_sim_combo_order,
                "supports_native_spread_key": caps.supports_native_spread_key,
                "sim_trading_hours_only": caps.sim_trading_hours_only,
                "sim_hours_note": caps.sim_hours_note,
                "min_order_interval_ms": caps.min_order_interval_ms,
                "max_quote_subscriptions": caps.max_quote_subscriptions,
                "ca_signing_ok": ca_ok,
                "ca_signing_detail": ca_detail,
            },
            "account": {
                "alias": acct.alias if acct else self.cfg.account_alias,
                "masked_account_id": acct.masked_account_id if acct else "****",
                "broker_id": acct.broker_id if acct else "",
                "signed": acct.signed if acct else False,
            },
            "calendar": {
                "trading_day": cal.trading_day.isoformat() if cal.trading_day else taipei_date(now_utc).isoformat(),
                "session_kind": cal.session_kind.value,
                "tradable": cal.tradable,
                "reason": cal.reason or "",
                "session_end_utc": cal.session.end_utc.isoformat() if cal.session else None,
            },
            "control": {
                "halted": self.gate.is_halted,
                "halt_reason": rt.halt_reason,
                "session_auth_kind": rt.session_auth_kind,
                "session_auth_until": auth_until_iso,
                "session_auth_remaining_s": auth_remaining_s,
                "session_auth_actor": rt.session_auth_actor,
                "armed_rules_count": armed_count,
                "session_orders_used": rt.session_orders_used,
                "session_orders_limit": self.cfg.execution.max_session_orders,
                "unresolved_intents_count": unresolved_intents,
            },
            "health": {
                "heartbeat_at": from_utc_us(rt.heartbeat_us).isoformat() if rt.heartbeat_us else None,
                "position_status": DataStatus.STALE.value if pos_stale and self.tracker.status == DataStatus.OK else self.tracker.status.value,
                "margin_status": DataStatus.STALE.value if mgn_stale and self._margin_status == DataStatus.OK else self._margin_status.value,
                "disk_ok": disk_ok,
                "free_mib": free_mib,
                "queue_depth": self._high_q.qsize() + self._normal_q.qsize(),
            },
            "margin": {
                "status": self._margin_status.value,
                "error": self._margin_error,
                "currency": "TWD",
                "equity": str(self._margin_snapshot.equity) if self._margin_snapshot and self._margin_snapshot.equity is not None else None,
                "equity_amount": str(self._margin_snapshot.equity_amount) if self._margin_snapshot and self._margin_snapshot.equity_amount is not None else None,
                "available_margin": str(self._margin_snapshot.available_margin) if self._margin_snapshot and self._margin_snapshot.available_margin is not None else None,
                "initial_margin": str(self._margin_snapshot.initial_margin) if self._margin_snapshot and self._margin_snapshot.initial_margin is not None else None,
                "maintenance_margin": str(self._margin_snapshot.maintenance_margin) if self._margin_snapshot and self._margin_snapshot.maintenance_margin is not None else None,
                "risk_indicator_pct": str(self._margin_snapshot.risk_indicator) if self._margin_snapshot and self._margin_snapshot.risk_indicator is not None else None,
                "risk_indicator_verified": self._margin_snapshot.risk_indicator_unit_verified if self._margin_snapshot else False,
                "daily_net_change_twd": daily_net_change,
                "fetched_at": self._margin_snapshot.received_at.isoformat() if self._margin_snapshot else None,
            },
            "pnl": {
                "system_unrealized_gross_twd": str(sys_unrealized) if sys_unrealized_complete else None,
                "broker_unrealized_twd": str(broker_unrealized) if has_broker_pnl else None,
                "realized_net_twd": str(realized_today) if self._realized_status == DataStatus.OK else None,
                "realized_status": self._realized_status.value,
                "note": "未實現毛損益（未扣手續費與稅）與已實現淨損益分列顯示，不合併加總。",
            },
            "positions_summary": {
                "total": len(positions),
                "unclassified": unclassified_cnt,
                "independent": independent_cnt,
                "grouped": grouped_cnt,
            },
            "pinned_alerts": [
                {
                    "alert_id": a.alert_id,
                    "severity": a.severity,
                    "code": a.code,
                    "contract_key": a.contract_key,
                    "message": a.message,
                    "created_at": from_utc_us(a.created_at_us).isoformat(),
                }
                for a in high_alerts
            ],
        }

    def get_positions_payload(
        self,
        *,
        side: str | None = None,
        protection: str | None = None,
        expiry_within_days: int | None = None,
    ) -> dict[str, Any]:
        now_utc = self.clock.now_utc()
        items: list[dict[str, Any]] = []

        with self.repo.session() as sess:
            active_acts = sess.scalars(
                select(ActivationRow).where(
                    ActivationRow.state.in_((RuleState.ARMED.value, RuleState.OBSERVE_ARMED.value))
                )
            ).all()
            armed_by_pk = {a.position_key: a for a in active_acts}
            rule_by_act: dict[str, dict[str, Any]] = {}
            tr_by_act: dict[str, RuleTrailingStateRow] = {}
            for a in active_acts:
                rv = sess.get(RuleVersionRow, (a.rule_id, a.version))
                if rv is not None:
                    rule_by_act[a.activation_id] = json.loads(rv.rule_json)
                tr = sess.get(RuleTrailingStateRow, a.activation_id)
                if tr is not None:
                    tr_by_act[a.activation_id] = tr

        for p in self.tracker.positions.values():
            if side and p.side.value != side.upper():
                continue
            if protection and p.classification.value != protection.upper():
                continue
            inst = self.gate.get_instrument(p.contract_key)
            days_to_expiry = None
            if inst is not None:
                days_to_expiry = round((inst.expiry_ts - now_utc).total_seconds() / 86400.0, 2)
                if expiry_within_days is not None and days_to_expiry > expiry_within_days:
                    continue

            q = self.gate.get_latest_quote(p.contract_key)
            opp_price = (q.bid if p.side == Side.LONG else q.ask) if q else None
            sys_gross_pnl = None
            if opp_price is not None and inst is not None:
                pts = (opp_price - p.avg_price) if p.side == Side.LONG else (p.avg_price - opp_price)
                sys_gross_pnl = str(pts * inst.multiplier * Decimal(p.qty))

            closeable, ext_open, sys_res = self.gate.compute_closeable_qty(p, self._broker_orders_cache)
            act = armed_by_pk.get(p.position_key)
            is_futures = inst is not None and inst.right is None

            # 組合期貨移動停損停利即時狀態（含動態觸發價）
            trailing_payload: dict[str, Any] = {
                "enabled": False,
                "hwm_profit_pts": None,
                "hwm_eval_price": None,
                "breakeven_armed": False,
                "trailing_armed": False,
                "dynamic_trigger_price": None,
                "stop_loss": None,
                "take_profit": None,
                "breakeven_activate_pts": None,
                "breakeven_offset_pts": None,
                "trailing_activate_pts": None,
                "trailing_drawback_pts": None,
            }
            if act is not None:
                rspec_d = rule_by_act.get(act.activation_id, {})
                tr_row = tr_by_act.get(act.activation_id)
                has_tr = bool(
                    rspec_d.get("breakeven_activate_pts") is not None
                    or rspec_d.get("trailing_drawback_pts") is not None
                )
                dyn_px_str: str | None = None
                if has_tr and tr_row is not None:
                    d_sign = Decimal("1") if p.side == Side.LONG else Decimal("-1")
                    floors: list[Decimal] = []
                    if tr_row.breakeven_armed:
                        floors.append(Decimal(rspec_d.get("breakeven_offset_pts") or "0"))
                    if tr_row.trailing_armed and tr_row.hwm_profit_pts is not None and rspec_d.get("trailing_drawback_pts"):
                        floors.append(Decimal(tr_row.hwm_profit_pts) - Decimal(rspec_d["trailing_drawback_pts"]))
                    if floors:
                        dyn_px_str = str(p.avg_price + d_sign * max(floors))
                trailing_payload = {
                    "enabled": has_tr,
                    "hwm_profit_pts": tr_row.hwm_profit_pts if tr_row else None,
                    "hwm_eval_price": tr_row.hwm_eval_price if tr_row else None,
                    "breakeven_armed": bool(tr_row.breakeven_armed) if tr_row else False,
                    "trailing_armed": bool(tr_row.trailing_armed) if tr_row else False,
                    "dynamic_trigger_price": dyn_px_str,
                    "stop_loss": rspec_d.get("stop_loss"),
                    "take_profit": rspec_d.get("take_profit"),
                    "breakeven_activate_pts": rspec_d.get("breakeven_activate_pts"),
                    "breakeven_offset_pts": rspec_d.get("breakeven_offset_pts"),
                    "trailing_activate_pts": rspec_d.get("trailing_activate_pts"),
                    "trailing_drawback_pts": rspec_d.get("trailing_drawback_pts"),
                }

            items.append(
                {
                    "position_key": p.position_key,
                    "contract_key": p.contract_key,
                    "broker_code": p.broker_code,
                    "product_code": inst.product_code if inst else "",
                    "is_futures": is_futures,
                    "multiplier": str(inst.multiplier) if inst else "1",
                    "side": p.side.value,
                    "qty": p.qty,
                    "avg_price": str(p.avg_price),
                    "last_price": str(q.last_price) if q and q.last_price is not None else (str(p.last_price) if p.last_price is not None else None),
                    "bid": str(q.bid) if q and q.bid is not None else None,
                    "ask": str(q.ask) if q and q.ask is not None else None,
                    "eval_price": str(opp_price) if opp_price is not None else None,
                    "system_gross_pnl_twd": sys_gross_pnl,
                    "broker_pnl_twd": str(p.broker_pnl) if p.broker_pnl is not None else None,
                    "closeable_qty": closeable,
                    "external_open_qty": ext_open,
                    "system_reserved_qty": sys_res,
                    "classification": p.classification.value,
                    "group_id": p.group_id,
                    "epoch": p.epoch,
                    "revision": p.revision,
                    "days_to_expiry": days_to_expiry,
                    "expiry_ts": inst.expiry_ts.isoformat() if inst else None,
                    "armed_activation": {
                        "activation_id": act.activation_id,
                        "rule_id": act.rule_id,
                        "version": act.version,
                        "state": act.state,
                        "expires_at": from_utc_us(act.expires_at_us).isoformat(),
                    }
                    if act
                    else None,
                    "trailing": trailing_payload,
                }
            )

        return {
            "status": self.tracker.status.value,
            "last_success_at": self.tracker.last_success_at.isoformat() if self.tracker.last_success_at else None,
            "last_error": self.tracker.last_error,
            "items": items,
            "groups": [
                {"group_id": gid, "purpose": purpose, "members": sorted(members)}
                for gid, (purpose, members) in self.tracker.groups.items()
            ],
        }

    def get_rules_payload(self) -> list[dict[str, Any]]:
        with self.repo.session() as sess:
            rows = sess.scalars(
                select(RuleVersionRow).order_by(RuleVersionRow.rule_id.asc(), RuleVersionRow.version.desc())
            ).all()
            latest_by_id: dict[str, RuleVersionRow] = {}
            for r in rows:
                if r.rule_id not in latest_by_id:
                    latest_by_id[r.rule_id] = r

            acts = sess.scalars(
                select(ActivationRow).order_by(ActivationRow.created_at_us.desc())
            ).all()
            act_by_rule: dict[str, ActivationRow] = {}
            for a in acts:
                if a.rule_id not in act_by_rule:
                    act_by_rule[a.rule_id] = a

        out = []
        for rule_id, row in latest_by_id.items():
            d = json.loads(row.rule_json)
            act = act_by_rule.get(rule_id)
            out.append(
                {
                    "rule_id": row.rule_id,
                    "version": row.version,
                    "rule_hash": row.rule_hash,
                    "created_by": row.created_by,
                    "created_at": from_utc_us(row.created_at_us).isoformat(),
                    "spec": d,
                    "latest_activation": {
                        "activation_id": act.activation_id,
                        "version": act.version,
                        "position_key": act.position_key,
                        "state": act.state,
                        "state_reason": act.state_reason,
                        "expires_at": from_utc_us(act.expires_at_us).isoformat(),
                    }
                    if act
                    else None,
                }
            )
        return out

    def export_rules_yaml(self) -> str:
        rules = [item["spec"] for item in self.get_rules_payload()]
        groups = []
        for gid, (purpose, member_pks) in self.tracker.groups.items():
            members = []
            for pk in sorted(member_pks):
                parts = pk.split(":", 2)
                if len(parts) == 3:
                    members.append({"contract_key": parts[1], "side": parts[2]})
            if members:
                groups.append({"id": gid, "purpose": purpose, "members": members})
        sg_list, sr_list = self.spreads.export_spreads_for_yaml()
        return export_safe_rules_yaml(
            rules=rules,
            groups=groups,
            spread_groups=sg_list,
            spread_rules=sr_list,
        )

    def get_orders_payload(self) -> dict[str, Any]:
        with self.repo.session() as sess:
            intents = sess.scalars(
                select(CloseIntentRow).order_by(CloseIntentRow.created_at_us.desc()).limit(200)
            ).all()
            orders = sess.scalars(select(BrokerOrderRow)).all()
            fills = sess.scalars(select(FillRow)).all()

        orders_by_intent: dict[str, list[dict[str, Any]]] = {}
        for o in orders:
            orders_by_intent.setdefault(o.intent_id, []).append(
                {
                    "broker_key": o.broker_key,
                    "status": o.status,
                    "cum_filled": o.cum_filled,
                    "cancelled_qty": o.cancelled_qty,
                    "avg_fill_price": o.avg_fill_price,
                    "reject_reason": o.reject_reason,
                    "sent_at": from_utc_us(o.sent_at_us).isoformat() if o.sent_at_us else None,
                    "ack_at": from_utc_us(o.ack_at_us).isoformat() if o.ack_at_us else None,
                }
            )

        fills_by_intent: dict[str, list[dict[str, Any]]] = {}
        for f in fills:
            if f.intent_id:
                fills_by_intent.setdefault(f.intent_id, []).append(
                    {
                        "fill_id": f.fill_id,
                        "deal_id": f.deal_id,
                        "broker_key": f.broker_key,
                        "qty": f.qty,
                        "price": f.price,
                        "exchange_ts": from_utc_us(f.exchange_ts_us).isoformat(),
                    }
                )

        intent_list = [
            {
                "intent_id": it.intent_id,
                "trace_id": it.trace_id,
                "activation_id": it.activation_id,
                "position_key": it.position_key,
                "contract_key": it.contract_key,
                "side": it.side,
                "reason": it.reason,
                "pre_order_qty": it.pre_order_qty,
                "requested_qty": it.requested_qty,
                "reserved_qty": it.reserved_qty,
                "limit_price": it.limit_price,
                "state": it.state,
                "outcome": it.outcome,
                "detail_message": it.detail_message,
                "created_at": from_utc_us(it.created_at_us).isoformat(),
                "updated_at": from_utc_us(it.updated_at_us).isoformat(),
                "orders": orders_by_intent.get(it.intent_id, []),
                "fills": fills_by_intent.get(it.intent_id, []),
            }
            for it in intents
        ]

        broker_orders = [
            {
                "broker_key": o.broker_key,
                "contract_key": o.contract_key,
                "action": o.action,
                "octype": o.octype,
                "price_type": "LMT",
                "order_type": "IOC" if o.is_owned_by_system else "EXT",
                "price": str(o.price),
                "qty": o.qty,
                "filled_qty": o.filled_qty,
                "remaining_qty": o.remaining_qty,
                "status": o.status,
                "is_owned_by_system": o.is_owned_by_system,
            }
            for o in self._broker_orders_cache
        ]
        return {"intents": intent_list, "broker_orders": broker_orders}

    def get_audit_payload(self, limit: int = 200) -> list[dict[str, Any]]:
        with self.repo.session() as sess:
            rows = sess.scalars(
                select(AuditEventRow).order_by(AuditEventRow.ts_us.desc()).limit(limit)
            ).all()
        return [
            {
                "event_id": r.event_id,
                "trace_id": r.trace_id,
                "seq": r.seq,
                "event_type": r.event_type,
                "trading_day": r.trading_day,
                "actor": r.actor,
                "contract_key": r.contract_key,
                "reason": r.reason,
                "before_after": json.loads(r.before_after_json) if r.before_after_json else None,
                "ts": from_utc_us(r.ts_us).isoformat(),
            }
            for r in rows
        ]

    def get_alerts_payload(self, limit: int = 200) -> list[dict[str, Any]]:
        with self.repo.session() as sess:
            rows = sess.scalars(
                select(AlertOutboxRow).order_by(AlertOutboxRow.created_at_us.desc()).limit(limit)
            ).all()
        deliveries = self.alerts.get_channel_deliveries([r.alert_id for r in rows])
        return [
            {
                "alert_id": r.alert_id,
                "severity": r.severity,
                "code": r.code,
                "contract_key": r.contract_key,
                "trace_id": r.trace_id,
                "message": r.message,
                "delivery_state": r.delivery_state,
                "channels": deliveries.get(r.alert_id, []),
                "acknowledged": r.acknowledged_at_us is not None,
                "acknowledged_by": r.acknowledged_by,
                "ack_note": r.ack_note,
                "created_at": from_utc_us(r.created_at_us).isoformat(),
            }
            for r in rows
        ]

    def get_spreads_payload(self) -> dict[str, Any]:
        details: list[dict[str, Any]] = []
        if hasattr(self.adapter, "fetch_position_details"):
            try:
                details = self.adapter.fetch_position_details()  # type: ignore[attr-defined]
            except Exception:
                details = []
        return self.spreads.get_spreads_payload(
            positions=self.tracker.positions,
            instruments=self.gate._instruments,
            position_details=details,
        )

    def get_realized_payload(self, *, date_from: str | None = None, date_to: str | None = None) -> dict[str, Any]:
        items = []
        sorted_cache = sorted(self._realized_cache, key=lambda x: x.trading_day, reverse=True)
        for r in sorted_cache:
            d_str = r.trading_day.isoformat()
            if date_from and d_str < date_from:
                continue
            if date_to and d_str > date_to:
                continue
            net_val: Decimal | None = None
            if r.pnl_twd is not None:
                net_val = r.pnl_twd - (r.fee or Decimal("0")) - (r.tax or Decimal("0"))
            items.append(
                {
                    "trading_day": d_str,
                    "contract_key": r.contract_key,
                    "side": r.side.value,
                    "qty": r.qty,
                    "open_price": str(r.entry_price) if r.entry_price is not None else None,
                    "close_price": str(r.exit_price) if r.exit_price is not None else None,
                    "gross_pnl": str(r.pnl_twd) if r.pnl_twd is not None else None,
                    "fee": str(r.fee) if r.fee is not None else None,
                    "tax": str(r.tax) if r.tax is not None else None,
                    "net_pnl": str(net_val) if net_val is not None else None,
                    "currency": "TWD",
                }
            )
        return {"status": self._realized_status.value, "items": items}

    def get_health_payload(self) -> dict[str, Any]:
        rt = self.repo.read_runtime()
        disk_ok, free_mib = self.repo.check_disk_space()
        p95 = 0.0
        if self._eval_latencies_ms:
            sorted_lat = sorted(self._eval_latencies_ms)
            idx = min(len(sorted_lat) - 1, int(len(sorted_lat) * 0.95))
            p95 = round(sorted_lat[idx], 3)
        caps = self.adapter.capabilities
        acct = self.adapter.account
        return {
            "status": "OK" if disk_ok else "DEGRADED",
            "environment": self.cfg.environment.value,
            "instance": {
                "instance_id": self._inst_cfg.instance_id,
                "display_name": self._inst_cfg.display_name,
                "ui_theme_color": self._inst_cfg.ui_theme_color,
                "broker_type": caps.broker_type,
                "broker_label": caps.broker_label,
                "account_alias": self.cfg.account_alias,
                "masked_account_id": acct.masked_account_id if acct else "****",
            },
            "halted": self.gate.is_halted,
            "heartbeat_at": from_utc_us(rt.heartbeat_us).isoformat() if rt.heartbeat_us else None,
            "disk_ok": disk_ok,
            "free_mib": free_mib,
            "queue_depth": self._high_q.qsize() + self._normal_q.qsize(),
            "eval_p95_ms": p95,
            "eval_samples": len(self._eval_latencies_ms),
            "config_hash": self.cfg.config_version_hash(),
        }
