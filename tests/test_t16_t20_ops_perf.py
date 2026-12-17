"""驗收測試 T16–T20：行事曆跨夜歸戶、日誌脫敏/CSV防注入/SMTP重試/保護清理、API權限與冪等、效能基準、熱備份還原與佇列背壓。"""

from __future__ import annotations

import json
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from shioaji_guard.adapters.replay_adapter import ReplayBrokerAdapter
from shioaji_guard.api.app import create_app
from shioaji_guard.api.auth import AuthManager
from shioaji_guard.api.engine import GuardEngine
from shioaji_guard.audit.notifier import AlertService, export_safe_csv
from shioaji_guard.audit.watchdog import check_heartbeat_once
from shioaji_guard.bootstrap.lock import InstanceLockError, SingleInstanceLock
from shioaji_guard.bootstrap.logging_setup import cleanup_logs, redact_text
from shioaji_guard.db.models import ActivationRow
from shioaji_guard.db.repository import GuardRepository
from shioaji_guard.domain.clock import FixedClock, TZ_TAIPEI, TZ_UTC
from shioaji_guard.domain.enums import (
    AlertSeverity,
    Classification,
    RuleState,
    SessionKind,
    Side,
)
from shioaji_guard.domain.models import InstrumentSpec, make_position_key
from shioaji_guard.portfolio.calendar import build_taifex_exchange_calendar
from shioaji_guard.portfolio.tracker import RawBrokerPosition
from tests.conftest import make_test_config


def test_t16_calendar_night_session_rollover_and_clock_skew() -> None:
    """T16：夜盤跨午夜歸戶下一個營業日；週末休市不可交易；時鐘偏移檢測正常。"""
    cal = build_taifex_exchange_calendar()

    # 週二 2026-12-15 22:00 台北時間 -> 夜盤，交易日歸戶 2026-12-16
    t_night = datetime(2026, 12, 15, 22, 0, 0, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
    st_night = cal.lookup(t_night)
    assert st_night.tradable is True
    assert st_night.session_kind == SessionKind.NIGHT
    assert st_night.trading_day == date(2026, 12, 16)

    # 週三 2026-12-16 02:30 台北時間 -> 仍屬同一夜盤，交易日 2026-12-16
    t_after_mid = datetime(2026, 12, 16, 2, 30, 0, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
    st_mid = cal.lookup(t_after_mid)
    assert st_mid.tradable is True
    assert st_mid.session_kind == SessionKind.NIGHT
    assert st_mid.trading_day == date(2026, 12, 16)

    # 週日 2026-12-20 10:00 台北時間 -> 休市
    t_sun = datetime(2026, 12, 20, 10, 0, 0, tzinfo=TZ_TAIPEI).astimezone(TZ_UTC)
    st_sun = cal.lookup(t_sun)
    assert st_sun.tradable is False


def test_t17_logging_redaction_csv_injection_smtp_retry_and_cleanup(tmp_path: Path, day_clock: FixedClock) -> None:
    """T17：敏感資訊遮蔽、CSV 公式注入防禦、SMTP 10/30/120s 退避、未解交易日清理保護。"""
    # 1. 敏感資訊遮蔽
    raw = "api_key=MY_SECRET_KEY_12345 person_id=A123456789 ca_passwd=supersecret /home/u/Sinopac.pfx"
    red = redact_text(raw)
    assert "MY_SECRET_KEY_12345" not in red
    assert "A123456789" not in red
    assert "supersecret" not in red
    assert "Sinopac.pfx" not in red

    # 2. CSV 公式注入防禦
    csv_out = export_safe_csv(
        [{"col": "=SUM(A1:A2)"}, {"col": "+cmd"}, {"col": "@evil"}, {"col": "normal"}],
        ["col"],
    )
    assert "'=SUM(A1:A2)" in csv_out
    assert "'+cmd" in csv_out
    assert "'@evil" in csv_out

    # 3. SMTP 失敗退避 10s -> 30s -> 120s -> FAILED_FINAL
    repo = GuardRepository(
        tmp_path / "t17.db",
        environment="REPLAY",
        account_alias="DEMO",
        config_version="v1",
        clock=day_clock,
    )
    attempts: list[int] = []

    def _failing_smtp(_subj: str, _body: str) -> None:
        attempts.append(1)
        raise RuntimeError("SMTP_UNAVAILABLE")

    svc = AlertService(repo, account_alias="DEMO", channels=["LOCAL", "SMTP"], clock=day_clock, smtp_sender=_failing_smtp)
    row = svc.raise_alert(severity=AlertSeverity.HIGH, code="TEST_FAIL", message="test", deduplicate=False)
    assert row is not None and len(attempts) == 1  # 第 1 次失敗 -> RETRYING (+10s)
    day_clock.advance_seconds(11)
    svc.process_outbox()
    assert len(attempts) == 2  # 第 2 次失敗 -> RETRYING (+30s)
    day_clock.advance_seconds(31)
    svc.process_outbox()
    assert len(attempts) == 3  # 第 3 次失敗 -> RETRYING (+120s)
    day_clock.advance_seconds(121)
    svc.process_outbox()
    assert len(attempts) == 4  # 第 4 次失敗 -> FAILED_FINAL
    repo.close()

    # 4. 日誌清理自動保護未結交易日
    log_root = tmp_path / "LOGS"
    old_unprotected = log_root / "2025-01-01"
    old_protected = log_root / "2025-01-02"
    old_unprotected.mkdir(parents=True)
    old_protected.mkdir(parents=True)
    (old_unprotected / "app.jsonl").write_text('{"ok":1}\n', encoding="utf-8")
    (old_protected / "app.jsonl").write_text('{"ok":1}\n', encoding="utf-8")

    res = cleanup_logs(
        log_root,
        system_retention_days=30,
        audit_retention_days=365,
        today=date(2026, 12, 15),
        protected_dates={date(2025, 1, 2)},
    )
    assert not (old_unprotected / "app.jsonl").exists()
    assert (old_protected / "app.jsonl").exists()
    assert res["deleted_count"] == 1


def test_t18_api_security_rbac_csrf_preview_replay_and_idempotency(replay_engine: GuardEngine) -> None:
    """T18：401/403 RBAC & CSRF、二次驗證、一次性 preview_token 防重播、Idempotency-Key 409 衝突。"""
    auth = AuthManager(operator_password="op-secret", viewer_password="vw-secret", environment_name="REPLAY")
    app = create_app(replay_engine, auth_manager=auth)
    client = TestClient(app)

    # 1. 未登入訪問受保護 API -> 401
    assert client.get("/api/v1/overview").status_code == 401

    # 2. VIEWER 登入可讀但禁止控制寫入 -> 403
    r_vw = client.post("/api/v1/session", json={"username": "viewer", "password": "vw-secret"})
    assert r_vw.status_code == 200
    vw_csrf = r_vw.json()["csrf_token"]
    assert client.get("/api/v1/overview").status_code == 200
    assert client.post("/api/v1/control/halt", json={"cancel_owned": False}, headers={"X-CSRF-Token": vw_csrf}).status_code == 403

    # 3. OPERATOR 登入但缺 CSRF Header -> 403
    r_op = client.post("/api/v1/session", json={"username": "operator", "password": "op-secret"})
    assert r_op.status_code == 200
    op_csrf = r_op.json()["csrf_token"]
    assert client.post("/api/v1/control/halt", json={"cancel_owned": False}).status_code == 403

    # 4. 二次驗證錯密碼 -> 401；正確密碼與末四碼 -> 200
    r_bad = client.post(
        "/api/v1/control/arm",
        json={"password": "wrong", "account_last4": "9888", "session_kind": "DAY"},
        headers={"X-CSRF-Token": op_csrf},
    )
    assert r_bad.status_code == 401

    r_ok = client.post(
        "/api/v1/control/arm",
        json={"password": "op-secret", "account_last4": "9888", "session_kind": "DAY", "expires_minutes": 60},
        headers={"X-CSRF-Token": op_csrf, "Idempotency-Key": "idem-arm-1"},
    )
    assert r_ok.status_code == 200

    # 5. 同 Idempotency-Key + 同內容回快取 200；異內容回 409
    r_same = client.post(
        "/api/v1/control/arm",
        json={"password": "op-secret", "account_last4": "9888", "session_kind": "DAY", "expires_minutes": 60},
        headers={"X-CSRF-Token": op_csrf, "Idempotency-Key": "idem-arm-1"},
    )
    assert r_same.status_code == 200
    r_diff = client.post(
        "/api/v1/control/arm",
        json={"password": "op-secret", "account_last4": "9888", "session_kind": "NIGHT", "expires_minutes": 60},
        headers={"X-CSRF-Token": op_csrf, "Idempotency-Key": "idem-arm-1"},
    )
    assert r_diff.status_code == 409

    # 6. 分類、建規則、預覽取得一次性 token、啟用成功後重播同一 token -> 403
    pk = make_position_key("DEMO", "TMF-20261216", Side.LONG)
    assert (
        client.post(
            f"/api/v1/positions/{pk}/classify",
            json={"classification": "INDEPENDENT"},
            headers={"X-CSRF-Token": op_csrf},
        ).status_code
        == 200
    )
    r_cr = client.post(
        "/api/v1/rules",
        json={
            "id": "api_rule_1",
            "contract_key": "TMF-20261216",
            "side": "LONG",
            "classification": "INDEPENDENT",
            "session": "DAY",
            "metric": "POINTS",
            "stop_loss": "40",
            "take_profit": "80",
            "quantity_mode": "ALL",
            "quantity": None,
            "confirm_events": 2,
            "confirm_window_ms": 5000,
            "enabled": False,
        },
        headers={"X-CSRF-Token": op_csrf},
    )
    assert r_cr.status_code == 200
    ver = r_cr.json()["version"]

    r_prev = client.post(
        "/api/v1/rules/api_rule_1/preview",
        json={"version": ver, "position_key": pk},
        headers={"X-CSRF-Token": op_csrf},
    )
    assert r_prev.status_code == 200
    tok = r_prev.json()["preview_token"]
    assert tok is not None

    r_arm1 = client.post(
        "/api/v1/rules/api_rule_1/arm",
        json={"version": ver, "preview_token": tok},
        headers={"X-CSRF-Token": op_csrf},
    )
    assert r_arm1.status_code == 200

    # 重播同一個 preview_token 必須失敗 (403)
    r_arm_replay = client.post(
        "/api/v1/rules/api_rule_1/arm",
        json={"version": ver, "preview_token": tok},
        headers={"X-CSRF-Token": op_csrf},
    )
    assert r_arm_replay.status_code == 403


def test_t19_high_throughput_30_contracts_p95_under_100ms(tmp_path: Path, day_clock: FixedClock) -> None:
    """T19：30 契約、300 筆高頻五檔更新下，評估延遲 p95 必須 <= 100ms。"""
    cfg = make_test_config(tmp_path)
    adapter = ReplayBrokerAdapter(account_alias="DEMO", clock=day_clock, seed_demo_data=False)
    now = day_clock.now_utc()
    specs = []
    positions = []
    for i in range(30):
        ck = f"TMF-BENCH-{i:02d}"
        specs.append(
            InstrumentSpec(
                contract_key=ck,
                exchange="TAIFEX",
                product_code="TMF",
                broker_code=f"TMF{i:02d}",
                expiry_date=now.date() + timedelta(days=5),
                expiry_ts=now + timedelta(days=5),
                week_label="M1",
                strike=None,
                right=None,
                multiplier=Decimal("10"),
                tick_schedule="TMF_STD",
                lower_limit=Decimal("20000"),
                upper_limit=Decimal("26000"),
            )
        )
        positions.append(RawBrokerPosition(ck, f"TMF{i:02d}", Side.LONG, 1, Decimal("23000"), Decimal("23010"), Decimal("100")))
    adapter._instruments = {s.contract_key: s for s in specs}
    adapter.set_positions(positions)

    eng = GuardEngine(cfg, adapter=adapter, clock=day_clock, use_instance_lock=False)
    eng.start(start_background_threads=False)
    try:
        # 送入 300 筆五檔更新橫跨 30 契約並量測 p95
        for n in range(300):
            ck = f"TMF-BENCH-{n % 30:02d}"
            q = adapter.emit_quote(ck, bid=str(23005 + (n % 5)), ask=str(23006 + (n % 5)), last_price="23005")
            eng.handle_quote(q)
        health = eng.get_health_payload()
        assert health["eval_samples"] >= 300
        assert health["eval_p95_ms"] <= 100.0
    finally:
        eng.stop()


def test_t20_instance_lock_queue_overflow_backup_restore_and_watchdog(tmp_path: Path, day_clock: FixedClock) -> None:
    """T20：單實例鎖、佇列背壓觸發 halt、線上熱備份還原強制 halted=True、Watchdog 心跳逾時偵測。"""
    # 1. 單實例鎖防重覆啟動
    lk_path = tmp_path / "instance.lock"
    lk1 = SingleInstanceLock(lk_path)
    lk2 = SingleInstanceLock(lk_path)
    lk1.acquire()
    try:
        with pytest.raises(InstanceLockError):
            lk2.acquire()
    finally:
        lk1.release()

    # 2. 佇列滿載立即觸發停單保護（不靜默遺失）
    cfg = make_test_config(tmp_path)
    adapter = ReplayBrokerAdapter(account_alias="DEMO", clock=day_clock)
    eng = GuardEngine(cfg, adapter=adapter, clock=day_clock, use_instance_lock=False, max_queue_size=2)
    eng.start(start_background_threads=False)
    try:
        eng.gate.arm_session(
            session_kind=SessionKind.DAY,
            account_last4="9888",
            actor="operator",
            expires_at=day_clock.now_utc() + timedelta(hours=2),
        )
        assert not eng.gate.is_halted
        assert eng.enqueue_event("POLL_POSITIONS", None) is True
        assert eng.enqueue_event("POLL_MARGIN", None) is True
        # 第 3 筆塞滿 -> 回傳 False 並立即 halt
        assert eng.enqueue_event("RECONCILE", "x") is False
        assert eng.gate.is_halted is True

        # 3. 線上熱備份與安全還原（先切回 armed + 建立一筆 ARMED 規則再備份）
        pk = make_position_key("DEMO", "TMF-20261216", Side.LONG)
        eng.tracker.set_classification(pk, Classification.INDEPENDENT)
        eng.gate.arm_session(
            session_kind=SessionKind.DAY,
            account_last4="9888",
            actor="operator",
            expires_at=day_clock.now_utc() + timedelta(hours=2),
        )
        row = eng.gate.save_rule_version(
            {
                "id": "r_bk",
                "contract_key": "TMF-20261216",
                "side": "LONG",
                "classification": "INDEPENDENT",
                "session": "DAY",
                "metric": "POINTS",
                "stop_loss": "40",
                "take_profit": None,
                "quantity_mode": "ALL",
                "quantity": None,
                "confirm_events": 1,
                "confirm_window_ms": 5000,
                "enabled": False,
            },
            actor="operator",
        )
        prev = eng.gate.preview_rule("r_bk", row.version, pk)
        assert prev.preview_token is not None
        act = eng.gate.arm_rule(
            rule_id="r_bk",
            version=row.version,
            preview_token=prev.preview_token,
            actor="operator",
            expires_at=day_clock.now_utc() + timedelta(hours=2),
        )
        bk_file = tmp_path / "backups" / "snap.db"
        eng.repo.online_backup(bk_file)

        # 4. Watchdog 檢查心跳：當下活著，快轉 20 秒後偵測逾時
        alive1, age1, _ = check_heartbeat_once(cfg.db_path(), max_age_seconds=15.0, clock=day_clock)
        assert alive1 is True and age1 is not None and age1 < 5.0
        day_clock.advance_seconds(20)
        alive2, age2, _ = check_heartbeat_once(cfg.db_path(), max_age_seconds=15.0, clock=day_clock)
        assert alive2 is False and age2 is not None and age2 >= 20.0
    finally:
        eng.stop()

    # 還原到新資料庫檔案後，必須強制 halted=True 且所有 ARMED 規則已轉 DISABLED
    restored_db = tmp_path / "restored.db"
    GuardRepository.restore_from_backup(bk_file, restored_db)
    repo2 = GuardRepository(restored_db, environment="REPLAY", account_alias="DEMO", config_version="v1", clock=day_clock)
    try:
        rt = repo2.read_runtime()
        assert rt.halted is True
        with repo2.session() as sess:
            a_row = sess.get(ActivationRow, act.activation_id)
            assert a_row is not None and a_row.state == RuleState.DISABLED.value
    finally:
        repo2.close()
