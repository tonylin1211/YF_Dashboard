"""
本機身分驗證、Session Cookie、CSRF 防護與角色權限控管模組 (Auth & RBAC)。

落實 SA 第 2 節、SD 第 6 節與驗收案例 T18：
1. 本機帳密採 `hashlib.scrypt` 加鹽雜湊，絕不明文儲存密碼，且不記錄於日誌。
2. 登入成功發放短效期 Session Cookie：
   - `HttpOnly=True`
   - `SameSite=Strict`
   - `Secure` 依設定 `api.require_https_cookie` 控制（遠端反向代理 HTTPS 必開，本機 loopback 測試可設 false）。
3. 所有變更類請求 (`POST` / `PUT` / `DELETE`) 必須同時通過：
   - Session 有效（否則 401）。
   - `X-CSRF-Token` 標頭與 Session 內 CSRF token 常數時間比對一致（否則 403）。
   - 若請求帶有 `Origin` 或 `Referer`，必須與本機 Host 同源（否則 403）。
4. 權限分級：
   - `OPERATOR`：可檢視與執行規則修改、預覽、啟用、停用、緊急停止、對帳、告警確認。
   - `VIEWER`：僅可唯讀檢視與匯出，所有控制與交易操作強制回傳 `403`。
5. 啟用交易授權 (`/api/v1/control/arm`) 要求重新驗證密碼 (`verify_password`)。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from shioaji_guard.domain.enums import UserRole

SESSION_COOKIE_NAME = "shioaji_guard_sid"


@dataclass(frozen=True, slots=True)
class LocalUser:
    """本機使用者帳號定義（僅保存 scrypt 鹽值與雜湊）。"""

    username: str
    role: UserRole
    salt_hex: str
    hash_hex: str


@dataclass(slots=True)
class AuthSession:
    """登入後發放之短效期 Session 記錄。"""

    session_id: str
    username: str
    role: UserRole
    csrf_token: str
    created_at: datetime
    expires_at: datetime
    last_seen_at: datetime


def _hash_password(password: str, salt: bytes) -> str:
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return dk.hex()


def make_user(username: str, password: str, role: UserRole) -> LocalUser:
    salt = secrets.token_bytes(16)
    return LocalUser(
        username=username,
        role=role,
        salt_hex=salt.hex(),
        hash_hex=_hash_password(password, salt),
    )


class AuthManager:
    """本機帳密、Session 與簡易防暴力登入節流管理器。"""

    def __init__(
        self,
        *,
        session_ttl_minutes: int = 120,
        operator_password: str | None = None,
        viewer_password: str | None = None,
        environment_name: str = "REPLAY",
    ) -> None:
        self._ttl = timedelta(minutes=session_ttl_minutes)
        self._lock = threading.Lock()
        self._sessions: dict[str, AuthSession] = {}
        self._login_failures: dict[str, list[float]] = {}

        # 從環境變數讀取操作者與唯讀檢視者密碼；REPLAY 模式提供明確的本機展示預設密碼
        op_pwd = operator_password or os.environ.get("GUARD_OPERATOR_PASSWORD")
        vw_pwd = viewer_password or os.environ.get("GUARD_VIEWER_PASSWORD")
        if not op_pwd:
            if environment_name.upper() == "REPLAY":
                op_pwd = "operator-replay-123"
            else:
                # 非 REPLAY 若未設定環境變數，仍生成隨機強密碼避免空密碼登入
                op_pwd = secrets.token_urlsafe(24)
        if not vw_pwd:
            if environment_name.upper() == "REPLAY":
                vw_pwd = "viewer-replay-123"
            else:
                vw_pwd = secrets.token_urlsafe(24)

        self._users: dict[str, LocalUser] = {
            "operator": make_user("operator", op_pwd, UserRole.OPERATOR),
            "viewer": make_user("viewer", vw_pwd, UserRole.VIEWER),
        }

    def verify_password(self, username: str, password: str) -> LocalUser | None:
        """常數時間密碼驗證。"""
        user = self._users.get(username)
        if user is None:
            return None
        salt = bytes.fromhex(user.salt_hex)
        candidate = _hash_password(password, salt)
        if hmac.compare_digest(candidate, user.hash_hex):
            return user
        return None

    def check_rate_limit(self, client_key: str, *, max_attempts: int = 10, window_s: float = 60.0) -> bool:
        """防暴力登入頻率限制：每分鐘最多嘗試 10 次失敗。"""
        now = time.monotonic()
        with self._lock:
            hist = [t for t in self._login_failures.get(client_key, []) if now - t < window_s]
            self._login_failures[client_key] = hist
            return len(hist) < max_attempts

    def record_login_failure(self, client_key: str) -> None:
        with self._lock:
            self._login_failures.setdefault(client_key, []).append(time.monotonic())

    def login(self, username: str, password: str, client_key: str = "local") -> AuthSession | None:
        """驗證帳密並建立新 Session。"""
        user = self.verify_password(username, password)
        if user is None:
            self.record_login_failure(client_key)
            return None
        now = datetime.now(timezone.utc)
        sess = AuthSession(
            session_id=secrets.token_urlsafe(32),
            username=user.username,
            role=user.role,
            csrf_token=secrets.token_urlsafe(24),
            created_at=now,
            expires_at=now + self._ttl,
            last_seen_at=now,
        )
        with self._lock:
            self._sessions[sess.session_id] = sess
        return sess

    def get_session(self, session_id: str | None) -> AuthSession | None:
        if not session_id:
            return None
        now = datetime.now(timezone.utc)
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                return None
            if sess.expires_at <= now:
                self._sessions.pop(session_id, None)
                return None
            sess.last_seen_at = now
            return sess

    def logout(self, session_id: str | None) -> bool:
        if not session_id:
            return False
        with self._lock:
            return self._sessions.pop(session_id, None) is not None

    def verify_csrf(self, sess: AuthSession, csrf_header: str | None) -> bool:
        if not csrf_header:
            return False
        return hmac.compare_digest(sess.csrf_token, csrf_header)
