"""
永豐期權帳務與自動平倉系統主套件 (Shioaji Guard v1.0.0)。

核心設計原則：
1. 所有交易行為嚴格以「減少已確認的既有部位」為限（禁止開倉、反手、攤平、自動換月）。
2. 價格與金額全程以字串建立 Decimal 計算，絕不以浮點誤差評估平倉條件。
3. 預設為離線 REPLAY 模式；正式 LIVE 須通過主機白名單、憑證檢核、二次驗證與逐筆授權。
"""

from __future__ import annotations

__version__ = "1.0.0"
CONFIG_SCHEMA_VERSION = "1.0"

__all__ = ["__version__", "CONFIG_SCHEMA_VERSION"]
