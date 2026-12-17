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
