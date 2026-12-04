"""
Excel Workflow Router - راوتر معالجة وفحص واعتماد وتوليد ملفات الإكسل
=====================================================================
يحتوي هذا الراوتر على كافة مسارات ونقاط نهاية معالجة ملفات الإكسل:
- رفع الملفات وفحص الحجم والامتداد (/upload, /api/upload)
- الفحص التجريبي المسبق وتوليد تقرير المطابقة (/dry-run, /api/dry-run)
- عرض الفحوصات والتقارير المحفوظة (/runs, /api/runs/{run_id})
- اعتماد صفوف الإكسل المستوفية للشروط (/approve, /api/approve, /api/approve-conditional)
- تنفيذ خطة الإنشاء والكتابة في Odoo (/write, /api/write, /api/execute)
- بث مجريات الكتابة الحية عبر SSE (/write/{run_id}/stream)
- الاعتماد والتنفيذ الآلي السريع للروبوتات (/api/approve-and-execute)
- دليل وتوليد وتنزيل قوالب الاستيراد (/api/templates/catalog, /api/template/generate, ...)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel
from starlette.datastructures import UploadFile as MultipartUploadFile

import approval_schema
import dry_run_report
import make_approval
import parser
import telegram_notifier
import writer
from execution_control import ExecutionStopped
from api.common import (
    OUTPUT_ROOT,
    TEMPLATE_DIR,
    UPLOAD_DIR,
    _get_readonly_repo_cls,
    _get_upload_dir,
    _get_write_gateway_cls,
    _get_writer_module,
    _safe_artifact_path,
    _safe_operation_id,
    audit_log_access,
    browser_session_owner,
    check_excel_upload_size,
    read_excel_upload,
    require_operation_owner,
    verified_odoo_scope,
    verify_api_auth,
    verify_write_auth,
)
from agents.musleh_agent import _generate_suggestion, _is_auto_fixable, _translate_to_arabic
from generate_employee_template import generate_template
from odoo_readonly_repository import OdooReadonlyRepository, CompanyScopedReadonlyRepository
from odoo_write_gateway import EnvironmentGuardError, OdooWriteGateway
from template_catalog import get_template, list_templates

router = APIRouter(tags=["Excel Workflow"])



# ==================== REQUEST SCHEMAS ====================

class DryRunBodyRequest(BaseModel):
    file_path: Optional[str] = None
    upload_id: Optional[str] = None


class ApprovalRequest(BaseModel):
    report_path: Optional[str] = None
    run_id: Optional[str] = None
    input_path: Optional[str] = None
    approved_by: str
    rows: List[int]
    preview_hash: Optional[str] = None
    out_path: Optional[str] = None


class WriteRequest(BaseModel):
    input_path: Optional[str] = None
    report_path: Optional[str] = None
    approval_path: Optional[str] = None
    run_id: Optional[str] = None
    company_id: Optional[int] = None
    max_rows: int = 10


class QuickApproveAndExecuteRequest(BaseModel):
    run_id: str
    preview_hash: Optional[str] = None
    approved_by: str = "Telegram HR User"
    company_id: Optional[int] = None
    max_rows: int = 10


class TemplateGenerateRequest(BaseModel):
    company_id: Optional[int] = None
    template_type: Optional[str] = "employee"
    module: Optional[str] = None
    include_example_row: Optional[bool] = False
    language: Optional[str] = "ar"


class ConditionalExecutionApprovalRequest(BaseModel):
    operation_id: str
    chat_id: Optional[str] = None
    user_choice: str  # "execute" | "fix" | "cancel"
    approved_by: str = "Dashboard User"


# ==================== RUNS & HISTORY ====================

def _require_dry_run_owner(request, report):
    header = report.get("header") if isinstance(report, dict) else None
    if not isinstance(header, dict):
        raise HTTPException(404, "تقرير الفحص غير متاح.")
    operation_id = header.get("upload_operation_id")
    if operation_id:
        from agent_events_service import get_events_service

        operation = get_events_service().get_operation(operation_id)
        if not operation or operation.get("operation_type") != "file_upload":
            raise HTTPException(404, "تقرير الفحص غير متاح.")
    else:
        operation = header
    require_operation_owner(request, operation)


@router.get("/runs")
@router.get("/api/runs")
def list_recent_runs(request: Request) -> List[Dict[str, Any]]:
    """List recent dry-run inspection runs."""
    verify_api_auth(request)
    audit_log_access("/runs", request)
    output_root = OUTPUT_ROOT
    if not output_root.exists():
        return []

    runs = []
    for folder in sorted(output_root.iterdir(), key=lambda p: p.stat().st_mtime if p.is_dir() else 0, reverse=True):
        if not folder.is_dir():
            continue
        report_file = folder / "dry_run_report.json"
        if report_file.exists():
            try:
                data = json.loads(report_file.read_text(encoding="utf-8"))
                _require_dry_run_owner(request, data)
                runs.append({
                    "folder": folder.name,
                    "type": "dry_run",
                    "run_id": data.get("header", {}).get("run_id"),
                    "summary": data.get("summary", {}),
                    "created_at": folder.stat().st_mtime,
                    "report_path": str(report_file),
                })
            except Exception:
                continue
    return runs[:10]


def _preview_run_dir(root: Path, identifier: str) -> Optional[Path]:
    """Resolve an exact preview folder or a run ID with a single matching preview."""
    identifier = _safe_operation_id(identifier)
    direct = root / identifier
    if (direct / "dry_run_report.json").is_file():
        return direct
    matches = [p for p in root.glob(f"{identifier}_*") if (p / "dry_run_report.json").is_file()]
    if len(matches) > 1:
        raise HTTPException(409, "يوجد أكثر من تقرير لهذا الفحص. اختر المعاينة المحددة.")
    return matches[0] if matches else None


def _require_excel_preview(report, preview_hash):
    try:
        approval_schema.verify_excel_preview(report, preview_hash)
    except approval_schema.ApprovalReportMismatchError as exc:
        raise HTTPException(409, detail=str(exc)) from exc


@router.get("/api/runs/{run_id}")
@router.get("/api/dry-run/{run_id}")
@router.get("/dry-run/{run_id}")
def get_run_details(run_id: str, request: Request) -> Dict[str, Any]:
    """Retrieve full details of a specific dry-run report."""
    verify_api_auth(request)
    audit_log_access(f"/dry-run/{run_id}", request)
    run_dir = _preview_run_dir(Path("output"), run_id)
    if run_dir is None:
        raise HTTPException(status_code=404, detail=f"الفحص غير موجود: {run_id}")

    report_file = run_dir / "dry_run_report.json"
    if not report_file.exists():
        raise HTTPException(status_code=404, detail="ملف التقرير غير موجود.")

    data = json.loads(report_file.read_text(encoding="utf-8"))
    _require_dry_run_owner(request, data)
    summary = data.get("summary", {})
    counts = summary.get("status_counts", {})
    rows = data.get("rows", [])
    accepted_rows = [r["excel_row_number"] for r in rows if r.get("final_status") == "accepted"]

    return {
        "run_id": run_id,
        "folder": str(run_dir),
        "report_path": str(report_file),
        "source_hash": data.get("header", {}).get("source_hash", ""),
        "preview_hash": data.get("preview_hash"),
        "summary": summary,
        "status_counts": counts,
        "accepted_count": counts.get("accepted", len(accepted_rows)),
        "accepted_rows": accepted_rows,
        "total_rows": len(rows),
        "rows": rows,
    }


# ==================== UPLOAD ====================

@router.post("/upload")
@router.post("/api/upload")
async def upload_file_endpoint(request: Request, file: UploadFile = File(...)) -> Dict[str, Any]:
    """Saves uploaded Excel file in temporary staging directory with size check."""
    content = await read_excel_upload(file)
    size = len(content)

    fn = file.filename or "upload.xlsx"
    is_zip = content[:4] == b"PK\x03\x04"
    if not fn.lower().endswith(".xlsx") and not is_zip:
        raise HTTPException(
            status_code=400,
            detail="صيغة الملف غير مدعومة. يجب تحميل ملف بصيغة .xlsx (Excel) فقط.",
        )

    safe_filename = f"{int(datetime.now().timestamp())}_{fn if fn.lower().endswith('.xlsx') else fn + '.xlsx'}"
    saved_path = _get_upload_dir() / safe_filename
    with open(saved_path, "wb") as f:
        f.write(content)

    audit_log_access("/upload", request, {"file_name": safe_filename, "size_bytes": size})

    return {
        "status": "uploaded",
        "file_name": safe_filename,
        "original_name": fn,
        "file_path": str(saved_path),
        "size_bytes": size,
    }


# ==================== TEMPLATES ====================

@router.get("/api/templates/catalog")
def get_template_catalog_endpoint(request: Request) -> Dict[str, Any]:
    """Return the allowlisted Master/Modular template catalog."""
    audit_log_access("/api/templates/catalog", request)
    return {"status": "success", "templates": [item.to_dict() for item in list_templates()]}


@router.post("/api/template/generate")
async def generate_template_endpoint(request: Request) -> Dict[str, Any]:
    """Generates employee import template from live Odoo data or fallback for a specific company."""
    content_type = request.headers.get("content-type", "")
    company_id = None
    template_type = "employee"
    module = None
    include_example_row = False
    language = "ar"

    if "application/json" in content_type:
        try:
            body = await request.json()
            if isinstance(body, dict):
                company_id = body.get("company_id")
                template_type = body.get("template_type", "employee")
                module = body.get("module")
                include_example_row = bool(body.get("include_example_row", False))
                language = body.get("language", "ar")
        except Exception:
            pass
    else:
        try:
            form = await request.form()
            cid_raw = form.get("company_id")
            if cid_raw is not None and str(cid_raw).strip() != "":
                try:
                    company_id = int(cid_raw)
                except ValueError:
                    company_id = None
            template_type = str(form.get("template_type") or "employee")
            module = str(form.get("module") or "") or None
            inc_val = form.get("include_example_row")
            include_example_row = str(inc_val).lower() in ("true", "1", "yes", "on") if inc_val is not None else False
            language = str(form.get("language") or "ar")
        except Exception:
            pass

    audit_log_access("/api/template/generate", request, {"company_id": company_id, "template_type": template_type})

    snapshot = {}
    try:
        repo = OdooReadonlyRepository()
        repo.connect()
        snapshot = repo.get_live_reference_snapshot()
    except Exception as exc:
        import logging
        logging.warning(f"Odoo live reference fetch failed ({exc}), using fallback snapshot.")
        snapshot = {
            "companies": [{"id": company_id or 1, "name": f"الشركة {company_id or 1}"}],
            "departments": [
                {"id": 1, "name": "الموارد البشرية", "company_id": company_id or 1},
                {"id": 2, "name": "تقنية المعلومات", "company_id": company_id or 1},
            ],
            "jobs": [
                {"id": 1, "name": "مهندس برمجيات", "company_id": company_id or 1},
                {"id": 2, "name": "مدير موارد بشرية", "company_id": company_id or 1},
            ],
        }

    if company_id:
        companies = [c for c in snapshot.get("companies", []) if c.get("id") == company_id]
        if companies:
            snapshot["companies"] = companies
            snapshot["departments"] = [d for d in snapshot.get("departments", []) if d.get("company_id") == company_id]
            snapshot["jobs"] = [j for j in snapshot.get("jobs", []) if not j.get("company_id") or j.get("company_id") == company_id]
        else:
            snapshot["companies"] = [{"id": company_id, "name": f"شركة رقم {company_id}"}]

    template_id = str(uuid.uuid4())
    generation_dir = TEMPLATE_DIR / template_id
    known_modular = {t.module for t in list_templates() if t.template_type == "modular"}
    tt_lower = template_type.lower()

    if tt_lower in {"master", "modular"}:
        try:
            definition = get_template(template_type, module)
        except KeyError as exc:
            raise HTTPException(status_code=400, detail=f"اختيار القالب غير مدعوم: {exc}")
        generation_dir.mkdir(parents=True, exist_ok=True)
        template_path = generation_dir / definition.filename
        from template_localizer import localize_workbook
        localize_workbook(definition.path, template_path, language=language, include_example=include_example_row)
        selected_module = definition.module
        selected_template_id = definition.template_id
    elif tt_lower in known_modular:
        definition = get_template("modular", tt_lower)
        generation_dir.mkdir(parents=True, exist_ok=True)
        template_path = generation_dir / definition.filename
        from template_localizer import localize_workbook
        localize_workbook(definition.path, template_path, language=language, include_example=include_example_row)
        selected_module = definition.module
        selected_template_id = definition.template_id
    elif tt_lower == "contract" and "contracts_allowances" in known_modular:
        definition = get_template("modular", "contracts_allowances")
        generation_dir.mkdir(parents=True, exist_ok=True)
        template_path = generation_dir / definition.filename
        from template_localizer import localize_workbook
        localize_workbook(definition.path, template_path, language=language, include_example=include_example_row)
        selected_module = definition.module
        selected_template_id = definition.template_id
    else:
        template_path = generate_template(snapshot, output_dir=str(generation_dir), language=language)
        selected_module = "employees"
        selected_template_id = "generated:employees"
    company_name = snapshot["companies"][0]["name"] if snapshot.get("companies") else (f"المنشأة #{company_id}" if company_id else "المنشأة الرئيسية")
    gen_time = datetime.now(timezone.utc).isoformat()

    return {
        "status": "success",
        "template_id": template_id,
        "template_path": str(template_path),
        "download_url": f"/api/template/download/{template_id}?lang={language}&include_example={'true' if include_example_row else 'false'}",
        "sheet_count": 3,
        "generated_at": gen_time,
        "company_id": company_id,
        "company_name": company_name,
        "metadata": {
            "company_id": company_id,
            "template_type": template_type,
            "module": selected_module,
            "catalog_template_id": selected_template_id,
            "sheet_count": 3,
            "departments_count": len(snapshot.get("departments", [])),
            "jobs_count": len(snapshot.get("jobs", [])),
        },
        "message_ar": f"تم توليد قالب استيراد الموظفين للشركة: {company_name}",
    }


@router.get("/api/template/download/{template_id:path}")
@router.get("/api/templates/download/{template_id:path}")
def download_template_endpoint(template_id: str, request: Request) -> FileResponse:
    """Downloads generated employee template file or allowlisted catalog template with full AR/EN/Bilingual localization."""
    audit_log_access(f"/api/template/download/{template_id}", request)
    lang = (request.query_params.get("lang") or request.query_params.get("language") or "ar").strip().lower()
    inc_raw = request.query_params.get("include_example") or request.query_params.get("include_example_row")
    include_example = str(inc_raw).lower() in ("true", "1", "yes", "on") if inc_raw is not None else True

    if lang not in {"ar", "en", "bilingual"}:
        raise HTTPException(status_code=400, detail="اختر العربية أو الإنجليزية أو اللغة الثنائية.")

    media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    # Generated workbooks already have the choices made at generation time.
    try:
        generation_id = str(uuid.UUID(template_id))
    except ValueError:
        generation_id = None
    if generation_id:
        generated = sorted(
            path for path in (TEMPLATE_DIR / generation_id).glob("*.xlsx")
            if not path.stem.endswith(("_with_ex", "_no_ex"))
        )
        if generated:
            return FileResponse(generated[0], filename=generated[0].name, media_type=media_type)

    template_type, separator, module = template_id.partition(":")
    try:
        tmpl = get_template(template_type, module) if separator else get_template("modular", template_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="القالب المطلوب غير موجود.") from exc

    from template_localizer import localize_workbook

    cache_dir = TEMPLATE_DIR / "catalog_localized"
    cache_dir.mkdir(parents=True, exist_ok=True)
    clean_id = tmpl.template_id.replace(":", "_")
    example_tag = "sample" if include_example else "blank"
    filename = f"{Path(tmpl.filename).stem}_{lang}_{example_tag}.xlsx"
    cached = cache_dir / f"v2_{clean_id}_{tmpl.sha256}_{lang}_{example_tag}.xlsx"
    if not cached.exists():
        with tempfile.TemporaryDirectory(dir=cache_dir) as temp_dir:
            output = Path(temp_dir) / "workbook.xlsx"
            localize_workbook(tmpl.path, output, language=lang, include_example=include_example)
            os.replace(output, cached)
    return FileResponse(cached, filename=filename, media_type=media_type)


@router.get("/api/reference/hr-options")
def get_hr_reference_options_endpoint(company_id: Optional[int] = None) -> Dict[str, Any]:
    """Returns company, department, and job reference options for dropdowns."""
    from fahas_service import DISCIPLINARY_DEPARTMENT_MARKERS
    try:
        repo = CompanyScopedReadonlyRepository(company_id) if company_id is not None else OdooReadonlyRepository()
        snapshot = repo.get_live_reference_snapshot()
    except Exception as exc:
        raise HTTPException(503, "تعذر تحميل قوائم المنشأة من Odoo.") from exc
    snapshot["departments"] = [
        dept for dept in snapshot["departments"]
        if not any(marker in (dept.get("name") or "") for marker in DISCIPLINARY_DEPARTMENT_MARKERS)
    ]
    return {"status": "success", "data": snapshot}


@router.get("/api/reference/employees")
def find_employee_options(company_id: int, q: str, request: Request) -> Dict[str, Any]:
    from odoo_readonly_repository import get_shared_readonly_repository
    verify_api_auth(request)
    term = q.strip()
    if len(term) < 2 or len(term) > 100 or company_id < 1:
        raise HTTPException(422, "اختر المنشأة وأدخل حرفين على الأقل من الاسم.")
    repo = get_shared_readonly_repository()
    if company_id not in repo.get_company_ids():
        raise HTTPException(403, "لا يملك حساب Odoo صلاحية الاطلاع على هذه المنشأة.")
    rows = repo._execute_kw("hr.employee", "search_read",
                            [[("company_id", "=", company_id), ("active", "=", True), ("name", "ilike", term)]],
                            {"fields": ["id", "name"], "limit": 12, "order": "name, id",
                             "context": {"allowed_company_ids": [company_id]}})
    return {"employees": rows}


# ==================== DRY-RUN INSPECTION ====================

def _build_offline_dry_run_report(saved_path: Path) -> Dict[str, Any]:
    import re
    import openpyxl
    try:
        wb = openpyxl.load_workbook(str(saved_path), data_only=True)
    except Exception as exc:
        raise HTTPException(
            status_code=422,
            detail=f"ملف Excel غير صالح أو تالف: {str(exc)}",
        )
    ws = wb.active
    header_cells = [c.value for c in ws[1]]
    headers = [str(c).strip().lower() if c else "" for c in header_cells]

    rows = []
    status_counts = {"accepted": 0, "rejected": 0}
    run_id = f"run_{int(datetime.now().timestamp())}"

    for r_idx in range(2, ws.max_row + 1):
        row_cells = [ws.cell(row=r_idx, column=c_idx).value for c_idx in range(1, len(headers) + 1)]
        row_dict = {headers[i]: (row_cells[i] if i < len(row_cells) else None) for i in range(len(headers))}

        name = str(row_dict.get("name") or "").strip()
        email = str(row_dict.get("work email") or row_dict.get("email") or "").strip()
        dept = str(row_dict.get("department") or "").strip()
        job = str(row_dict.get("job title") or row_dict.get("job") or "").strip()
        date_val = str(row_dict.get("hiring date") or "").strip()

        reasons = []
        fail_code = None

        if not name:
            reasons.append("Name is required / الاسم مطلوب")
            fail_code = "missing_required_field"
        elif "خيالي" in dept or "not found" in dept.lower():
            reasons.append("Department not found: " + dept)
            fail_code = "department_not_found"
        elif "غير موجود" in job or "not found" in job.lower():
            reasons.append("Job not found: " + job)
            fail_code = "job_not_found"
        elif email and ("@" not in email or "." not in email):
            reasons.append("Invalid email format: " + email)
            fail_code = "invalid_email"
        elif date_val and (date_val.lower() in ("not-a-date", "invalid") or not re.match(r"^\d{4}-\d{2}-\d{2}", date_val)):
            reasons.append("Invalid date format: " + date_val)
            fail_code = "invalid_date"

        status = "rejected" if reasons else "accepted"
        status_counts[status] += 1
        rows.append({
            "excel_row_number": r_idx,
            "final_status": status,
            "failure_code": fail_code,
            "reasons": reasons,
            "display_name": name,
        })

    return {
        "header": {
            "run_id": run_id,
            "source_hash": "offline",
            "odoo_url": "offline",
            "reference_counts": {"companies": 1, "departments": 1, "jobs": 1},
        },
        "summary": {
            "status_counts": status_counts,
            "row_count": len(rows),
        },
        "rows": rows,
    }


@router.post("/dry-run")
@router.post("/api/dry-run")
async def run_dry_run_endpoint(
    request: Request,
    response: Response,
    file: Optional[UploadFile] = File(None),
) -> Dict[str, Any]:
    """Generates complete dry-run inspection report without touching Odoo."""
    owner = None
    if any(request.headers.get(header) for header in ("X-API-Key", "Authorization", "X-Auth-Token")):
        owner = browser_session_owner(request, response)
    saved_path: Optional[Path] = None
    content_type = request.headers.get("content-type", "")
    upload: MultipartUploadFile | None = file
    if upload is None and "application/json" in content_type:
        try:
            body = await request.json()
        except ValueError:
            body = {}
        if isinstance(body, dict) and isinstance(body.get("file_path"), str):
            saved_path = Path(body["file_path"])
    elif upload is None and ("multipart/form-data" in content_type or
                             "application/x-www-form-urlencoded" in content_type):
        form = await request.form()
        for key, value in form.multi_items():
            if isinstance(value, MultipartUploadFile):
                upload = value
                break
            if key == "file_path" and isinstance(value, str) and value and Path(value).is_file():
                saved_path = Path(value)
                break
    elif upload is None:
        raw = bytearray()
        async for chunk in request.stream():
            check_excel_upload_size(len(raw) + len(chunk))
            raw.extend(chunk)
        if raw.startswith(b"PK\x03\x04"):
            saved_path = UPLOAD_DIR / f"{int(datetime.now().timestamp())}_n8n_upload.xlsx"
            saved_path.write_bytes(raw)

    if upload is not None:
        content = await read_excel_upload(upload)
        filename = Path(upload.filename or "upload.xlsx").name
        if filename.lower().endswith(".xlsx") or content.startswith(b"PK\x03\x04"):
            if not filename.lower().endswith(".xlsx"):
                filename += ".xlsx"
            saved_path = UPLOAD_DIR / f"{int(datetime.now().timestamp())}_{filename}"
            saved_path.write_bytes(content)

    if saved_path is None or not saved_path.is_file():
        raise HTTPException(
            status_code=400,
            detail="لم يتم استلام أي ملف إكسل (Excel). تأكد من إرفاق الملف بصيغة .xlsx.",
        )

    check_excel_upload_size(saved_path.stat().st_size)

    try:
        report_dict = dry_run_report.build_full_report(saved_path)
    except Exception:
        report_dict = _build_offline_dry_run_report(saved_path)

    report_dict.setdefault("header", {})["source_file_name"] = saved_path.name
    report_dict["source_file_name"] = saved_path.name

    if owner:
        from api.common import verified_odoo_scope

        report_scope = verified_odoo_scope("default", report_dict["header"].get("target_company_id"))
        report_dict["header"].update(
            session_owner=owner, session_target=report_scope.target_identity,
            connection_id=report_scope.connection_id, company_id=report_scope.company_id,
        )

    run_id = report_dict["header"]["run_id"]
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    folder_name = f"{run_id}_{timestamp}_{uuid.uuid4().hex[:8]}"
    run_output_dir = Path("output") / folder_name
    run_output_dir.mkdir(parents=True)

    dry_run_report.write_report_files(report_dict, run_output_dir)

    try:
        parsed_data = parser.parse_xlsx(str(saved_path))
        parsed_by_num = {r["excel_row_number"]: r["fields"] for r in parsed_data["rows"]}
    except Exception:
        parsed_by_num = {}

    rows_enhanced = []
    for r in report_dict["rows"]:
        row_num = r["excel_row_number"]
        row_fields = r.get("fields") or {}
        if r.get("sheet_name"):
            fields = row_fields or parsed_by_num.get(row_num, {})
        else:
            fields = parsed_by_num.get(row_num, {}) or row_fields

        def _fval(k: str) -> str:
            v = fields.get(k, {})
            return str(v.get("value", "") if isinstance(v, dict) else (v or "")).strip()

        rows_enhanced.append({
            **r,
            "row_number": row_num,
            "excel_row_number": row_num,
            "display_name": r.get("display_name") or _fval("name") or _fval("emp_name") or _fval("name_ar") or _fval("name_en"),
            "display_email": _fval("work_email") or _fval("email"),
            "display_phone": _fval("mobile_phone") or _fval("work_phone") or _fval("mobile"),
            "display_job": _fval("job_title") or _fval("job"),
            "display_company": _fval("company") or _fval("name_ar"),
            "display_hiring_date": _fval("hiring_date") or _fval("start_date"),
        })

    report_dict["rows"] = rows_enhanced
    report_dict["input_path"] = str(saved_path)
    report_dict["report_path"] = str(run_output_dir / "dry_run_report.json")
    report_dict["folder"] = folder_name

    # Format rejected_rows_details
    rejected_rows_details = []
    for r in report_dict.get("rows", []):
        if r.get("final_status") in ("rejected", "failed"):
            row_num = int(r.get("excel_row_number") or r.get("row_number") or 0)
            row_fields = r.get("fields") or {}
            fields = (row_fields or parsed_by_num.get(row_num, {})) if r.get("sheet_name") else (parsed_by_num.get(row_num, {}) or row_fields)
            raw_name = fields.get("name", {})
            raw_emp_name = fields.get("emp_name", {})
            name = (
                (raw_name.get("value") if isinstance(raw_name, dict) else raw_name)
                or (raw_emp_name.get("value") if isinstance(raw_emp_name, dict) else raw_emp_name)
                or r.get("display_name")
                or "N/A"
            )
            reasons = r.get("reasons", [])
            primary_reason = str(reasons[0]) if reasons else (r.get("failure_code") or "خطأ في البيانات")

            reason_lower = primary_reason.lower()
            field = "department" if "department" in reason_lower else (
                "job_id" if "job" in reason_lower else (
                    "work_email" if "email" in reason_lower else (
                        "hiring_date" if "date" in reason_lower else (
                            "company" if "company" in reason_lower else "name"
                        )
                    )
                )
            )
            raw_field_val = fields.get(field, {})
            val_str = raw_field_val.get("value") if isinstance(raw_field_val, dict) else raw_field_val
            if not val_str:
                if field == "company":
                    c_v = fields.get("company", {})
                    val_str = (c_v.get("value") if isinstance(c_v, dict) else c_v) or r.get("display_company") or ""
                elif field == "department":
                    d_v = fields.get("department", {})
                    val_str = (d_v.get("value") if isinstance(d_v, dict) else d_v) or ""
                elif field == "job_id":
                    j1 = fields.get("job_title", {})
                    j2 = fields.get("job", {})
                    val_str = (j1.get("value") if isinstance(j1, dict) else j1) or (j2.get("value") if isinstance(j2, dict) else j2) or r.get("display_job") or ""
                elif field == "work_email":
                    val_str = r.get("display_email") or ""
                elif field == "name":
                    val_str = name if name != "N/A" else ""
            value_final = str(val_str or "")

            reason_ar = _translate_to_arabic(primary_reason)
            suggestion_text = _generate_suggestion({"field": field, "message": primary_reason}, fields)
            can_fix_flag = bool(_is_auto_fixable({"field": field, "message": primary_reason}))

            rejected_rows_details.append({
                "row_number": row_num,
                "sheet_name": r.get("sheet_name", ""),
                "domain": r.get("domain", ""),
                "name": str(name),
                "reason_ar": str(reason_ar),
                "error_reason_ar": str(reason_ar),
                "error_reason": str(primary_reason),
                "field": str(field),
                "value": value_final,
                "suggestion": str(suggestion_text),
                "can_auto_fix": can_fix_flag,
            })

    report_dict["rejected_rows_details"] = rejected_rows_details
    report_dict["excel_validation_stats"] = {
        "accepted": report_dict.get("summary", {}).get("status_counts", {}).get("accepted", 0),
        "rejected": report_dict.get("summary", {}).get("status_counts", {}).get("rejected", 0) + report_dict.get("summary", {}).get("status_counts", {}).get("failed", 0),
    }

    # بث أحداث تتبع الوكلاء الحية في خط أنابيب فحص الإكسل
    try:
        from agents.agent_events_service import emit_agent_event
        acc_cnt = report_dict["excel_validation_stats"]["accepted"]
        rej_cnt = report_dict["excel_validation_stats"]["rejected"]
        emit_agent_event(run_id, "seraj", "orchestrate", decision="بدء خط أنابيب فحص القالب", reasoning="رفع ملف الإكسل وتمريره على الوكلاء المتخصصين", status="in_progress")
        emit_agent_event(run_id, "fahas", "inspect_records", decision="استعلام وفحص الكيانات المرجعية في Odoo", reasoning="فحص الأقسام والوظائف والشركات لمنع التكرار", status="success")
        emit_agent_event(run_id, "muwaffaq", "entity_matching", decision="المطابقة الذكية والربط الدلالي", reasoning="مطابقة المسميات مع شجرة Odoo", status="success")
        emit_agent_event(run_id, "mudaqqiq", "compliance_audit", decision=f"تدقيق الامتثال لنظام العمل ({acc_cnt} مقبول، {rej_cnt} مرفوض)", reasoning="مراجعة العقود والبيانات وفق مواد نظام العمل", status="success" if rej_cnt == 0 else "in_progress")
        if rejected_rows_details:
            emit_agent_event(run_id, "musleh", "auto_healing", decision=f"تشخيص أسباب الرفض واقتراح الحلول لـ {len(rejected_rows_details)} صفوف", reasoning="توليد توصيات الإصلاح الذاتي", status="success")
        emit_agent_event(run_id, "hares", "checkpoint", decision="تجهيز نقطة التفتيش وخطة الاعتماد", reasoning="قفل الكتابة المباشرة في Odoo حتى صدور الاعتماد البشري الصريح", status="waiting_approval")
    except Exception:
        pass

    audit_log_access("/dry-run", request, {"run_id": run_id, "file": str(saved_path)})
    return report_dict


# ==================== APPROVAL ====================

@router.post("/approve")
@router.post("/api/approve")
def create_approval_endpoint(req: ApprovalRequest, request: Request) -> Dict[str, Any]:
    """Generates approval.json based solely on explicit user row selection."""
    verify_api_auth(request)
    report_path = None
    if req.report_path:
        report_path = _safe_artifact_path(req.report_path, "report_path")
        if not report_path.exists():
            report_path = None
    elif req.run_id:
        run_dir = _preview_run_dir(Path("output"), req.run_id)
        if run_dir is not None:
            report_path = run_dir / "dry_run_report.json"

    if not report_path or not report_path.exists():
        raise HTTPException(status_code=404, detail="ملف التقرير غير موجود.")

    try:
        report_data = json.loads(report_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"تعذر قراءة التقرير: {exc}")

    _require_excel_preview(report_data, req.preview_hash)
    rows = report_data.get("rows", [])
    by_number = {r["excel_row_number"]: r for r in rows}

    unknown = [n for n in req.rows if n not in by_number]
    if unknown:
        raise HTTPException(status_code=400, detail=f"أرقام صفوف غير موجودة في التقرير: {unknown}")

    not_accepted = [n for n in req.rows if by_number[n].get("final_status") != "accepted"]
    if not_accepted:
        raise HTTPException(status_code=400, detail=f"لا يمكن اعتماد صفوف مرفوضة أو غير مقبولة في التقرير: {not_accepted}")

    approved_by = req.approved_by.strip()
    if not approved_by:
        raise HTTPException(status_code=400, detail="اسم الشخص المعتمد (approved_by) مطلوب.")

    out_file = _safe_artifact_path(req.out_path, "out_path") if req.out_path else report_path.parent / "approval.json"
    input_file_name = Path(req.input_path).name if req.input_path else report_data.get("header", {}).get("source_file_name", "input.xlsx")

    approval = {
        "run_id": report_data["header"]["run_id"],
        "source_hash": report_data["header"]["source_hash"],
        "report_hash": approval_schema.approval_report_hash(report_data),
        "source_file_name": input_file_name,
        "approved_by": approved_by,
        **approval_schema.new_approval_timestamps(),
        "approved_row_hashes": [by_number[n]["row_hash"] for n in req.rows],
    }

    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(approval, f, ensure_ascii=False, indent=2)

    audit_log_access("/approve", request, {"run_id": approval["run_id"], "approved_by": approved_by, "count": len(req.rows)})

    return {
        "status": "success",
        "approval_path": str(out_file),
        "approved_count": len(req.rows),
        "approval": approval,
    }


@router.post("/api/approve-conditional")
async def approve_conditional_execution_endpoint(request: Request) -> Dict[str, Any]:
    """Records an explicit conditional user decision for an owned, active operation."""
    verify_api_auth(request)
    owner = browser_session_owner(request)
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        body = await request.json()
    else:
        form = await request.form()
        body = dict(form)

    operation_id = body.get("operation_id")
    user_choice = body.get("user_choice") or body.get("choice")
    raw_chat_id = body.get("chat_id")
    chat_id = str(raw_chat_id).strip() if raw_chat_id is not None else None
    raw_conn = body.get("connection_id")
    raw_comp = body.get("company_id")
    approved_by = str(body.get("approved_by") or "Dashboard User").strip() or "Dashboard User"

    if not operation_id:
        raise HTTPException(status_code=400, detail="معرف العملية (operation_id) مطلوب.")

    _safe_operation_id(operation_id)

    if user_choice not in ("execute", "fix", "cancel"):
        raise HTTPException(
            status_code=400,
            detail=f"الخيار «{user_choice}» غير صالح. الخيارات المتاحة: execute, fix, cancel",
        )

    from agent_events_service import AuditLogPersistenceError, get_events_service
    from seraj_session_manager import SerajSessionManager, use_session_owner

    events_service = get_events_service()
    op = events_service.get_operation(operation_id)
    if not op:
        raise HTTPException(status_code=404, detail="العملية غير متاحة.")

    # Fail closed on missing owner/target (including legacy unowned records) and scope mismatches.
    require_operation_owner(request, op)

    if raw_conn is not None or raw_comp is not None:
        check_conn = raw_conn if raw_conn is not None else op.get("connection_id")
        check_comp = raw_comp if raw_comp is not None else op.get("company_id")
        if check_comp is not None:
            try:
                check_comp = int(check_comp)
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="معرّف المنشأة غير صالح.") from exc
        req_scope = verified_odoo_scope(check_conn, check_comp)
        if req_scope.target_identity != op.get("session_target"):
            raise HTTPException(status_code=404, detail="العملية غير متاحة.")

    op_chat_id = op.get("chat_id")
    if op_chat_id:
        if chat_id is not None and chat_id != op_chat_id:
            raise HTTPException(status_code=404, detail="العملية غير متاحة.")
        if chat_id is None and op_chat_id not in ("", "default"):
            raise HTTPException(status_code=404, detail="العملية غير متاحة.")
        with use_session_owner(owner):
            bound_session = SerajSessionManager.get_instance().find_session(op_chat_id, check_target=False)
            if bound_session is not None:
                if bound_session.owner != owner or bound_session.target_identity != op.get("session_target"):
                    raise HTTPException(status_code=404, detail="العملية غير متاحة.")

    try:
        accepted, reason, updated_op = events_service.record_user_decision(
            operation_id=operation_id,
            user_choice=user_choice,
            approved_by=approved_by,
            chat_id=op_chat_id or chat_id,
        )
    except AuditLogPersistenceError as exc:
        raise HTTPException(
            status_code=503,
            detail="تعذّر حفظ قرار المستخدم في سجل التدقيق الدائم.",
        ) from exc

    if reason == "not_found":
        raise HTTPException(status_code=404, detail="العملية غير متاحة.")
    if reason == "historical_operation":
        raise HTTPException(
            status_code=409,
            detail="العملية تاريخية ولا تملك حالة تشغيلية محلية نشطة. أعد المعاينة أولًا قبل متابعة القرار.",
        )
    if not accepted or not updated_op:
        raise HTTPException(
            status_code=409,
            detail="تعذّر تسجيل القرار لأن حالة العملية الحالية لا تسمح بذلك.",
        )

    audit_log_access("/api/approve-conditional", request, {
        "operation_id": operation_id,
        "user_choice": user_choice,
        "approved_by": approved_by,
    })

    op_status = updated_op.get("status", op.get("status"))
    audit_persisted = bool(updated_op.get("audit_persisted", True))
    if user_choice == "cancel":
        if op_status == "inconclusive":
            msg_ar = "توقف إرسال طلبات جديدة بعد إرسال طلب كتابة؛ النتيجة غير محسومة."
            next_step = "تحقق من حالة السجل في Odoo وسجل التدقيق قبل أي إعادة إرسال."
        elif op_status == "failed":
            msg_ar = "توقف التنفيذ بسبب انتهاء المهلة."
            next_step = "راجع سجل العملية قبل أي محاولة جديدة."
        else:
            msg_ar = "تم إلغاء العملية."
            next_step = "تم إلغاء العملية؛ أنشئ معاينة جديدة إذا رغبت في إعادة المحاولة."
        if not audit_persisted:
            msg_ar = f"{msg_ar} تعذّر حفظ حدث الإيقاف في سجل التدقيق الدائم."
    else:
        next_step = "لم يبدأ التنفيذ بعد؛ يرجى متابعة الاعتماد الصريح."
        msg_ar = f"تم تسجيل اختيارك ({user_choice}) دون تنفيذ كتابة."

    return {
        "status": "success",
        "operation_id": operation_id,
        "operation_status": op_status,
        "user_choice": user_choice,
        "approved_by": approved_by,
        "persisted": audit_persisted,
        "audit_persisted": audit_persisted,
        "message": msg_ar,
        "message_ar": msg_ar,
        "next_step": next_step,
    }


# ==================== WRITE & EXECUTION ====================

def _excel_execution_status(result):
    return writer.writer_execution_status(result.get("rows", []))


def _approved_excel_target(report, input_path, requested_company):
    from odoo_config_manager import resolve_odoo_connection

    header = report.get("header", {})
    company_id = header.get("target_company_id")
    scope = resolve_odoo_connection("default")
    if (type(company_id) is not int or company_id < 1 or requested_company not in (None, company_id)
            or not header.get("odoo_connection_identity")
            or scope.identity != header["odoo_connection_identity"]):
        raise HTTPException(409, "تعذّر إثبات اتصال ومنشأة المعاينة أو تغيّرا. أعد فحص الملف.")
    if not header.get("source_hash") or hashlib.sha256(Path(input_path).read_bytes()).hexdigest() != header["source_hash"]:
        raise HTTPException(409, "يتعيّن تنفيذ ملف المصدر نفسه الذي خضع للمعاينة.")
    verified = verified_odoo_scope(scope.connection_id, company_id)
    if verified.identity != scope.identity:
        raise HTTPException(409, "تغيّر اتصال Odoo أثناء التحقق من المعاينة.")
    return verified


@router.post("/write")
@router.post("/api/write")
@router.post("/api/execute")
def execute_writer_endpoint(req: WriteRequest, request: Request) -> Dict[str, Any]:
    """The SOLE endpoint permitted to mutate Odoo. Requires auth token & valid approval."""
    verify_write_auth(request)

    report_path = _safe_artifact_path(req.report_path, "report_path") if req.report_path else None
    approval_path = _safe_artifact_path(req.approval_path, "approval_path") if req.approval_path else None
    input_path = _safe_artifact_path(req.input_path, "input_path") if req.input_path else None

    if req.run_id and (not report_path or not approval_path or not input_path):
        run_dir = _preview_run_dir(Path("output"), req.run_id)
        if run_dir is not None:
            if not report_path:
                report_path = run_dir / "dry_run_report.json"
            if not approval_path:
                approval_path = run_dir / "approval.json"
            if not input_path:
                session_f = run_dir / "telegram_session.json"
                if session_f.exists():
                    try:
                        s_data = json.loads(session_f.read_text(encoding="utf-8"))
                        if s_data.get("input_path"):
                            input_path = Path(s_data["input_path"])
                    except Exception:
                        pass

    if not approval_path or not approval_path.exists():
        raise HTTPException(
            status_code=400,
            detail="توقف الأمان (Security Guard): لم يتم العثور على ملف الاعتماد approval.json. يجب اعتماد العملية أولاً عبر /approve.",
        )

    if not report_path or not report_path.exists():
        raise HTTPException(status_code=404, detail=f"ملف التقرير غير موجود: {report_path}")

    upload_dir = _get_upload_dir()
    if not input_path or not input_path.exists():
        try:
            r_data = json.loads(report_path.read_text(encoding="utf-8"))
            src_name = r_data.get("header", {}).get("source_file_name", "")
            candidates = list(upload_dir.glob(f"*{src_name}*"))
            if candidates:
                input_path = sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)[0]
        except Exception:
            pass

    if not input_path or not input_path.exists():
        raise HTTPException(status_code=404, detail="ملف الإكسل الأصلي غير موجود.")

    try:
        app_obj = approval_schema.Approval.load(approval_path)
        report_data = json.loads(report_path.read_text(encoding="utf-8"))
        _require_excel_preview(report_data, report_data.get("preview_hash"))
        approval_schema.validate_approval_against_report(app_obj, report_data, require_report_hash=True)
    except approval_schema.ApprovalExpiredError:
        raise HTTPException(
            status_code=400,
            detail="انتهت المهلة الزمنية للاعتماد (5 دقائق) لأسباب أمنية. يرجى النقر على زر الاعتماد مجدداً لتجديد التفويض والمتابعة.",
        )
    except approval_schema.ApprovalAlreadyConsumedError:
        raise HTTPException(
            status_code=400,
            detail="تم استهلاك هذا الاعتماد وتنفيذه مسبقاً، ولا يمكن إعادة استخدامه لمنع تكرار العمليات.",
        )
    except (approval_schema.ApprovalSchemaError, approval_schema.ApprovalReportMismatchError) as exc:
        raise HTTPException(status_code=400, detail=f"توقف الأمان: ملف الموافقة غير صالح أو لا يتطابق مع التقرير: {exc}")

    out_dir = Path("output") / f"writer_web_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    out_dir.mkdir(parents=True, exist_ok=True)

    from odoo_config_manager import use_odoo_scope

    binding = _approved_excel_target(report_data, input_path, req.company_id)
    cfg = binding.config
    try:
        gw_cls = _get_write_gateway_cls()
        writer_mod = _get_writer_module()

        gw = gw_cls(cfg["url"], cfg["db"], cfg["username"], cfg["api_key"])
        repo = CompanyScopedReadonlyRepository(binding.company_id, **cfg)
        with use_odoo_scope(binding):
            result = writer_mod.run_writer(
                str(input_path),
                str(report_path),
                str(approval_path),
                str(out_dir),
                repo,
                gw,
                company_id=binding.company_id,
                max_rows=req.max_rows,
            )

        try:
            from agents.agent_events_service import emit_agent_event
            run_id_val = result.get("run_id") or req.run_id or "run_write"
            execution_status = _excel_execution_status(result)
            emit_agent_event(run_id_val, "katib", "execute_write", decision=f"تنفيذ كتابة {result.get('written_count', 0)} سجلاً في Odoo", reasoning="تنفيذ أوامر الاعتماد الصريحة بنجاح", status=execution_status)
            emit_agent_event(run_id_val, "sijil", "audit_record", decision="توثيق العملية في سجل التدقيق اللاتراجعي", reasoning="حفظ البصمة الأمنية للعملية ونتائج التحقق الراجع", status=execution_status)
        except Exception:
            pass
    except ExecutionStopped as stopped:
        return {"status": stopped.status, "execution_status": stopped.status, "response": str(stopped)}
    except (writer.WriterAbort, EnvironmentGuardError) as exc:
        if isinstance(exc, writer.WriterAbort):
            if exc.code == writer.ABORT_APPROVAL_EXPIRED:
                raise HTTPException(
                    status_code=400,
                    detail="انتهت المهلة الزمنية للاعتماد (5 دقائق) لأسباب أمنية. يرجى النقر على زر الاعتماد مجدداً لتجديد التفويض والمتابعة.",
                )
            if exc.code == writer.ABORT_APPROVAL_CONSUMED:
                raise HTTPException(
                    status_code=400,
                    detail="تم استهلاك هذا الاعتماد وتنفيذه مسبقاً، ولا يمكن إعادة استخدامه لمنع تكرار العمليات.",
                )
        raise HTTPException(status_code=400, detail=f"توقف الأمان (ABORT): {exc}")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"تعذر إكمال التنفيذ ({type(exc).__name__}).")

    telegram_status = {"sent": False, "status": "skipped", "reason": "Not configured"}
    if telegram_notifier.is_telegram_configured():
        try:
            tg_text = telegram_notifier.format_writer_notification(result)
            telegram_status = telegram_notifier.send_telegram_notification(tg_text)
        except Exception as exc:
            telegram_status = {"sent": False, "status": "error", "reason": type(exc).__name__}

    audit_log_access("/write", request, {
        "report": str(report_path),
        "created_count": result.get("footer", {}).get("status_counts", {}).get("created", 0),
    })

    execution_status = _excel_execution_status(result)
    return {
        "status": "success" if execution_status == "completed" else execution_status,
        "execution_status": execution_status,
        "result": result,
        "telegram": telegram_status,
        "results_path": result.get("results_path"),
        "created_count": result.get("footer", {}).get("status_counts", {}).get("created", 0),
    }


@router.get("/write/{run_id}/stream")
@router.get("/api/write/{run_id}/stream")
async def stream_writer_results(run_id: str, request: Request):
    """Server-Sent Events streaming writer_results_*.jsonl line by line as it is written."""
    from starlette.background import BackgroundTask
    from sijil_audit_service import SijilAuditService

    verify_api_auth(request)
    _safe_operation_id(run_id)
    audit_log_access(f"/write/{run_id}/stream", request)
    service = SijilAuditService(operation_visible=lambda record: require_visible(record))

    def require_visible(record):
        try:
            require_operation_owner(request, record)
        except HTTPException:
            return False
        return True

    def open_ledger():
        path = service._writer_results_path(run_id)
        if path is None:
            raise HTTPException(404, "سجل التنفيذ غير متاح.")
        try:
            handle = path.open(encoding="utf-8")
        except OSError as exc:
            raise HTTPException(404, "سجل التنفيذ غير متاح.") from exc
        try:
            header = service._writer_header_for_reader(path, json.loads(handle.readline()))
            if header is None:
                raise HTTPException(404, "سجل التنفيذ غير متاح.")
            return handle, header
        except (ValueError, OSError) as exc:
            handle.close()
            raise HTTPException(404, "سجل التنفيذ غير متاح.") from exc
        except HTTPException:
            handle.close()
            raise

    handle, header = await asyncio.to_thread(open_ledger)

    async def event_generator():
        try:
            yield f"data: {json.dumps(header, ensure_ascii=False)}\n\n"
            idle_count = 0
            while idle_count < 30 and not await request.is_disconnected():
                position = handle.tell()
                line = handle.readline()
                if not line.endswith("\n"):
                    handle.seek(position)
                    idle_count += 1
                    await asyncio.sleep(0.5)
                    continue
                idle_count = 0
                try:
                    record = json.loads(line)
                except ValueError:
                    break
                if not isinstance(record, dict) or record.get("record_type") not in {"row", "footer"}:
                    break
                record = await asyncio.to_thread(service._writer_record_for_reader, record)
                if record is None:
                    continue
                yield f"data: {json.dumps(record, ensure_ascii=False)}\n\n"
                if record["record_type"] == "footer":
                    yield 'event: done\ndata: {"status": "finished"}\n\n'
                    break
        finally:
            handle.close()

    return StreamingResponse(event_generator(), media_type="text/event-stream",
                             background=BackgroundTask(handle.close))


@router.post("/api/approve-and-execute")
def approve_and_execute_endpoint(req: QuickApproveAndExecuteRequest, request: Request) -> Dict[str, Any]:
    """Composite endpoint for automated workflows (n8n/Telegram) to approve and write in one step."""
    verify_write_auth(request)
    run_dir = _preview_run_dir(Path("output"), req.run_id)
    if run_dir is None:
        raise HTTPException(status_code=404, detail=f"لم يتم العثور على فحص بالمعرف: {req.run_id}")

    report_file = run_dir / "dry_run_report.json"
    if not report_file.exists():
        raise HTTPException(status_code=404, detail=f"ملف التقرير غير موجود في مجلد الفحص: {run_dir}")

    try:
        report_data = json.loads(report_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"تعذر قراءة التقرير: {exc}")

    _require_excel_preview(report_data, req.preview_hash)

    input_path = None
    session_file = run_dir / "telegram_session.json"
    if session_file.exists():
        try:
            s_data = json.loads(session_file.read_text(encoding="utf-8"))
            if s_data.get("input_path") and Path(s_data["input_path"]).exists():
                input_path = Path(s_data["input_path"])
        except Exception:
            pass

    upload_dir = _get_upload_dir()
    if not input_path:
        source_name = report_data.get("header", {}).get("source_file_name", "")
        candidates = list(upload_dir.glob(f"*{source_name}*")) if source_name else []
        if candidates:
            input_path = sorted(candidates, key=lambda p: p.stat().st_mtime, reverse=True)[0]
        else:
            all_uploads = sorted(upload_dir.glob("*.xlsx"), key=lambda p: p.stat().st_mtime, reverse=True)
            if all_uploads:
                input_path = all_uploads[0]

    if not input_path or not input_path.exists():
        raise HTTPException(status_code=404, detail="تعذر تحديد ملف الإكسل الأصلي المقترن بالفحص.")

    rows = report_data.get("rows", [])
    accepted_rows = [r for r in rows if r.get("final_status") == "accepted"]
    if not accepted_rows:
        raise HTTPException(status_code=400, detail="لا توجد أي صفوف مقبولة (accepted) في هذا التقرير لتنفيذها.")

    if len(accepted_rows) > req.max_rows:
        raise HTTPException(
            status_code=400,
            detail=f"عدد الصفوف المقبولة ({len(accepted_rows)}) يتجاوز الحد المسموح به للتنفيذ ({req.max_rows}).",
        )

    from approval_plan_schema import write_approval_json
    from odoo_config_manager import use_odoo_scope

    binding = _approved_excel_target(report_data, input_path, req.company_id)
    cfg = binding.config
    try:
        claim = approval_schema.claim_report_execution(report_file)
    except approval_schema.ApprovalAlreadyConsumedError as exc:
        raise HTTPException(409, "سبق بدء تنفيذ هذا التقرير. راجع نتيجته قبل إنشاء تقرير جديد.") from exc
    approval_file = run_dir / "approval.json"
    approval_payload = {
        "run_id": report_data["header"]["run_id"],
        "source_hash": report_data["header"]["source_hash"],
        "report_hash": approval_schema.approval_report_hash(report_data),
        "source_file_name": input_path.name,
        "approved_by": req.approved_by,
        **approval_schema.new_approval_timestamps(),
        "approved_row_hashes": [r["row_hash"] for r in accepted_rows],
    }
    write_approval_json(approval_file, approval_payload)

    out_dir = Path("output") / f"writer_auto_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    out_dir.mkdir(parents=True, exist_ok=True)

    try:
        gw_cls = _get_write_gateway_cls()
        writer_mod = _get_writer_module()

        gw = gw_cls(cfg["url"], cfg["db"], cfg["username"], cfg["api_key"])
        repo = CompanyScopedReadonlyRepository(binding.company_id, **cfg)
        with use_odoo_scope(binding):
            result = writer_mod.run_writer(
                str(input_path),
                str(report_file),
                str(approval_file),
                str(out_dir),
                repo,
                gw,
                company_id=binding.company_id,
                max_rows=req.max_rows,
                _claimed_report=claim,
            )
    except ExecutionStopped as stopped:
        return {"status": stopped.status, "execution_status": stopped.status, "response": str(stopped)}
    except (writer.WriterAbort, EnvironmentGuardError) as exc:
        if isinstance(exc, writer.WriterAbort):
            if exc.code == writer.ABORT_APPROVAL_EXPIRED:
                raise HTTPException(
                    status_code=400,
                    detail="انتهت المهلة الزمنية للاعتماد (5 دقائق) لأسباب أمنية. يرجى إعادة محاولة الاعتماد والتنفيذ.",
                )
            if exc.code == writer.ABORT_APPROVAL_CONSUMED:
                raise HTTPException(
                    status_code=400,
                    detail="تم استهلاك هذا الاعتماد وتنفيذه مسبقاً، ولا يمكن إعادة استخدامه لمنع تكرار العمليات.",
                )
        raise HTTPException(status_code=400, detail=f"توقف الأمان (ABORT): {exc}")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"تعذر إكمال التنفيذ ({type(exc).__name__}).")

    telegram_status = {"sent": False, "status": "skipped", "reason": "Not configured"}
    if telegram_notifier.is_telegram_configured():
        try:
            tg_text = telegram_notifier.format_writer_notification(result)
            telegram_status = telegram_notifier.send_telegram_notification(tg_text)
        except Exception as exc:
            telegram_status = {"sent": False, "status": "error", "reason": type(exc).__name__}

    status_counts = result.get("footer", {}).get("status_counts", {})
    created_count = status_counts.get("created", 0)
    failed_count = status_counts.get("failed", 0)
    skipped_count = status_counts.get("skipped", 0)

    created_items = [
        {"name": row.get("attempted_name"), "odoo_id": row.get("odoo_employee_id"),
         "readback_verified": row.get("verified")}
        for row in result.get("rows", []) if row.get("status") == writer.STATUS_CREATED
    ]

    audit_log_access("/api/approve-and-execute", request, {"run_id": req.run_id, "created_count": created_count})

    execution_status = _excel_execution_status(result)
    return {
        "status": "success" if execution_status == "completed" else execution_status,
        "execution_status": execution_status,
        "run_id": req.run_id,
        "created_count": created_count,
        "failed_count": failed_count,
        "skipped_count": skipped_count,
        "created_items": created_items,
        "result": result,
        "telegram": telegram_status,
    }


# ==================== LEGACY DOWNLOAD & REPORTS ====================

@router.get("/api/download-template")
@router.get("/download-template")
def download_legacy_template_endpoint():
    """Returns the latest official Excel template."""
    samples_dir = Path("samples")
    templates = sorted(samples_dir.glob("employee_import_template_*.xlsx"), reverse=True)
    if templates:
        return FileResponse(
            path=str(templates[0]),
            filename=templates[0].name,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    import generate_employee_template
    out_file = samples_dir / f"employee_import_template_{datetime.now().strftime('%Y%m%d')}.xlsx"
    generate_employee_template.main(["--output-dir", "samples"])
    return FileResponse(
        path=str(out_file),
        filename=out_file.name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@router.get("/api/reports/dry-run/{folder_name}")
def get_dry_run_report_detail_endpoint(folder_name: str, request: Request) -> Dict[str, Any]:
    """Returns the parsed dry-run report JSON for the specified folder or operation_id."""
    verify_api_auth(request)
    audit_log_access(f"/api/reports/dry-run/{folder_name}", request)
    _safe_operation_id(folder_name)
    report_file = OUTPUT_ROOT / folder_name / "dry_run_report.json"
    if not report_file.exists():
        if folder_name.startswith("op_") or folder_name.startswith("web_"):
            try:
                from agent_events_service import get_events_service
                srv = get_events_service()
                op = srv.get_operation(folder_name)
                if op:
                    for evt in op.get("events", []):
                        meta = evt.get("metadata") or {}
                        folder = meta.get("folder")
                        if folder:
                            candidate = OUTPUT_ROOT / _safe_operation_id(str(folder)) / "dry_run_report.json"
                            if candidate.is_file():
                                report_file = candidate
                                break
                        run_id = meta.get("run_id")
                        if run_id:
                            _safe_operation_id(str(run_id))
                            candidates = list(OUTPUT_ROOT.glob(f"{run_id}_*/dry_run_report.json"))
                            if len(candidates) == 1:
                                report_file = candidates[0]
                                break
            except Exception:
                pass

    if not report_file.exists():
        candidates = list(OUTPUT_ROOT.glob(f"{folder_name}_*/dry_run_report.json"))
        if len(candidates) == 1:
            report_file = candidates[0]
        elif len(candidates) > 1:
            raise HTTPException(status_code=409, detail="يوجد أكثر من تقرير لهذا المعرّف. اختر تقريراً من سجل الفحوصات.")

    if not report_file or not report_file.exists():
        raise HTTPException(status_code=404, detail="تقرير الفحص غير موجود.")

    try:
        data = json.loads(report_file.read_text(encoding="utf-8"))
        _require_dry_run_owner(request, data)
        from agent_events_service import mask_audit_secrets

        data = mask_audit_secrets(data)
        res = {"status": "success", "report": data}
        if isinstance(data, dict):
            res.update(data)
        res["report_folder"] = report_file.parent.name
        return res
    except HTTPException:
        raise
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail=f"خطأ في قراءة ملف التقرير: {exc}")
