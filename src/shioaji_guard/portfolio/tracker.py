"""
全量部位快照追蹤、Epoch/Revision 版本控制與保護群組模組 (Portfolio Tracker)。

嚴格落實 SA FR03/FR07、SD 第 3 節與驗收案例 T03、T10、T11：
1. 嚴格區分「零口 (`EMPTY`)」、「查詢超時／失敗 (`STALE`/`ERROR`)」：
   - 查詢失敗或超時時**保留前一次有效部位並標記過期，絕不將錯誤當成空倉**（T03）。
   - 查詢成功且回傳空陣列時，確認為空倉 (`EMPTY`) 並使所有既有授權失效。
2. `epoch` 與 `revision` 規則：
   - 從零開新倉、反向或無法證明連續性 -> 建立新 `epoch`（舊授權全面失效）。
   - 僅當「數量 (`qty`) 或平均成本 (`avg_price`)」改變才遞增 `revision`；
     單純市場價格波動 (`last_price` / `broker_pnl`) **絕不改版**。
3. 保護分類與群組（T10）：
   - 新偵測部位預設 `UNCLASSIFIED`（未分類／未保護），禁止自動平倉。
   - 屬於有效保護群組 (`GROUPED`) 之成員禁止指定為 `INDEPENDENT`，第一版只告警、嚴禁單腿自動平倉。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from shioaji_guard.domain.enums import Classification, DataStatus, Side
from shioaji_guard.domain.models import PositionItem, make_position_key


@dataclass(frozen=True, slots=True)
class RawBrokerPosition:
    """Adapter 從券商回傳之單筆原始持倉（未附 epoch/revision）。"""

    contract_key: str
    broker_code: str
    side: Side
    qty: int
    avg_price: Decimal
    last_price: Decimal | None
    broker_pnl: Decimal | None
    position_id_ref: str | None = None
    currency: str = "TWD"
    is_special_daytrade: bool = False
    is_unrecognized_combo: bool = False
    native_spread_key: str | None = None
    native_spread_leg2: str | None = None


@dataclass(frozen=True, slots=True)
class SnapshotDiff:
    """一次全量部位對帳後的差異摘要（用於驅動授權失效與外部異動告警）。"""

    status: DataStatus
    batch_id: str
    received_at: datetime
    positions: dict[str, PositionItem]
    invalidated_keys: tuple[str, ...]      # 消失、反向、數量或均價改變導致舊授權失效的 position_key
    newly_detected_keys: tuple[str, ...]   # 新開倉（須標記未分類／未保護告警）
    external_changes: tuple[str, ...]      # 盤中外部／人工變更明細說明


class PortfolioTracker:
    """維護單一帳戶之最新已確認部位、epoch/revision 與分類／群組狀態。"""

    def __init__(self, account_alias: str) -> None:
        self.account_alias = account_alias
        self._status: DataStatus = DataStatus.STALE
        self._last_success_at: datetime | None = None
        self._last_batch_id: str | None = None
        self._last_error: str | None = None

        self._positions: dict[str, PositionItem] = {}
        self._epoch_history: dict[str, int] = {}
        self._classifications: dict[str, Classification] = {}
        self._group_by_position: dict[str, str] = {}
        self._groups: dict[str, tuple[str, set[str]]] = {}  # group_id -> (purpose, set[position_key])

    @property
    def status(self) -> DataStatus:
        return self._status

    @property
    def last_success_at(self) -> datetime | None:
        return self._last_success_at

    @property
    def last_batch_id(self) -> str | None:
        return self._last_batch_id

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def positions(self) -> dict[str, PositionItem]:
        return dict(self._positions)

    @property
    def groups(self) -> dict[str, tuple[str, set[str]]]:
        return {gid: (purpose, set(members)) for gid, (purpose, members) in self._groups.items()}

    def is_stale(self, now_utc: datetime, stale_ms: int) -> bool:
        if self._last_success_at is None:
            return True
        age_ms = (now_utc - self._last_success_at).total_seconds() * 1000.0
        return age_ms > stale_ms

    def get_position(self, position_key: str) -> PositionItem | None:
        return self._positions.get(position_key)

    def register_group(self, group_id: str, purpose: str, members: list[tuple[str, Side]]) -> None:
        """建立避險／價差保護群組（成員不可重複屬於多群組，且自動標記為 GROUPED）。"""
        keys = {make_position_key(self.account_alias, ck, sd) for ck, sd in members}
        for pk in keys:
            existing_grp = self._group_by_position.get(pk)
            if existing_grp is not None and existing_grp != group_id:
                raise ValueError(f"部位 {pk} 已屬於保護群組 {existing_grp}，不可重複加入")
        self._groups[group_id] = (purpose, keys)
        for pk in keys:
            self._group_by_position[pk] = group_id
            self._classifications[pk] = Classification.GROUPED
            if pk in self._positions:
                p = self._positions[pk]
                self._positions[pk] = PositionItem(
                    position_key=p.position_key,
                    account_alias=p.account_alias,
                    contract_key=p.contract_key,
                    broker_code=p.broker_code,
                    side=p.side,
                    qty=p.qty,
                    avg_price=p.avg_price,
                    last_price=p.last_price,
                    broker_pnl=p.broker_pnl,
                    epoch=p.epoch,
                    revision=p.revision,
                    updated_at=p.updated_at,
                    position_id_ref=p.position_id_ref,
                    currency=p.currency,
                    is_special_daytrade=p.is_special_daytrade,
                    is_unrecognized_combo=p.is_unrecognized_combo,
                    classification=Classification.GROUPED,
                    group_id=group_id,
                    native_spread_key=p.native_spread_key,
                    native_spread_leg2=p.native_spread_leg2,
                )

    def set_classification(self, position_key: str, classification: Classification) -> None:
        """
        明確設定單一部位保護分類：
        - 禁止將已屬於有效保護群組的成員設為 INDEPENDENT（SD 第 3 節、SA 第 3 節 P02）。
        """
        if position_key in self._group_by_position and classification == Classification.INDEPENDENT:
            raise ValueError(
                f"部位 {position_key} 目前屬於保護群組 {self._group_by_position[position_key]}，禁止同時指定為 INDEPENDENT"
            )
        self._classifications[position_key] = classification
        if position_key in self._positions:
            p = self._positions[position_key]
            self._positions[position_key] = PositionItem(
                position_key=p.position_key,
                account_alias=p.account_alias,
                contract_key=p.contract_key,
                broker_code=p.broker_code,
                side=p.side,
                qty=p.qty,
                avg_price=p.avg_price,
                last_price=p.last_price,
                broker_pnl=p.broker_pnl,
                epoch=p.epoch,
                revision=p.revision,
                updated_at=p.updated_at,
                position_id_ref=p.position_id_ref,
                currency=p.currency,
                is_special_daytrade=p.is_special_daytrade,
                is_unrecognized_combo=p.is_unrecognized_combo,
                classification=classification,
                group_id=self._group_by_position.get(position_key),
                native_spread_key=p.native_spread_key,
                native_spread_leg2=p.native_spread_leg2,
            )

    def has_opposite_side_position(self, contract_key: str, side: Side) -> bool:
        """檢查同一契約是否同時存在相反方向庫存（SD 4.2 節步驟 2：無法明確指定平倉對象時阻擋）。"""
        opp_side = Side.SHORT if side == Side.LONG else Side.LONG
        opp_key = make_position_key(self.account_alias, contract_key, opp_side)
        opp = self._positions.get(opp_key)
        return opp is not None and opp.qty > 0

    def mark_query_failed(self, error_message: str, now_utc: datetime) -> SnapshotDiff:
        """
        部位查詢失敗或超時（驗收 T03）：
        保留既有前值並標記 ERROR（絕不清空部位當成空倉），通知引擎停用自動下單。
        """
        self._status = DataStatus.ERROR
        self._last_error = error_message
        return SnapshotDiff(
            status=DataStatus.ERROR,
            batch_id=self._last_batch_id or "ERROR",
            received_at=now_utc,
            positions=dict(self._positions),
            invalidated_keys=(),
            newly_detected_keys=(),
            external_changes=(),
        )

    def apply_snapshot(
        self,
        *,
        batch_id: str,
        raw_items: list[RawBrokerPosition],
        received_at: datetime,
    ) -> SnapshotDiff:
        """
        套用一次「完整成功」的全量持倉快照並計算 epoch/revision 變更。
        """
        next_positions: dict[str, PositionItem] = {}
        invalidated: list[str] = []
        newly_detected: list[str] = []
        external_changes: list[str] = []

        # 彙整同 (contract_key, side) 的正口數持倉
        for raw in raw_items:
            if raw.qty <= 0:
                continue
            pk = make_position_key(self.account_alias, raw.contract_key, raw.side)
            prev = self._positions.get(pk)
            grp_id = self._group_by_position.get(pk)
            cls_val = (
                Classification.GROUPED
                if grp_id is not None
                else self._classifications.get(pk, Classification.UNCLASSIFIED)
            )

            if prev is None:
                # 從零開新倉：遞增 epoch、revision=1，並預設為 UNCLASSIFIED（除非已先入群組）
                new_epoch = self._epoch_history.get(pk, 0) + 1
                self._epoch_history[pk] = new_epoch
                new_rev = 1
                newly_detected.append(pk)
                if self._last_success_at is not None:
                    external_changes.append(f"新開倉 {pk} qty={raw.qty} avg={raw.avg_price}")
            else:
                new_epoch = prev.epoch
                # 僅數量或平均成本改變才更新 revision；單純價格波動不改版（SD 第 3 節）
                if raw.qty != prev.qty or raw.avg_price != prev.avg_price:
                    new_rev = prev.revision + 1
                    invalidated.append(pk)
                    external_changes.append(
                        f"部位異動 {pk}: qty {prev.qty}->{raw.qty}, avg {prev.avg_price}->{raw.avg_price}"
                    )
                else:
                    new_rev = prev.revision

            next_positions[pk] = PositionItem(
                position_key=pk,
                account_alias=self.account_alias,
                contract_key=raw.contract_key,
                broker_code=raw.broker_code,
                side=raw.side,
                qty=raw.qty,
                avg_price=raw.avg_price,
                last_price=raw.last_price,
                broker_pnl=raw.broker_pnl,
                epoch=new_epoch,
                revision=new_rev,
                updated_at=received_at,
                position_id_ref=raw.position_id_ref,
                currency=raw.currency,
                is_special_daytrade=raw.is_special_daytrade,
                is_unrecognized_combo=raw.is_unrecognized_combo,
                classification=cls_val,
                group_id=grp_id,
                native_spread_key=raw.native_spread_key,
                native_spread_leg2=raw.native_spread_leg2,
            )

        # 檢查已消失（歸零或到期）的舊部位 -> 使舊授權全面失效（T03 / T11）
        for old_pk, old_item in self._positions.items():
            if old_pk not in next_positions:
                invalidated.append(old_pk)
                external_changes.append(f"部位消失/歸零 {old_pk} (原 qty={old_item.qty})")

        self._positions = next_positions
        self._last_success_at = received_at
        self._last_batch_id = batch_id
        self._last_error = None
        self._status = DataStatus.OK if next_positions else DataStatus.EMPTY

        return SnapshotDiff(
            status=self._status,
            batch_id=batch_id,
            received_at=received_at,
            positions=dict(self._positions),
            invalidated_keys=tuple(dict.fromkeys(invalidated)),
            newly_detected_keys=tuple(newly_detected),
            external_changes=tuple(external_changes),
        )
