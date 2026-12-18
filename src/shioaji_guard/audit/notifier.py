"""
稽核通知派送、多通道獨立重試 (LOCAL / TELEGRAM / SMTP) 與安全 CSV 匯出模組。

落實 SD v1.0 第 6、7 節與 SD v2.0 第 6 節（驗收 T17、T26）：
1. 告警依 `(account_alias, code, contract_key)` 去重；恢復後重現立即通知。
2. `LOCAL` 畫面與結構化日誌為基本通知；另支援 **Telegram Bot (`HTML` 安全跳脫)** 與 **SMTP (TLS)**。
3. 透過 `alert_channel_delivery` 獨立追蹤各外部通道派送狀態：
   - 失敗依 `10、30、120` 秒退避重試（Telegram 429 尊重 `Retry-After`）。
   - `CRITICAL` 告警永不受一般速率節流靜音。
   - 若啟用 `fallback_to_smtp_on_fail` 且 Telegram 最終失敗 (`FAILED_FINAL`)，自動建立 SMTP 備援派送（參考 `ptt_monitor/notifier.py` 備援設計）。
4. 確認已讀 (`ack_alert`) 僅記錄已讀時間與備註，**絕不解除交易鎖定或 MANUAL 狀態**。
5. `export_safe_csv()` 針對開頭含 `=`, `+`, `-`, `@`, `\t`, `\r` 者前置單引號 `'` 防公式注入。
"""

from __future__ import annotations

import csv
import io
import os
import smtplib
import time
import uuid
from collections import deque
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import Any, Callable, Sequence

from sqlalchemy import select

from shioaji_guard.audit.telegram import TelegramNotifier, TelegramRateLimitError
from shioaji_guard.bootstrap.config import TelegramConfig
from shioaji_guard.bootstrap.logging_setup import GuardLogger, redact_text
from shioaji_guard.db.models import AlertChannelDeliveryRow, AlertOutboxRow
from shioaji_guard.db.repository import GuardRepository
from shioaji_guard.domain.clock import Clock, SystemClock, from_utc_us, to_taipei_iso, to_utc_us
from shioaji_guard.domain.enums import AlertSeverity

# SD 第 7 節：通知失敗重試間隔（秒）
RETRY_BACKOFF_SECONDS = (10, 30, 120)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_SEVERITY_RANK = {
    AlertSeverity.INFO.value: 1,
    AlertSeverity.WARNING.value: 2,
    AlertSeverity.HIGH.value: 3,
    AlertSeverity.CRITICAL.value: 4,
}


def sanitize_csv_cell(value: Any) -> str:
    """防試算表公式注入：開頭為 = / + / - / @ / Tab / CR 時前置單引號。"""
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
    """管理系統告警持久化、去重、確認已讀與多通道 (LOCAL / TELEGRAM / SMTP) 獨立重試派送。"""

    def __init__(
        self,
        repo: GuardRepository,
        *,
        account_alias: str,
        channels: list[str],
        environment_name: str = "REPLAY",
        account_mask: str = "****",
        broker_label: str = "SINOPAC",
        instance_name: str = "",
        telegram_config: TelegramConfig | None = None,
        telegram_notifier: TelegramNotifier | None = None,
        clock: Clock | None = None,
        logger: GuardLogger | None = None,
        smtp_sender: Callable[[str, str], None] | None = None,
    ) -> None:
        self._repo = repo
        self._account_alias = account_alias
        self._account_mask = account_mask
        self._environment_name = environment_name
        self._broker_label = broker_label.upper()
        self._instance_name = instance_name
        self._channels = [c.upper() for c in channels]
        self._tg_cfg = telegram_config or TelegramConfig()
        self._tg = telegram_notifier or TelegramNotifier()
        self._clock = clock or SystemClock()
        self._logger = logger
        self._smtp_sender = smtp_sender
        self._active_conditions: set[str] = set()
        self._tg_recent_sent_mono: deque[float] = deque()

    def set_account_mask(self, mask: str) -> None:
        self._account_mask = mask

    def clear_condition(self, code: str, contract_key: str | None = None) -> None:
        dk = f"{self._account_alias}:{code}:{contract_key or '*'}"
        self._active_conditions.discard(dk)

    def _should_notify_telegram(self, severity: AlertSeverity) -> bool:
        if not (self._tg_cfg.enabled or "TELEGRAM" in self._channels):
            return False
        if severity == AlertSeverity.CRITICAL:
            return True
        return _SEVERITY_RANK.get(severity.value, 0) >= _SEVERITY_RANK.get(self._tg_cfg.min_severity.value, 3)

    def _check_tg_rate_limit(self, severity: AlertSeverity) -> bool:
        """非 CRITICAL 套用每分鐘速率節流；CRITICAL 永不靜音。"""
        if severity == AlertSeverity.CRITICAL:
            return True
        now_m = time.monotonic()
        while self._tg_recent_sent_mono and now_m - self._tg_recent_sent_mono[0] > 60.0:
            self._tg_recent_sent_mono.popleft()
        if len(self._tg_recent_sent_mono) >= self._tg_cfg.rate_limit_per_minute:
            return False
        return True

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
        """建立並派送一筆告警（可依 account+code+contract 去重；CRITICAL 永不靜音）。"""
        dk = f"{self._account_alias}:{code}:{contract_key or '*'}"
        if deduplicate and severity != AlertSeverity.CRITICAL and dk in self._active_conditions:
            return None
        if deduplicate:
            self._active_conditions.add(dk)

        tid = trace_id or f"tr-{uuid.uuid4().hex[:12]}"
        aid = f"al-{uuid.uuid4().hex[:12]}"
        extra_secrets = [self._tg.bot_token] if self._tg.bot_token else None
        safe_msg = redact_text(message, extra_secrets)
        now_utc = self._clock.now_utc()
        now_us = to_utc_us(now_utc)

        want_smtp = "SMTP" in self._channels
        want_tg = self._should_notify_telegram(severity)
        needs_ext = want_smtp or want_tg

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
            # LOCAL 通道永遠立即記錄送達
            sess.add(
                AlertChannelDeliveryRow(
                    delivery_id=f"dl-{uuid.uuid4().hex[:12]}",
                    alert_id=aid,
                    channel="LOCAL",
                    delivery_state="DELIVERED_LOCAL",
                    attempts=1,
                    next_retry_at_us=None,
                    updated_at_us=now_us,
                )
            )
            if want_tg:
                sess.add(
                    AlertChannelDeliveryRow(
                        delivery_id=f"dl-{uuid.uuid4().hex[:12]}",
                        alert_id=aid,
                        channel="TELEGRAM",
                        delivery_state="PENDING",
                        attempts=0,
                        next_retry_at_us=now_us,
                        updated_at_us=now_us,
                    )
                )
            if want_smtp:
                sess.add(
                    AlertChannelDeliveryRow(
                        delivery_id=f"dl-{uuid.uuid4().hex[:12]}",
                        alert_id=aid,
                        channel="SMTP",
                        delivery_state="PENDING",
                        attempts=0,
                        next_retry_at_us=now_us,
                        updated_at_us=now_us,
                    )
                )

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
        """獨立處理 TELEGRAM 與 SMTP 待派送／待重試佇列（10/30/120s 退避，終敗記 FAILED_FINAL）。"""
        ref_now = now_utc or self._clock.now_utc()
        now_us = to_utc_us(ref_now)
        processed = 0

        with self._repo.begin_immediate() as sess:
            deliveries = sess.scalars(
                select(AlertChannelDeliveryRow).where(
                    AlertChannelDeliveryRow.channel.in_(("TELEGRAM", "SMTP")),
                    AlertChannelDeliveryRow.delivery_state.in_(("PENDING", "RETRYING")),
                    AlertChannelDeliveryRow.next_retry_at_us <= now_us,
                )
            ).all()

            touched_alerts: set[str] = set()
            for d_row in deliveries:
                alert = sess.get(AlertOutboxRow, d_row.alert_id)
                if alert is None:
                    continue
                touched_alerts.add(alert.alert_id)
                sev_enum = AlertSeverity(alert.severity)

                if d_row.channel == "TELEGRAM":
                    if not self._check_tg_rate_limit(sev_enum):
                        d_row.delivery_state = "RETRYING"
                        d_row.next_retry_at_us = to_utc_us(ref_now + timedelta(seconds=10))
                        d_row.last_error = "RATE_LIMITED_LOCAL"
                        d_row.updated_at_us = now_us
                        continue
                    processed += 1
                    try:
                        html_msg = self._tg.format_alert_html(
                            severity=alert.severity,
                            environment=self._environment_name,
                            account_alias=alert.account_alias,
                            account_mask=self._account_mask,
                            code=alert.code,
                            message=alert.message,
                            trace_id=alert.trace_id,
                            contract_key=alert.contract_key,
                            taipei_time=to_taipei_iso(from_utc_us(alert.created_at_us)),
                            broker_label=self._broker_label,
                            instance_name=self._instance_name,
                        )
                        self._tg.send_html(html_msg)
                        d_row.delivery_state = "DELIVERED"
                        d_row.attempts += 1
                        d_row.next_retry_at_us = None
                        d_row.last_error = None
                        d_row.updated_at_us = now_us
                        self._tg_recent_sent_mono.append(time.monotonic())
                    except Exception as exc:
                        d_row.attempts += 1
                        safe_err = redact_text(str(exc), [self._tg.bot_token] if self._tg.bot_token else None)
                        d_row.last_error = safe_err
                        d_row.updated_at_us = now_us
                        if d_row.attempts <= len(RETRY_BACKOFF_SECONDS):
                            delay_s = (
                                exc.retry_after_s
                                if isinstance(exc, TelegramRateLimitError)
                                else RETRY_BACKOFF_SECONDS[d_row.attempts - 1]
                            )
                            d_row.delivery_state = "RETRYING"
                            d_row.next_retry_at_us = to_utc_us(ref_now + timedelta(seconds=delay_s))
                        else:
                            d_row.delivery_state = "FAILED_FINAL"
                            d_row.next_retry_at_us = None
                            # Telegram 終敗時，若設定啟用備援且尚未建立 SMTP 派送 -> 自動補發 SMTP 備援
                            if self._tg_cfg.fallback_to_smtp_on_fail and (
                                self._smtp_sender is not None or bool(os.environ.get("SMTP_HOST", "").strip())
                            ):
                                existing_smtp = sess.scalars(
                                    select(AlertChannelDeliveryRow).where(
                                        AlertChannelDeliveryRow.alert_id == alert.alert_id,
                                        AlertChannelDeliveryRow.channel == "SMTP",
                                    )
                                ).first()
                                if existing_smtp is None:
                                    sess.add(
                                        AlertChannelDeliveryRow(
                                            delivery_id=f"dl-{uuid.uuid4().hex[:12]}",
                                            alert_id=alert.alert_id,
                                            channel="SMTP",
                                            delivery_state="PENDING",
                                            attempts=0,
                                            next_retry_at_us=now_us,
                                            last_error="FALLBACK_FROM_TELEGRAM",
                                            updated_at_us=now_us,
                                        )
                                    )
                        if self._logger:
                            self._logger.error(
                                "notifier",
                                "TELEGRAM_DELIVERY_FAILED",
                                f"Telegram 通知 {alert.alert_id} 第 {d_row.attempts} 次失敗 ({d_row.delivery_state})：{safe_err}",
                                trace_id=alert.trace_id,
                                details={"alert_id": alert.alert_id, "attempts": d_row.attempts, "state": d_row.delivery_state},
                            )

                elif d_row.channel == "SMTP":
                    processed += 1
                    subject = f"[Guard {alert.severity}][{self._broker_label}][{self._environment_name}] {alert.code} ({alert.account_alias})"
                    body = f"時間：{to_taipei_iso(from_utc_us(alert.created_at_us))}\n追蹤碼：{alert.trace_id}\n訊息：{alert.message}\n"
                    try:
                        self._send_smtp(subject, body)
                        d_row.delivery_state = "DELIVERED"
                        d_row.attempts += 1
                        d_row.next_retry_at_us = None
                        d_row.last_error = None
                        d_row.updated_at_us = now_us
                    except Exception as exc:
                        d_row.attempts += 1
                        safe_err = redact_text(str(exc))
                        d_row.last_error = safe_err
                        d_row.updated_at_us = now_us
                        if d_row.attempts <= len(RETRY_BACKOFF_SECONDS):
                            delay_s = RETRY_BACKOFF_SECONDS[d_row.attempts - 1]
                            d_row.delivery_state = "RETRYING"
                            d_row.next_retry_at_us = to_utc_us(ref_now + timedelta(seconds=delay_s))
                        else:
                            d_row.delivery_state = "FAILED_FINAL"
                            d_row.next_retry_at_us = None
                        if self._logger:
                            self._logger.error(
                                "notifier",
                                "NOTIFY_DELIVERY_FAILED",
                                f"外部通知 {alert.alert_id} 第 {d_row.attempts} 次送達失敗 ({d_row.delivery_state})：{safe_err}",
                                trace_id=alert.trace_id,
                                details={"alert_id": alert.alert_id, "attempts": d_row.attempts, "state": d_row.delivery_state},
                            )

            # 同步彙整主表 AlertOutboxRow.delivery_state 與 attempts（維持向下相容）
            for aid in touched_alerts:
                alert = sess.get(AlertOutboxRow, aid)
                if alert is None:
                    continue
                ext_rows = sess.scalars(
                    select(AlertChannelDeliveryRow).where(
                        AlertChannelDeliveryRow.alert_id == aid,
                        AlertChannelDeliveryRow.channel.in_(("TELEGRAM", "SMTP")),
                    )
                ).all()
                if not ext_rows:
                    continue
                states = {r.delivery_state for r in ext_rows}
                alert.attempts = max(r.attempts for r in ext_rows)
                if states == {"DELIVERED"}:
                    alert.delivery_state = "DELIVERED"
                    alert.next_retry_at_us = None
                elif "RETRYING" in states or "PENDING" in states:
                    alert.delivery_state = "RETRYING"
                    next_ts = [r.next_retry_at_us for r in ext_rows if r.next_retry_at_us is not None]
                    alert.next_retry_at_us = min(next_ts) if next_ts else None
                elif "DELIVERED" in states:
                    alert.delivery_state = "DELIVERED_PARTIAL"
                    alert.next_retry_at_us = None
                else:
                    alert.delivery_state = "FAILED_FINAL"
                    alert.next_retry_at_us = None

        return processed

    def send_telegram_test(self, actor: str) -> dict[str, Any]:
        """P04 操作者測試發送 Telegram 訊息（不觸發任何交易，回傳送達結果與 trace_id）。"""
        tid = f"tgtest-{uuid.uuid4().hex[:10]}"
        now_utc = self._clock.now_utc()
        html_msg = self._tg.format_alert_html(
            severity="INFO",
            environment=self._environment_name,
            account_alias=self._account_alias,
            account_mask=self._account_mask,
            code="TELEGRAM_TEST",
            message=f"操作者 {actor} 觸發 Telegram 通道連線測試成功（本訊息僅供測試，無任何下單行為）。",
            trace_id=tid,
            taipei_time=to_taipei_iso(now_utc),
        )
        try:
            self._tg.send_html(html_msg)
            if self._logger:
                self._logger.info("notifier", "TELEGRAM_TEST_OK", f"操作者 {actor} Telegram 測試推播成功", trace_id=tid)
            return {"ok": True, "trace_id": tid, "message": "Telegram 測試訊息已成功送達"}
        except Exception as exc:
            safe_err = redact_text(str(exc), [self._tg.bot_token] if self._tg.bot_token else None)
            if self._logger:
                self._logger.error("notifier", "TELEGRAM_TEST_FAILED", f"Telegram 測試推播失敗：{safe_err}", trace_id=tid)
            return {"ok": False, "trace_id": tid, "message": safe_err}

    def get_channel_deliveries(self, alert_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
        """查詢指定告警於各通道 (LOCAL/TELEGRAM/SMTP) 之獨立送達明細。"""
        if not alert_ids:
            return {}
        out: dict[str, list[dict[str, Any]]] = {}
        with self._repo.session() as sess:
            rows = sess.scalars(
                select(AlertChannelDeliveryRow).where(AlertChannelDeliveryRow.alert_id.in_(alert_ids))
            ).all()
        for r in rows:
            out.setdefault(r.alert_id, []).append(
                {
                    "channel": r.channel,
                    "delivery_state": r.delivery_state,
                    "attempts": r.attempts,
                    "last_error": r.last_error,
                }
            )
        return out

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
