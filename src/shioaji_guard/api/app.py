"""
FastAPI REST API、WebSocket 即時事件流與靜態前端介面主應用 (API Server)。

完全落實 SD 第 6 節與驗收案例 T05、T15、T17、T18：
- 統一錯誤格式：`{code, message, trace_id, retryable, field_errors}`
- 狀態碼語意：`401` (未登入) / `403` (權限或 CSRF/Origin 拒絕) / `409` (版本或冪等衝突) /
  `422` (契約或規則驗證失敗) / `429` (登入節流) / `503` (服務或儲存不可用) / `202` (非同步對帳接受)
- 安全性：HttpOnly + SameSite=Strict Cookie、CSRF Header、Origin 同源驗證、
  操作者與檢視者 RBAC 分離、啟用交易二次密碼驗證、CSV 公式注入防禦、
  緊急停止 (`POST /api/v1/control/halt`) 不受版本鎖阻擋。
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, Header, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from shioaji_guard.api.auth import SESSION_COOKIE_NAME, AuthManager, AuthSession
from shioaji_guard.api.engine import GuardEngine
from shioaji_guard.audit.notifier import export_safe_csv
from shioaji_guard.bootstrap.config import ConfigValidationError, RuleConfigItem, parse_rules_import_yaml
from shioaji_guard.db.models import GroupMemberRow, ProtectionGroupRow
from shioaji_guard.db.repository import IdempotencyConflictError
from shioaji_guard.domain.clock import to_utc_us
from shioaji_guard.domain.enums import Classification, SessionKind, Side, SpreadCostSource, UserRole
from shioaji_guard.domain.models import make_position_key


# ==================================================================
# 統一錯誤處理輔助
# ==================================================================
class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        field_errors: list[dict[str, str]] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.retryable = retryable
        self.field_errors = field_errors or []


# ==================================================================
# 請求 Pydantic 模型
# ==================================================================
class LoginRequest(BaseModel):
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)


class ControlArmRequest(BaseModel):
    password: str = Field(min_length=1)
    account_last4: str = Field(min_length=4, max_length=8)
    session_kind: str = Field(pattern="^(DAY|NIGHT)$")
    expires_minutes: int | None = Field(default=None, ge=1, le=720)


class ControlHaltRequest(BaseModel):
    cancel_owned: bool = False
    reason: str = Field(default="OPERATOR_EMERGENCY_HALT", min_length=1)


class PreviewRequest(BaseModel):
    version: int = Field(ge=1)
    position_key: str = Field(min_length=1)


class ArmRuleRequest(BaseModel):
    version: int = Field(ge=1)
    preview_token: str = Field(min_length=8)
    expires_at: str | None = None


class DisableRuleRequest(BaseModel):
    reason: str = Field(default="OPERATOR_DISABLED", min_length=1)


class ImportRulesRequest(BaseModel):
    yaml_text: str = Field(min_length=1)


class ClassifyPositionRequest(BaseModel):
    classification: str = Field(pattern="^(UNCLASSIFIED|INDEPENDENT|GROUPED)$")


class CreateGroupRequest(BaseModel):
    group_id: str = Field(min_length=1)
    purpose: str = Field(min_length=1)
    members: list[dict[str, str]] = Field(min_length=1)


class AckAlertRequest(BaseModel):
    note: str = Field(default="", max_length=500)


class BindSpreadRequest(BaseModel):
    spread_id: str | None = None
    label: str = Field(min_length=1, max_length=128)
    short_contract_key: str = Field(min_length=1)
    long_contract_key: str = Field(min_length=1)
    allocated_qty: int = Field(ge=1)
    entry_short_price: str | None = None
    entry_long_price: str | None = None
    cost_source: str = Field(default="OPERATOR_CONFIRMED")
    binding_source: str = Field(default="OPERATOR_MANUAL")
    short_dseqs: list[str] = Field(default_factory=list)
    long_dseqs: list[str] = Field(default_factory=list)


class SpreadPreviewRequest(BaseModel):
    version: int = Field(ge=1)


class SpreadArmRequest(BaseModel):
    version: int = Field(ge=1)
    preview_token: str = Field(min_length=8)
    expires_at: str | None = None


# ==================================================================
# FastAPI 應用工廠
# ==================================================================
def create_app(
    engine: GuardEngine,
    *,
    auth_manager: AuthManager | None = None,
    static_dir: str | Path | None = None,
) -> FastAPI:
    app = FastAPI(
        title="永豐期權帳務與自動平倉系統 API",
        version="1.0.0",
        docs_url="/api/docs",
        redoc_url=None,
    )

    auth = auth_manager or AuthManager(
        session_ttl_minutes=engine.cfg.api.session_ttl_minutes,
        environment_name=engine.cfg.environment.value,
    )
    app.state.engine = engine
    app.state.auth = auth

    @app.exception_handler(ApiError)
    async def _handle_api_error(_req: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": exc.code,
                "message": exc.message,
                "trace_id": f"err-{uuid.uuid4().hex[:10]}",
                "retryable": exc.retryable,
                "field_errors": exc.field_errors,
            },
        )

    @app.exception_handler(IdempotencyConflictError)
    async def _handle_idem_conflict(_req: Request, exc: IdempotencyConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content={
                "code": "IDEMPOTENCY_CONFLICT",
                "message": str(exc),
                "trace_id": f"err-{uuid.uuid4().hex[:10]}",
                "retryable": False,
                "field_errors": [],
            },
        )

    # ------------------------------------------------------------------
    # 驗證與防禦相依函式 (Auth / Origin / CSRF / RBAC)
    # ------------------------------------------------------------------
    def _check_origin(request: Request) -> None:
        origin = request.headers.get("origin")
        if origin:
            o_parsed = urlparse(origin)
            req_host = request.headers.get("host", "")
            if o_parsed.netloc and req_host and o_parsed.netloc != req_host:
                raise ApiError(403, "ORIGIN_MISMATCH", f"禁止跨來源寫入請求 Origin={origin}")

    def _require_session(request: Request) -> AuthSession:
        sid = request.cookies.get(SESSION_COOKIE_NAME)
        sess = auth.get_session(sid)
        if sess is None:
            raise ApiError(401, "UNAUTHORIZED", "尚未登入或工作階段已過期，請重新登入")
        return sess

    def _require_operator(
        request: Request,
        x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
    ) -> AuthSession:
        _check_origin(request)
        sess = _require_session(request)
        if not auth.verify_csrf(sess, x_csrf_token):
            raise ApiError(403, "CSRF_INVALID", "缺少或無效的 X-CSRF-Token 標頭")
        if sess.role != UserRole.OPERATOR:
            raise ApiError(403, "FORBIDDEN_ROLE", "目前為唯讀檢視帳號 (VIEWER)，禁止執行控制或變更操作")
        return sess

    def _idempotency_check(key: str | None, payload: dict[str, Any]) -> JSONResponse | None:
        if not key:
            return None
        cached = engine.repo.check_or_store_command(key, payload)
        if cached is not None:
            _hit, status_code, body = cached
            return JSONResponse(status_code=status_code, content=body)
        return None

    def _idempotency_save(key: str | None, payload: dict[str, Any], status_code: int, body: dict[str, Any]) -> None:
        if key:
            engine.repo.save_command_response(key, payload, status_code, body)

    # ==================================================================
    # 1. 身分驗證與工作階段 (/api/v1/session)
    # ==================================================================
    @app.post("/api/v1/session")
    def login(body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        client_ip = request.client.host if request.client else "local"
        if not auth.check_rate_limit(client_ip):
            raise ApiError(429, "RATE_LIMITED", "登入失敗次數過多，請於 1 分鐘後再試", retryable=True)
        sess = auth.login(body.username, body.password, client_key=client_ip)
        if sess is None:
            engine.logger.warning("api", "LOGIN_FAILED", f"帳號 {body.username} 登入驗證失敗 (ip={client_ip})")
            raise ApiError(401, "INVALID_CREDENTIALS", "帳號或密碼錯誤")

        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=sess.session_id,
            httponly=True,
            samesite="strict",
            secure=engine.cfg.api.require_https_cookie,
            max_age=engine.cfg.api.session_ttl_minutes * 60,
            path="/",
        )
        engine.logger.info("api", "LOGIN_SUCCESS", f"使用者 {sess.username} ({sess.role.value}) 已登入")
        return {
            "username": sess.username,
            "role": sess.role.value,
            "csrf_token": sess.csrf_token,
            "expires_at": sess.expires_at.isoformat(),
        }

    @app.get("/api/v1/session")
    def get_session_info(sess: AuthSession = Depends(_require_session)) -> dict[str, Any]:
        return {
            "username": sess.username,
            "role": sess.role.value,
            "csrf_token": sess.csrf_token,
            "expires_at": sess.expires_at.isoformat(),
        }

    @app.delete("/api/v1/session")
    def logout(request: Request, response: Response) -> dict[str, Any]:
        sid = request.cookies.get(SESSION_COOKIE_NAME)
        auth.logout(sid)
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return {"logged_out": True}

    # ==================================================================
    # 2. P01 總覽、P02 部位與已實現損益查詢
    # ==================================================================
    @app.get("/api/v1/overview")
    def get_overview(_sess: AuthSession = Depends(_require_session)) -> dict[str, Any]:
        return engine.get_overview_payload()

    @app.get("/api/v1/positions")
    def get_positions(
        side: str | None = Query(default=None),
        protection: str | None = Query(default=None),
        expiry_within_days: int | None = Query(default=None, ge=0),
        _sess: AuthSession = Depends(_require_session),
    ) -> dict[str, Any]:
        return engine.get_positions_payload(
            side=side,
            protection=protection,
            expiry_within_days=expiry_within_days,
        )

    @app.post("/api/v1/positions/{position_key:path}/classify")
    def classify_position(
        position_key: str,
        body: ClassifyPositionRequest,
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        try:
            cls = Classification(body.classification)
            engine.tracker.set_classification(position_key, cls)
        except ValueError as exc:
            raise ApiError(422, "CLASSIFICATION_INVALID", str(exc)) from exc
        engine.logger.info(
            "api",
            "POSITION_CLASSIFIED",
            f"操作者 {sess.username} 將部位 {position_key} 分類為 {cls.value}",
        )
        return {"position_key": position_key, "classification": cls.value}

    @app.post("/api/v1/groups")
    def create_group(
        body: CreateGroupRequest,
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        try:
            members = [(m["contract_key"], Side(m["side"])) for m in body.members]
            engine.tracker.register_group(body.group_id, body.purpose, members)
            now_us = to_utc_us(engine.clock.now_utc())
            with engine.repo.begin_immediate() as db_s:
                if db_s.get(ProtectionGroupRow, body.group_id) is None:
                    db_s.add(
                        ProtectionGroupRow(
                            group_id=body.group_id,
                            account_alias=engine.cfg.account_alias,
                            purpose=body.purpose,
                            active=True,
                            created_at_us=now_us,
                        )
                    )
                    for ck, sd in members:
                        pk = make_position_key(engine.cfg.account_alias, ck, sd)
                        db_s.add(GroupMemberRow(group_id=body.group_id, position_key=pk, epoch=1, active=True))
        except Exception as exc:
            raise ApiError(422, "GROUP_INVALID", str(exc)) from exc
        engine.logger.info("api", "GROUP_CREATED", f"操作者 {sess.username} 建立保護群組 {body.group_id}")
        return {"group_id": body.group_id, "purpose": body.purpose, "member_count": len(body.members)}

    @app.get("/api/v1/realized")
    def get_realized(
        date_from: str | None = Query(default=None, alias="from"),
        date_to: str | None = Query(default=None, alias="to"),
        fmt: str = Query(default="json", alias="format"),
        _sess: AuthSession = Depends(_require_session),
    ) -> Any:
        data = engine.get_realized_payload(date_from=date_from, date_to=date_to)
        if fmt.lower() == "csv":
            csv_text = export_safe_csv(
                data["items"],
                ["trading_day", "contract_key", "side", "qty", "open_price", "close_price", "gross_pnl", "fee", "tax", "net_pnl", "currency"],
            )
            return PlainTextResponse(
                content=csv_text,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="realized_pnl.csv"'},
            )
        return data

    # ==================================================================
    # 3. P03 規則版本、匯入匯出、預覽與啟用停用
    # ==================================================================
    @app.get("/api/v1/rules")
    def list_rules(_sess: AuthSession = Depends(_require_session)) -> dict[str, Any]:
        return {"items": engine.get_rules_payload()}

    @app.get("/api/v1/rules/export")
    def export_rules(_sess: AuthSession = Depends(_require_session)) -> PlainTextResponse:
        yaml_text = engine.export_rules_yaml()
        return PlainTextResponse(
            content=yaml_text,
            media_type="application/x-yaml; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="rules_safe_export.yaml"'},
        )

    @app.post("/api/v1/rules/import")
    def import_rules(
        body: ImportRulesRequest,
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        try:
            parsed = parse_rules_import_yaml(body.yaml_text)
        except ConfigValidationError as exc:
            raise ApiError(422, "YAML_INVALID", str(exc), field_errors=exc.field_errors) from exc

        saved_rules = []
        for grp in parsed.groups:
            try:
                engine.tracker.register_group(grp.id, grp.purpose, [(m.contract_key, m.side) for m in grp.members])
            except ValueError as exc:
                raise ApiError(422, "GROUP_CONFLICT", str(exc)) from exc

        for r in parsed.rules:
            d = r.model_dump(mode="json")
            d["enabled"] = False  # 匯入規則一律先成草稿，絕不直接啟用
            row = engine.gate.save_rule_version(d, actor=sess.username)
            saved_rules.append({"rule_id": row.rule_id, "version": row.version})

        saved_spreads = []
        for sg in parsed.spread_groups:
            try:
                engine.spreads.bind_spread(
                    spread_id=sg.spread_id,
                    label=sg.label,
                    short_contract_key=sg.short_contract_key,
                    long_contract_key=sg.long_contract_key,
                    allocated_qty=sg.allocated_qty,
                    entry_short_price=Decimal(sg.entry_short_price),
                    entry_long_price=Decimal(sg.entry_long_price),
                    instruments=engine.gate._instruments,
                    actor=sess.username,
                    cost_source=sg.cost_source,
                    binding_source="IMPORTED_YAML",
                )
                saved_spreads.append(sg.spread_id)
            except ValueError as exc:
                raise ApiError(422, "SPREAD_IMPORT_FAILED", str(exc)) from exc

        saved_spread_rules = []
        for sr in parsed.spread_rules:
            sd = sr.model_dump(mode="json")
            sd["enabled"] = False
            srow = engine.spreads.save_spread_rule_version(sd, actor=sess.username)
            saved_spread_rules.append({"rule_id": srow.rule_id, "version": srow.version})

        return {
            "imported_groups": len(parsed.groups),
            "imported_rules": saved_rules,
            "imported_spread_groups": saved_spreads,
            "imported_spread_rules": saved_spread_rules,
        }

    @app.post("/api/v1/rules")
    def create_rule(
        raw_rule: dict[str, Any],
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        try:
            item = RuleConfigItem.model_validate(raw_rule)
        except Exception as exc:
            raise ApiError(422, "RULE_VALIDATION_FAILED", str(exc)) from exc

        if item.quantity is not None and item.quantity > engine.cfg.execution.max_order_qty:
            raise ApiError(422, "QTY_EXCEEDS_MAX", f"固定口數 {item.quantity} 超過系統單筆上限 {engine.cfg.execution.max_order_qty}")

        d = item.model_dump(mode="json")
        d["enabled"] = False
        row = engine.gate.save_rule_version(d, actor=sess.username)
        return {"rule_id": row.rule_id, "version": row.version, "rule_hash": row.rule_hash}

    @app.put("/api/v1/rules/{rule_id}")
    def update_rule(
        rule_id: str,
        raw_rule: dict[str, Any],
        if_match: str | None = Header(default=None, alias="If-Match"),
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        if raw_rule.get("id") and raw_rule["id"] != rule_id:
            raise ApiError(422, "RULE_ID_MISMATCH", "路徑 rule_id 與內文 id 不符")
        raw_rule = {**raw_rule, "id": rule_id}
        try:
            item = RuleConfigItem.model_validate(raw_rule)
        except Exception as exc:
            raise ApiError(422, "RULE_VALIDATION_FAILED", str(exc)) from exc

        expected_ver: int | None = None
        if if_match is not None:
            cleaned = if_match.strip().strip('"').lstrip("vV")
            try:
                expected_ver = int(cleaned)
            except ValueError as exc:
                raise ApiError(422, "INVALID_IF_MATCH", f"無效的 If-Match 版本標頭：{if_match}") from exc

        d = item.model_dump(mode="json")
        d["enabled"] = False
        try:
            row = engine.gate.save_rule_version(d, actor=sess.username, expected_version=expected_ver)
        except ValueError as exc:
            if "VERSION_CONFLICT" in str(exc):
                raise ApiError(409, "VERSION_CONFLICT", str(exc)) from exc
            raise ApiError(422, "RULE_SAVE_ERROR", str(exc)) from exc
        return {"rule_id": row.rule_id, "version": row.version, "rule_hash": row.rule_hash}

    @app.post("/api/v1/rules/{rule_id}/preview")
    def preview_rule(
        rule_id: str,
        body: PreviewRequest,
        _sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        try:
            p = engine.gate.preview_rule(rule_id, body.version, body.position_key)
        except KeyError as exc:
            raise ApiError(422, "PREVIEW_TARGET_NOT_FOUND", str(exc)) from exc
        except Exception as exc:
            raise ApiError(422, "PREVIEW_ERROR", str(exc)) from exc

        pos = engine.tracker.get_position(body.position_key)
        est_lim = p.limit_price_sl if p.limit_price_sl is not None else p.limit_price_tp
        return {
            "rule_id": p.rule_id,
            "rule_version": p.rule_version,
            "position_key": p.position_key,
            "epoch": p.epoch,
            "revision": p.revision,
            "contract_key": pos.contract_key if pos else "",
            "side": pos.side.value if pos else "",
            "avg_cost": str(p.avg_cost),
            "eval_price": str(p.eval_price) if p.eval_price is not None else None,
            "stop_loss_trigger_price": str(p.trigger_sl_price) if p.trigger_sl_price is not None else None,
            "take_profit_trigger_price": str(p.trigger_tp_price) if p.trigger_tp_price is not None else None,
            "breakeven_activate_price": str(p.breakeven_activate_price) if p.breakeven_activate_price is not None else None,
            "trailing_activate_price": str(p.trailing_activate_price) if p.trailing_activate_price is not None else None,
            "initial_trailing_stop_price": str(p.initial_trailing_stop_price) if p.initial_trailing_stop_price is not None else None,
            "observe_mode": p.observe_mode,
            "warnings": list(p.warnings),
            "current_gross_twd": str(p.gross_twd) if p.gross_twd is not None else None,
            "closeable_qty": p.closeable_qty,
            "order_qty": p.planned_qty,
            "estimated_limit_price": str(est_lim) if est_lim is not None else None,
            "already_triggered": p.already_triggered,
            "can_arm": p.can_arm,
            "blocking_reasons": list(p.block_reasons),
            "preview_token": p.preview_token,
            "token_expires_at": p.token_expires_at.isoformat() if p.token_expires_at else None,
            "disclaimer": (
                "目前為 OBSERVE 唯讀觀察模式：啟用後僅進行即時 HWM 移動停損／停利模擬監控與 Telegram 推播，嚴格禁止任何實單送出。"
                if p.observe_mode
                else "自動平倉僅採限價 IOC (LMT/IOC/Cover) 最多送單一次，極端行情下不保證必成或於目標價成交。"
            ),
        }

    @app.post("/api/v1/rules/{rule_id}/arm")
    def arm_rule(
        rule_id: str,
        body: ArmRuleRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        sess: AuthSession = Depends(_require_operator),
    ) -> Any:
        req_payload = {"action": "arm_rule", "rule_id": rule_id, **body.model_dump()}
        cached = _idempotency_check(idempotency_key, req_payload)
        if cached is not None:
            return cached

        cal = engine.calendar.lookup(engine.clock.now_utc())
        if body.expires_at:
            try:
                exp_dt = datetime.fromisoformat(body.expires_at)
            except ValueError as exc:
                raise ApiError(422, "INVALID_EXPIRES_AT", "expires_at 須為合法 ISO-8601 時間格式") from exc
        else:
            exp_dt = cal.session.end_utc if cal.session else (engine.clock.now_utc() + timedelta(hours=4))

        try:
            act = engine.gate.arm_rule(
                rule_id=rule_id,
                version=body.version,
                preview_token=body.preview_token,
                actor=sess.username,
                expires_at=exp_dt,
            )
        except PermissionError as exc:
            raise ApiError(403, "ARM_FORBIDDEN", str(exc)) from exc
        except ValueError as exc:
            raise ApiError(409, "ARM_CONFLICT", str(exc)) from exc
        except Exception as exc:
            raise ApiError(422, "ARM_FAILED", str(exc)) from exc

        res = {
            "activation_id": act.activation_id,
            "rule_id": act.rule_id,
            "version": act.version,
            "position_key": act.position_key,
            "state": act.state,
            "expires_at": datetime.fromtimestamp(act.expires_at_us / 1_000_000, tz=timezone.utc).isoformat(),
        }
        _idempotency_save(idempotency_key, req_payload, 200, res)
        engine.ws_hub.broadcast("RULE_ARMED", res)
        return res

    @app.post("/api/v1/rules/{rule_id}/disable")
    def disable_rule(
        rule_id: str,
        body: DisableRuleRequest,
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        cnt = engine.gate.disable_rule_activations(rule_id, actor=sess.username, reason=body.reason)
        engine.ws_hub.broadcast("RULE_DISABLED", {"rule_id": rule_id, "disabled_count": cnt})
        return {"rule_id": rule_id, "disabled_count": cnt}

    # ==================================================================
    # 4. 交易授權、緊急停止 (不受版本鎖阻擋) 與唯讀對帳
    # ==================================================================
    @app.post("/api/v1/control/arm")
    def arm_session(
        body: ControlArmRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        sess: AuthSession = Depends(_require_operator),
    ) -> Any:
        # 二次密碼驗證（不存入冪等 payload，避免密碼落庫！）
        if auth.verify_password(sess.username, body.password) is None:
            raise ApiError(401, "REAUTH_FAILED", "二次密碼驗證失敗，拒絕啟用交易時段授權")

        safe_payload = {
            "action": "control_arm",
            "account_last4": body.account_last4,
            "session_kind": body.session_kind,
            "expires_minutes": body.expires_minutes,
        }
        cached = _idempotency_check(idempotency_key, safe_payload)
        if cached is not None:
            return cached

        now_utc = engine.clock.now_utc()
        cal = engine.calendar.lookup(now_utc)
        if body.expires_minutes is not None:
            exp_dt = now_utc + timedelta(minutes=body.expires_minutes)
        elif cal.session is not None:
            exp_dt = cal.session.end_utc
        else:
            exp_dt = now_utc + timedelta(hours=4)

        try:
            res = engine.gate.arm_session(
                session_kind=SessionKind(body.session_kind),
                account_last4=body.account_last4,
                actor=sess.username,
                expires_at=exp_dt,
            )
        except PermissionError as exc:
            raise ApiError(403, "SESSION_ARM_FORBIDDEN", str(exc)) from exc
        except RuntimeError as exc:
            raise ApiError(503, "SESSION_ARM_BLOCKED", str(exc)) from exc
        except ValueError as exc:
            raise ApiError(422, "SESSION_ARM_INVALID", str(exc)) from exc

        _idempotency_save(idempotency_key, safe_payload, 200, res)
        engine.ws_hub.broadcast("SESSION_ARMED", res)
        return res

    @app.post("/api/v1/control/halt")
    def emergency_halt(
        body: ControlHaltRequest,
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        """緊急停止最高優先（免版本檢查與 If-Match，驗收 T15）。"""
        res = engine.gate.halt(cancel_owned=body.cancel_owned, reason=body.reason, actor=sess.username)
        engine.ws_hub.broadcast("EMERGENCY_HALT", res)
        return res

    @app.post("/api/v1/reconcile", status_code=202)
    def trigger_reconcile(
        sess: AuthSession = Depends(_require_operator),
    ) -> JSONResponse:
        """唯讀對帳入口：立即排入或執行並回傳 202 + trace_id。"""
        tid = f"rec-{uuid.uuid4().hex[:10]}"
        engine.logger.info("api", "RECONCILE_REQUESTED", f"操作者 {sess.username} 觸發全量對帳", trace_id=tid)
        # 若背景執行緒運行中則交給事件處理器，否則同步執行確保測試立即反映
        if engine._threads:
            engine.enqueue_event("RECONCILE", tid, high_priority=False)
        else:
            engine.reconcile_all(trace_id=tid)
        return JSONResponse(status_code=202, content={"accepted": True, "trace_id": tid})

    # ==================================================================
    # 4.5 v2.0 Phase 1：多組垂直價差硬持久化、規則預覽啟用與 Telegram 測試
    # ==================================================================
    @app.get("/api/v1/spreads")
    def list_spreads(_sess: AuthSession = Depends(_require_session)) -> dict[str, Any]:
        return engine.get_spreads_payload()

    @app.post("/api/v1/spreads")
    def bind_spread(
        body: BindSpreadRequest,
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        try:
            cs = Decimal(body.entry_short_price) if body.entry_short_price else None
            cl = Decimal(body.entry_long_price) if body.entry_long_price else None
            row = engine.spreads.bind_spread(
                spread_id=body.spread_id,
                label=body.label,
                short_contract_key=body.short_contract_key,
                long_contract_key=body.long_contract_key,
                allocated_qty=body.allocated_qty,
                entry_short_price=cs,
                entry_long_price=cl,
                instruments=engine.gate._instruments,
                actor=sess.username,
                cost_source=SpreadCostSource(body.cost_source),
                binding_source=body.binding_source,
                short_dseqs=body.short_dseqs,
                long_dseqs=body.long_dseqs,
            )
        except Exception as exc:
            raise ApiError(422, "SPREAD_BIND_INVALID", str(exc)) from exc
        return {
            "spread_id": row.spread_id,
            "strategy_type": row.strategy_type,
            "entry_net_credit": row.entry_net_credit,
            "allocated_qty": row.allocated_qty,
            "status": row.status,
        }

    @app.delete("/api/v1/spreads/{spread_id}")
    def unbind_spread(
        spread_id: str,
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        try:
            ok = engine.spreads.unbind_spread(spread_id, actor=sess.username)
        except ValueError as exc:
            raise ApiError(409, "SPREAD_UNBIND_BLOCKED", str(exc)) from exc
        if not ok:
            raise ApiError(404, "SPREAD_NOT_FOUND", f"找不到垂直價差群組 {spread_id}")
        return {"spread_id": spread_id, "unbound": True}

    @app.post("/api/v1/spreads/{spread_id}/rules")
    def create_spread_rule(
        spread_id: str,
        raw_rule: dict[str, Any],
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        payload = {**raw_rule, "spread_id": spread_id, "enabled": False}
        try:
            row = engine.spreads.save_spread_rule_version(payload, actor=sess.username)
        except Exception as exc:
            raise ApiError(422, "SPREAD_RULE_INVALID", str(exc)) from exc
        return {"rule_id": row.rule_id, "version": row.version, "spread_id": row.spread_id, "rule_hash": row.rule_hash}

    @app.put("/api/v1/spreads/{spread_id}/rules/{rule_id}")
    def update_spread_rule(
        spread_id: str,
        rule_id: str,
        raw_rule: dict[str, Any],
        if_match: str | None = Header(default=None, alias="If-Match"),
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        expected_ver: int | None = None
        if if_match is not None:
            try:
                expected_ver = int(if_match.strip().strip('"').lstrip("vV"))
            except ValueError as exc:
                raise ApiError(422, "INVALID_IF_MATCH", f"無效的 If-Match 版本：{if_match}") from exc
        payload = {**raw_rule, "id": rule_id, "spread_id": spread_id, "enabled": False}
        try:
            row = engine.spreads.save_spread_rule_version(payload, actor=sess.username, expected_version=expected_ver)
        except ValueError as exc:
            if "VERSION_CONFLICT" in str(exc):
                raise ApiError(409, "VERSION_CONFLICT", str(exc)) from exc
            raise ApiError(422, "SPREAD_RULE_INVALID", str(exc)) from exc
        return {"rule_id": row.rule_id, "version": row.version, "spread_id": row.spread_id, "rule_hash": row.rule_hash}

    @app.post("/api/v1/spreads/{spread_id}/rules/{rule_id}/preview")
    def preview_spread_rule(
        spread_id: str,
        rule_id: str,
        body: SpreadPreviewRequest,
        _sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        try:
            return engine.spreads.preview_spread_rule(
                spread_id=spread_id,
                rule_id=rule_id,
                version=body.version,
                quotes=engine.gate._latest_quotes,
                instruments=engine.gate._instruments,
            )
        except KeyError as exc:
            raise ApiError(404, "SPREAD_RULE_NOT_FOUND", str(exc)) from exc
        except Exception as exc:
            raise ApiError(422, "SPREAD_PREVIEW_ERROR", str(exc)) from exc

    @app.post("/api/v1/spreads/{spread_id}/rules/{rule_id}/arm")
    def arm_spread_rule(
        spread_id: str,
        rule_id: str,
        body: SpreadArmRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        sess: AuthSession = Depends(_require_operator),
    ) -> Any:
        req_payload = {"action": "arm_spread_rule", "spread_id": spread_id, "rule_id": rule_id, **body.model_dump()}
        cached = _idempotency_check(idempotency_key, req_payload)
        if cached is not None:
            return cached

        cal = engine.calendar.lookup(engine.clock.now_utc())
        if body.expires_at:
            try:
                exp_dt = datetime.fromisoformat(body.expires_at)
            except ValueError as exc:
                raise ApiError(422, "INVALID_EXPIRES_AT", "expires_at 須為合法 ISO-8601 時間") from exc
        else:
            exp_dt = cal.session.end_utc if cal.session else (engine.clock.now_utc() + timedelta(hours=4))

        try:
            act = engine.spreads.arm_spread_rule(
                spread_id=spread_id,
                rule_id=rule_id,
                version=body.version,
                preview_token=body.preview_token,
                actor=sess.username,
                expires_at=exp_dt,
            )
        except PermissionError as exc:
            raise ApiError(403, "SPREAD_ARM_FORBIDDEN", str(exc)) from exc
        except ValueError as exc:
            raise ApiError(409, "SPREAD_ARM_CONFLICT", str(exc)) from exc

        res = {
            "activation_id": act.activation_id,
            "spread_id": act.spread_id,
            "rule_id": act.rule_id,
            "version": act.version,
            "state": act.state,
            "expires_at": datetime.fromtimestamp(act.expires_at_us / 1_000_000, tz=timezone.utc).isoformat(),
        }
        _idempotency_save(idempotency_key, req_payload, 200, res)
        engine.ws_hub.broadcast("SPREAD_RULE_ARMED", res)
        return res

    @app.post("/api/v1/spreads/{spread_id}/rules/{rule_id}/disable")
    def disable_spread_rule(
        spread_id: str,
        rule_id: str,
        body: DisableRuleRequest,
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        cnt = engine.spreads.disable_spread_rule(rule_id, actor=sess.username, reason=body.reason)
        return {"spread_id": spread_id, "rule_id": rule_id, "disabled_count": cnt}

    @app.post("/api/v1/notifications/telegram/test")
    def test_telegram_notification(
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        res = engine.alerts.send_telegram_test(actor=sess.username)
        if not res["ok"]:
            raise ApiError(502, "TELEGRAM_SEND_FAILED", res["message"])
        return res

    # ==================================================================
    # 5. P04 委託、稽核、告警與健康檢查
    # ==================================================================
    @app.get("/api/v1/orders")
    def get_orders(
        fmt: str = Query(default="json", alias="format"),
        _sess: AuthSession = Depends(_require_session),
    ) -> Any:
        data = engine.get_orders_payload()
        if fmt.lower() == "csv":
            csv_text = export_safe_csv(
                data["intents"],
                ["created_at", "trace_id", "intent_id", "contract_key", "side", "reason", "requested_qty", "limit_price", "state", "outcome", "detail_message"],
            )
            return PlainTextResponse(
                content=csv_text,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="orders_intents.csv"'},
            )
        return data

    @app.get("/api/v1/audit")
    def get_audit(
        limit: int = Query(default=200, ge=1, le=2000),
        fmt: str = Query(default="json", alias="format"),
        _sess: AuthSession = Depends(_require_session),
    ) -> Any:
        rows = engine.get_audit_payload(limit=limit)
        if fmt.lower() == "csv":
            csv_text = export_safe_csv(
                rows,
                ["ts", "seq", "trace_id", "event_type", "trading_day", "actor", "contract_key", "reason"],
            )
            return PlainTextResponse(
                content=csv_text,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="audit_events.csv"'},
            )
        return {"items": rows}

    @app.get("/api/v1/alerts")
    def get_alerts(
        limit: int = Query(default=200, ge=1, le=2000),
        fmt: str = Query(default="json", alias="format"),
        _sess: AuthSession = Depends(_require_session),
    ) -> Any:
        rows = engine.get_alerts_payload(limit=limit)
        if fmt.lower() == "csv":
            csv_text = export_safe_csv(
                rows,
                ["created_at", "severity", "code", "contract_key", "trace_id", "message", "delivery_state", "acknowledged", "acknowledged_by", "ack_note"],
            )
            return PlainTextResponse(
                content=csv_text,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="alerts.csv"'},
            )
        return {"items": rows}

    @app.post("/api/v1/alerts/{alert_id}/ack")
    def ack_alert(
        alert_id: str,
        body: AckAlertRequest,
        sess: AuthSession = Depends(_require_operator),
    ) -> dict[str, Any]:
        """確認已讀僅記時間與備註，絕不解除任何交易鎖或 MANUAL 狀態 (SD 第 7 節)。"""
        ok = engine.alerts.ack_alert(alert_id, actor=sess.username, note=body.note)
        if not ok:
            raise ApiError(404, "ALERT_NOT_FOUND", f"找不到告警 {alert_id}")
        return {"alert_id": alert_id, "acknowledged": True, "acknowledged_by": sess.username}

    @app.get("/api/v1/health")
    def health() -> dict[str, Any]:
        return engine.get_health_payload()

    # ==================================================================
    # 6. WebSocket 即時事件流 (2s 心跳，前端 >6s 離線停用送單)
    # ==================================================================
    @app.websocket("/api/v1/events")
    async def ws_events(ws: WebSocket) -> None:
        sid = ws.cookies.get(SESSION_COOKIE_NAME)
        if auth.get_session(sid) is None:
            await ws.close(code=4401)
            return

        await ws.accept()
        loop = asyncio.get_running_loop()
        sub_id, q = engine.ws_hub.register(loop)
        try:
            # 立即送出初始連線心跳
            await ws.send_json(
                {
                    "seq": 0,
                    "type": "HEARTBEAT",
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "data": {"halted": engine.gate.is_halted, "environment": engine.cfg.environment.value},
                }
            )
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=2.0)
                    await ws.send_json(msg)
                except asyncio.TimeoutError:
                    await ws.send_json(
                        {
                            "seq": -1,
                            "type": "HEARTBEAT",
                            "ts": datetime.now(timezone.utc).isoformat(),
                            "data": {"halted": engine.gate.is_halted, "environment": engine.cfg.environment.value},
                        }
                    )
        except WebSocketDisconnect:
            pass
        finally:
            engine.ws_hub.unregister(sub_id)

    # ==================================================================
    # 7. 靜態前端 SPA 掛載 (Vue 3 build 產物)
    # ==================================================================
    dist_path = Path(static_dir) if static_dir else (Path(__file__).resolve().parents[3] / "frontend" / "dist")
    if dist_path.exists() and (dist_path / "index.html").exists():
        assets_dir = dist_path / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str) -> Response:
            if full_path.startswith("api/"):
                return JSONResponse(status_code=404, content={"code": "NOT_FOUND", "message": "API 路徑不存在"})
            candidate = dist_path / full_path
            if full_path and candidate.is_file():
                return FileResponse(str(candidate))
            return FileResponse(str(dist_path / "index.html"))

    return app
