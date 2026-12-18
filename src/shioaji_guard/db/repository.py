"""
SQLite WAL 資料庫管理、BEGIN IMMEDIATE 原子交易、線上備份與安全還原模組 (Repository)。

落實 SD 第 3、4.2、5、7 節與驗收案例 T14、T20：
- 強制啟用 `WAL`、`foreign_keys=ON`、`synchronous=FULL`、`busy_timeout=5000`。
- 提供 `begin_immediate()` 確保意圖建立、唯一性檢查與口數保留於同一 SQLite 寫入鎖內完成。
- 提供 `online_backup()` 透過原生 `sqlite3.Connection.backup()` 線上熱備份。
- 提供 `restore_from_backup()`：還原後**強制將 `runtime_state.halted=True` 並停用所有既有授權**，
  嚴格確保「還原後不可自動啟用」（驗收 T20）。
- 提供 `check_disk_space()` 與 `check_integrity()`，磁碟空間低於下限或資料庫異常時立即回報。
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from sqlalchemy import create_engine, event, select, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from shioaji_guard.db.models import (
    ActivationRow,
    AlertOutboxRow,
    AuditEventRow,
    Base,
    BrokerOrderRow,
    CloseIntentRow,
    CommandLogRow,
    FillRow,
    PreviewTokenRow,
    RuntimeStateRow,
)
from shioaji_guard.domain.clock import Clock, SystemClock, to_utc_us
from shioaji_guard.domain.enums import IntentState, RuleState


class IdempotencyConflictError(Exception):
    """同 Idempotency-Key 但 payload 內容不同（API 回 409 Conflict）。"""


class StorageHealthError(RuntimeError):
    """磁碟空間不足或資料庫無法寫入（必須立即切斷送單權）。"""


class GuardRepository:
    """SQLite WAL 資料庫單一操作介面。"""

    def __init__(
        self,
        db_path: str | Path,
        *,
        environment: str,
        account_alias: str,
        config_version: str,
        min_free_mib: int = 256,
        clock: Clock | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.environment = environment
        self.account_alias = account_alias
        self.config_version = config_version
        self.min_free_mib = min_free_mib
        self._clock = clock or SystemClock()

        self.engine: Engine = create_engine(
            f"sqlite:///{self.db_path}",
            future=True,
            connect_args={"check_same_thread": False, "timeout": 10.0},
        )

        @event.listens_for(self.engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn: Any, _conn_record: Any) -> None:
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=FULL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()

        self._session_factory = sessionmaker(bind=self.engine, expire_on_commit=False, future=True)
        Base.metadata.create_all(self.engine)
        self._ensure_runtime_row()

    def _ensure_runtime_row(self) -> None:
        """
        確保 singleton `runtime_state` 存在，且**每次啟動一律強制 halted=True**（SD 第 5 與 8 節）。
        """
        now_us = to_utc_us(self._clock.now_utc())
        with self.begin_immediate() as sess:
            rt = sess.get(RuntimeStateRow, 1)
            if rt is None:
                rt = RuntimeStateRow(
                    id=1,
                    environment=self.environment,
                    account_alias=self.account_alias,
                    halted=True,
                    halt_reason="STARTUP_HALTED",
                    heartbeat_us=now_us,
                    config_version=self.config_version,
                )
                sess.add(rt)
            else:
                # 程序重啟先強制 halted，且清除前次時段授權（須人工核對後重新啟用）
                rt.environment = self.environment
                rt.account_alias = self.account_alias
                rt.halted = True
                rt.halt_reason = "RESTART_HALTED"
                rt.heartbeat_us = now_us
                rt.config_version = self.config_version
                rt.session_auth_until_us = None
                rt.session_auth_kind = None

    @contextmanager
    def session(self) -> Iterator[Session]:
        """一般唯讀或標準交易 Session。"""
        with self._session_factory() as sess:
            try:
                yield sess
                sess.commit()
            except Exception:
                sess.rollback()
                raise

    @contextmanager
    def begin_immediate(self) -> Iterator[Session]:
        """
        以 SQLite `BEGIN IMMEDIATE` 開啟寫入獨占交易（SD 第 4.2 節步驟 5），
        防止兩個競爭檢查同時通過造成重複送單或雙重保留。
        """
        with self._session_factory() as sess:
            try:
                sess.execute(text("BEGIN IMMEDIATE"))
                yield sess
                sess.commit()
            except Exception:
                sess.rollback()
                raise

    def close(self) -> None:
        self.engine.dispose()

    def check_integrity(self) -> tuple[bool, str]:
        """開機執行 SQLite `PRAGMA quick_check` 完整性檢查。"""
        try:
            with self.engine.connect() as conn:
                res = conn.execute(text("PRAGMA quick_check")).scalar()
                ok = str(res).lower() == "ok"
                return ok, str(res)
        except Exception as exc:
            return False, str(exc)

    def check_disk_space(self) -> tuple[bool, int]:
        """回傳 `(空間是否充足, 剩餘 MiB)`；低於 `min_free_mib` 時引擎必須立刻停單（驗收 T20）。"""
        usage = shutil.disk_usage(self.db_path.parent)
        free_mib = int(usage.free // (1024 * 1024))
        return free_mib >= self.min_free_mib, free_mib

    def update_heartbeat(self, now_utc: datetime | None = None) -> int:
        ts_us = to_utc_us(now_utc or self._clock.now_utc())
        with self.begin_immediate() as sess:
            rt = sess.get(RuntimeStateRow, 1)
            assert rt is not None
            rt.heartbeat_us = ts_us
        return ts_us

    def read_runtime(self) -> RuntimeStateRow:
        with self.session() as sess:
            rt = sess.get(RuntimeStateRow, 1)
            assert rt is not None
            return rt

    def set_halted(self, halted: bool, reason: str) -> RuntimeStateRow:
        with self.begin_immediate() as sess:
            rt = sess.get(RuntimeStateRow, 1)
            assert rt is not None
            rt.halted = halted
            rt.halt_reason = reason
            if halted:
                rt.session_auth_until_us = None
                rt.session_auth_kind = None
            return rt

    def append_audit(
        self,
        *,
        event_id: str,
        trace_id: str,
        event_type: str,
        trading_day: str,
        actor: str,
        contract_key: str | None = None,
        before_after: dict[str, Any] | None = None,
        reason: str = "",
        sess: Session | None = None,
    ) -> AuditEventRow:
        """只增補寫入稽核事件（支援嵌入外部 BEGIN IMMEDIATE 交易）。"""
        now_us = to_utc_us(self._clock.now_utc())
        payload_s = json.dumps(before_after or {}, ensure_ascii=False, default=str)

        def _do(s: Session) -> AuditEventRow:
            rt = s.get(RuntimeStateRow, 1)
            assert rt is not None
            rt.audit_seq += 1
            row = AuditEventRow(
                event_id=event_id,
                trace_id=trace_id,
                seq=rt.audit_seq,
                event_type=event_type,
                ts_us=now_us,
                trading_day=trading_day,
                actor=actor,
                contract_key=contract_key,
                before_after_json=payload_s,
                reason=reason,
            )
            s.add(row)
            return row

        if sess is not None:
            return _do(sess)
        with self.begin_immediate() as s:
            return _do(s)

    def check_or_store_command(
        self,
        command_id: str,
        payload: dict[str, Any],
    ) -> tuple[bool, int, dict[str, Any]] | None:
        """
        檢查 Idempotency-Key：
        - 若不存在回傳 None（由呼叫端執行後呼叫 `save_command_response()`）。
        - 若存在且 payload_hash 相同 -> 回傳 `(True, status_code, cached_response)`。
        - 若存在但 payload_hash 不同 -> 拋出 `IdempotencyConflictError (409)`。
        """
        p_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()
        with self.session() as sess:
            existing = sess.get(CommandLogRow, command_id)
            if existing is None:
                return None
            if existing.payload_hash != p_hash:
                raise IdempotencyConflictError(f"Idempotency-Key={command_id} 重複但請求內容不一致")
            return True, existing.status_code, json.loads(existing.response_json)

    def save_command_response(
        self,
        command_id: str,
        payload: dict[str, Any],
        status_code: int,
        response_data: dict[str, Any],
    ) -> None:
        p_hash = hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()
        now_us = to_utc_us(self._clock.now_utc())
        with self.begin_immediate() as sess:
            if sess.get(CommandLogRow, command_id) is None:
                sess.add(
                    CommandLogRow(
                        command_id=command_id,
                        payload_hash=p_hash,
                        status_code=status_code,
                        response_json=json.dumps(response_data, ensure_ascii=False, default=str),
                        created_at_us=now_us,
                    )
                )

    def unresolved_trading_days(self) -> set[str]:
        """回傳仍有未結意圖 (UNKNOWN / MANUAL / DISPATCHING / RECONCILING) 的交易日（清理時強制保留）。"""
        unresolved_states = (
            IntentState.RESERVED.value,
            IntentState.DISPATCHING.value,
            IntentState.ACK.value,
            IntentState.PARTIAL.value,
            IntentState.CANCEL_PENDING.value,
            IntentState.UNKNOWN.value,
            IntentState.RECONCILING.value,
            IntentState.MANUAL.value,
        )
        days: set[str] = set()
        with self.session() as sess:
            intents = sess.scalars(
                select(CloseIntentRow).where(CloseIntentRow.state.in_(unresolved_states))
            ).all()
            if intents:
                tids = [i.trace_id for i in intents]
                auds = sess.scalars(
                    select(AuditEventRow.trading_day).where(AuditEventRow.trace_id.in_(tids))
                ).all()
                days.update(auds)
        return days

    def online_backup(self, dest_path: str | Path) -> Path:
        """
        使用 SQLite 原生 `backup()` API 進行一致的線上熱備份（SD 第 7 節、驗收 T20）。
        先備份至 `.partial` 再原子更名，避免產生半毀備份檔。
        """
        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_suffix(target.suffix + ".partial")

        src = sqlite3.connect(str(self.db_path))
        dst = sqlite3.connect(str(partial))
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
            src.close()

        partial.replace(target)
        return target

    @classmethod
    def restore_from_backup(cls, backup_path: str | Path, target_db_path: str | Path) -> None:
        """
        從備份檔還原資料庫（驗收 T20）：
        **安全鐵則**：還原後強制將 `runtime_state.halted=1`、清空時段授權、並將所有 `ARMED` 規則轉 `DISABLED`，
        保證還原後絕不自動啟用交易！
        """
        src_p = Path(backup_path)
        dst_p = Path(target_db_path)
        if not src_p.exists():
            raise FileNotFoundError(f"找不到備份檔案：{src_p}")
        dst_p.parent.mkdir(parents=True, exist_ok=True)

        # 移除目標舊 WAL/SHM 暫存檔避免混用
        for suffix in ("-wal", "-shm"):
            Path(str(dst_p) + suffix).unlink(missing_ok=True)

        src = sqlite3.connect(str(src_p))
        dst = sqlite3.connect(str(dst_p))
        try:
            src.backup(dst)
            cur = dst.cursor()
            # 強制安全鎖定：還原後一律停單並撤銷舊授權
            cur.execute(
                "UPDATE runtime_state SET halted = 1, halt_reason = 'RESTORED_FROM_BACKUP', "
                "session_auth_until_us = NULL, session_auth_kind = NULL"
            )
            cur.execute(
                "UPDATE activation SET state = ?, state_reason = 'DISABLED_ON_RESTORE' "
                "WHERE state IN ('ARMED', 'OBSERVE_ARMED', 'TRIGGERED')",
                (RuleState.DISABLED.value,),
            )
            # 若存在 v2.0 spread_activation 表，還原後一併強制停用所有價差授權（但保留 spread_group 與 HWM！）
            tbl = cur.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='spread_activation'"
            ).fetchone()
            if tbl is not None:
                cur.execute(
                    "UPDATE spread_activation SET state = ?, state_reason = 'DISABLED_ON_RESTORE' "
                    "WHERE state IN ('ARMED', 'OBSERVE_ARMED', 'TRIGGERED')",
                    (RuleState.DISABLED.value,),
                )
            dst.commit()
        finally:
            dst.close()
            src.close()
