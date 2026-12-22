"""
Audit, Operations & System Health Router
========================================
Handles system health status, Odoo connection configuration, LLM engine settings,
Sijil audit ledger & reports, and multi-agent lifecycle operations and approvals.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, contextmanager

from execution_control import ExecutionStopped, check_execution, current_execution, execution_scope
import hashlib
import json
import logging
import os
import re
import time
import uuid
import xmlrpc.client
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, StrictBool

from appraisal_excel_import import check_appraisal_row, create_excel_appraisal
from odoo_appraisal_write_gateway import OdooAppraisalWriteGateway
from odoo_readonly_repository import CompanyScopedReadonlyRepository

import approval_schema
import dry_run_report
import telegram_notifier
import writer
from api.common import (
    OUTPUT_ROOT,
    UPLOAD_DIR,
    _get_readonly_repo_cls,
    _get_upload_dir,
    _get_write_gateway_cls,
    audit_log_access,
    read_excel_upload,
    verify_api_auth,
)
from odoo_config_manager import (
    clear_active_odoo_config,
    get_active_odoo_config,
    normalize_odoo_url,
    save_active_odoo_config,
    test_odoo_connection,
)
from odoo_readonly_repository import OdooReadonlyRepository
from odoo_write_gateway import OdooWriteGateway

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Audit, Status & Multi-Agent Operations"])


# ==================== SCHEMAS ====================

class ConnectionSettingsRequest(BaseModel):
    url: str
    db: str
    username: str
    api_key: Optional[str] = None


class LLMProviderSettingsRequest(BaseModel):
    programmatic_tools_enabled: StrictBool | None = None
    mode: Optional[str] = "auto"  # "auto" | "manual"
    active_provider: Optional[str] = "local"  # "local" | "cloud"
    fallback_enabled: Optional[bool] = True
    local_base_url: Optional[str] = "http://localhost:11434/v1"
    local_model: Optional[str] = "qwen3.5:9b"
    cloud_provider: Optional[str] = "openrouter"
    cloud_base_url: Optional[str] = "https://openrouter.ai/api/v1"
    cloud_api_key: Optional[str] = None
    cloud_model: Optional[str] = "openrouter/auto"


class LLMTestRequest(BaseModel):
    target: str  # "local" | "cloud"
    provider: Optional[str] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    model: Optional[str] = None


class AgentApprovalApiRequest(BaseModel):
    chat_id: str = "web_default"
    operation_id: Optional[str] = None
    plan_id: Optional[str] = None
    report_folder: Optional[str] = None
    preview_hash: Optional[str] = None
    approved_by: Optional[str] = "مشغّل النظام"
    modified_payload: Optional[Dict[str, Any]] = None


class AgentCancelApiRequest(BaseModel):
    chat_id: str = "web_default"
    operation_id: Optional[str] = None


def _get_dashboard_html() -> str:
    try:
        import web_service
        if hasattr(web_service, "get_main_dashboard_html"):
            return web_service.get_main_dashboard_html()
    except Exception:
        pass
    dashboard_file = Path(__file__).resolve().parent.parent.parent / "frontend" / "dashboard.html"
    if dashboard_file.exists():
        return dashboard_file.read_text(encoding="utf-8")
    return "<h1>بوابة أتمتة إدخال الموظفين في Odoo</h1>"


# ==================== STATUS & HEALTH ====================

@router.get("/api/status")
@router.get("/status")
def get_system_status(request: Request) -> Dict[str, Any]:
    audit_log_access("/status", request)
    cfg = get_active_odoo_config()
    odoo_url = cfg.get("url", "")
    odoo_db = cfg.get("db", "")
    odoo_user = cfg.get("username", "")
    telegram_configured = telegram_notifier.is_telegram_configured()

    companies: List[Dict[str, Any]] = []
    default_comp_id = None
    default_comp_name = "المنشأة الرئيسية"
    is_connected = False
    conn_error = None

    if odoo_url and odoo_db and odoo_user and cfg.get("api_key"):
        try:
            repo_cls = _get_readonly_repo_cls()
            repo = repo_cls()
            repo.connect()
            def_comp = repo.get_default_company()
            default_comp_id = def_comp.get("id")
            default_comp_name = def_comp.get("name", "")
            real_comps = repo.get_accessible_companies()
            if real_comps:
                companies = [
                    {
                        "id": c["id"],
                        "name": f"{c['name']} (ID: {c['id']})",
                        "selected": (c["id"] == default_comp_id)
                    }
                    for c in real_comps
                ]
            is_connected = True
        except Exception as exc:
            conn_error = str(exc)

    return {
        "status": "online",
        "lockdown": not is_connected,
        "lockdown_reason": "قاعدة بيانات Odoo غير متصلة. النظام في وضع القفل ويسمح فقط بالإعدادات." if not is_connected else None,
        "odoo": {
            "url": odoo_url,
            "database": odoo_db,
            "username": odoo_user,
            "connected": is_connected,
        },
        "default_company_id": default_comp_id,
        "default_company_name": default_comp_name,
        "companies": companies,
        "connection_name": odoo_db or "default",
        "connection_error": conn_error,
        "settings": {
            "labor_law_checks": True,
            "readback_verification": True,
            "audit_ledger_immutable": True,
            "telegram_notifications": telegram_configured,
        },
        "telegram": {
            "configured": telegram_configured,
            "bot_configured": bool(os.environ.get("TELEGRAM_BOT_TOKEN")),
            "chat_configured": bool(os.environ.get("TELEGRAM_CHAT_ID")),
        },
        "mode": "test_safe",
    }


# ==================== CONNECTION SETTINGS ====================

@router.post("/api/settings/connection")
def update_connection_settings(payload: ConnectionSettingsRequest, request: Request) -> Dict[str, Any]:
    """Updates and validates Odoo connection settings dynamically from user inputs."""
    verify_api_auth(request)
    clean_url = normalize_odoo_url(payload.url)
    audit_log_access("/api/settings/connection", request, {"url": clean_url, "db": payload.db, "username": payload.username})
    api_key = payload.api_key or os.environ.get("ODOO_API_KEY", "")

    test_res = test_odoo_connection(clean_url, payload.db, payload.username, api_key)
    if not test_res.get("ok"):
        raise HTTPException(
            status_code=400,
            detail=f"فشل التحقق من الاتصال بخادم Odoo: {test_res.get('error')}",
        )

    # Save to config/odoo_connection.json and update runtime os.environ
    save_active_odoo_config(clean_url, payload.db, payload.username, api_key)

    # Also persist in .env if available
    try:
        env_file = Path(".env")
        if env_file.exists():
            env_lines = env_file.read_text(encoding="utf-8").splitlines()
            updates = {
                "ODOO_URL": clean_url,
                "ODOO_DB": payload.db.strip(),
                "ODOO_USER": payload.username.strip(),
                "ODOO_USERNAME": payload.username.strip(),
            }
            if payload.api_key:
                updates["ODOO_API_KEY"] = payload.api_key.strip()
            new_lines = []
            applied_keys = set()
            for line in env_lines:
                replaced = False
                for k, v in updates.items():
                    if line.startswith(f"{k}=") or line.startswith(f"{k} ="):
                        new_lines.append(f"{k}={v}")
                        applied_keys.add(k)
                        replaced = True
                        break
                if not replaced:
                    new_lines.append(line)
            for k, v in updates.items():
                if k not in applied_keys:
                    new_lines.append(f"{k}={v}")
            env_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    except Exception:
        pass

    comps = test_res.get("companies", [])
    default_cid = test_res.get("user_company_id") or (comps[0]["id"] if comps else None)
    default_cname = test_res.get("user_company_name") or (comps[0]["name"] if comps else "المنشأة الرئيسية")

    companies_data = [
        {
            "id": c["id"],
            "name": f"{c['name']} (ID: {c['id']})",
            "selected": (c["id"] == default_cid),
        }
        for c in comps
    ]

    return {
        "status": "success",
        "message": f"تم التحقق من قاعدة {payload.db} وحفظ الاتصال بنجاح. إصدار Odoo: {test_res.get('server_version')}",
        "odoo": {
            "url": clean_url,
            "database": payload.db,
            "username": payload.username,
            "connected": True,
        },
        "default_company_id": default_cid,
        "default_company_name": default_cname,
        "companies": companies_data,
    }


@router.post("/api/settings/connection/reset")
def reset_connection_settings(request: Request) -> Dict[str, Any]:
    """Resets and completely wipes old Odoo connection credentials from storage and environment."""
    verify_api_auth(request)
    audit_log_access("/api/settings/connection/reset", request)
    clear_active_odoo_config()
    try:
        env_file = Path(".env")
        if env_file.exists():
            lines = env_file.read_text(encoding="utf-8").splitlines()
            keys_to_clear = {"ODOO_URL", "ODOO_DB", "ODOO_USER", "ODOO_USERNAME", "ODOO_API_KEY"}
            new_lines = [l for l in lines if not any(l.strip().startswith(f"{k}=") or l.strip().startswith(f"{k} =") for k in keys_to_clear)]
            env_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    except Exception:
        pass
    return {
        "status": "success",
        "message": "تم حذف بيانات الاتصال القديمة بالكامل من الخادم وملفات الإعدادات.",
        "odoo": {
            "url": "",
            "database": "",
            "username": "",
            "connected": False,
        },
    }


# ==================== LLM SETTINGS ====================

@router.get("/api/settings/llm")
def get_llm_settings_endpoint(request: Request) -> Dict[str, Any]:
    """استرجاع إعدادات محرك الذكاء الاصطناعي وحالة الاتصال المباشرة للمزودات"""
    audit_log_access("/api/settings/llm", request)
    from llm_config_manager import check_local_health, get_masked_llm_config

    masked = get_masked_llm_config()
    local = masked["local"]
    cloud = masked["cloud"]
    active = masked["active_provider"]
    local_h = check_local_health(local["base_url"], auto_start=False)
    cloud_h = {"status": "configured" if cloud["has_api_key"] else "missing_key"}
    effective = f'{cloud["provider"]} ({cloud["model"]})' if active == "cloud" else f'Ollama ({local["model"]})'

    return {
        "status": "success",
        "config": masked,
        "health": {
            "local": local_h,
            "cloud": cloud_h,
            "effective_engine": effective
        }
    }


@router.post("/api/settings/llm")
def update_llm_settings_endpoint(payload: LLMProviderSettingsRequest, request: Request) -> Dict[str, Any]:
    """تحديث وحفظ إعدادات محرك الذكاء الاصطناعي والتبديل بين السحابي والمحلي"""
    verify_api_auth(request)
    audit_log_access("/api/settings/llm", request, {
        "mode": payload.mode,
        "active_provider": payload.active_provider,
        "cloud_provider": payload.cloud_provider
    })
    from llm_config_manager import PROVIDER_PRESETS, check_cloud_health, get_masked_llm_config, load_llm_config, save_llm_config

    saved = load_llm_config()
    cloud_provider = payload.cloud_provider or saved["cloud"]["provider"]
    preset = PROVIDER_PRESETS.get(cloud_provider, PROVIDER_PRESETS["custom"])
    same_provider = cloud_provider == saved["cloud"]["provider"]
    update_data = {
        "mode": payload.mode or saved["mode"],
        "active_provider": payload.active_provider or saved["active_provider"],
        "fallback_enabled": payload.fallback_enabled if payload.fallback_enabled is not None else saved["fallback_enabled"],
        "local": {
            "base_url": payload.local_base_url or saved["local"]["base_url"],
            "model": payload.local_model or saved["local"]["model"],
        },
        "cloud": {
            "provider": cloud_provider,
            "base_url": payload.cloud_base_url or (saved["cloud"]["base_url"] if same_provider else preset["base_url"]),
            "model": payload.cloud_model or (saved["cloud"]["model"] if same_provider else preset["default_model"]),
        }
    }
    if payload.programmatic_tools_enabled is not None:
        update_data["programmatic_tools_enabled"] = payload.programmatic_tools_enabled
    if payload.cloud_api_key is not None:
        update_data["cloud"]["api_key"] = payload.cloud_api_key

    if update_data["active_provider"] == "cloud":
        cloud = update_data["cloud"]
        result = check_cloud_health(cloud["provider"], cloud["base_url"], payload.cloud_api_key, cloud["model"])
        if not result["available"]:
            raise HTTPException(status_code=422, detail=result["message"])

    save_llm_config(update_data)
    masked = get_masked_llm_config()

    return {
        "status": "success",
        "message": "تم حفظ وتحديث إعدادات محرك الذكاء الاصطناعي بنجاح.",
        "config": masked
    }


@router.post("/api/settings/llm/test")
def test_llm_settings_endpoint(payload: LLMTestRequest, request: Request) -> Dict[str, Any]:
    """اختبار فوري للاتصال بالمشغل المحلي (Ollama) أو السحابي (API)"""
    verify_api_auth(request)
    audit_log_access("/api/settings/llm/test", request, {"target": payload.target})
    from llm_config_manager import test_provider_connection

    res = test_provider_connection(payload.target, {
        "provider": payload.provider,
        "base_url": payload.base_url,
        "api_key": payload.api_key,
        "model": payload.model
    })
    return res


@router.post("/api/settings/llm/start-local")
def start_local_ollama_endpoint(request: Request) -> Dict[str, Any]:
    """تشغيل خادم Ollama المحلي في الخلفية فوراً والتحقق من صحته"""
    verify_api_auth(request)
    audit_log_access("/api/settings/llm/start-local", request)
    from llm_config_manager import check_local_health, start_local_ollama_process

    health = check_local_health()
    if health.get("available"):
        return {
            "status": "success",
            "message": "خادم Ollama المحلي قيد التشغيل بالفعل ومتاح للاستخدام.",
            "health": health,
        }

    success, msg = start_local_ollama_process()
    if not success:
        return {
            "status": "error",
            "message": msg,
            "health": health,
        }

    time.sleep(2)
    new_health = check_local_health()
    return {
        "status": "success",
        "message": "تم إطلاق خادم Ollama المحلي في الخلفية بنجاح.",
        "health": new_health,
    }


# ==================== SIJIL AUDIT TRAIL ====================

@router.get("/api/sijil/summary")
def get_sijil_summary_endpoint(request: Request) -> Dict[str, Any]:
    """Returns aggregated audit metrics compiled by agent Sijil."""
    verify_api_auth(request)
    audit_log_access("/api/sijil/summary", request)
    from sijil_audit_service import SijilAuditService
    service = SijilAuditService(operation_visible=lambda op: _visible_operation(request, op))
    summary = service.compile_audit_summary()
    return {"status": "success", "summary": summary}


@router.get("/api/sijil/report/html", response_class=HTMLResponse)
def get_sijil_html_report_endpoint(request: Request) -> str:
    """Returns the executive dark-mode HTML audit report designed with Resend/Supabase styles."""
    verify_api_auth(request)
    audit_log_access("/api/sijil/report/html", request)
    from sijil_audit_service import SijilAuditService
    service = SijilAuditService(operation_visible=lambda op: _visible_operation(request, op))
    return service.generate_html_report()


@router.get("/api/sijil/report/pdf")
def get_sijil_pdf_report_endpoint(request: Request) -> FileResponse:
    """Generates and downloads the executive audit & governance PDF report via Playwright."""
    verify_api_auth(request)
    audit_log_access("/api/sijil/report/pdf", request)
    from sijil_audit_service import SijilAuditService, SijilPdfUnavailable
    service = SijilAuditService(operation_visible=lambda op: _visible_operation(request, op))
    try:
        pdf_path, _ = service.generate_pdf_report()
    except SijilPdfUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return FileResponse(
        pdf_path,
        media_type="application/pdf",
        filename="sijil_governance_report.pdf",
    )


@router.get("/sijil", response_class=HTMLResponse)
def get_sijil_portal_page(request: Request) -> str:
    """Returns the unified operational cockpit positioned on agent Sijil audit portal."""
    audit_log_access("/sijil", request)
    return _get_dashboard_html()


@router.get("/api/sijil/search")
def get_sijil_search_endpoint(request: Request, q: str = "") -> Dict[str, Any]:
    """Unified operational search across all audit sources and plans."""
    verify_api_auth(request)
    audit_log_access("/api/sijil/search", request, {"q": q})
    from sijil_audit_service import SijilAuditService
    service = SijilAuditService(operation_visible=lambda op: _visible_operation(request, op))
    res = service.search_operations(q)
    return res


@router.get("/api/sijil/operation/{identifier}")
def get_sijil_operation_detail_endpoint(identifier: str, request: Request) -> Dict[str, Any]:
    """Retrieves full documentation and audit trail of a specific operation."""
    verify_api_auth(request)
    audit_log_access(f"/api/sijil/operation/{identifier}", request)
    from sijil_audit_service import SijilAuditService
    service = SijilAuditService(operation_visible=lambda op: _visible_operation(request, op))
    try:
        op = service.get_operation_detail(identifier)
        return {"status": "success", "operation": op}
    except Exception as exc:
        raise HTTPException(status_code=404, detail="العملية غير متاحة.") from exc


@router.get("/api/sijil/operation/{identifier}/pdf")
def get_sijil_operation_pdf_endpoint(
    identifier: str, request: Request, include_conversation: bool = False
) -> FileResponse:
    """Generates and downloads the official A4 white-paper audit report in Arabic PDF."""
    verify_api_auth(request)
    audit_log_access(
        f"/api/sijil/operation/{identifier}/pdf",
        request,
        {"include_conversation": include_conversation},
    )
    from sijil_audit_service import SijilAuditService, SijilPdfUnavailable
    service = SijilAuditService(operation_visible=lambda op: _visible_operation(request, op))
    try:
        pdf_path, _ = service.generate_operation_pdf_report(
            identifier, include_conversation=include_conversation
        )
        safe_filename = f"sijil_audit_report_{identifier.replace('/', '_')}.pdf"
        return FileResponse(
            pdf_path,
            media_type="application/pdf",
            filename=safe_filename,
        )
    except SijilPdfUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.get("/api/sijil/recent")
def get_sijil_recent_operations_endpoint(
    request: Request,
    limit: int = 10,
    offset: int = 0,
) -> Dict[str, Any]:
    """Returns recent audited operations ledger for quick browsing with authentication and pagination."""
    verify_api_auth(request)
    if limit < 1 or offset < 0:
        raise HTTPException(status_code=422, detail="حجم الصفحة أو موضع البداية غير صالح.")
    audit_log_access("/api/sijil/recent", request, {"limit": limit, "offset": offset})
    from sijil_audit_service import SijilAuditService, SijilBatchWindowUnavailable
    service = SijilAuditService(operation_visible=lambda op: _visible_operation(request, op))
    try:
        all_ops = service.get_recent_operations(limit=10000)
    except SijilBatchWindowUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    ops = all_ops[offset : offset + limit]
    total_count = len(all_ops)
    return {
        "status": "success",
        "operations": ops,
        "total": total_count,
        "limit": limit,
        "offset": offset,
        "page": (offset // limit) + 1 if limit else 1,
    }


# ==================== MULTI-AGENT OPERATIONS & COCKPIT ====================

@router.get("/api/agents/overview")
def get_agents_overview_endpoint(request: Request) -> Dict[str, Any]:
    """Returns directory of all 8 agents with live status."""
    verify_api_auth(request)
    audit_log_access("/api/agents/overview", request)
    from agent_events_service import get_events_service
    srv = get_events_service()
    agents = srv.get_agents_overview(visible=lambda op: _visible_operation(request, op))
    return {
        "status": "success",
        "agents": agents,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def _visible_operation(request, operation):
    from api.common import require_operation_owner

    try:
        require_operation_owner(request, operation)
        return True
    except HTTPException:
        return False


@router.get("/api/agents/operations")
def get_agents_operations_endpoint(request: Request, limit: int = 30, offset: int = 0, q: str = "", group: str = "all") -> Dict[str, Any]:
    """Return one page and the count for the same filters."""
    verify_api_auth(request)
    audit_log_access("/api/agents/operations", request)
    from agent_events_service import get_events_service
    if limit < 1 or offset < 0:
        raise HTTPException(status_code=422, detail="حجم الصفحة أو موضع البداية غير صالح.")
    operations, total = get_events_service().operations_page(limit, offset, q, group, visible=lambda op: _visible_operation(request, op))
    from agent_events_service import operation_state, public_event
    return {"status": "success", "operations": [dict(public_event(op), operation_state=operation_state(op)) for op in operations],
            "total": total}


@router.get("/api/agents/operations/{operation_id}")
def get_agent_operation_endpoint(operation_id: str, request: Request) -> Dict[str, Any]:
    """Returns full operation details, timeline, and current execution state."""
    verify_api_auth(request)
    audit_log_access(f"/api/agents/operations/{operation_id}", request)
    from agent_events_service import get_events_service
    srv = get_events_service()
    op = srv.get_operation(operation_id)
    from api.common import require_operation_owner
    if op is None:
        from sijil_audit_service import SijilAuditService

        sijil = SijilAuditService(operation_visible=lambda candidate: _visible_operation(request, candidate))
        try:
            audit_op = sijil.get_operation_detail(operation_id)
        except (ValueError, KeyError) as exc:
            raise HTTPException(404, "العملية غير متاحة.") from exc
        return {"status": "success", "operation": audit_op, "source": "sijil_audit"}
    require_operation_owner(request, op)

    return {"status": "success", "operation": op, "source": "live_events"}


@router.get("/api/agents/operations/{operation_id}/events")
def get_agent_operation_events_endpoint(operation_id: str, request: Request, after: int = 0) -> Dict[str, Any]:
    """Returns events for an operation occurred after sequence `after` (for live polling)."""
    verify_api_auth(request)
    from agent_events_service import get_events_service
    srv = get_events_service()
    op = srv.get_operation(operation_id)
    from api.common import require_operation_owner
    require_operation_owner(request, op)
    if after < 0:
        raise HTTPException(422, "تسلسل الأحداث غير صالح.")
    from agent_events_service import operation_replay
    state = op["operation_state"]
    return {
        "status": "success",
        "operation_id": operation_id,
        **operation_replay(op, after),
        "is_active": not state["terminal"],
        "operation_status": op.get("status", "unknown"),
        "operation_status_label": op.get("status_label", "قيد المعالجة"),
        "operation_state": state,
    }


@router.get("/api/agent-traces/{operation_id}")
def get_agent_traces_endpoint(operation_id: str, request: Request) -> Dict[str, Any]:
    """Return traces only when an operation record establishes the access boundary."""
    verify_api_auth(request)
    from agent_events_service import get_events_service
    from api.common import require_operation_owner

    audit_log_access(f"/api/agent-traces/{operation_id}", request)
    srv = get_events_service()
    op = srv.get_operation(operation_id)
    require_operation_owner(request, op)
    events = op["events"]
    return {
        "operation_id": operation_id,
        "events": events,
        "total_events": len(events),
        "operation_state": op["operation_state"],
        "operation_status": op.get("status", "unknown") if op else "unknown",
    }


@router.get("/api/agents/operations/{operation_id}/stream")
async def stream_agent_operation_events(operation_id: str, request: Request):
    """Server-Sent Events (SSE) stream delivering real agent execution events."""
    verify_api_auth(request)
    from agent_events_service import get_events_service
    srv = get_events_service()

    from api.common import require_operation_owner
    await asyncio.to_thread(require_operation_owner, request, srv.get_operation(operation_id))

    from agent_events_service import operation_replay

    cursor = request.headers.get("Last-Event-ID") or request.query_params.get("after", "0")
    if not re.fullmatch(r"[0-9]{1,18}", cursor):
        raise HTTPException(422, "تسلسل الأحداث غير صالح.")

    def frame(kind, data, seq=None):
        event_id = f"id: {seq}\n" if seq is not None else ""
        return f"{event_id}event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    async def event_generator():
        last_seq = int(cursor)
        heartbeat_ticks = 0
        while not await request.is_disconnected():
            op = srv.get_operation(operation_id)
            try:
                await asyncio.to_thread(require_operation_owner, request, op)
            except HTTPException:
                break
            window = operation_replay(op, last_seq)
            status = {"operation_id": operation_id, "status": op.get("status"),
                      "operation_state": op["operation_state"], "last_sequence": window["last_sequence"]}
            if window["replay_gap"]:
                yield frame("snapshot_required", status)
                break
            for event in window["events"]:
                last_seq = event["sequence"]
                yield frame("agent_event", event, last_seq)

            if op["operation_state"]["terminal"]:
                yield frame("operation_ended", status)
                break
            heartbeat_ticks += 1
            if heartbeat_ticks % 10 == 0:
                yield frame("ping", {"time": int(time.time())})
            await asyncio.sleep(0.5)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


def _resolve_dry_run_report_file(identifier: Optional[str]) -> Optional[Path]:
    if not identifier:
        return None
    cleaned = Path(identifier).name
    direct = Path("output") / cleaned / "dry_run_report.json"
    if direct.exists():
        return direct
    if cleaned.startswith("op_"):
        try:
            from agent_events_service import get_events_service
            srv = get_events_service()
            op = srv.get_operation(cleaned)
            if op:
                for evt in op.get("events", []):
                    meta = evt.get("metadata") or {}
                    f = meta.get("folder")
                    if f and (Path("output") / f / "dry_run_report.json").exists():
                        return Path("output") / f / "dry_run_report.json"
                    run_id = meta.get("run_id")
                    if run_id:
                        candidates = list(Path("output").glob(f"*{run_id}*/dry_run_report.json"))
                        if candidates:
                            return candidates[0]
        except Exception:
            pass
    candidates = list(Path("output").glob(f"*{cleaned}*/dry_run_report.json"))
    if candidates:
        return candidates[0]
    return None


def _execute_approved_appraisals(rows, repo, header, *, connection=None):
    created = []
    failures = []
    gateway = None
    for row in rows:
        fields = {key: entry.get("value") for key, entry in row.get("fields", {}).items()}
        issues, employee, score = check_appraisal_row(fields, repo)
        row_label = f"صف {row.get('excel_row_number') or '—'}"
        if issues:
            failures.append(f"{row_label} — " + " ".join(message for _, message in issues))
            continue
        expected_employee = (row.get("resolved_ids") or {}).get("employee_match_id")
        if expected_employee != employee["id"]:
            failures.append(f"{row_label} — تغيّرت مطابقة الموظف منذ الفحص. أعد فحص الملف.")
            continue

        if gateway is None:
            cfg = connection if connection is not None else get_active_odoo_config()
            if (cfg["db"] != header.get("odoo_db") or
                    cfg["url"] != normalize_odoo_url(header.get("odoo_url") or "")):
                raise ValueError("تغيّر اتصال Odoo منذ الفحص. أعد فحص الملف قبل الاعتماد.")
            gateway = OdooAppraisalWriteGateway(cfg["url"], cfg["db"], cfg["username"], cfg["api_key"])
        try:
            item = create_excel_appraisal(fields, employee, score, gateway)
        except ExecutionStopped as exc:
            return created, failures, 0, exc
        except xmlrpc.client.Fault:
            failures.append(f"{row_label} — رفض Odoo إنشاء تقييم الأداء.")
        except Exception:
            return created, failures, 1, None
        else:
            if type(item.get("id")) is not int or item["id"] < 1:
                return created, failures, 1, None
            created.append(item)
            if item["readback_verified"] is None:
                return created, failures, 1, None
            if item["readback_verified"] is False:
                failures.append(f"{row_label} — أظهر التحقق اختلاف أثر التقييم عن المعاينة.")
    return created, failures, 0, None


def _approved_excel_odoo_link(scope, template_type: str) -> Optional[str]:
    """Build navigation from the same server-owned origin that executed this approval."""
    from urllib.parse import urlsplit

    raw = scope.config.get("url")
    if (template_type == "appraisal" or not isinstance(raw, str)
            or not raw or any(c.isspace() or ord(c) < 32 for c in raw)):
        return None
    try:
        origin = urlsplit(raw)
        port = origin.port
    except ValueError:
        return None
    if (origin.scheme not in {"http", "https"} or not origin.hostname
            or not re.fullmatch(r"[a-zA-Z0-9.\-:\[\]]+", origin.netloc)
            or origin.path not in {"", "/"} or "?" in raw or "#" in raw or port == 0):
        return None

    destination = "recruitment" if template_type == "recruitment" else "employees"
    return f"{origin.scheme}://{origin.netloc}/odoo/{destination}"


@execution_scope()
def _execute_excel_approval(
    payload: AgentApprovalApiRequest,
    report_file: Path,
    srv: Any,
    request: Request,
) -> Dict[str, Any]:
    import uuid
    op_id = payload.operation_id or f"op_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    operation = srv.get_operation(payload.operation_id) if payload.operation_id else None
    from api.common import require_operation_owner
    from seraj_session_manager import use_session_owner

    require_operation_owner(request, operation)
    if operation.get("operation_type") != "file_upload":
        raise HTTPException(404, "عملية الاستيراد غير متاحة.")

    run_dir = report_file.parent
    try:
        report_data = json.loads(report_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"تعذر قراءة ملف تقرير الفحص: {exc}")

    try:
        approval_schema.verify_excel_preview(report_data, payload.preview_hash)
    except approval_schema.ApprovalReportMismatchError as exc:
        raise HTTPException(409, detail=str(exc)) from exc

    header = report_data.get("header", {})
    template_type = report_data.get("summary", {}).get("template_type") or header.get("template_type") or "legacy_employee"
    template_title = report_data.get("summary", {}).get("template_title") or header.get("template_title") or "الموارد البشرية"
    if payload.modified_payload:
        raise HTTPException(409, "تغيرت معاملات تقرير الفحص. أعد المعاينة والاعتماد.")
    if isinstance(operation, dict) and (operation.get("execution_stop") or operation.get("status") == "cancelled"):
        raise HTTPException(status_code=409, detail="أُلغيت العملية. أعد فحص الملف قبل طلب الاعتماد.")
    bound_upload = header.get("upload_operation_id")
    target_company_id = header.get("target_company_id")
    scoped_repo = None
    upload_scope = None
    if bound_upload:
        from odoo_config_manager import resolve_odoo_connection

        upload_scope = resolve_odoo_connection("default")
        if header.get("odoo_connection_identity") != upload_scope.identity:
            raise HTTPException(409, "تغيّر اتصال Odoo منذ الفحص. أعد فحص الملف قبل الاعتماد.")
        if bound_upload != payload.operation_id or header.get("upload_chat_id") != payload.chat_id:
            raise HTTPException(status_code=409, detail="تقرير الفحص لا يخص هذه العملية.")
        input_path = _get_upload_dir() / Path(header.get("upload_source_file", "")).name
        if not input_path.is_file() or hashlib.sha256(input_path.read_bytes()).hexdigest() != header.get("source_hash"):
            raise HTTPException(status_code=409, detail="ملف التقرير تغيّر. أعد فحص الملف قبل الاعتماد.")
        if target_company_id:
            try:
                scoped_repo = CompanyScopedReadonlyRepository(target_company_id, **upload_scope.config)
                scoped_repo.get_default_company()
            except Exception as exc:
                raise HTTPException(status_code=400, detail="المنشأة المحددة في الفحص غير متاحة.") from exc

    if not bound_upload:
        raise HTTPException(409, "هذا التقرير لا يثبت اتصال المعاينة ونطاقها. أعد فحص الملف قبل الاعتماد.")
    if template_type != "appraisal" and (type(target_company_id) is not int or target_company_id < 1):
        raise HTTPException(409, "اختر المنشأة المستهدفة وأعد فحص الملف قبل الاعتماد.")
    if report_file.with_name(".approval-execution").exists():
        raise HTTPException(409, "سبق بدء تنفيذ هذا التقرير. راجع نتيجته قبل إنشاء تقرير جديد.")

    rows = report_data.get("rows", [])
    accepted_rows = [r for r in rows if r.get("final_status") == "accepted"]
    if not accepted_rows:
        srv.emit_event(
            operation_id=op_id,
            agent="hares",
            event_type="approval_rejected",
            status="failed",
            description_ar="رفض حارس الإذن بالتنفيذ نظراً لعدم وجود أي صفوف مقبولة في التقرير",
        )
        return {
            "status": "error",
            "operation_id": op_id,
            "response": "لا توجد أي صفوف مقبولة (accepted) في نتائج الفحص لتنفيذها في Odoo.",
            "operation": srv.get_operation(op_id),
        }

    if template_type not in ("appraisal", "legacy_employee") and any(
        "approved_writes" not in row for row in accepted_rows
    ):
        raise HTTPException(409, "هذا التقرير لا يثبّت خطوات الكتابة. أعد الفحص قبل الاعتماد.")

    from approval_plan_schema import write_approval_json
    from execution_control import active_execution

    with active_execution(op_id):
        latest = srv.get_operation(op_id)
        if isinstance(latest, dict) and (latest.get("execution_stop") or latest.get("status") == "cancelled"):
            raise HTTPException(409, "أُلغيت العملية. أعد فحص الملف قبل الاعتماد.")
        try:
            claim = approval_schema.claim_report_execution(report_file)
        except approval_schema.ApprovalAlreadyConsumedError as exc:
            raise HTTPException(409, "سبق بدء تنفيذ هذا التقرير. راجع نتيجته قبل إنشاء تقرير جديد.") from exc

    srv.emit_event(
        operation_id=op_id,
        agent="hares",
        event_type="action_approved",
        action="hitl_approval_verified",
        reasoning="تحقق حارس من توقيع المشغّل ومطابقة البصمة المشفرة للصفوف المقبولة، وإصدار ترخيص التنفيذ.",
        decision="منح رمز الصلاحية (Write Token) والإذن للكاتب ببدء الكتابة في Odoo.",
        status="waiting_approval",
        description_ar="حارس يتحقق من اعتماد المشغّل الصريح لنتائج الفحص ويأذن للكاتب بالتنفيذ في Odoo",
    )

    approved_by = payload.approved_by or "مشغّل النظام"
    approval_file = run_dir / "approval.json"
    approval_payload = {
        "run_id": report_data.get("header", {}).get("run_id", run_dir.name),
        "source_hash": report_data.get("header", {}).get("source_hash", "offline"),
        "source_file_name": input_path.name if input_path else "input.xlsx",
        "approved_by": approved_by,
        "report_hash": approval_schema.approval_report_hash(report_data),
        **approval_schema.new_approval_timestamps(),
        "approved_row_hashes": [r["row_hash"] for r in accepted_rows if "row_hash" in r],
    }
    write_approval_json(approval_file, approval_payload)

    srv.emit_event(
        operation_id=op_id,
        agent="katib",
        from_agent="hares",
        to_agent="katib",
        event_type="write_started",
        action="odoo_bulk_insert_start",
        reasoning="استلام ترخيص التنفيذ وفتح جلسة اتصال آمنة وموثقة مع Odoo API لمعالجة السجلات المقبولة.",
        decision="بدء الإدخال المتزامن للسجلات وحفظ معرفات الكائنات الناتجة.",
        status="executing_write",
        description_ar=f"كاتب يبدأ تنفيذ اعتماد {len(accepted_rows)} سجلاً في Odoo ({template_title})...",
    )

    from dataclasses import replace
    from odoo_config_manager import use_odoo_scope

    binding = ExitStack()
    binding.enter_context(use_session_owner(operation["session_owner"]))
    binding.enter_context(use_odoo_scope(replace(upload_scope, company_id=target_company_id)))
    created_count = 0
    created_items = []
    try:
        repo_cls = _get_readonly_repo_cls()
        repo = scoped_repo or (repo_cls(**upload_scope.config) if upload_scope else repo_cls())
        if template_type != "appraisal":
            cfg = upload_scope.config if upload_scope else get_active_odoo_config()
            gw = _get_write_gateway_cls()(cfg["url"], cfg["db"], cfg["username"], cfg["api_key"])

        failed_count = 0
        failed_rows = []
        write_issues = []
        sheets_execution_summary: Dict[str, Any] = {}
        uncertain_count = 0
        reused_count = 0

        if template_type == "appraisal":
            created_items, failed_rows, uncertain_count, stopped = _execute_approved_appraisals(
                accepted_rows, repo, header, connection=upload_scope.config,
            )
            created_count = sum(item.get("readback_verified") is True for item in created_items)
            failed_count = len(failed_rows)
            if stopped:
                raise stopped
        elif template_type != "legacy_employee":
            result = writer.execute_master_onboarding_sheets(
                input_path=input_path,
                accepted_rows=accepted_rows,
                repository=repo,
                gateway=gw,
                target_company_id=target_company_id,
                event_emitter=srv,
                operation_id=op_id,
            )
            created_count = result["created_count"]
            failed_count = result["failed_count"]
            created_items = result["created_items"]
            failed_rows = result["failed_rows"]
            write_issues = result["write_issues"]
            sheets_execution_summary = result["sheets_execution_summary"]
            uncertain_count = result["uncertain_count"]
            reused_count = result["reused_count"]
            if result.get("stopped"):
                raise result["stopped"]
        elif input_path and input_path.exists():
            out_dir = Path("output") / f"writer_auto_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
            out_dir.mkdir(parents=True, exist_ok=True)
            writer_res = writer.run_writer(
                str(input_path),
                str(report_file),
                str(approval_file),
                str(out_dir),
                repo,
                gw,
                company_id=target_company_id,
                max_rows=max(50, len(accepted_rows)),
                _claimed_report=claim,
            )
            status_counts = writer_res.get("footer", {}).get("status_counts", {})
            rows = writer_res.get("rows", [])
            acknowledged = [row for row in rows if row.get("status") == writer.STATUS_CREATED]
            created_count = sum(row.get("verified") is True for row in acknowledged)
            failed_count = status_counts.get("failed", 0) + sum(row.get("verified") is False for row in acknowledged)
            uncertain_count = status_counts.get("outcome_uncertain", 0) + sum(
                row.get("verified") is None for row in acknowledged
            )
            created_items = [
                {"model": "hr.employee", "id": row["odoo_employee_id"], "name": row.get("attempted_name"),
                 "readback_verified": row.get("verified")}
                for row in acknowledged
            ]
        else:
            created_count = 0
            failed_count = len(accepted_rows)

        check_execution()
        confirmed_write_count = sum(item.get("readback_verified") is True for item in created_items)
        if uncertain_count:
            message = "بقي أثر بعض طلبات الكتابة غير محسوم أو تعذّر التحقق منه. راجع سجل العملية دون إعادة التنفيذ."
            srv.emit_event(operation_id=op_id, agent="katib", event_type="write_inconclusive",
                           status="inconclusive", description_ar=message,
                           metadata={"created_count": created_count, "uncertain_count": uncertain_count,
                                     "failed_count": failed_count, "items": created_items,
                                     "confirmed_write_count": confirmed_write_count,
                                     "write_issues": write_issues})
            return {"status": "inconclusive", "execution_status": "inconclusive", "mode": "excel_import",
                    "operation_id": op_id, "created_count": created_count, "failed_count": failed_count,
                    "uncertain_count": uncertain_count, "created_items": created_items, "write_issues": write_issues,
                    "confirmed_write_count": confirmed_write_count,
                    "sheets_execution_summary": sheets_execution_summary,
                    "response": message, "operation": srv.get_operation(op_id)}
        if not confirmed_write_count and created_count == 0 and (failed_count or not reused_count):
            err_msg = "\n".join(failed_rows[:3]) if failed_rows else (
                f"تعذّر تنفيذ {failed_count or len(accepted_rows)} سجل في Odoo. راجع تفاصيل العملية."
            )
            srv.emit_event(
                operation_id=op_id,
                agent="katib",
                event_type="write_failed",
                status="failed",
                description_ar=err_msg,
                metadata={"created_count": 0, "failed_count": failed_count, "items": [], "write_issues": write_issues},
            )
            srv.update_operation_status(op_id, "failed")
            return {
                "status": "error",
                "mode": "excel_import",
                "operation_id": op_id,
                "created_count": 0,
                "failed_count": failed_count,
                "write_issues": write_issues,
                "response": err_msg,
                "operation": srv.get_operation(op_id),
            }

        execution_status = "partial" if failed_count else "completed"
        srv.emit_event(
            operation_id=op_id,
            agent="katib",
            event_type="write_completed",
            action="odoo_bulk_insert_complete",
            decision="إحالة نتيجة الاستيراد إلى سجل للتوثيق.",
            status=execution_status,
            description_ar=f"اكتمل تنفيذ {created_count} صف. تعذّر إكمال {failed_count} صف.",
            metadata={"created_count": created_count, "failed_count": failed_count, "items": created_items,
                      "confirmed_write_count": confirmed_write_count, "write_issues": write_issues},
        )
        srv.emit_event(
            operation_id=op_id,
            agent="sijil",
            from_agent="katib",
            to_agent="sijil",
            event_type="operation_documented",
            action="cryptographic_audit_seal",
            reasoning="توثيق البصمة الجنائية المشفرة (SHA-256) وسند الاعتماد غير القابل للتراجع في دفتر التدقيق.",
            decision="إصدار ختم التوثيق النهائي وإغلاق العملية كـ مكتملة ومحمية من التلاعب.",
            status=execution_status,
            description_ar="سجل يوثق نتيجة التنفيذ وتوليد سند الاعتماد.",
        )
        srv.update_operation_status(op_id, execution_status)

        if created_count == 0 and confirmed_write_count:
            succ_msg = "تأكد تنفيذ خطوات تابعة، وتعذّر إكمال الصفوف. راجع سجل العملية."
        elif created_count == 0 and reused_count:
            succ_msg = "طابقت المعاينة المنشأة المعتمدة. لم يلزم إنشاء سجل جديد."
        elif template_type == "appraisal":
            succ_msg = f"تم إنشاء {created_count} من تقييمات الأداء في Odoo."
            if failed_count:
                succ_msg += f" تعذّر إنشاء {failed_count}.\n" + "\n".join(failed_rows[:3])
        elif template_type == "recruitment":
            succ_msg = (
                f"تم اعتماد وتنفيذ {created_count} طلباً بنجاح في تطبيق «التوظيف» (Recruitment) بـ Odoo عبر الوكيل «كاتب».\n"
                f"ملاحظة: تظهر السجلات في Odoo داخل تطبيق: التوظيف -> المتقدمون للوظائف (Recruitment -> Applications)."
            )
        elif sheets_execution_summary:
            executed_names = " -> ".join(sheets_execution_summary.keys())
            succ_msg = (
                f"تم اعتماد وتنفيذ {created_count} سجلاً بنجاح عبر أوراق الماستر ({executed_names}) "
                f"بالترتيب الاعتمادي في Odoo عبر الوكيل «كاتب»."
            )
        else:
            succ_msg = f"تم اعتماد وتنفيذ {created_count} سجلاً بنجاح في Odoo عبر الوكيل «كاتب»."
        return {
            "status": "success" if execution_status == "completed" else execution_status,
            "execution_status": execution_status,
            "mode": "excel_import",
            "operation_id": op_id,
            "created_count": created_count,
            "failed_count": failed_count,
            "template_type": template_type,
            "odoo_link": _approved_excel_odoo_link(upload_scope, template_type)
            if execution_status == "completed" else None,
            "created_items": created_items,
            "confirmed_write_count": confirmed_write_count,
            "write_issues": write_issues,
            "sheets_execution_summary": sheets_execution_summary,
            "response": succ_msg,
            "operation": srv.get_operation(op_id),
        }
    except approval_schema.ApprovalAlreadyConsumedError as exc:
        raise HTTPException(409, "سبق بدء تنفيذ هذا التقرير. راجع نتيجته قبل إنشاء تقرير جديد.") from exc
    except ExecutionStopped as stopped:
        srv.stop_execution(op_id, stopped)
        return {"status": stopped.status, "execution_status": stopped.status, "operation_id": op_id,
                "created_count": created_count, "created_items": created_items,
                "response": str(stopped), "operation": srv.get_operation(op_id)}
    except writer.WriterAbort:
        message = "تغيّر نطاق المعاينة أو أحد مراجعها. أعد الفحص قبل الاعتماد."
        srv.update_operation_status(op_id, "failed")
        raise HTTPException(409, message)
    except Exception as exc:
        control = current_execution()
        status = "inconclusive" if control is not None and control.write_dispatched else "failed"
        srv.emit_event(
            operation_id=op_id,
            agent="katib",
            event_type="write_error",
            status=status,
            description_ar="تعذر استكمال الكتابة أو التحقق في Odoo.",
            error=type(exc).__name__,
        )
        srv.update_operation_status(op_id, status)
        return {
            "status": status,
            "execution_status": status,
            "mode": "excel_import",
            "operation_id": op_id,
            "response": "تعذّر إتمام استيراد الملف. راجع النتيجة قبل إعادة المعاينة.",
            "operation": srv.get_operation(op_id),
        }
    finally:
        binding.close()


@contextmanager
def _owned_conversation(request, chat_id, operation_id, events):
    from api.common import browser_session_owner, require_operation_owner, verified_odoo_scope
    from odoo_config_manager import use_odoo_scope
    from seraj_session_manager import SerajSessionManager, use_session_owner

    with use_session_owner(browser_session_owner(request)):
        manager = SerajSessionManager.get_instance()
        session = manager.find_session(chat_id, check_target=False)
        if session is None:
            raise HTTPException(404, "الجلسة غير متاحة.")
        scope = verified_odoo_scope(session.connection_id, session.company_id)
        with use_odoo_scope(scope), session.turn_lock:
            if manager.find_session(chat_id) is not session:
                raise HTTPException(404, "الجلسة غير متاحة.")
            operation = events.get_operation(operation_id) if operation_id else None
            if operation:
                require_operation_owner(request, operation)
                if (operation.get("chat_id") != chat_id or
                        operation.get("session_target") != session.target_identity):
                    raise HTTPException(404, "العملية غير متاحة.")
            yield session


@router.post("/api/agents/approve")
def post_agent_approve_endpoint(payload: AgentApprovalApiRequest, request: Request) -> Dict[str, Any]:
    """Explicit human approval of a pending operation plan or Excel batch dry-run."""
    verify_api_auth(request)
    audit_log_access("/api/agents/approve", request, {"chat_id": payload.chat_id, "op_id": payload.operation_id})
    from agent_events_service import get_events_service
    from seraj_llm_service import SerajLLMService
    from seraj_session_manager import SerajSessionManager

    srv = get_events_service()

    # 1. First, check if this is an Excel Dry-Run Batch Operation
    report_file = None
    if payload.report_folder:
        from api.common import _safe_operation_id

        direct = Path("output") / _safe_operation_id(payload.report_folder) / "dry_run_report.json"
        if not direct.is_file():
            raise HTTPException(404, "تقرير المعاينة المحدد غير متاح.")
        report_file = direct
    elif payload.operation_id:
        report_file = _resolve_dry_run_report_file(payload.operation_id)

    if not report_file and payload.chat_id and payload.chat_id.startswith("web_upload_"):
        raise HTTPException(status_code=404, detail="تقرير فحص هذه العملية غير متاح. أعد فحص الملف.")

    if report_file and report_file.exists():
        return _execute_excel_approval(payload, report_file, srv, request)

    # 2. Otherwise, treat as conversational chat approval (e.g. employee single edit/delete plan)
    with _owned_conversation(request, payload.chat_id, payload.operation_id, srv) as session, ExitStack() as stack:
        plan = session.pending_action if session else None
        if not plan or (payload.plan_id and payload.plan_id != plan.get("plan_id")) or (
            payload.operation_id and plan.get("source_operation_id")
            and payload.operation_id != plan["source_operation_id"]
        ) or (
            not payload.plan_id and plan.get("source_operation_id")
            and payload.operation_id != plan["source_operation_id"]
        ):
            raise HTTPException(409, "لا توجد خطة مطابقة بانتظار اعتمادك. افتح آخر مراجعة للطلب.")
        from execution_control import ExecutionStopped, active_execution, execution_scope

        existing = srv.get_operation(payload.operation_id) if payload.operation_id else None
        if existing and existing.get("execution_stop"):
            raise HTTPException(409, "توقف التنفيذ المرتبط بهذه العملية. أعد المعاينة أولًا.")
        with active_execution(payload.operation_id) as previous:
            if previous is not None:
                raise HTTPException(409, "المعاينة قيد الإنهاء. أعد محاولة الاعتماد بعد اكتمالها.")
            control = stack.enter_context(execution_scope(payload.operation_id))

        if payload.modified_payload:
            raise HTTPException(409, "تغيّرت معاملات الخطة. أنشئ معاينة جديدة ثم اعتمدها.")

        seraj = SerajLLMService()
        try:
            reply = seraj.chat_turn(
                user_query="تأكيد",
                chat_id=payload.chat_id,
                operation_id=payload.operation_id,
                connection_id=session.connection_id,
                company_id=session.company_id,
            )
            control.finish()
        except ExecutionStopped as stopped:
            if payload.operation_id:
                srv.stop_execution(payload.operation_id, stopped)
            return {"status": stopped.status, "operation_id": payload.operation_id,
                    "response": str(stopped), "operation": srv.get_operation(payload.operation_id) if payload.operation_id else None}

        op = srv.get_operation(payload.operation_id) if payload.operation_id else None
        status = getattr(seraj, "last_approval_execution_status", None)
        if status not in {"completed", "failed", "cancelled", "inconclusive"}:
            status = "failed"
        if op and not op.get("execution_stop") and op.get("status") != status:
            srv.update_operation_status(payload.operation_id, status)
            op = srv.get_operation(payload.operation_id)

        return {
            "status": "success" if status == "completed" else status,
            "execution_status": status,
            "operation_id": payload.operation_id,
            "response": reply,
            "operation": op,
            "pending_action": session.pending_action if session else None,
        }


@router.post("/api/agents/cancel")
def post_agent_cancel_endpoint(payload: AgentCancelApiRequest, request: Request) -> Dict[str, Any]:
    """Explicit human cancellation of a pending operation plan."""
    verify_api_auth(request)
    audit_log_access("/api/agents/cancel", request, {"chat_id": payload.chat_id, "op_id": payload.operation_id})
    from agent_events_service import get_events_service
    from seraj_llm_service import SerajLLMService
    from seraj_session_manager import SerajSessionManager

    srv = get_events_service()
    op = srv.get_operation(payload.operation_id) if payload.operation_id else None
    if op and op.get("operation_type") == "file_upload":
        from execution_control import active_execution

        if op.get("chat_id") and op["chat_id"] != payload.chat_id:
            raise HTTPException(status_code=409, detail="هذه العملية تتبع جلسة أخرى.")
        report_file = _resolve_dry_run_report_file(payload.operation_id)
        with active_execution(payload.operation_id):
            latest = srv.get_operation(payload.operation_id)
            if latest.get("status") != "cancelled":
                if latest.get("status") in {"executing_write", "verifying_result", "partial", "inconclusive"} or any(
                    event.get("event_type") == "write_completed" for event in latest.get("events", [])
                ):
                    raise HTTPException(409, "بدأ تنفيذ الاستيراد في Odoo. راجع سجل العملية.")
                if report_file:
                    try:
                        approval_schema.claim_report_execution(report_file)
                    except approval_schema.ApprovalAlreadyConsumedError as exc:
                        raise HTTPException(409, "سبق بدء تنفيذ التقرير. راجع سجل العملية.") from exc
                srv.stop_execution(payload.operation_id, ExecutionStopped("cancelled", "cancelled", False))
        return {"status": "success", "execution_status": "cancelled", "operation_id": payload.operation_id,
                "response": "أُلغيت العملية.", "operation": srv.get_operation(payload.operation_id)}

    if op and op.get("operation_type") == "conversation":
        from api.common import require_operation_owner
        from api.routers.chat import stop_conversation_execution

        require_operation_owner(request, op)
        if op.get("chat_id") != payload.chat_id:
            raise HTTPException(status_code=404, detail="العملية غير متاحة.")
        stopped = stop_conversation_execution(srv, op)
        return {**stopped, "response": stopped.get("message", "توقف تنفيذ العملية."), "pending_action": None}

    with _owned_conversation(request, payload.chat_id, payload.operation_id, srv) as session:
        if payload.operation_id:
            srv.update_operation_status(payload.operation_id, "cancelled")

        seraj = SerajLLMService()
        reply = seraj.chat_turn(
            user_query="إلغاء",
            chat_id=payload.chat_id,
            operation_id=payload.operation_id,
            connection_id=session.connection_id,
            company_id=session.company_id,
        )

        if payload.operation_id:
            srv.update_operation_status(payload.operation_id, "cancelled")

        op = srv.get_operation(payload.operation_id) if payload.operation_id else None

        return {
            "status": "success",
            "operation_id": payload.operation_id,
            "response": reply,
            "operation": op,
            "pending_action": session.pending_action if session else None,
        }


@router.post("/api/agents/upload")
async def upload_agent_file_endpoint(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    chat_id: str = Form("web_default"),
    operation_id: Optional[str] = Form(None),
    company_id: Optional[int] = Form(None, gt=0),
) -> Dict[str, Any]:
    """Uploads file in agent cockpit, creating staging operation and parsing."""
    verify_api_auth(request)
    audit_log_access("/api/agents/upload", request)
    from agent_events_service import get_events_service
    from api.common import _safe_operation_id

    srv = get_events_service()
    if operation_id:
        _safe_operation_id(operation_id)
        if srv.get_operation(operation_id):
            raise HTTPException(409, "يجب استخدام معرّف جديد لعملية الاستيراد.")

    content = await read_excel_upload(file)
    size = len(content)

    fn = Path(file.filename or "upload.xlsx").name
    if not fn.lower().endswith(".xlsx") or not content.startswith(b"PK"):
        raise HTTPException(status_code=400, detail="اختر ملف Excel صالحًا بصيغة .xlsx.")

    from dataclasses import replace
    from api.common import browser_session_owner
    from odoo_config_manager import resolve_odoo_connection, use_odoo_scope
    from seraj_session_manager import use_session_owner

    scope = resolve_odoo_connection("default")
    repository = None
    if company_id is not None:
        try:
            repository = CompanyScopedReadonlyRepository(company_id, **scope.config)
            repository.get_default_company()
        except Exception as exc:
            logger.warning("Could not verify upload company %s", company_id)
            raise HTTPException(status_code=400, detail="تعذّر التحقق من المنشأة المختارة في Odoo.") from exc
    elif all(scope.config.get(key) for key in ("url", "db", "username", "api_key")):
        repository = _get_readonly_repo_cls()(**scope.config)

    scope = replace(scope, company_id=company_id)
    owner = browser_session_owner(request, response)
    safe_filename = f"{uuid.uuid4().hex}_{fn}"
    saved_path = _get_upload_dir() / safe_filename
    with open(saved_path, "wb") as f:
        f.write(content)

    with use_session_owner(owner), use_odoo_scope(scope):
        op_id = srv.start_operation(
            user_query=f"رفع ملف: {fn}",
            operation_type="file_upload",
            company_id=company_id,
            chat_id=chat_id,
            operation_id=operation_id,
        )
    srv.emit_event(
        operation_id=op_id,
        agent="seraj",
        event_type="file_received",
        status="inspecting_data",
        description_ar=f"استلام الملف «{fn}» ({max(1, size // 1024)} كيلوبايت) وبدء الفحص والتدقيق",
    )
    srv.emit_event(
        operation_id=op_id,
        agent="fahas",
        from_agent="seraj",
        to_agent="fahas",
        event_type="spreadsheet_analysis",
        status="inspecting_data",
        description_ar=f"فاحص يحلل بنية الجدول وأعمدة ملف الإكسل «{fn}» ومطابقة الحقول المرجعية وقواعد نظام العمل",
    )
    try:
        report_dict = (
            dry_run_report.build_full_report(saved_path, repository=repository)
            if repository is not None else dry_run_report.build_full_report(saved_path)
        )
        report_dict["header"].update({
            "upload_operation_id": op_id,
            "upload_chat_id": chat_id,
            "upload_source_file": saved_path.name,
            "target_company_id": company_id or report_dict["header"].get("target_company_id"),
            "odoo_connection_identity": scope.identity,
        })
        run_id = report_dict["header"]["run_id"]
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        folder_name = f"{run_id}_{timestamp}_{uuid.uuid4().hex[:8]}"
        run_output_dir = Path("output") / folder_name
        run_output_dir.mkdir(parents=True, exist_ok=True)
        dry_run_report.write_report_files(report_dict, run_output_dir)
        summary = report_dict.get("summary", {})
        counts = summary.get("status_counts", {})
        total_rows = summary.get("row_count", len(report_dict.get("rows", [])))
        tmpl_title = (
            report_dict.get("header", {}).get("template_title")
            or report_dict.get("summary", {}).get("template_title")
            or f"ملف '{fn}'"
        )
        srv.emit_event(
            operation_id=op_id,
            agent="fahas",
            event_type="dry_run_completed",
            status="completed",
            description_ar=f"أنجز فاحص تقرير الفحص الجاف (Dry-Run): {total_rows} صفاً، مقبول {counts.get('accepted', 0)}، مرفوض {counts.get('rejected', 0)} (دون أي كتابة في Odoo)",
            metadata={"run_id": run_id, "summary": summary, "folder": folder_name},
        )
        dry_run_data = {
            "run_id": run_id,
            "preview_hash": report_dict["preview_hash"],
            "folder": folder_name,
            "summary": summary,
            "status_counts": counts,
            "total_rows": total_rows,
            "accepted_count": counts.get("accepted", 0),
            "rejected_count": counts.get("rejected", 0),
            "template_title": tmpl_title,
            "sheets_processed": summary.get("sheets_processed", []),
            "sheets_skipped_empty": summary.get("sheets_skipped_empty", []),
            "report_url": f"/api/reports/dry-run/{folder_name}",
        }
    except Exception as exc:
        srv.emit_event(
            operation_id=op_id,
            agent="fahas",
            event_type="spreadsheet_error",
            status="failed",
            description_ar=f"تعذر استكمال فحص ملف الإكسل «{fn}»: {exc}",
            error=str(exc),
        )
        srv.update_operation_status(op_id, "failed")
        logger.warning("Excel inspection failed for operation %s: %s", op_id, type(exc).__name__)
        raise HTTPException(status_code=422, detail="تعذّر قراءة الملف وفحصه. تأكد من صحة القالب ثم أعد المحاولة.") from exc

    srv.update_operation_status(op_id, "completed")
    return {
        "status": "success",
        "operation_id": op_id,
        "operation": srv.get_operation(op_id),
        "filename": fn,
        "size": size,
        "path": str(saved_path),
        "dry_run_report": dry_run_data,
        "message": f"تم استلام وفحص الملف «{fn}» بنجاح في المنظومة.",
    }

