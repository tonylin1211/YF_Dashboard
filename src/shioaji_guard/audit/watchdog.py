"""
獨立心跳監督程序 (External Watchdog Supervisor)。

落實 SA 第 5 節與 SD 第 7 節：
獨立於主服務運作，每 5 秒讀取 SQLite `runtime_state.heartbeat_us`；
若心跳停滯超過 15 秒，立即寫入 `LOGS/YYYY-MM-DD/watchdog.jsonl` 並發送重大告警通知，
提醒操作人員至券商端確認掛單與庫存。
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from shioaji_guard.bootstrap.logging_setup import GuardLogger, setup_guard_logging
from shioaji_guard.domain.clock import Clock, SystemClock, to_utc_us


def check_heartbeat_once(
    db_path: str | Path,
    *,
    max_age_seconds: float = 15.0,
    clock: Clock | None = None,
) -> tuple[bool, float | None, str]:
    """
    單次讀取 SQLite `runtime_state.heartbeat_us` 並計算心跳年齡（秒）。
    回傳 `(is_alive, age_seconds, detail)`。
    """
    p = Path(db_path)
    if not p.exists():
        return False, None, f"找不到資料庫檔案：{p}"
    clk = clock or SystemClock()
    now_us = to_utc_us(clk.now_utc())
    try:
        conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3.0)
        try:
            row = conn.execute("SELECT heartbeat_us, halted, halt_reason FROM runtime_state WHERE id = 1").fetchone()
        finally:
            conn.close()
        if row is None:
            return False, None, "runtime_state 尚無心跳紀錄"
        hb_us, halted, halt_reason = row
        age_s = max(0.0, (now_us - int(hb_us)) / 1_000_000.0)
        if age_s > max_age_seconds:
            return False, age_s, f"主服務心跳逾時 {age_s:.1f}s (> {max_age_seconds}s)，請立即至券商端確認掛單與庫存"
        return True, age_s, f"正常 (age={age_s:.1f}s, halted={bool(halted)}, reason={halt_reason})"
    except Exception as exc:
        return False, None, f"讀取心跳失敗：{exc}"


def run_watchdog_loop(
    db_path: str | Path,
    log_dir: str | Path,
    *,
    poll_seconds: float = 5.0,
    max_age_seconds: float = 15.0,
    max_cycles: int | None = None,
    logger: GuardLogger | None = None,
) -> None:
    """獨立監督主迴圈（每 5 秒檢查，逾 15 秒發 CRITICAL 告警）。"""
    log = logger or setup_guard_logging(log_dir, service="watchdog", mode="WATCHDOG")
    log.info("watchdog", "WATCHDOG_STARTED", f"獨立心跳監督已啟動 (db={db_path}, poll={poll_seconds}s, timeout={max_age_seconds}s)")
    was_dead = False
    cycles = 0
    try:
        while True:
            alive, age_s, detail = check_heartbeat_once(db_path, max_age_seconds=max_age_seconds)
            if not alive:
                if not was_dead:
                    log.error("watchdog", "HEARTBEAT_TIMEOUT", detail, details={"age_seconds": age_s})
                    was_dead = True
            else:
                if was_dead:
                    log.info("watchdog", "HEARTBEAT_RECOVERED", f"主服務心跳恢復：{detail}")
                    was_dead = False
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                break
            time.sleep(poll_seconds)
    except KeyboardInterrupt:
        pass
    finally:
        log.info("watchdog", "WATCHDOG_STOPPED", "獨立心跳監督已停止")
        if logger is None:
            log.close()
