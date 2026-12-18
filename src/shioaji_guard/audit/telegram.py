"""
Telegram Bot 即時通知模組 (Telegram Bot Notifier)。

參考使用者既有專案 `tonylin1211/ptt_monitor/notifier.py` 架構並依交易安全規格 (Shioaji_SD_v2.0.md 第 6 節) 強化：
1. 沿用官方 Telegram Bot HTTP API：`POST https://api.telegram.org/bot<TOKEN>/sendMessage`。
2. 憑證 (`TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`) **嚴格僅從環境變數 (`.env`) 讀取**，絕不寫入 YAML。
3. 訊息一律先經 `redact_text()` 脫敏，並採 `parse_mode="HTML"` + `html.escape()` 格式化，
   徹底避免事件代碼或契約代碼含底線（如 `BEAR_CALL_SPREAD`、`HARD_SL`、`MAIN_FUT`）時觸發舊版 Markdown 400 解析失敗。
4. 強制設定 `timeout=5.0` 秒，並正確處理 HTTP 429 `Retry-After`，所有例外輸出均自動遮蔽 Token。
"""

from __future__ import annotations

import html
import os
from typing import Any, Callable

import httpx

from shioaji_guard.bootstrap.logging_setup import redact_text


class TelegramRateLimitError(RuntimeError):
    """Telegram 回傳 HTTP 429，附帶建議等待秒數 (retry_after_s)。"""

    def __init__(self, message: str, retry_after_s: int = 10) -> None:
        super().__init__(message)
        self.retry_after_s = max(1, int(retry_after_s))


class TelegramNotifier:
    """安全且具超時保護之 Telegram Bot 推播器。"""

    def __init__(
        self,
        *,
        bot_token: str | None = None,
        chat_id: str | None = None,
        timeout_s: float = 5.0,
        http_post: Callable[[str, dict[str, Any], float], tuple[int, str]] | None = None,
    ) -> None:
        self._explicit_token = bot_token
        self._explicit_chat_id = chat_id
        self._timeout_s = timeout_s
        self._http_post = http_post

    @property
    def bot_token(self) -> str:
        return (self._explicit_token if self._explicit_token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()

    @property
    def chat_id(self) -> str:
        return (self._explicit_chat_id if self._explicit_chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")).strip()

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def format_alert_html(
        self,
        *,
        severity: str,
        environment: str,
        account_alias: str,
        account_mask: str,
        code: str,
        message: str,
        trace_id: str,
        contract_key: str | None = None,
        taipei_time: str = "",
        broker_label: str = "SINOPAC",
        instance_name: str = "",
    ) -> str:
        """組裝安全脫敏之 HTML 訊息（v3.0 FR16 強制標示券商與實例代號，防多實例混淆）。"""
        icon = "🚨" if severity in ("CRITICAL", "HIGH") else "⚠️" if severity == "WARNING" else "ℹ️"
        e_sev = html.escape(severity)
        e_env = html.escape(environment)
        e_broker = html.escape(broker_label.upper())
        e_acct = html.escape(f"{account_alias} ({account_mask})")
        e_code = html.escape(code)
        e_msg = html.escape(redact_text(message, [self.bot_token] if self.bot_token else None))
        e_tid = html.escape(trace_id)

        lines = [
            f"{icon} <b>[Guard {e_sev}][{e_broker}][{e_env}]</b>",
        ]
        if instance_name:
            lines.append(f"<b>實例：</b>{html.escape(instance_name)}")
        lines.extend(
            [
                f"<b>帳戶：</b>{e_acct}",
                f"<b>事件代碼：</b><code>{e_code}</code>",
            ]
        )
        if contract_key:
            lines.append(f"<b>契約／組合：</b><code>{html.escape(contract_key)}</code>")
        lines.append(f"<b>說明：</b>{e_msg}")
        lines.append(f"<b>追蹤碼：</b><code>{e_tid}</code>")
        if taipei_time:
            lines.append(f"<b>時間：</b>{html.escape(taipei_time)}")
        if severity == "CRITICAL":
            app_hint = "凱基隨身營業員／大三元" if broker_label.upper() == "KGI" else "永豐大戶投／好神通"
            lines.append(f"<b>請立即開啟{app_hint}核對部位與委託！</b>")
        return "\n".join(lines)

    def send_html(self, html_text: str) -> None:
        """發送 HTML 格式訊息至指定 Telegram chat_id；失敗拋出已脫敏例外。"""
        token = self.bot_token
        cid = self.chat_id
        if not token or not cid:
            raise RuntimeError("尚未設定 TELEGRAM_BOT_TOKEN 或 TELEGRAM_CHAT_ID 環境變數")

        safe_html = redact_text(html_text, [token])
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload: dict[str, Any] = {
            "chat_id": cid,
            "text": safe_html,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }

        try:
            if self._http_post is not None:
                status_code, body = self._http_post(url, payload, self._timeout_s)
            else:
                with httpx.Client(timeout=self._timeout_s) as client:
                    resp = client.post(url, json=payload)
                    status_code, body = resp.status_code, resp.text
        except Exception as exc:
            safe_err = redact_text(str(exc), [token])
            raise RuntimeError(f"Telegram 網路連線異常：{safe_err}") from None

        if status_code == 200:
            return
        safe_body = redact_text(body[:300], [token])
        if status_code == 429:
            retry_after = 10
            try:
                import json

                parsed = json.loads(body)
                retry_after = int(parsed.get("parameters", {}).get("retry_after", 10))
            except Exception:
                pass
            raise TelegramRateLimitError(f"Telegram 頻率限制 (429)：{safe_body}", retry_after_s=retry_after)
        raise RuntimeError(f"Telegram API 回應錯誤 HTTP {status_code}：{safe_body}")
