"""
期交所跨級距合法價梯純函式模組 (Multi-Tier Decimal Tick Ladder)。

嚴格落實 SD 第 4.1–4.2 節與驗收案例 T04：
- 全程採用 `Decimal` 運算，零浮點誤差。
- 臺指選擇權 (`TXO_STD`) 級距：
  - 未滿 10 點：0.1 點
  - 10 點以上未滿 50 點：0.5 點
  - 50 點以上未滿 500 點：1 點
  - 500 點以上未滿 1,000 點：5 點
  - 1,000 點以上：10 點
- 微型臺指 (`TMF_STD`)、小臺 (`MXF_STD`)、大臺 (`TXF_STD`)：全區間 1 點。
- 跨級距計算價差跳數與移跳（滑價限價邊界）一律「逐跳計數」，絕不全程套用起始 tick！
"""

from __future__ import annotations

from decimal import Decimal


def tick_size_at(price: Decimal, schedule: str) -> Decimal:
    """回傳指定價位往上升級時的最小跳動單位。"""
    if schedule in ("TMF_STD", "MXF_STD", "TXF_STD"):
        return Decimal("1")
    # 預設為期交所 TXO_STD 價梯
    if price < Decimal("10"):
        return Decimal("0.1")
    if price < Decimal("50"):
        return Decimal("0.5")
    if price < Decimal("500"):
        return Decimal("1")
    if price < Decimal("1000"):
        return Decimal("5")
    return Decimal("10")


def tick_size_below(price: Decimal, schedule: str) -> Decimal:
    """回傳指定價位往下跳一檔時應套用的跳動單位（處理恰在邊界 10/50/500/1000 往下跨級距）。"""
    if schedule in ("TMF_STD", "MXF_STD", "TXF_STD"):
        return Decimal("1")
    if price <= Decimal("10"):
        return Decimal("0.1")
    if price <= Decimal("50"):
        return Decimal("0.5")
    if price <= Decimal("500"):
        return Decimal("1")
    if price <= Decimal("1000"):
        return Decimal("5")
    return Decimal("10")


def is_valid_tick(price: Decimal, schedule: str) -> bool:
    """檢查價格是否為嚴格正數且完全符合該價位級距的合法跳動單位。"""
    if not price.is_finite() or price <= Decimal("0"):
        return False
    step = tick_size_at(price, schedule)
    return (price % step) == Decimal("0")


def next_tick_up(price: Decimal, schedule: str) -> Decimal:
    """從合法價格往上移動 1 個合法跳動單位。"""
    step = tick_size_at(price, schedule)
    return (price + step).normalize()


def next_tick_down(price: Decimal, schedule: str) -> Decimal:
    """從合法價格往下移動 1 個合法跳動單位（跨級距邊界如 50 -> 49.5、10 -> 9.9）。"""
    step = tick_size_below(price, schedule)
    return (price - step).normalize()


def step_ticks(price: Decimal, k: int, direction: int, schedule: str) -> Decimal:
    """
    從起始合法價格沿 `direction` (+1 往上、-1 往下) 逐跳移動 `k` 個合法跳動單位。
    - 賣出平倉（多單）：direction = -1（從觸發買一向下移 k 跳）
    - 買回平倉（空單）：direction = +1（從觸發賣一向上移 k 跳）
    """
    if k < 0:
        raise ValueError("移動跳數 k 不可為負")
    if not is_valid_tick(price, schedule):
        raise ValueError(f"起始價格 {price} 不符合 {schedule} 合法跳動單位")
    cur = price
    for _ in range(k):
        cur = next_tick_up(cur, schedule) if direction > 0 else next_tick_down(cur, schedule)
        if cur <= Decimal("0"):
            raise ValueError(f"向下移動 {k} 跳後價格非正 ({cur})")
    return cur


def count_ticks_between(low: Decimal, high: Decimal, schedule: str, *, max_scan: int = 50_000) -> int | None:
    """
    跨級距逐跳計算兩個合法價位 `low <= high` 之間的合法跳數（驗收 T04）。
    若任一價位不合法或 `low > high`，回傳 None。
    """
    if low > high or not is_valid_tick(low, schedule) or not is_valid_tick(high, schedule):
        return None
    if low == high:
        return 0
    # 單一固定跳動商品直接整除加速
    if schedule in ("TMF_STD", "MXF_STD", "TXF_STD"):
        return int((high - low) / Decimal("1"))

    cur = low
    ticks = 0
    while cur < high and ticks < max_scan:
        cur = next_tick_up(cur, schedule)
        ticks += 1
    return ticks if cur == high else None
