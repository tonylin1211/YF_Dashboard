"""
v3.0 券商 Adapter 延遲匯入工廠 (Lazy Broker Adapter Factory)。

嚴格落實 SD v3.0 第 1 節「延遲匯入 (Lazy Import)」原則：
- 僅在 `broker.type == "sinopac"` 時匯入 `shioaji_adapter`（`.venv-sinopac` 無須安裝 `kgisuperpy`）。
- 僅在 `broker.type == "kgi"` 時匯入 `kgi_adapter`（`.venv-kgi` 無須安裝 `shioaji`）。
- `broker.type == "replay"` 載入共用離線回放 Adapter。
"""

from __future__ import annotations

from shioaji_guard.adapters.protocol import BrokerAdapter
from shioaji_guard.bootstrap.config import GuardConfig
from shioaji_guard.bootstrap.logging_setup import GuardLogger
from shioaji_guard.domain.clock import Clock


def create_broker_adapter(
    cfg: GuardConfig,
    *,
    clock: Clock,
    logger: GuardLogger | None = None,
) -> BrokerAdapter:
    """依設定檔動態延遲建立對應券商 Adapter。"""
    acct = cfg.selected_account()
    btype = cfg.resolved_broker_type()

    if btype == "replay":
        from shioaji_guard.adapters.replay_adapter import ReplayBrokerAdapter

        return ReplayBrokerAdapter(
            account_alias=acct.alias,
            broker_id=acct.broker_id,
            account_id=acct.account_id,
            clock=clock,
            seed_demo_data=True,
        )

    if btype == "sinopac":
        from shioaji_guard.adapters.shioaji_adapter import ShioajiBrokerAdapter

        return ShioajiBrokerAdapter(
            mode=cfg.environment,
            account_alias=acct.alias,
            broker_id=acct.broker_id,
            account_id=acct.account_id,
            allowed_products=acct.allowed_products,
            clock=clock,
            logger=logger,
        )

    if btype == "kgi":
        from shioaji_guard.adapters.kgi_adapter import KgiBrokerAdapter

        lib_path = cfg.broker.lib_cg_crypt_path if cfg.broker is not None else None
        return KgiBrokerAdapter(
            mode=cfg.environment,
            account_alias=acct.alias,
            broker_id=acct.broker_id,
            account_id=acct.account_id,
            allowed_products=acct.allowed_products,
            lib_cg_crypt_path=lib_path,
            clock=clock,
            logger=logger,
        )

    raise ValueError(f"不支援的券商類型 broker.type={btype!r}（僅支援 sinopac / kgi / replay）")
