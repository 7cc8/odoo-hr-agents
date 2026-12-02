"""
API Common Layer - أدوات ومحددات الأمان والمصادقة والمسارات المشتركة
=====================================================================
تجمع هذه الوحدة الثوابت والدوال الأمنية المشتركة لكافة راوترات الـ API:
- التحقق من المصادقة (verify_api_auth, verify_write_auth)
- التحقق من سلامة المسارات ومعرفات العمليات (_safe_artifact_path, _safe_operation_id)
- تسجيل عمليات الوصول والتدقيق الأمني (audit_log_access)
- مسارات التخزين والتحميل المعتمدة
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import HTTPException, Request, Response
from starlette.datastructures import UploadFile


def check_excel_upload_size(size: int) -> None:
    from parser import ParserError, check_xlsx_size, xlsx_size_limit_message

    try:
        check_xlsx_size(size)
    except ParserError as exc:
        raise HTTPException(status_code=413, detail=xlsx_size_limit_message()) from exc


async def read_excel_upload(file: UploadFile) -> bytes:
    from parser import MAX_FILE_SIZE_BYTES

    if file.size is not None:
        check_excel_upload_size(file.size)
    content = await file.read(MAX_FILE_SIZE_BYTES + 1)
    check_excel_upload_size(len(content))
    return content


# مجلدات التخزين والمخرجات
OUTPUT_ROOT = Path("output").resolve()
UPLOAD_DIR = Path("output") / "web_uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

TEMPLATE_DIR = Path("output") / "templates"
TEMPLATE_DIR.mkdir(parents=True, exist_ok=True)

LOGS_DIR = Path("logs")
LOGS_DIR.mkdir(parents=True, exist_ok=True)
API_LOG_FILE = LOGS_DIR / "web_access.log"

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")

# إعدادات مصادقة الكتابة
WRITE_API_TOKEN = os.environ.get("WRITE_API_TOKEN", "").strip()

def _get_insecure_published_tokens() -> frozenset[str]:
    import sys
    ws = sys.modules.get("web_service")
    if ws is not None and hasattr(ws, "INSECURE_PUBLISHED_WRITE_TOKENS"):
        return getattr(ws, "INSECURE_PUBLISHED_WRITE_TOKENS")
    return frozenset()

INSECURE_PUBLISHED_WRITE_TOKENS: frozenset[str] = frozenset()


def audit_log_access(endpoint: str, request: Request, details: Optional[Dict[str, Any]] = None) -> None:
    """Logs every API access request for compliance and audit trail."""
    try:
        client_ip = request.client.host if request.client else "unknown"
        user_agent = request.headers.get("user-agent", "unknown")
        entry = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "endpoint": endpoint,
            "method": request.method,
            "client_ip": client_ip,
            "user_agent": user_agent,
            "details": details or {},
        }
        with open(API_LOG_FILE, "a", encoding="utf-8") as f:
            from agent_events_service import mask_audit_secrets
            f.write(json.dumps(mask_audit_secrets(entry), ensure_ascii=False) + "\n")
    except Exception:
        pass


def _configured_operator_token() -> str:
    return os.environ.get("WRITE_API_TOKEN", WRITE_API_TOKEN).strip()


def verify_api_auth(request: Request) -> None:
    """Verifies that the request provides a valid API token via X-API-Key, Authorization, X-Auth-Token, or query param."""
    token = request.headers.get("X-API-Key")
    if not token:
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            token = auth_header[7:].strip()
        elif auth_header:
            token = auth_header.strip()
    if not token:
        token = request.headers.get("X-Auth-Token")

    expected = _configured_operator_token()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="خدمة الكتابة معطلة حتى يضبط المشغّل WRITE_API_TOKEN في مخزن الأسرار.",
        )
    insecure_tokens = INSECURE_PUBLISHED_WRITE_TOKENS or _get_insecure_published_tokens()
    if expected in insecure_tokens:
        raise HTTPException(
            status_code=503,
            detail="WRITE_API_TOKEN يساوي قيمة منشورة علناً في المستودع؛ ولّد رمزاً عشوائياً جديداً "
            "(python -c \"import secrets; print(secrets.token_urlsafe(32))\") واضبطه في بيئة الخادم والبوت.",
        )
    if not token or not secrets.compare_digest(token, expected):
        raise HTTPException(
            status_code=401,
            detail="غير مصرّح: يجب توفير رمز المصادقة للكتابة (X-API-Key) للوصول إلى المورد.",
        )


def verify_write_auth(request: Request) -> None:
    """Authentication token check for write mutations."""
    verify_api_auth(request)


_SESSION_COOKIE = "seraj_owner"
_SESSION_COOKIE_FORMAT = re.compile(r"([A-Za-z0-9_-]{43})\.([0-9]{1,12})\.([a-f0-9]{64})")
_SESSION_COOKIE_TTL = 30 * 24 * 60 * 60
# The shared operator token is known to browsers and cannot sign these credentials.
_SESSION_SIGNING_KEY = os.environ.get("SERAJ_BROWSER_SIGNING_KEY", "").encode() or secrets.token_bytes(32)
if len(_SESSION_SIGNING_KEY) < 32:
    raise RuntimeError("SERAJ_BROWSER_SIGNING_KEY must be at least 32 bytes.")


def _browser_signature(payload: str) -> str:
    operator = hashlib.sha256(_configured_operator_token().encode()).hexdigest()
    return hmac.digest(_SESSION_SIGNING_KEY, f"seraj-owner:{operator}:{payload}".encode(), "sha256").hex()


def browser_session_owner(request: Request, response: Optional[Response] = None) -> str:
    """Identify a server-authorized browser independently of chat IDs and display names."""
    verify_api_auth(request)
    credential = request.cookies.get(_SESSION_COOKIE)
    if credential is not None:
        match = _SESSION_COOKIE_FORMAT.fullmatch(credential)
        if match and int(match[2]) > int(time.time()) and hmac.compare_digest(
            match[3], _browser_signature(f"{match[1]}.{match[2]}")
        ):
            return "web:" + hashlib.sha256(credential.encode()).hexdigest()
        rejected = Response()
        rejected.delete_cookie(
            _SESSION_COOKIE, httponly=True, secure=request.url.scheme == "https", samesite="strict",
        )
        raise HTTPException(404, "انتهت صلاحية جلسة المتصفح أو تعذر التحقق منها. ابدأ جلسة جديدة.",
                            headers={"Set-Cookie": rejected.headers["set-cookie"]})
    if response is None:
        raise HTTPException(404, "الجلسة غير متاحة.")
    payload = f"{secrets.token_urlsafe(32)}.{int(time.time()) + _SESSION_COOKIE_TTL}"
    credential = f"{payload}.{_browser_signature(payload)}"
    response.set_cookie(
        _SESSION_COOKIE, credential, httponly=True, secure=request.url.scheme == "https",
        samesite="strict", max_age=_SESSION_COOKIE_TTL,
    )
    return "web:" + hashlib.sha256(credential.encode()).hexdigest()


def verified_odoo_scope(connection_id: Optional[str], company_id: Optional[int]):
    from dataclasses import replace
    from odoo_agent_tools import _get_repository
    from odoo_config_manager import OdooConnectionScopeError, resolve_odoo_connection, use_odoo_scope

    try:
        scope = resolve_odoo_connection(connection_id)
    except OdooConnectionScopeError as exc:
        raise HTTPException(403, str(exc)) from exc
    if company_id is not None:
        with use_odoo_scope(scope):
            try:
                allowed = _get_repository().get_company_ids()
            except Exception as exc:
                raise HTTPException(503, "تعذر التحقق من نطاق المنشأة في Odoo.") from exc
        if company_id not in allowed or scope.company_id not in (None, company_id):
            raise HTTPException(403, "المنشأة المختارة غير متاحة لهذا الحساب.")
        scope = replace(scope, company_id=company_id)
    return scope


def require_operation_owner(request: Request, operation):
    """Require a signed browser owner and an independently verified destination."""
    if not isinstance(operation, dict) or not all(
        isinstance(operation.get(key), str) and operation[key]
        for key in ("session_owner", "session_target", "connection_id")
    ) or "company_id" not in operation:
        raise HTTPException(404, "العملية غير متاحة.")
    company_id = operation["company_id"]
    if company_id is not None and (type(company_id) is not int or company_id < 1):
        raise HTTPException(404, "العملية غير متاحة.")
    if operation["session_owner"] != browser_session_owner(request):
        raise HTTPException(404, "العملية غير متاحة.")
    target = (operation["connection_id"], company_id)
    verified = getattr(request.state, "operation_scopes", None)
    if verified is None:
        verified = request.state.operation_scopes = {}
    if target not in verified:
        verified[target] = verified_odoo_scope(*target)
    if operation["session_target"] != verified[target].target_identity:
        raise HTTPException(404, "العملية غير متاحة.")


def _safe_artifact_path(value: str, field_name: str) -> Path:
    """Resolve an artifact path without allowing access outside output/."""
    candidate = Path(value).resolve()
    try:
        import web_service
        root = getattr(web_service, "OUTPUT_ROOT", OUTPUT_ROOT)
    except Exception:
        root = OUTPUT_ROOT
    try:
        candidate.relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"مسار {field_name} غير مسموح؛ يجب أن يكون ضمن مخزن العملية.")
    return candidate


def _safe_operation_id(value: str) -> str:
    """Sanitize and validate an alphanumeric operation or run ID."""
    if not SAFE_ID_RE.fullmatch(value or ""):
        raise HTTPException(status_code=400, detail="معرّف العملية غير صالح.")
    return value


def _get_upload_dir() -> Path:
    try:
        import web_service
        return getattr(web_service, "UPLOAD_DIR", UPLOAD_DIR)
    except Exception:
        return UPLOAD_DIR


def _get_write_gateway_cls():
    try:
        import web_service
        from odoo_write_gateway import OdooWriteGateway
        return getattr(web_service, "OdooWriteGateway", OdooWriteGateway)
    except Exception:
        try:
            from odoo_write_gateway import OdooWriteGateway
            return OdooWriteGateway
        except Exception:
            return None


def _get_readonly_repo_cls():
    try:
        import web_service
        from odoo_readonly_repository import OdooReadonlyRepository
        return getattr(web_service, "OdooReadonlyRepository", OdooReadonlyRepository)
    except Exception:
        try:
            from odoo_readonly_repository import OdooReadonlyRepository
            return OdooReadonlyRepository
        except Exception:
            return None


def _get_writer_module():
    try:
        import web_service
        import writer
        return getattr(web_service, "writer", writer)
    except Exception:
        try:
            import writer
            return writer
        except Exception:
            return None
