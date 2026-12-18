r"""
結構化 JSON Lines 日誌、依日期目錄整理與嚴格機敏遮罩模組 (Structured Logging)。

完全對應 SD 第 7 節與使用者開發習慣：
1. 所有日誌整齊存放於專案根目錄 `./LOGS/YYYY-MM-DD/<service>.jsonl`
   （例如 `LOGS/2026-12-17/app.jsonl`、`LOGS/2026-12-17/audit.jsonl`、`LOGS/2026-12-17/watchdog.jsonl`）。
2. 每筆日誌皆為標準 JSON Lines，包含：
   `ts_utc`, `ts_taipei`, `trading_day`, `mode`, `level`, `service`, `module`,
   `event_code`, `trace_id`, `contract_key`, `rule_version`, `position_revision`,
   `quote_age_ms`, `latency_ms`, `error_code`, `reason`, `details`。
3. 雙層機敏遮罩（驗收 T17）：
   - 自動遮罩環境變數中的 `SHIOAJI_API_KEY`、`SHIOAJI_SECRET_KEY`、`SHIOAJI_CA_PASSWD`、`SMTP_PASSWORD`、`SESSION_SECRET` 等實際值。
   - 自動遮罩鍵名含 `key/secret/password/token/ca_path/person_id/cookie` 的字典欄位。
   - 自動遮罩疑似臺灣身分證字號 (`[A-Z][12]\d{8}`) 與 `.pfx/.p12` 憑證路徑。
4. 跨日自動切換日期資料夾並壓縮前日 `.jsonl` 為 `.jsonl.gz`，並提供安全過期清理函式。
"""

from __future__ import annotations

import gzip
import json
import logging
import os
import re
import shutil
import threading
import traceback
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from shioaji_guard.domain.clock import Clock, SystemClock, taipei_date, to_taipei_iso

# 機敏鍵名、憑證路徑與臺灣身分證字號遮罩規則
_SENSITIVE_KEY_RE = re.compile(
    r"(api_?key|secret|password|passwd|token|cookie|authorization|ca_?path|ca_?passwd|person_?id|cert)",
    re.IGNORECASE,
)
_SENSITIVE_KV_RE = re.compile(
    r"((?:api_?key|secret_?key|password|passwd|ca_?passwd|token|person_?id|cookie)\s*[=:]\s*)([^\s,;\"'{}]+)",
    re.IGNORECASE,
)
_TW_ID_RE = re.compile(r"\b[A-Z][12]\d{8}\b")
_CERT_PATH_RE = re.compile(r"(?:/[\w.\-]+)+\.(?:pfx|p12|pem|key)", re.IGNORECASE)
_TG_BOT_URL_RE = re.compile(r"(bot)\d+:[A-Za-z0-9_-]{20,}")

_ENV_SECRET_KEYS = (
    "SHIOAJI_API_KEY",
    "SHIOAJI_SECRET_KEY",
    "SHIOAJI_CA_PASSWD",
    "SHIOAJI_CA_PASSWORD",
    "SHIOAJI_CA_PATH",
    "SHIOAJI_PERSON_ID",
    "KGI_PERSON_ID",
    "KGI_PASSWORD",
    "KGI_CA_PASSWORD",
    "KGI_CA_PATH",
    "KGI_ACCOUNT_ID",
    "GUARD_SESSION_SECRET",
    "GUARD_OPERATOR_PASSWORD",
    "GUARD_VIEWER_PASSWORD",
    "SMTP_PASSWORD",
    "TELEGRAM_BOT_TOKEN",
)


def _active_env_secrets() -> list[str]:
    vals: list[str] = []
    for k in _ENV_SECRET_KEYS:
        v = os.environ.get(k, "").strip()
        if len(v) >= 4:
            vals.append(v)
    return vals


def redact_text(text: str, extra_secrets: list[str] | None = None) -> str:
    """遮罩字串中所有已知金鑰、憑證路徑、密碼與身分證字號。"""
    if not text:
        return text
    out = _SENSITIVE_KV_RE.sub(r"\1***REDACTED***", text)
    out = _TG_BOT_URL_RE.sub(r"\1***REDACTED***", out)
    out = _TW_ID_RE.sub("***ID_REDACTED***", out)
    out = _CERT_PATH_RE.sub("***CERT_PATH_REDACTED***", out)
    for secret in _active_env_secrets() + (extra_secrets or []):
        if secret and len(secret) >= 4 and secret in out:
            out = out.replace(secret, "***REDACTED***")
    return out


def redact_obj(value: Any, extra_secrets: list[str] | None = None) -> Any:
    """遞迴遮罩字典、串列與字串中的機敏資訊。"""
    if isinstance(value, str):
        return redact_text(value, extra_secrets)
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if _SENSITIVE_KEY_RE.search(str(k)):
                cleaned[k] = "***REDACTED***"
            else:
                cleaned[k] = redact_obj(v, extra_secrets)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [redact_obj(x, extra_secrets) for x in value]
    return value


class DailyDateJsonlHandler(logging.Handler):
    """執行緒安全、依台北日期自動建立 `LOGS/YYYY-MM-DD/<service>.jsonl` 之日誌寫入器。"""

    def __init__(
        self,
        log_root: str | Path,
        service: str,
        mode: str,
        *,
        rotate_daily: bool = True,
        compress: bool = True,
        clock: Clock | None = None,
        extra_secrets: list[str] | None = None,
    ) -> None:
        super().__init__()
        self._root = Path(log_root)
        self._service = service
        self._mode = mode
        self._rotate_daily = rotate_daily
        self._compress = compress
        self._clock = clock or SystemClock()
        self._extra_secrets = extra_secrets or []
        self._lock = threading.RLock()
        self._current_date: date | None = None
        self._current_path: Path | None = None
        self._stream: Any = None
        self._ensure_stream(taipei_date(self._clock.now_utc()))

    @property
    def current_path(self) -> Path | None:
        return self._current_path

    def _ensure_stream(self, target_date: date) -> None:
        if self._stream is not None and (not self._rotate_daily or self._current_date == target_date):
            return
        old_path = self._current_path
        if self._stream is not None:
            try:
                self._stream.flush()
                self._stream.close()
            finally:
                self._stream = None
        if self._compress and old_path is not None and old_path.exists():
            gz_path = old_path.with_suffix(old_path.suffix + ".gz")
            try:
                with old_path.open("rb") as fi, gzip.open(gz_path, "wb") as fo:
                    shutil.copyfileobj(fi, fo)
                old_path.unlink(missing_ok=True)
            except OSError:
                pass
        day_dir = self._root / target_date.isoformat()
        day_dir.mkdir(parents=True, exist_ok=True)
        path = day_dir / f"{self._service}.jsonl"
        self._stream = path.open("a", encoding="utf-8")
        self._current_date = target_date
        self._current_path = path

    def emit(self, record: logging.LogRecord) -> None:
        try:
            now_utc = self._clock.now_utc()
            now_date = taipei_date(now_utc)
            exc_text: str | None = None
            if record.exc_info and record.exc_info[0] is not None:
                exc_text = "".join(traceback.format_exception(*record.exc_info))
            elif getattr(record, "sg_exception", None):
                exc_text = str(getattr(record, "sg_exception"))

            payload: dict[str, Any] = {
                "ts_utc": now_utc.isoformat(),
                "ts_taipei": to_taipei_iso(now_utc),
                "trading_day": getattr(record, "sg_trading_day", now_date.isoformat()),
                "mode": getattr(record, "sg_mode", self._mode),
                "level": record.levelname,
                "service": self._service,
                "module": getattr(record, "sg_module", record.module),
                "event_code": getattr(record, "sg_event_code", "GENERAL"),
                "trace_id": getattr(record, "sg_trace_id", None),
                "contract_key": getattr(record, "sg_contract_key", None),
                "rule_version": getattr(record, "sg_rule_version", None),
                "position_revision": getattr(record, "sg_position_revision", None),
                "quote_age_ms": getattr(record, "sg_quote_age_ms", None),
                "latency_ms": getattr(record, "sg_latency_ms", None),
                "error_code": getattr(record, "sg_error_code", None),
                "reason": redact_text(
                    str(getattr(record, "sg_reason", None) or record.getMessage()),
                    self._extra_secrets,
                ),
                "exception": redact_text(exc_text, self._extra_secrets) if exc_text else None,
            }
            details = getattr(record, "sg_details", None)
            if details is not None:
                payload["details"] = redact_obj(details, self._extra_secrets)

            line = json.dumps(payload, ensure_ascii=False, default=str)
            with self._lock:
                self._ensure_stream(now_date)
                assert self._stream is not None
                self._stream.write(line + "\n")
                self._stream.flush()
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        with self._lock:
            if self._stream is not None:
                try:
                    self._stream.flush()
                    self._stream.close()
                finally:
                    self._stream = None
        super().close()


class GuardLogger:
    """強型別結構化日誌封裝，供系統所有模組統一記錄完整稽核與運作軌跡。"""

    def __init__(self, logger: logging.Logger, mode: str, service: str) -> None:
        self._logger = logger
        self.mode = mode
        self.service = service

    def log(
        self,
        level: int,
        module: str,
        event_code: str,
        reason: str,
        *,
        trading_day: str | None = None,
        trace_id: str | None = None,
        contract_key: str | None = None,
        rule_version: str | None = None,
        position_revision: int | None = None,
        quote_age_ms: float | None = None,
        latency_ms: float | None = None,
        error_code: str | None = None,
        exception: BaseException | str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        exc_info = exception if isinstance(exception, BaseException) else None
        extra: dict[str, Any] = {
            "sg_mode": self.mode,
            "sg_module": module,
            "sg_event_code": event_code,
            "sg_trace_id": trace_id,
            "sg_contract_key": contract_key,
            "sg_rule_version": rule_version,
            "sg_position_revision": position_revision,
            "sg_quote_age_ms": round(quote_age_ms, 2) if quote_age_ms is not None else None,
            "sg_latency_ms": round(latency_ms, 2) if latency_ms is not None else None,
            "sg_error_code": error_code,
            "sg_reason": reason,
            "sg_exception": str(exception) if isinstance(exception, str) else None,
            "sg_details": details,
        }
        if trading_day is not None:
            extra["sg_trading_day"] = trading_day
        self._logger.log(level, reason, exc_info=exc_info, extra=extra)

    def debug(self, module: str, event_code: str, reason: str, **kwargs: Any) -> None:
        self.log(logging.DEBUG, module, event_code, reason, **kwargs)

    def info(self, module: str, event_code: str, reason: str, **kwargs: Any) -> None:
        self.log(logging.INFO, module, event_code, reason, **kwargs)

    def warning(self, module: str, event_code: str, reason: str, **kwargs: Any) -> None:
        self.log(logging.WARNING, module, event_code, reason, **kwargs)

    def error(self, module: str, event_code: str, reason: str, **kwargs: Any) -> None:
        self.log(logging.ERROR, module, event_code, reason, **kwargs)

    def close(self) -> None:
        for h in list(self._logger.handlers):
            h.close()
            self._logger.removeHandler(h)


def setup_guard_logging(
    log_dir: str | Path,
    *,
    service: str,
    mode: str,
    level: str = "INFO",
    rotate_daily: bool = True,
    compress: bool = True,
    clock: Clock | None = None,
    console: bool = True,
    extra_secrets: list[str] | None = None,
) -> GuardLogger:
    """建立依日期資料夾整理之結構化日誌器 (`LOGS/YYYY-MM-DD/<service>.jsonl`)。"""
    py_logger = logging.getLogger(f"shioaji_guard.{service}.{id(clock or log_dir)}")
    py_logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    py_logger.propagate = False
    for h in list(py_logger.handlers):
        h.close()
        py_logger.removeHandler(h)

    py_logger.addHandler(
        DailyDateJsonlHandler(
            log_root=log_dir,
            service=service,
            mode=mode,
            rotate_daily=rotate_daily,
            compress=compress,
            clock=clock,
            extra_secrets=extra_secrets,
        )
    )

    if console:
        ch = logging.StreamHandler()
        ch.setLevel(getattr(logging, level.upper(), logging.INFO))

        class _RedactingConsoleFormatter(logging.Formatter):
            def format(self, record: logging.LogRecord) -> str:
                ts = to_taipei_iso((clock or SystemClock()).now_utc())
                mod = getattr(record, "sg_module", record.module)
                code = getattr(record, "sg_event_code", "GENERAL")
                tid = getattr(record, "sg_trace_id", None)
                tid_s = f" trace={tid}" if tid else ""
                msg = redact_text(record.getMessage(), extra_secrets)
                return f"[{ts}] [{record.levelname}] [{service}/{mod}] [{code}]{tid_s} {msg}"

        ch.setFormatter(_RedactingConsoleFormatter())
        py_logger.addHandler(ch)

    return GuardLogger(py_logger, mode=mode, service=service)


def cleanup_logs(
    log_root: str | Path,
    *,
    system_retention_days: int = 30,
    audit_retention_days: int = 365,
    today: date | None = None,
    protected_dates: set[date] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    依保留日數清理已輪替過期日誌（對應 SD 第 7 節與驗收 T17）：
    - 保留今日與 `protected_dates`（有未結案件／MANUAL 追蹤紀錄的交易日絕不刪除！）。
    - 分別套用系統日誌保留天數 (預設 30 天) 與稽核日誌保留天數 (預設 365 天)。
    - 回傳清理數量、釋放位元組數與失敗原因清單。
    """
    root = Path(log_root)
    ref_today = today or taipei_date(SystemClock().now_utc())
    protected = protected_dates or set()
    sys_cutoff = ref_today - timedelta(days=system_retention_days)
    aud_cutoff = ref_today - timedelta(days=audit_retention_days)

    deleted_files: list[str] = []
    freed_bytes = 0
    errors: list[str] = []

    if not root.exists():
        return {"deleted_count": 0, "freed_bytes": 0, "deleted_files": [], "errors": []}

    for day_dir in sorted(root.iterdir()):
        if not day_dir.is_dir():
            continue
        try:
            d = date.fromisoformat(day_dir.name)
        except ValueError:
            continue
        if d >= ref_today or d in protected:
            continue

        for f in sorted(day_dir.iterdir()):
            if not f.is_file():
                continue
            is_audit = f.name.startswith("audit")
            cutoff = aud_cutoff if is_audit else sys_cutoff
            if d < cutoff:
                try:
                    sz = f.stat().st_size
                    if not dry_run:
                        f.unlink()
                    deleted_files.append(str(f))
                    freed_bytes += sz
                except OSError as exc:
                    errors.append(f"{f}: {exc}")

        if not dry_run:
            try:
                if not any(day_dir.iterdir()):
                    day_dir.rmdir()
            except OSError:
                pass

    return {
        "deleted_count": len(deleted_files),
        "freed_bytes": freed_bytes,
        "deleted_files": deleted_files,
        "errors": errors,
    }
