"""Pytest 共用 fixtures：可控時鐘、離線設定、GuardEngine 與 FastAPI TestClient。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from shioaji_guard.adapters.replay_adapter import ReplayBrokerAdapter
from shioaji_guard.api.engine import GuardEngine
from shioaji_guard.bootstrap.config import GuardConfig
from shioaji_guard.domain.clock import FixedClock, TZ_TAIPEI, TZ_UTC
from shioaji_guard.domain.enums import EnvironmentMode


def make_test_config(
    tmp_path: Path,
    *,
    environment: EnvironmentMode = EnvironmentMode.REPLAY,
    account_alias: str = "DEMO",
    allow_live: bool = False,
    broker_id: str = "F002000",
    account_id: str = "9999888",
    rules: list[dict[str, Any]] | None = None,
    groups: list[dict[str, Any]] | None = None,
    min_free_mib: int = 1,
) -> GuardConfig:
    data: dict[str, Any] = {
        "schema_version": "1.0",
        "environment": environment.value,
        "account_alias": account_alias,
        "allow_live": allow_live,
        "accounts": [
            {
                "alias": account_alias,
                "broker_id": broker_id,
                "account_id": account_id,
                "allowed_products": ["TMF", "MXF", "TXF", "TXO"],
            }
        ],
        "poll": {
            "position_poll_ms": 5000,
            "margin_poll_ms": 15000,
            "query_timeout_ms": 5000,
            "position_stale_ms": 15000,
            "margin_stale_ms": 45000,
            "read_retry_delays_s": [2, 5, 10],
        },
        "retention": {
            "system_log_days": 30,
            "audit_days": 365,
            "backup_days": 30,
        },
        "execution": {
            "price_type": "LMT",
            "order_type": "IOC",
            "octype": "Cover",
            "auto_resubmit": False,
            "max_order_qty": 10,
            "max_session_orders": 20,
            "max_slippage_ticks": 3,
            "max_spread_ticks": 5,
            "max_quote_age_ms": 3000,
            "signal_ttl_ms": 2000,
            "order_ack_timeout_ms": 5000,
            "reconcile_timeout_ms": 30000,
            "expiry_cutoff_buffer_s": 300,
        },
        "groups": groups or [],
        "rules": rules or [],
        "alerts": {
            "min_available_margin_twd": "100000",
            "min_risk_indicator_pct": "120",
            "account_loss_twd": "50000",
            "notification_channels": ["LOCAL"],
        },
        "logging": {
            "dir": str(tmp_path / "LOGS"),
            "level": "DEBUG",
            "rotate_daily": True,
            "compress": True,
        },
        "storage": {
            "data_dir": str(tmp_path / "data"),
            "backup_dir": str(tmp_path / "backups"),
            "min_free_mib": min_free_mib,
        },
        "api": {
            "host": "127.0.0.1",
            "port": 8080,
            "session_ttl_minutes": 120,
            "require_https_cookie": False,
        },
    }
    return GuardConfig.model_validate(data)


@pytest.fixture()
def day_clock() -> FixedClock:
    # 2026-12-15 (週二) 10:00:00+08:00，屬正常日盤時段
    dt_tpe = datetime(2026, 12, 15, 10, 0, 0, tzinfo=TZ_TAIPEI)
    return FixedClock(dt_tpe.astimezone(TZ_UTC))


@pytest.fixture()
def replay_engine(tmp_path: Path, day_clock: FixedClock) -> GuardEngine:
    cfg = make_test_config(tmp_path)
    adapter = ReplayBrokerAdapter(
        account_alias="DEMO",
        broker_id="F002000",
        account_id="9999888",
        clock=day_clock,
        seed_demo_data=True,
    )
    eng = GuardEngine(cfg, adapter=adapter, clock=day_clock, use_instance_lock=False)
    eng.start(start_background_threads=False)
    yield eng
    eng.stop()
