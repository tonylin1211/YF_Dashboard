"""
命令列入口點 (CLI Entry Point: `shioaji-guard`)。

支援子命令：
- `shioaji-guard validate --config <yaml>`：嚴格驗證設定契約並輸出摘要。
- `shioaji-guard run --config <yaml> [--env-file .env] [--host ...] [--port ...] [--replay-ticker]`：
  啟動主核心引擎與 FastAPI + Vue 3 儀表板伺服器。
- `shioaji-guard watchdog --config <yaml> [--interval 5] [--stale 15]`：
  啟動獨立監督程序，每 5 秒檢查 SQLite 心跳，停擺逾 15 秒立即告警。
- `shioaji-guard backup --config <yaml> [--output <path>]`：
  執行 SQLite 線上熱備份（不鎖死主服務）。
- `shioaji-guard restore --config <yaml> --backup <path>`：
  由備份安全還原資料庫，還原後強制 `halted=true` 並停用所有授權（T20）。
- `shioaji-guard cleanup --config <yaml> [--dry-run]`：
  依設定天數安全清理過期日誌，自動保護仍有未結案件 (UNKNOWN/MANUAL) 的交易日。
"""

from __future__ import annotations

import argparse
import os
import signal
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

from shioaji_guard.api.app import create_app
from shioaji_guard.api.engine import GuardEngine
from shioaji_guard.audit.watchdog import run_watchdog_loop
from shioaji_guard.bootstrap.config import ConfigValidationError, load_config_file
from shioaji_guard.bootstrap.logging_setup import cleanup_logs, setup_guard_logging
from shioaji_guard.db.repository import GuardRepository


def _cmd_validate(args: argparse.Namespace) -> int:
    try:
        cfg = load_config_file(args.config)
    except ConfigValidationError as exc:
        print(f"[VALIDATE_FAILED] {exc}", file=sys.stderr)
        for fe in exc.field_errors:
            print(f"  - {fe['field']}: {fe['message']}", file=sys.stderr)
        return 2

    acct = cfg.selected_account()
    inst = cfg.resolved_instance()
    print("[VALIDATE_OK] 設定契約驗證通過！")
    print(f"  實例代號 (instance_id) : {inst.instance_id} ({inst.display_name}, 主題色={inst.ui_theme_color})")
    print(f"  券商介面 (broker.type) : {cfg.resolved_broker_type()}")
    print(f"  環境模式 (environment) : {cfg.environment.value}")
    print(f"  帳戶別名 (account)     : {acct.alias} ({acct.broker_id} / ****{acct.account_id[-4:]})")
    print(f"  監聽位址 (bind)        : {cfg.effective_host()}:{cfg.effective_port()}")
    print(f"  允許實單 (allow_live)  : {cfg.allow_live}")
    print(f"  資料庫路徑 (db_path)   : {cfg.db_path()}")
    print(f"  日誌目錄 (logging.dir) : {cfg.logging.dir}")
    print(f"  保護群組數 / 規則數    : {len(cfg.groups)} / {len(cfg.rules)}")
    print(f"  設定指紋 (hash)        : {cfg.config_version_hash()}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    try:
        cfg = load_config_file(args.config)
    except ConfigValidationError as exc:
        print(f"[CONFIG_ERROR] {exc}", file=sys.stderr)
        return 2

    # 優先載入命令列 --env-file；若未手動覆蓋且設定檔指定 broker.env_file，則載入該實例專屬 .env
    env_file = args.env_file
    if env_file is None and cfg.broker and cfg.broker.env_file:
        env_file = cfg.broker.env_file
    if env_file is None:
        env_file = ".env"
    if Path(env_file).exists():
        load_dotenv(env_file, override=False)

    engine = GuardEngine(
        cfg,
        use_instance_lock=not args.no_lock,
        enable_replay_ticker=args.replay_ticker or (cfg.environment.value == "REPLAY" and not args.no_ticker),
    )

    def _handle_sig(_signum: int, _frame: object) -> None:
        engine.stop()

    signal.signal(signal.SIGTERM, _handle_sig)

    start_info = engine.start(start_background_threads=True)
    app = create_app(engine)

    host = args.host or cfg.effective_host()
    port = args.port or cfg.effective_port()
    inst = cfg.resolved_instance()
    engine.logger.info(
        "cli",
        "SERVER_STARTING",
        f"啟動 [{cfg.resolved_broker_type().upper()}] 實例 {inst.instance_id} 儀表板伺服器 http://{host}:{port}（模式={start_info['environment']}，帳戶={start_info['account_alias']}）",
    )
    try:
        uvicorn.run(app, host=host, port=port, log_level="warning")
    finally:
        engine.stop()
    return 0


def _cmd_watchdog(args: argparse.Namespace) -> int:
    cfg = load_config_file(args.config)
    logger = setup_guard_logging(
        log_dir=cfg.logging.dir,
        service="watchdog",
        mode=cfg.environment.value,
        level=cfg.logging.level,
        rotate_daily=cfg.logging.rotate_daily,
        compress=cfg.logging.compress,
    )
    run_watchdog_loop(
        db_path=cfg.db_path(),
        log_dir=cfg.logging.dir,
        poll_seconds=args.interval,
        max_age_seconds=args.stale,
        logger=logger,
    )
    return 0


def _cmd_backup(args: argparse.Namespace) -> int:
    cfg = load_config_file(args.config)
    repo = GuardRepository(
        db_path=cfg.db_path(),
        environment=cfg.environment.value,
        account_alias=cfg.account_alias,
        config_version=cfg.config_version_hash(),
        min_free_mib=cfg.storage.min_free_mib,
    )
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = Path(args.output) if args.output else (Path(cfg.storage.backup_dir) / f"{cfg.db_path().stem}_{ts}.db")
    saved = repo.online_backup(out_path)
    repo.close()
    print(f"[BACKUP_OK] 已完成線上熱備份：{saved}")
    return 0


def _cmd_restore(args: argparse.Namespace) -> int:
    cfg = load_config_file(args.config)
    GuardRepository.restore_from_backup(args.backup, cfg.db_path())
    print(f"[RESTORE_OK] 已安全還原資料庫至 {cfg.db_path()}，並強制停單 (halted=True) 且停用所有舊授權。")
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    cfg = load_config_file(args.config)
    protected: set[date] = set()
    if cfg.db_path().exists():
        repo = GuardRepository(
            db_path=cfg.db_path(),
            environment=cfg.environment.value,
            account_alias=cfg.account_alias,
            config_version=cfg.config_version_hash(),
            min_free_mib=cfg.storage.min_free_mib,
        )
        protected = {date.fromisoformat(s) for s in repo.unresolved_trading_days()}
        repo.close()

    res = cleanup_logs(
        cfg.logging.dir,
        system_retention_days=cfg.retention.system_log_days,
        audit_retention_days=cfg.retention.audit_days,
        protected_dates=protected,
        dry_run=args.dry_run,
    )
    print(f"[CLEANUP_DONE] dry_run={args.dry_run} result={res}")
    return 0


def _cmd_kgi_poc(args: argparse.Namespace) -> int:
    """
    v3.0 K0 凱基 PoC 探測命令：
    1. 檢查 Linux `libCGCrypt.so` 憑證簽章動態庫載入狀態。
    2. 檢查 `kgisuperpy` SDK 安裝版本與 `login / set_FutAccount / SWQuote / FutAccount / FutOrder` 介面簽章。
    3. 檢查凱基 SIM 開放時段（台灣營業日 10:00–22:00）。
    4. 若 `.env.kgi` 已提供 `KGI_PERSON_ID`、`KGI_PASSWORD` 與 `KGI_ACCOUNT_ID` 且指定 `--live-probe`，
       進一步連線凱基執行唯讀 `Margin / PositionDetail` 與 `SWQuote` 封包欄位實測。
    """
    import inspect

    from shioaji_guard.adapters.kgi_adapter import is_kgi_sim_open, verify_lib_cg_crypt_loadable

    env_path = Path(args.env_file) if args.env_file else Path(".env.kgi")
    if env_path.exists():
        load_dotenv(env_path, override=False)

    print("=== [K0 PoC] 凱基期貨 Linux 環境與 SDK 探測 ===")
    # 1. libCGCrypt.so
    ca_ok, ca_detail = verify_lib_cg_crypt_loadable(args.lib_path)
    print(f"[1/4] Linux libCGCrypt.so 簽章自檢 : {'OK' if ca_ok else 'MISSING/FAIL'} -> {ca_detail}")

    # 2. SIM 開放時段
    now_utc = datetime.now(timezone.utc)
    sim_ok, sim_detail = is_kgi_sim_open(now_utc)
    print(f"[2/4] 凱基 SIM 測試時段檢查        : {'OPEN' if sim_ok else 'CLOSED'} -> {sim_detail}")

    # 3. kgisuperpy SDK 結構檢查
    try:
        import kgisuperpy as kgi  # type: ignore[import-not-found]
    except Exception as exc:
        print(f"[3/4] kgisuperpy SDK 匯入          : FAILED ({type(exc).__name__}: {exc})")
        print("      請於獨立虛擬環境安裝：.venv-kgi/bin/pip install -e '.[kgi]'")
        return 2

    ver = getattr(kgi, "__version__", "unknown")
    public_attrs = sorted(a for a in dir(kgi) if not a.startswith("_"))
    print(f"[3/4] kgisuperpy SDK 匯入          : OK (version={ver})")
    print(f"      頂層公開屬性 ({len(public_attrs)})     : {', '.join(public_attrs[:30])}")
    if hasattr(kgi, "login"):
        try:
            print(f"      kgi.login 簽章               : {inspect.signature(kgi.login)}")
        except (TypeError, ValueError):
            pass
    for mod_name in ("SWQuote", "FutQuote", "FutAccount", "FutOrder"):
        obj = getattr(kgi, mod_name, None)
        if obj is not None:
            sub_attrs = sorted(a for a in dir(obj) if not a.startswith("_"))
            print(f"      kgi.{mod_name:<10} 公開成員     : {', '.join(sub_attrs[:20])}")

    # 4. 憑證／連線實測狀態
    has_creds = bool(os.environ.get("KGI_PERSON_ID", "").strip() and os.environ.get("KGI_PASSWORD", "").strip())
    print(f"[4/4] .env.kgi 登入憑證檢查        : {'READY' if has_creds else 'NOT_CONFIGURED'} (env_file={env_path})")
    if not has_creds:
        print("      提示：尚未於 .env.kgi 設定 KGI_PERSON_ID / KGI_PASSWORD / KGI_ACCOUNT_ID，僅完成離線 SDK 與簽章庫探測。")
        return 0 if ca_ok else 1

    if not args.live_probe:
        print("      提示：偵測到憑證，若要連線凱基主機實測 SWQuote 封包欄位，請加上 --live-probe。")
        return 0

    person_id = os.environ["KGI_PERSON_ID"].strip()
    password = os.environ["KGI_PASSWORD"].strip()
    acct_id = os.environ.get("KGI_ACCOUNT_ID", "").strip()
    is_sim = bool(args.sim)
    if is_sim and not sim_ok:
        print(f"[ABORT] {sim_detail}")
        return 3

    print(f"[LIVE_PROBE] 正在連線凱基主機 (simulation={is_sim})...")
    api = kgi.login(person_id, password, is_sim)
    try:
        print(f"      api 公開成員                 : {', '.join(sorted(a for a in dir(api) if not a.startswith('_'))[:30])}")
        if acct_id and hasattr(api, "set_FutAccount"):
            api.set_FutAccount(acct_id)
            print(f"      set_FutAccount(****{acct_id[-4:]}) : OK")
        swq = getattr(api, "SWQuote", None)
        if swq is not None:
            print(f"      api.SWQuote 公開成員         : {', '.join(sorted(a for a in dir(swq) if not a.startswith('_'))[:25])}")
        fa = getattr(api, "FutAccount", None)
        if fa is not None:
            print(f"      api.FutAccount 公開成員      : {', '.join(sorted(a for a in dir(fa) if not a.startswith('_'))[:25])}")
        fo = getattr(api, "FutOrder", None)
        if fo is not None:
            print(f"      api.FutOrder 公開成員        : {', '.join(sorted(a for a in dir(fo) if not a.startswith('_'))[:25])}")
    finally:
        if hasattr(api, "logout"):
            try:
                api.logout()
            except Exception:
                pass
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="shioaji-guard", description="永豐期權帳務與自動平倉系統 CLI")
    sub = p.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate", help="嚴格驗證 YAML 設定契約")
    p_val.add_argument("--config", required=True, help="主設定 YAML 檔案路徑")
    p_val.set_defaults(func=_cmd_validate)

    p_run = sub.add_parser("run", help="啟動核心引擎與儀表板伺服器")
    p_run.add_argument("--config", required=True, help="主設定 YAML 檔案路徑")
    p_run.add_argument("--env-file", default=None, help="環境變數檔路徑（未指定時優先讀 broker.env_file，否則 .env）")
    p_run.add_argument("--host", default=None, help="覆蓋監聽位址")
    p_run.add_argument("--port", type=int, default=None, help="覆蓋監聽埠號")
    p_run.add_argument("--no-lock", action="store_true", help="停用單實例互斥鎖（僅供測試）")
    p_run.add_argument("--replay-ticker", action="store_true", help="REPLAY 模式啟用模擬報價跳動")
    p_run.add_argument("--no-ticker", action="store_true", help="REPLAY 模式停用模擬報價跳動")
    p_run.set_defaults(func=_cmd_run)

    p_wd = sub.add_parser("watchdog", help="啟動獨立心跳監督程序")
    p_wd.add_argument("--config", required=True, help="主設定 YAML 檔案路徑")
    p_wd.add_argument("--interval", type=float, default=5.0, help="檢查間隔秒數（預設 5）")
    p_wd.add_argument("--stale", type=float, default=15.0, help="心跳過期告警門檻秒數（預設 15）")
    p_wd.set_defaults(func=_cmd_watchdog)

    p_bk = sub.add_parser("backup", help="線上熱備份 SQLite 資料庫")
    p_bk.add_argument("--config", required=True, help="主設定 YAML 檔案路徑")
    p_bk.add_argument("--output", default=None, help="備份輸出檔案路徑（選填）")
    p_bk.set_defaults(func=_cmd_backup)

    p_rs = sub.add_parser("restore", help="從備份安全還原資料庫（強制停單）")
    p_rs.add_argument("--config", required=True, help="主設定 YAML 檔案路徑")
    p_rs.add_argument("--backup", required=True, help="備份來源檔案路徑")
    p_rs.set_defaults(func=_cmd_restore)

    p_cl = sub.add_parser("cleanup", help="依保留日數安全清理過期日誌")
    p_cl.add_argument("--config", required=True, help="主設定 YAML 檔案路徑")
    p_cl.add_argument("--dry-run", action="store_true", help="僅試算不實際刪除")
    p_cl.set_defaults(func=_cmd_cleanup)

    p_k0 = sub.add_parser("kgi-poc", help="執行 v3.0 K0 凱基 PoC 探測（libCGCrypt.so / kgisuperpy / SWQuote）")
    p_k0.add_argument("--env-file", default=".env.kgi", help="凱基環境變數檔路徑（預設 .env.kgi）")
    p_k0.add_argument("--lib-path", default=None, help="手動指定 libCGCrypt.so 檔案路徑")
    p_k0.add_argument("--live-probe", action="store_true", help="連線凱基主機進行唯讀介面探測")
    p_k0.add_argument("--sim", action="store_true", help="搭配 --live-probe 使用凱基 SIM 測試主機")
    p_k0.set_defaults(func=_cmd_kgi_poc)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
