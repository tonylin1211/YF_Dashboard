"""
稽核通知派送、重試與安全 CSV 匯出模組 (Audit Notifier & Safe CSV Export)。

落實 SD 第 6 與 7 節與驗收案例 T17：
1. 告警依 `(account_alias, code, contract_key)` 去重；恢復後重現立即通知。
2. `LOCAL` 畫面與結構化日誌為基本通知；另支援 `SMTP` (TLS) 外部郵件。
3. 外部通知送達失敗採 `10、30、120` 秒重試退避，最終失敗置頂並寫本機系統日誌。
4. 確認已讀 (`ack_alert`) 僅記錄已讀時間與備註，**絕不解除交易鎖定或 MANUAL 狀態**。
5. `export_safe_csv()` 針對所有欄位開頭含 `=`, `+`, `-`, `@`, `\t`, `\r` 者前置單引號 `'`，
   徹底防禦試算表公式注入攻擊（SD 第 6 節）。
"""

from __future__ import annotations

import csv
import io
import os
import smtplib
import uuid
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Any, Callable, Sequence

from sqlalchemy import select

from shioaji_guard.bootstrap.logging_setup import GuardLogger, redact_text
from shioaji_guard.db.models import AlertOutboxRow
from shioaji_guard.db.repository import GuardRepository
from shioaji_guard.domain.clock import Clock, SystemClock, from_utc_us, to_taipei_iso, to_utc_us
from shioaji_guard.domain.enums import AlertSeverity

# SD 第 7 節：通知失敗重試間隔（秒）
RETRY_BACKOFF_SECONDS = (10, 30, 120)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_cell(value: Any) -> str:
    """防試算表公式注入：開頭為 = / + / - / @ / Tab / CR 時前置單引號（純負數除外仍防禦最安全）。"""
    if value is None:
        return ""
    s = str(value)
    if s and s[0] in _FORMULA_PREFIXES:
        return "'" + s
    return s


def export_safe_csv(rows: Sequence[dict[str, Any]], columns: Sequence[str]) -> str:
    """將交易／稽核／告警紀錄安全匯出為 UTF-8 CSV 字串（含公式注入防禦）。"""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([sanitize_csv_cell(row.get(col)) for col in columns])
    return buf.getvalue()


class AlertService:
    """管理系統告警持久化、去重、確認已讀與外部通知重試。"""

    def __init__(
        self,
        repo: GuardRepository,
        *,
        account_alias: str,
        channels: list[str],
        clock: Clock | None = None,
        logger: GuardLogger | None = None,
        smtp_sender: Callable[[str, str], None] | None = None,
    ) -> None:
        self._repo = repo
        self._account_alias = account_alias
        self._channels = [c.upper() for c in channels]
        self._clock = clock or SystemClock()
        self._logger = logger
        self._smtp_sender = smtp_sender
        # 記錄目前處於異常中的 dedup_key，恢復後呼叫 clear_condition() 即解除去重
        self._active_conditions: set[str] = set()

    def clear_condition(self, code: str, contract_key: str | None = None) -> None:
        dk = f"{self._account_alias}:{code}:{contract_key or '*'}"
        self._active_conditions.discard(dk)

    def raise_alert(
        self,
        *,
        severity: AlertSeverity,
        code: str,
        message: str,
        trace_id: str | None = None,
        contract_key: str | None = None,
        deduplicate: bool = True,
    ) -> AlertOutboxRow | None:
        """建立並派送一筆告警（可依 account+code+contract 去重）。"""
        dk = f"{self._account_alias}:{code}:{contract_key or '*'}"
        if deduplicate and dk in self._active_conditions:
            return None
        if deduplicate:
            self._active_conditions.add(dk)

        tid = trace_id or f"tr-{uuid.uuid4().hex[:12]}"
        aid = f"al-{uuid.uuid4().hex[:12]}"
        safe_msg = redact_text(message)
        now_utc = self._clock.now_utc()
        now_us = to_utc_us(now_utc)

        needs_ext = "SMTP" in self._channels
        row = AlertOutboxRow(
            alert_id=aid,
            trace_id=tid,
            account_alias=self._account_alias,
            dedup_key=dk,
            severity=severity.value,
            code=code,
            contract_key=contract_key,
            message=safe_msg,
            created_at_us=now_us,
            delivery_state="PENDING" if needs_ext else "DELIVERED_LOCAL",
            attempts=0,
            next_retry_at_us=now_us if needs_ext else None,
        )
        with self._repo.begin_immediate() as sess:
            sess.add(row)

        if self._logger:
            lvl_fn = self._logger.error if severity in (AlertSeverity.HIGH, AlertSeverity.CRITICAL) else self._logger.warning
            lvl_fn(
                "alert",
                code,
                safe_msg,
                trace_id=tid,
                contract_key=contract_key,
                details={"alert_id": aid, "severity": severity.value},
            )

        if needs_ext:
            self.process_outbox(now_utc)

        return row

    def process_outbox(self, now_utc: datetime | None = None) -> int:
        """處理待派送或待重試之外部通知（10s / 30s / 120s 退避，終敗記 FAILED_FINAL）。"""
        ref_now = now_utc or self._clock.now_utc()
        now_us = to_utc_us(ref_now)
        processed = 0

        with self._repo.begin_immediate() as sess:
            rows = sess.scalars(
                select(AlertOutboxRow).where(
                    AlertOutboxRow.delivery_state.in_(("PENDING", "RETRYING")),
                    AlertOutboxRow.next_retry_at_us <= now_us,
                )
            ).all()

            for r in rows:
                processed += 1
                subject = f"[Shioaji-Guard {r.severity}] {r.code} ({r.account_alias})"
                body = f"時間：{to_taipei_iso(from_utc_us(r.created_at_us))}\n追蹤碼：{r.trace_id}\n訊息：{r.message}\n"
                try:
                    self._send_smtp(subject, body)
                    r.delivery_state = "DELIVERED"
                    r.attempts += 1
                    r.next_retry_at_us = None
                except Exception as exc:
                    r.attempts += 1
                    safe_err = redact_text(str(exc))
                    if r.attempts <= len(RETRY_BACKOFF_SECONDS):
                        delay_s = RETRY_BACKOFF_SECONDS[r.attempts - 1]
                        r.delivery_state = "RETRYING"
                        r.next_retry_at_us = to_utc_us(ref_now + timedelta(seconds=delay_s))
                    else:
                        r.delivery_state = "FAILED_FINAL"
                        r.next_retry_at_us = None
                    if self._logger:
                        self._logger.error(
                            "notifier",
                            "NOTIFY_DELIVERY_FAILED",
                            f"外部通知 {r.alert_id} 第 {r.attempts} 次送達失敗 ({r.delivery_state})：{safe_err}",
                            trace_id=r.trace_id,
                            details={"alert_id": r.alert_id, "attempts": r.attempts, "state": r.delivery_state},
                        )
        return processed

    def _send_smtp(self, subject: str, body: str) -> None:
        if self._smtp_sender is not None:
            self._smtp_sender(subject, body)
            return
        host = os.environ.get("SMTP_HOST", "").strip()
        port = int(os.environ.get("SMTP_PORT", "587"))
        user = os.environ.get("SMTP_USER", "").strip()
        passwd = os.environ.get("SMTP_PASSWORD", "").strip()
        to_addr = os.environ.get("SMTP_TO", "").strip()
        if not host or not to_addr:
            raise RuntimeError("尚未設定 SMTP_HOST / SMTP_TO 環境變數")
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = user or "shioaji-guard@localhost"
        msg["To"] = to_addr
        msg.set_content(body)
        with smtplib.SMTP(host, port, timeout=5.0) as smtp:
            smtp.starttls()
            if user and passwd:
                smtp.login(user, passwd)
            smtp.send_message(msg)

    def ack_alert(self, alert_id: str, actor: str, note: str) -> AlertOutboxRow | None:
        """確認已讀（SD 第 6 節：僅記錄已讀與備註，絕不解除交易鎖定）。"""
        now_us = to_utc_us(self._clock.now_utc())
        with self._repo.begin_immediate() as sess:
            row = sess.get(AlertOutboxRow, alert_id)
            if row is None:
                return None
            row.acknowledged_at_us = now_us
            row.acknowledged_by = actor
            row.ack_note = redact_text(note)
            return row
