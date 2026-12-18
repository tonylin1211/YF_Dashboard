"""
作業系統層單例檔案鎖模組 (Single-Instance File Lock)。

落實 SD 第 1 與 8 節：
啟動時取得 `fcntl.flock` 獨占非阻塞鎖，確保同一環境與帳戶於單機僅存在唯一主程式與唯一 SDK session，
杜絕重複啟動造成雙重送單或資料庫競爭。
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path
from typing import IO


class InstanceLockError(RuntimeError):
    """無法取得單例檔案鎖（已有另一組實例執行中）。"""


class SingleInstanceLock:
    """基於 POSIX `fcntl.flock` 的單例鎖（支援 context manager）。"""

    def __init__(self, lock_path: str | Path) -> None:
        self.lock_path = Path(lock_path)
        self._fp: IO[str] | None = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fp = self.lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            fp.close()
            raise InstanceLockError(f"無法取得單例鎖（可能已有實例執行中）：{self.lock_path}") from exc
        fp.seek(0)
        fp.truncate()
        fp.write(f"{os.getpid()}\n")
        fp.flush()
        self._fp = fp

    def release(self) -> None:
        if self._fp is not None:
            try:
                fcntl.flock(self._fp.fileno(), fcntl.LOCK_UN)
            finally:
                self._fp.close()
                self._fp = None

    def __enter__(self) -> SingleInstanceLock:
        self.acquire()
        return self

    def __exit__(self, *_args: object) -> None:
        self.release()


class MultiInstanceGuardLock:
    """
    v3.0 FR16 / T34 多實例三層互斥鎖：
    同時鎖定「實例鎖檔」、「SQLite DB 路徑鎖」與「本機綁定 Port 鎖」；
    任一項碰撞（例如兩實例誤設相同 DB 或相同 Port）立即釋放已取得鎖並拋出 InstanceLockError！
    """

    def __init__(
        self,
        *,
        instance_lock_path: str | Path,
        db_lock_path: str | Path,
        port_lock_path: str | Path | None = None,
    ) -> None:
        raw_paths = [Path(instance_lock_path).resolve(), Path(db_lock_path).resolve()]
        if port_lock_path is not None:
            raw_paths.append(Path(port_lock_path).resolve())
        # 去重並固定字典序取得鎖，防止多程序同時啟動時發生鎖序死結
        unique_sorted = sorted(set(raw_paths), key=lambda p: str(p))
        self._locks = [SingleInstanceLock(p) for p in unique_sorted]
        self._acquired: list[SingleInstanceLock] = []

    def acquire(self) -> None:
        try:
            for lk in self._locks:
                lk.acquire()
                self._acquired.append(lk)
        except Exception:
            self.release()
            raise

    def release(self) -> None:
        for lk in reversed(self._acquired):
            try:
                lk.release()
            except Exception:
                pass
        self._acquired.clear()

    def __enter__(self) -> MultiInstanceGuardLock:
        self.acquire()
        return self

    def __exit__(self, *_args: object) -> None:
        self.release()
