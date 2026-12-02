"""Writer stage: creates approved, re-validated employees in Odoo (test DBs only).

Reads nothing from Odoo except through the injected read-only repository and
never calls any Odoo method except through OdooWriteGateway.create_employee /
read_employee. Every preflight failure aborts before the results file exists
and before any create call.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

from approval_schema import (
    Approval,
    ApprovalAlreadyConsumedError,
    ApprovalExpiredError,
    ApprovalReportMismatchError,
    ApprovalSchemaError,
    claim_report_execution,
    validate_approval_against_report,
)
from odoo_write_gateway import EnvironmentGuardError, verify_odoo_readback
from execution_control import ExecutionStopped, check_execution, execution_scope
from xmlrpc.client import Fault, ProtocolError

DEFAULT_MAX_ROWS = 3
DEFAULT_READ_RETRIES = 3
DEFAULT_BACKOFF_SECONDS = 1.0

STATUS_CREATED = "created"
STATUS_FAILED = "failed"
STATUS_UNCERTAIN = "outcome_uncertain"
STATUS_NOT_ATTEMPTED = "not_attempted"

ABORT_APPROVAL_INVALID = "approval_invalid"
ABORT_APPROVAL_EXPIRED = "approval_expired"
ABORT_APPROVAL_CONSUMED = "approval_already_consumed"
ABORT_REPORT_UNREADABLE = "report_unreadable"
ABORT_APPROVAL_REPORT_MISMATCH = "approval_report_mismatch"
ABORT_SOURCE_FILE_NAME_MISMATCH = "source_file_name_mismatch"
ABORT_SOURCE_CHANGED = "source_changed_since_dry_run"
ABORT_ENVIRONMENT_MISMATCH = "environment_mismatch"
ABORT_NO_APPROVED_ROWS = "no_approved_rows"
ABORT_DUPLICATE_APPROVED_HASH = "duplicate_approved_row_hash"
ABORT_TOO_MANY_ROWS = "too_many_approved_rows"
ABORT_RESULTS_FILE_EXISTS = "results_file_exists"
ABORT_SOURCE_UNREADABLE = "source_unreadable"
ABORT_INVALID_COMPANY_ID = "invalid_company_id"

ROW_NOT_FOUND = "approved_row_not_found_in_file"
ROW_HASH_CHANGED = "row_hash_changed"
ROW_HASH_AMBIGUOUS = "approved_row_hash_ambiguous"
ROW_REVALIDATION_ERROR = "revalidation_error"
ROW_REVALIDATION_NOT_ACCEPTED = "revalidation_not_accepted"
ROW_REFERENCE_CHANGED = "reference_changed_since_dry_run"
ROW_COMPANY_ID_MISMATCH = "company_id_mismatch"
ROW_MISSING_WORK_EMAIL = "missing_work_email"
ROW_GUARD_BLOCKED = "environment_guard_blocked"
ROW_WRITE_REJECTED = "write_rejected"
ROW_OUTCOME_UNCERTAIN = "create_outcome_uncertain"
ROW_STOPPED = "stopped_after_earlier_failure"

READBACK_FIELDS = ["name", "work_email", "company_id", "department_id", "job_id", "hiring_date"]
REFERENCE_KEYS = (("company_id", "company"), ("department_id", "department"), ("job_id", "job"))


class WriterAbort(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def retry_call(
    fn: Callable[[], Any],
    max_attempts: int = DEFAULT_READ_RETRIES,
    backoff_base: float = DEFAULT_BACKOFF_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    """Executes a read-only callable with exponential backoff on exceptions.

    Retries up to max_attempts. For attempt k (1-indexed):
    if attempt k < max_attempts fails with an Exception, sleeps backoff_base * (2 ** (k - 1))
    and retries. If attempt max_attempts fails, re-raises the exception.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except ExecutionStopped:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt < max_attempts:
                delay = backoff_base * (2 ** (attempt - 1))
                sleep_fn(delay)
            else:
                raise last_exc


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_url(url: Any) -> str:
    return str(url or "").rstrip("/")


def _id_of(item: Any) -> Optional[int]:
    if isinstance(item, dict) and isinstance(item.get("id"), int):
        return item["id"]
    return None


def _m2o_id(value: Any) -> Optional[int]:
    if isinstance(value, (list, tuple)) and value and isinstance(value[0], int):
        return value[0]
    return None


def _as_dict(result: Any) -> Dict[str, Any]:
    return result.to_dict() if hasattr(result, "to_dict") else dict(result)


class _ResultsLog:
    """Append-only JSONL file, opened with 'x' so an existing file is never touched."""

    def __init__(self, path: Path):
        self.path = path
        self._fh = open(path, "x", encoding="utf-8")

    def append(self, record: Dict[str, Any]) -> None:
        self._fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._fh.flush()
        os.fsync(self._fh.fileno())

    def close(self) -> None:
        self._fh.close()


def _row_record(number, row_hash, status, code=None, reasons=None, **extra) -> Dict[str, Any]:
    record = {
        "record_type": "row",
        "excel_row_number": number,
        "row_hash": row_hash,
        "status": status,
        "failure_code": code,
        "reasons": list(reasons or []),
        "odoo_employee_id": None,
    }
    record.update(extra)
    return record


def build_create_values(row: Dict[str, Any], ids: Dict[str, Optional[int]]) -> Dict[str, Any]:
    fields = row["fields"]
    values: Dict[str, Any] = {
        "name": fields["name"]["value"],
        "work_email": fields["work_email"]["value"],
        "company_id": ids["company_id"],
    }
    for key in ("work_phone", "mobile_phone", "job_title"):
        if fields.get(key) and fields[key]["value"]:
            values[key] = fields[key]["value"]
    if fields.get("hiring_date") and fields["hiring_date"]["value"]:
        values["hiring_date"] = fields["hiring_date"]["value"]
    if ids.get("department_id") is not None:
        values["department_id"] = ids["department_id"]
    if ids.get("job_id") is not None:
        values["job_id"] = ids["job_id"]
    return values


def writer_execution_status(rows):
    """Project row evidence to the existing execution states."""
    created = [row.get("verified") for row in rows if row.get("status") == STATUS_CREATED]
    if (any(row.get("status") == STATUS_UNCERTAIN for row in rows)
            or any(value is not True and value is not False for value in created)):
        return "inconclusive"
    confirmed = sum(value is True for value in created)
    if confirmed and confirmed == len(rows):
        return "completed"
    return "partial" if confirmed else "failed"


def _attempt_row(
    row,
    report_row,
    repository,
    gateway,
    validator_factory,
    log,
    target_company_id: int,
    read_retries: int = DEFAULT_READ_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
    pre_summary: Optional[Dict[str, Any]] = None,
):
    """Returns (final_record, stop_run)."""
    number, row_hash = row["excel_row_number"], row["row_hash"]

    def rec(status, code=None, reasons=None, **extra):
        return _row_record(number, row_hash, status, code, reasons, **extra)

    try:
        snapshot = retry_call(
            repository.get_live_reference_snapshot,
            max_attempts=read_retries,
            sleep_fn=sleep_fn,
        )
        if pre_summary:
            if pre_summary.get("company_created"):
                cc = pre_summary["company_created"]
                if cc.get("name") and cc["name"].lower() not in [c.get("name", "").lower() for c in snapshot.get("companies", [])]:
                    snapshot.setdefault("companies", []).append({"id": cc["id"], "name": cc["name"], "active": True})
            for dc in pre_summary.get("departments_created", []):
                if dc.get("name") and dc["name"].lower() not in [(d.get("complete_name") or d.get("name") or "").lower() for d in snapshot.get("departments", [])]:
                    snapshot.setdefault("departments", []).append({"id": dc["id"], "name": dc["name"], "complete_name": dc["name"], "company_id": [target_company_id, ""]})
            for jc in pre_summary.get("jobs_created", []):
                if jc.get("name") and jc["name"].lower() not in [(j.get("name") or "").lower() for j in snapshot.get("jobs", [])]:
                    snapshot.setdefault("jobs", []).append({"id": jc["id"], "name": jc["name"], "company_id": [target_company_id, ""]})

        validation = _as_dict(
            validator_factory(repository).validate_single_row(
                row, snapshot["companies"], snapshot["departments"], snapshot["jobs"]
            )
        )
    except ExecutionStopped:
        return rec(STATUS_NOT_ATTEMPTED, ROW_STOPPED), True
    except Exception as exc:
        return rec(STATUS_FAILED, ROW_REVALIDATION_ERROR, [type(exc).__name__]), False

    if validation.get("final_status") != "accepted":
        return rec(
            STATUS_FAILED,
            ROW_REVALIDATION_NOT_ACCEPTED,
            validation.get("reasons"),
            validator_status=validation.get("final_status"),
            validator_failure_code=validation.get("failure_code"),
        ), False

    refs = validation.get("resolved_references") or {}
    current = {ids_key: _id_of(refs.get(ref_key)) for ids_key, ref_key in REFERENCE_KEYS}
    reported = report_row.get("resolved_ids") or {}
    changed = [k for k in current if current[k] != reported.get(k)]
    if changed or current["company_id"] is None:
        return rec(
            STATUS_FAILED,
            ROW_REFERENCE_CHANGED,
            [f"{k} changed since preview" for k in changed],
        ), False

    if current["company_id"] != target_company_id:
        return rec(
            STATUS_FAILED,
            ROW_COMPANY_ID_MISMATCH,
            [
                f"Resolved company_id ({current['company_id']}) does not match target company_id ({target_company_id})."
            ],
            resolved_company_id=current["company_id"],
            target_company_id=target_company_id,
        ), False

    values = build_create_values(row, current)
    attempted = {"attempted_name": values["name"]}
    if not values["work_email"].strip():
        return rec(STATUS_FAILED, ROW_MISSING_WORK_EMAIL, ["work_email is required for creation."], **attempted), False

    log.append({"record_type": "attempt", "excel_row_number": number, "row_hash": row_hash, **attempted})

    context = {"allowed_company_ids": [target_company_id]}
    try:
        new_id = gateway.create_employee(values, context=context)
    except ExecutionStopped as stopped:
        if stopped.status == "inconclusive":
            return rec(STATUS_UNCERTAIN, ROW_OUTCOME_UNCERTAIN, **attempted), True
        return rec(STATUS_NOT_ATTEMPTED, ROW_STOPPED, **attempted), True
    except EnvironmentGuardError:
        return rec(STATUS_FAILED, ROW_GUARD_BLOCKED, ["The gateway blocked the write."], **attempted), True
    except Fault:
        return rec(STATUS_FAILED, ROW_WRITE_REJECTED, ["Odoo rejected the write."], **attempted), False
    except Exception as exc:
        return rec(
            STATUS_UNCERTAIN,
            ROW_OUTCOME_UNCERTAIN,
            [type(exc).__name__, "Review the operation in Odoo before any retry."],
            **attempted,
        ), True

    if type(new_id) is not int or new_id < 1:
        return rec(STATUS_UNCERTAIN, ROW_OUTCOME_UNCERTAIN, ["Odoo did not confirm the created record."], **attempted), True

    extra: Dict[str, Any] = dict(attempted)
    interrupted = False
    try:
        stored = retry_call(
            lambda: gateway.read_employee(new_id, ["id", *READBACK_FIELDS], context=context),
            max_attempts=read_retries,
            sleep_fn=sleep_fn,
        )
        required = {"id": new_id, **{key: values[key] for key in READBACK_FIELDS if key in values}}
        evidence = verify_odoo_readback(lambda: stored, required)
        extra["verified"] = evidence["readback_verified"]
        extra["verification_status"] = evidence["verification_status"]
        extra["verification_problems"] = evidence.get("verification_fields", [])
    except ExecutionStopped:
        interrupted = True
        extra["verification_status"] = "unavailable"
        extra["verified"] = None
    except Exception as exc:
        extra["verified"] = None
        extra["verification_status"] = "unavailable"
        extra["verification_error"] = type(exc).__name__
    record = rec(STATUS_CREATED, None, ["Created."], **extra)
    record["odoo_employee_id"] = new_id
    return record, interrupted


def _normalize_iso_date(raw_val: Any, fallback: Optional[str] = None) -> Optional[str]:
    """يحوّل القيمة الزمنية إلى صيغة YYYY-MM-DD صالحة لأودو."""
    if raw_val is None:
        return fallback
    if hasattr(raw_val, "strftime"):
        return raw_val.strftime("%Y-%m-%d")
    txt = str(raw_val).strip()
    if not txt or txt.startswith("="):
        return fallback
    if len(txt) == 7 and txt[4] == "-":
        return f"{txt}-01"
    part = txt.split("T")[0].split(" ")[0].strip()
    if len(part) >= 10 and part[4] == "-" and part[7] == "-":
        return part[:10]
    return fallback


def _safe_float(raw_val: Any, default: float = 0.0) -> float:
    if raw_val is None:
        return default
    txt = str(raw_val).strip().replace(",", "")
    if not txt or txt.startswith("="):
        return default
    try:
        return float(txt)
    except (ValueError, TypeError):
        return default


def _get_muwaffaq_instance() -> Any:
    try:
        from agents.muwaffaq_agent import get_muwaffaq_agent
        return get_muwaffaq_agent()
    except Exception:
        return None


def _resolve_with_muwaffaq(
    query: str,
    candidates_map: Dict[str, int],
    entity_type: str = "employee",
    muwaffaq: Any = None,
) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """يطابق الاسم أو المصطلح أولاً بالتطابق المباشر ثم عبر وكيل موفق (MuwaffaqAgent)."""
    q_clean = str(query or "").strip()
    if not q_clean or not candidates_map:
        return None, None
    q_low = q_clean.lower()
    if q_clean in candidates_map:
        return candidates_map[q_clean], None
    if q_low in candidates_map:
        return candidates_map[q_low], None

    agent = muwaffaq or _get_muwaffaq_instance()
    if not agent or not hasattr(agent, "find_match"):
        return None, None

    candidates_list = []
    seen_ids = set()
    for name_key, rec_id in candidates_map.items():
        if not name_key or rec_id in seen_ids:
            continue
        seen_ids.add(rec_id)
        candidates_list.append({"id": rec_id, "name": name_key})

    if not candidates_list:
        return None, None

    try:
        res = agent.find_match({
            "query": q_clean,
            "field_type": entity_type,
            "candidates": candidates_list,
        })
        best = res.get("best_match") if isinstance(res, dict) else None
        if isinstance(best, dict) and best.get("id") is not None and res.get("status") in ("matched", "proposed"):
            conf_val = float(best.get("confidence", res.get("confidence", 0.0)) or 0.0)
            if conf_val >= 0.55:
                return int(best["id"]), {
                    "query": q_clean,
                    "matched_id": int(best["id"]),
                    "matched_name": str(best.get("name") or best.get("display_name") or ""),
                    "confidence": round(conf_val, 3),
                    "strategy": str(best.get("strategy") or res.get("strategy_used") or "semantic"),
                    "entity_type": entity_type,
                }
    except Exception as exc:
        logger.debug(f"Muwaffaq find_match failed for '{q_clean}' ({entity_type}): {exc}")
    return None, None


def _extract_raw_sheet_rows(ws: Any, spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """يستخرج صفوف ورقة إكسل واحدة كقاموس مسطح {key: value} اعتماداً على _map_columns_to_keys."""
    from excel_template_validator import _detect_header_and_data_rows, _map_columns_to_keys

    header_row_idx, _validator_data_start = _detect_header_and_data_rows(ws, spec)
    header_cells = [cell.value for cell in ws[header_row_idx]]
    col_map = _map_columns_to_keys(header_cells, spec)
    if not col_map:
        return []

    data_start_row = header_row_idx + 1
    if header_row_idx == 2 and ws.max_row > 3:
        first_cell = ws.cell(row=3, column=1)
        first_txt = str(first_cell.value or "").strip()
        is_italic = bool(getattr(getattr(first_cell, "font", None), "italic", False))
        if is_italic or "1088776655" in first_txt or "شركة النخبة" in first_txt:
            data_start_row = 4

    rows_out: List[Dict[str, Any]] = []
    for r_idx in range(data_start_row, ws.max_row + 1):
        fields: Dict[str, Any] = {}
        has_any = False
        for key, col_idx in col_map.items():
            raw_v = ws.cell(row=r_idx, column=col_idx).value
            if raw_v is None:
                fields[key] = ""
                continue
            txt = str(raw_v).strip()
            if txt.startswith("="):
                fields[key] = ""
                continue
            if txt:
                has_any = True
            fields[key] = raw_v if not isinstance(raw_v, str) else txt
        if has_any:
            rows_out.append({"excel_row_number": r_idx, "fields": fields})
    return rows_out


def _setup_onboarding_prerequisites(
    input_path: Path,
    repository: Any,
    gateway: Any,
    target_company_id: int,
) -> Tuple[int, Dict[str, Any]]:
    """
    تأسيس المتطلبات المسبقة للمنشأة والهيكل التنظيمي بالترتيب الاعتمادي:
    1) تأسيس/ربط المنشأة (res.company) بدعم المطابقة الدلالية عبر موفق.
    2) تأسيس/ربط الأقسام (hr.department).
    3) تأسيس/ربط المسميات الوظيفية (hr.job).
    """
    summary: Dict[str, Any] = {
        "company_id": target_company_id,
        "company_created": None,
        "departments_created": [],
        "jobs_created": [],
    }

    if not input_path.exists():
        return target_company_id, summary

    try:
        import openpyxl
        wb = openpyxl.load_workbook(input_path, data_only=True)
    except Exception:
        return target_company_id, summary

    try:
        from excel_template_validator import (
            TEMPLATE_SPECS,
            _detect_header_and_data_rows,
            _map_columns_to_keys,
            _resolve_sheet_domain,
            is_auxiliary_sheet,
        )
    except Exception:
        TEMPLATE_SPECS = {}
        _detect_header_and_data_rows = None
        _map_columns_to_keys = None
        _resolve_sheet_domain = None
        is_auxiliary_sheet = lambda s: s.strip().lower() in {"instructions", "reference"}

    muwaffaq = _get_muwaffaq_instance()

    comp_sheet = None
    for name in wb.sheetnames:
        if is_auxiliary_sheet(name):
            continue
        domain = _resolve_sheet_domain(name) if _resolve_sheet_domain else None
        name_lower = name.strip().lower()
        if domain == "company" or any(k in name_lower for k in ("company", "منشأة", "منشاه", "شركة")):
            comp_sheet = wb[name]
            break

    effective_company_id = target_company_id
    comp_candidates: Dict[str, int] = {}
    try:
        companies = repository.get_companies() if hasattr(repository, "get_companies") else []
        for c in companies:
            if c.get("name") and c.get("id") is not None:
                comp_candidates[str(c["name"]).strip()] = int(c["id"])
                comp_candidates[str(c["name"]).strip().lower()] = int(c["id"])
    except Exception:
        pass

    if comp_sheet and comp_sheet.max_row >= 2:
        comp_rows: List[Dict[str, Any]] = []
        if "company" in TEMPLATE_SPECS and _detect_header_and_data_rows and _map_columns_to_keys:
            try:
                comp_rows = _extract_raw_sheet_rows(comp_sheet, TEMPLATE_SPECS["company"])
            except Exception:
                comp_rows = []

        comp_payload: Dict[str, Any] = {}
        if comp_rows:
            f = comp_rows[0].get("fields", {})
            comp_name = str(f.get("name_ar") or f.get("name_en") or "").strip()
            if comp_name:
                comp_payload["name"] = comp_name
                if f.get("vat_number"):
                    comp_payload["vat"] = str(f["vat_number"]).strip()
                if f.get("city"):
                    comp_payload["city"] = str(f["city"]).strip()
        else:
            comp_name = None
            for r_idx in range(2, min(comp_sheet.max_row + 1, 6)):
                for cell in comp_sheet[r_idx]:
                    val = str(cell.value or "").strip()
                    if val and not val.endswith("*") and not val.startswith("=") and not any(h in val for h in ["اسم", "بيانات", "Company", "رقم", "سجل", "ملف"]):
                        comp_name = val
                        break
                if comp_name:
                    break
            if comp_name:
                comp_payload["name"] = comp_name

        if comp_payload.get("name"):
            c_name = comp_payload["name"]
            matched_cid, _ = _resolve_with_muwaffaq(c_name, comp_candidates, entity_type="company", muwaffaq=muwaffaq)
            if matched_cid is not None:
                effective_company_id = matched_cid
            elif hasattr(gateway, "create_record"):
                try:
                    new_cid = gateway.create_record("res.company", comp_payload)
                    effective_company_id = int(new_cid)
                    summary["company_created"] = {"id": int(new_cid), "name": c_name}
                    comp_candidates[c_name] = int(new_cid)
                    comp_candidates[c_name.lower()] = int(new_cid)
                except Exception as e:
                    logger.debug(f"Company setup prerequisite check skipped: {e}")

    summary["company_id"] = effective_company_id

    dept_candidates: Dict[str, int] = {}
    job_candidates: Dict[str, int] = {}
    try:
        depts_list = repository.get_departments(effective_company_id) if hasattr(repository, "get_departments") else []
        for d in depts_list:
            d_id = d.get("id")
            for k_name in (d.get("name"), d.get("complete_name")):
                if k_name and d_id is not None:
                    dept_candidates[str(k_name).strip()] = int(d_id)
                    dept_candidates[str(k_name).strip().lower()] = int(d_id)
        jobs_list = repository.get_jobs(effective_company_id) if hasattr(repository, "get_jobs") else []
        for j in jobs_list:
            j_id = j.get("id")
            j_name = j.get("name") or ""
            if j_name and j_id is not None:
                job_candidates[str(j_name).strip()] = int(j_id)
                job_candidates[str(j_name).strip().lower()] = int(j_id)
    except Exception as e:
        logger.debug(f"Reference cache read skipped: {e}")

    needed_depts: set = set()
    needed_jobs: set = set()

    for sheet_name in wb.sheetnames:
        if is_auxiliary_sheet(sheet_name):
            continue
        sheet = wb[sheet_name]
        if sheet.max_row < 2:
            continue

        domain = _resolve_sheet_domain(sheet_name) if _resolve_sheet_domain else None
        spec = TEMPLATE_SPECS.get(domain) if domain else None
        if _detect_header_and_data_rows and _map_columns_to_keys and spec:
            header_row, data_start = _detect_header_and_data_rows(sheet, spec)
            header_cells = [c.value for c in sheet[header_row]]
            col_map = _map_columns_to_keys(header_cells, spec)
            dept_col = col_map.get("department") or col_map.get("dept")
            job_col = col_map.get("job_title") or col_map.get("job")
            start_r = data_start
        else:
            header_row = 1
            h_vals = [str(c.value or "").strip().lower() for c in sheet[1]]
            if not any("name" in h or "اسم" in h or "department" in h or "قسم" in h for h in h_vals) and sheet.max_row >= 2:
                header_row = 2
                h_vals = [str(c.value or "").strip().lower() for c in sheet[2]]
            dept_col = None
            job_col = None
            for c_idx, h in enumerate(h_vals, 1):
                if any(k in h for k in ["department", "القسم", "إدارة", "ادارة"]):
                    dept_col = c_idx
                elif any(k in h for k in ["job", "وظيفة", "مسمى", "مسمي"]):
                    job_col = c_idx
            start_r = header_row + 1

        if dept_col or job_col:
            for r_idx in range(start_r, sheet.max_row + 1):
                if dept_col:
                    d_val = str(sheet.cell(row=r_idx, column=dept_col).value or "").strip()
                    if d_val and not d_val.startswith("=") and not d_val.endswith("*"):
                        matched_d, _ = _resolve_with_muwaffaq(d_val, dept_candidates, entity_type="department", muwaffaq=muwaffaq)
                        if matched_d is None:
                            needed_depts.add(d_val)
                if job_col:
                    j_val = str(sheet.cell(row=r_idx, column=job_col).value or "").strip()
                    if j_val and not j_val.startswith("=") and not j_val.endswith("*"):
                        matched_j, _ = _resolve_with_muwaffaq(j_val, job_candidates, entity_type="job", muwaffaq=muwaffaq)
                        if matched_j is None:
                            needed_jobs.add(j_val)

    for d_name in sorted(needed_depts):
        if d_name.lower() in dept_candidates:
            continue
        try:
            if hasattr(gateway, "create_record"):
                d_id = gateway.create_record("hr.department", {
                    "name": d_name,
                    "company_id": effective_company_id,
                })
                summary["departments_created"].append({"id": d_id, "name": d_name})
                dept_candidates[d_name] = int(d_id)
                dept_candidates[d_name.lower()] = int(d_id)
        except Exception as e:
            logger.debug(f"Could not auto-create department '{d_name}': {e}")

    for j_name in sorted(needed_jobs):
        if j_name.lower() in job_candidates:
            continue
        try:
            if hasattr(gateway, "create_record"):
                j_id = gateway.create_record("hr.job", {
                    "name": j_name,
                    "company_id": effective_company_id,
                })
                summary["jobs_created"].append({"id": j_id, "name": j_name})
                job_candidates[j_name] = int(j_id)
                job_candidates[j_name.lower()] = int(j_id)
        except Exception as e:
            logger.debug(f"Could not auto-create job '{j_name}': {e}")

    return effective_company_id, summary


def _resolve_employee_id_for_row(
    emp_ident: str,
    emp_id_num: str,
    employee_id_map: Dict[str, int],
    repo_emp_candidates: Dict[str, int],
    muwaffaq: Any = None,
) -> Tuple[Optional[int], Optional[Dict[str, Any]]]:
    """يبحث عن معرف الموظف عبر الهوية/الإقامة، ثم الاسم المباشر، ثم وكيل موفق."""
    for key in (emp_id_num, emp_ident):
        k = str(key or "").strip()
        if not k:
            continue
        if k in employee_id_map:
            return employee_id_map[k], None
        if k.lower() in employee_id_map:
            return employee_id_map[k.lower()], None

    combined = {**repo_emp_candidates, **employee_id_map}
    if emp_ident:
        matched_id, trace = _resolve_with_muwaffaq(emp_ident, combined, entity_type="employee", muwaffaq=muwaffaq)
        if matched_id is not None:
            return matched_id, trace

    if not emp_ident and not emp_id_num and len(set(employee_id_map.values())) == 1:
        return next(iter(employee_id_map.values())), None
    return None, None


def _execute_domain_record(
    domain: str,
    fields: Dict[str, Any],
    repository: Any,
    gateway: Any,
    effective_company_id: int,
    employee_id_map: Dict[str, int],
    repo_emp_candidates: Dict[str, int],
    dept_candidates: Dict[str, int],
    job_candidates: Dict[str, int],
    leave_type_id: int,
    muwaffaq: Any = None,
    *,
    pinned=None,
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]], Optional[str]]:
    """
    ينفّذ سجلاً واحداً من أي ورقة تشغيلية (3..13) باستخدام SAFE_WRITE_FIELDS المعتمدة فقط.
    يعيد: (created_item_dict | None, muwaffaq_match_dict | None, error_msg | None)
    """
    emp_ident = str(fields.get("emp_name") or fields.get("name") or "").strip()
    emp_id_num = str(fields.get("emp_id") or fields.get("id_number") or "").strip()
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    target_emp_id: Optional[int] = None
    m_trace: Optional[Dict[str, Any]] = None
    if pinned is not None:
        target_emp_id = pinned.get("employee_id")
    elif domain != "recruitment":
        target_emp_id, m_trace = _resolve_employee_id_for_row(
            emp_ident, emp_id_num, employee_id_map, repo_emp_candidates, muwaffaq=muwaffaq
        )
        if not target_emp_id:
            return None, m_trace, f"تعذر ربط الموظف '{emp_ident or emp_id_num}' بسجل موجود في أودو."

    def submit(model, values, item, trace):
        if pinned is not None:
            return {"model": model, "values": values}, trace, None
        return {**item, "id": gateway.create_record(model, values)}, trace, None

    if domain == "contract":
        wage_val = _safe_float(fields.get("wage") or fields.get("total_salary"), 0.0)
        if wage_val <= 0:
            return None, m_trace, "الراتب الأساسي في العقد يجب أن يكون أكبر من صفر."
        payload: Dict[str, Any] = {
            "name": f"عقد عمل - {emp_ident or target_emp_id}",
            "employee_id": target_emp_id,
            "wage": wage_val,
            "state": "open",
            "company_id": effective_company_id,
        }
        d_start = _normalize_iso_date(fields.get("start_date"))
        d_end = _normalize_iso_date(fields.get("end_date"))
        if d_start:
            payload["date_start"] = d_start
        if d_end:
            payload["date_end"] = d_end
        housing = _safe_float(fields.get("housing"), 0.0)
        transport = _safe_float(fields.get("transport"), 0.0)
        other = _safe_float(fields.get("other_allowance"), 0.0)
        if housing or transport or other:
            payload["notes"] = f"نوع العقد: {fields.get('contract_type', 'محدد المدة')} | سكن: {housing} | نقل: {transport} | أخرى: {other}"
        return submit("hr.contract", payload, {"domain": domain, "model": "hr.contract", "employee_id": target_emp_id, "wage": wage_val, "name": payload["name"]}, m_trace)

    if domain == "payroll":
        d_from = _normalize_iso_date(fields.get("month"), today_str[:7] + "-01")
        payload = {
            "name": f"مسير راتب وتأمينات - {emp_ident or target_emp_id}",
            "employee_id": target_emp_id,
            "date_from": d_from,
            "date_to": d_from,
            "company_id": effective_company_id,
            "note": (
                f"GOSI: {fields.get('gosi_type', '')} | رقم: {fields.get('gosi_sub_num', '')} | "
                f"بنك: {fields.get('bank_name', '')} | أجر خاضع: {fields.get('gosi_wage', '')} | "
                f"صافي متوقع: {fields.get('net_salary', '')}"
            ),
        }
        return submit("hr.payslip", payload, {"domain": domain, "model": "hr.payslip", "employee_id": target_emp_id, "name": payload["name"]}, m_trace)

    if domain == "timeoff":
        d_from = _normalize_iso_date(fields.get("start_date"), today_str)
        d_to = _normalize_iso_date(fields.get("end_date"), d_from)
        days = _safe_float(fields.get("days_count"), 1.0)
        leave_label = str(fields.get("leave_type") or "إجازة سنوية").strip()
        payload = {
            "name": f"{leave_label} - {emp_ident or target_emp_id}",
            "employee_id": target_emp_id,
            "holiday_status_id": leave_type_id,
            "request_date_from": d_from,
            "request_date_to": d_to,
            "number_of_days": max(0.5, days),
            "company_id": effective_company_id,
        }
        return submit("hr.leave", payload, {"domain": domain, "model": "hr.leave", "employee_id": target_emp_id, "days": days, "name": payload["name"]}, m_trace)

    if domain == "attendance":
        month_base = _normalize_iso_date(fields.get("month"), today_str)
        payload = {
            "employee_id": target_emp_id,
            "check_in": f"{month_base} 08:00:00",
            "check_out": f"{month_base} 16:00:00",
        }
        return submit("hr.attendance", payload, {"domain": domain, "model": "hr.attendance", "employee_id": target_emp_id, "name": f"حضور {month_base[:7]} - {emp_ident}"}, m_trace)

    if domain == "overtime":
        ot_date = _normalize_iso_date(fields.get("date"), today_str)
        hours = _safe_float(fields.get("hours"), 0.0)
        amt = _safe_float(fields.get("total_amount"), 0.0)
        payload = {
            "name": f"عمل إضافي ({hours} س) - {emp_ident or target_emp_id}",
            "employee_id": target_emp_id,
            "date_from": ot_date,
            "date_to": ot_date,
            "company_id": effective_company_id,
            "note": f"نوع الإضافي: {fields.get('overtime_type', 'عادي')} | ساعات: {hours} | مستحق: {amt} | مبرر: {fields.get('reason', '')}",
        }
        return submit("hr.payslip", payload, {"domain": domain, "model": "hr.payslip", "employee_id": target_emp_id, "hours": hours, "name": payload["name"]}, m_trace)

    if domain == "loan":
        amt = _safe_float(fields.get("loan_amount"), 0.0)
        inst = _safe_float(fields.get("installment_amt"), 0.0)
        if inst <= 0:
            terms = max(1.0, _safe_float(fields.get("term_months"), 1.0))
            inst = round(amt / terms, 2) if amt > 0 else 0.0
        payload = {
            "name": f"{fields.get('loan_type') or 'سلفة موظف'} - {emp_ident or target_emp_id}",
            "employee_id": target_emp_id,
            "loan_amount": amt,
            "installment": inst,
            "date": _normalize_iso_date(fields.get("start_date"), today_str),
            "company_id": effective_company_id,
        }
        return submit("hr.loan", payload, {"domain": domain, "model": "hr.loan", "employee_id": target_emp_id, "loan_amount": amt, "name": payload["name"]}, m_trace)

    if domain == "disciplinary":
        return None, m_trace, "تعذّر إثبات عقد كتابة الجزاءات لهذا القالب. استخدم خدمة معاينة الجزاءات لقاعدة تدعم الموديول المخصص."

    if domain == "end_of_service":
        h_date = _normalize_iso_date(fields.get("hire_date"), today_str)
        t_date = _normalize_iso_date(fields.get("term_date"), today_str)
        payload = {
            "name": f"مخالصة نهاية خدمة - {emp_ident or target_emp_id}",
            "employee_id": target_emp_id,
            "date_from": h_date,
            "date_to": t_date,
            "company_id": effective_company_id,
            "note": f"السبب: {fields.get('reason', '')} | المكافأة: {fields.get('eos_amount', '')} | الصافي: {fields.get('net_settlement', '')}",
        }
        return submit("hr.payslip", payload, {"domain": domain, "model": "hr.payslip", "employee_id": target_emp_id, "name": payload["name"]}, m_trace)

    if domain == "appraisal":
        yr = str(fields.get("year") or today_str[:4]).strip()
        d_close = f"{yr[:4]}-12-31" if yr[:4].isdigit() else today_str
        payload = {
            "employee_id": target_emp_id,
            "date_close": d_close,
            "company_id": effective_company_id,
            "note": f"السنة: {yr} | النوع: {fields.get('type', '')} | المقيّم: {fields.get('manager', '')} | التقدير: {fields.get('rating', '')} | الدرجة: {fields.get('total_score', '')} | التوصية: {fields.get('recommendation', '')}",
        }
        return submit("hr.appraisal", payload, {"domain": domain, "model": "hr.appraisal", "employee_id": target_emp_id, "name": f"تقييم {yr} - {emp_ident}"}, m_trace)

    if domain == "recruitment":
        cand_name = str(fields.get("name") or emp_ident or "مرشح جديد").strip()
        job_title = str(fields.get("job") or fields.get("job_title") or "").strip()
        dept_title = str(fields.get("dept") or fields.get("department") or "").strip()
        if pinned is not None:
            j_id, d_id = pinned.get("job_id"), pinned.get("department_id")
            jt = dt = None
        else:
            j_id, jt = _resolve_with_muwaffaq(job_title, job_candidates, entity_type="job", muwaffaq=muwaffaq) if job_title else (None, None)
            d_id, dt = _resolve_with_muwaffaq(dept_title, dept_candidates, entity_type="department", muwaffaq=muwaffaq) if dept_title else (None, None)
        payload = {
            "partner_name": cand_name,
            "company_id": effective_company_id,
        }
        if fields.get("email"):
            payload["email_from"] = str(fields["email"]).strip()
        if fields.get("mobile"):
            payload["partner_phone"] = str(fields["mobile"]).strip()
        exp_sal = _safe_float(fields.get("expected_salary"), 0.0)
        if exp_sal > 0:
            payload["salary_expected"] = exp_sal
        if j_id:
            payload["job_id"] = j_id
        if d_id:
            payload["department_id"] = d_id
        if pinned is not None and pinned.get("stage_id"):
            payload["stage_id"] = pinned["stage_id"]
        return submit("hr.applicant", payload, {"domain": domain, "model": "hr.applicant", "name": cand_name, "job": job_title}, (jt or dt))

    if domain == "gr":
        return None, m_trace, "تعذّر إثبات عقد كتابة المعاملات الحكومية لهذا القالب. استخدم خدمة المعاملات الحكومية."

    return None, m_trace, f"نطاق غير مدعوم للتنفيذ التلقائي: {domain}"


def _setup_onboarding_post_requisites(
    input_path: Path,
    repository: Any,
    gateway: Any,
    target_company_id: int,
    employee_id_map: Dict[str, int],
) -> Dict[str, Any]:
    """
    تأسيس السجلات اللاحقة بعد إنشاء الموظفين بالترتيب الاعتمادي:
    1) تأسيس العقود والبدلات (hr.contract).
    2) تأسيس سجلات الإجازات (hr.leave) والحضور (hr.attendance) والسلف (hr.loan) عبر الأوراق اللاحقة.
    """
    summary: Dict[str, Any] = {
        "contracts_created": [],
        "leaves_created": [],
        "attendances_created": [],
        "loans_created": [],
    }

    if not input_path.exists() or not hasattr(gateway, "create_record"):
        return summary

    try:
        import openpyxl
        wb = openpyxl.load_workbook(input_path, data_only=True)
    except Exception:
        return summary

    try:
        from excel_template_validator import TEMPLATE_SPECS, _resolve_sheet_domain, is_auxiliary_sheet
    except Exception:
        TEMPLATE_SPECS = {}
        _resolve_sheet_domain = None
        is_auxiliary_sheet = lambda s: s.strip().lower() in {"instructions", "reference"}

    muwaffaq = _get_muwaffaq_instance()
    repo_emp_candidates: Dict[str, int] = {}
    try:
        for o_emp in (repository.get_employees() if hasattr(repository, "get_employees") else []):
            if o_emp.get("name") and o_emp.get("id") is not None:
                repo_emp_candidates[str(o_emp["name"]).strip()] = int(o_emp["id"])
                repo_emp_candidates[str(o_emp["name"]).strip().lower()] = int(o_emp["id"])
    except Exception:
        pass

    domain_bucket_map = {
        "contract": "contracts_created",
        "timeoff": "leaves_created",
        "attendance": "attendances_created",
        "loan": "loans_created",
    }

    if _resolve_sheet_domain and TEMPLATE_SPECS:
        for s_name in wb.sheetnames:
            if is_auxiliary_sheet(s_name):
                continue
            dom = _resolve_sheet_domain(s_name)
            if dom not in domain_bucket_map:
                continue
            spec = TEMPLATE_SPECS.get(dom)
            if not spec:
                continue
            rows = _extract_raw_sheet_rows(wb[s_name], spec)
            for r_info in rows:
                flds = r_info.get("fields", {})
                item, _, _ = _execute_domain_record(
                    dom, flds, repository, gateway, target_company_id,
                    employee_id_map, repo_emp_candidates, {}, {}, 1, muwaffaq=muwaffaq
                )
                if item:
                    summary[domain_bucket_map[dom]].append(item)
        return summary

    contract_sheet = None
    for name in wb.sheetnames:
        name_lower = name.strip().lower()
        if "contract" in name_lower or "عقد" in name_lower or "عقود" in name_lower:
            contract_sheet = wb[name]
            break

    if contract_sheet and contract_sheet.max_row >= 2:
        header_row = 1
        h_vals = [str(c.value or "").strip().lower() for c in contract_sheet[1]]
        if not any("wage" in h or "راتب" in h or "عقد" in h or "salary" in h for h in h_vals) and contract_sheet.max_row >= 2:
            header_row = 2
            h_vals = [str(c.value or "").strip().lower() for c in contract_sheet[2]]

        emp_col = None
        wage_col = None
        start_col = None
        end_col = None

        for c_idx, h in enumerate(h_vals, 1):
            if any(k in h for k in ["اسم", "name", "هوية", "إقامة", "iqama", "employee"]):
                if emp_col is None:
                    emp_col = c_idx
            elif any(k in h for k in ["راتب أساسي", "الراتب", "wage", "basic", "salary"]):
                wage_col = c_idx
            elif any(k in h for k in ["بداية", "start", "تاريخ بداية"]):
                start_col = c_idx
            elif any(k in h for k in ["نهاية", "end", "تاريخ نهاية"]):
                end_col = c_idx

        if wage_col:
            for r_idx in range(header_row + 1, contract_sheet.max_row + 1):
                raw_wage = contract_sheet.cell(row=r_idx, column=wage_col).value
                if raw_wage is None or str(raw_wage).strip() == "":
                    continue
                try:
                    wage_val = float(raw_wage)
                except (ValueError, TypeError):
                    continue

                emp_ident = str(contract_sheet.cell(row=r_idx, column=emp_col).value or "").strip() if emp_col else ""
                target_emp_id, _ = _resolve_employee_id_for_row(
                    emp_ident, "", employee_id_map, repo_emp_candidates, muwaffaq=muwaffaq
                )
                if target_emp_id:
                    try:
                        contract_payload: Dict[str, Any] = {
                            "name": f"عقد عمل - {emp_ident or target_emp_id}",
                            "employee_id": target_emp_id,
                            "wage": wage_val,
                            "state": "open",
                            "company_id": target_company_id,
                        }
                        if start_col:
                            s_val = contract_sheet.cell(row=r_idx, column=start_col).value
                            if s_val:
                                contract_payload["date_start"] = str(s_val).split("T")[0].split(" ")[0]
                        if end_col:
                            e_val = contract_sheet.cell(row=r_idx, column=end_col).value
                            if e_val:
                                contract_payload["date_end"] = str(e_val).split("T")[0].split(" ")[0]

                        c_id = gateway.create_record("hr.contract", contract_payload)
                        summary["contracts_created"].append({"id": c_id, "employee_id": target_emp_id, "wage": wage_val})
                    except Exception as e:
                        logger.debug(f"Could not create contract for employee {target_emp_id}: {e}")

    return summary


def _excel_name(value):
    return str(value or "").strip().casefold()


def _exact_excel_reference(value, records):
    name = _excel_name(value)
    if not name:
        return None
    matches = {ref["id"] for ref in records if type(ref.get("id")) is int and ref["id"] > 0
               and name in {_excel_name(ref.get("name")), _excel_name(ref.get("complete_name"))}}
    return next(iter(matches)) if len(matches) == 1 else None


_EXCEL_REFS = {
    "company_id": ("res.company", "companies"),
    "department_id": ("hr.department", "departments"),
    "job_id": ("hr.job", "jobs"),
    "employee_id": ("hr.employee", "employees"),
    "stage_id": ("hr.recruitment.stage", "stages"),
    "holiday_status_id": ("hr.leave.type", "leave_types"),
}
_EXCEL_ENTITIES = {
    "res.company": "منشأة", "hr.department": "قسم", "hr.job": "وظيفة",
    "hr.employee": "موظف", "hr.applicant": "طلب توظيف", "hr.contract": "عقد",
    "hr.payslip": "مسير", "hr.leave": "إجازة", "hr.attendance": "حضور",
    "hr.loan": "سلفة", "hr.appraisal": "تقييم",
}


def prepare_excel_writes(report, repository, company_id):
    """Freeze Excel write payloads and dependencies in the dry-run rows."""
    rows = report["rows"]
    snapshot = repository.get_live_reference_snapshot()
    jobs = [ref for ref in snapshot.get("jobs", [])
            if _m2o_id(ref.get("company_id")) in (None, company_id)]
    departments = [ref for ref in snapshot.get("departments", [])
                   if _m2o_id(ref.get("company_id")) in (None, company_id)]
    company_names = {_excel_name(ref.get("name")) for ref in snapshot.get("companies", []) if ref.get("id") == company_id}
    stage_names = {
        "معتمد ومباشر": "contract signed", "عقد موقع": "contract signed",
        "عرض عمل مرسل": "contract proposal", "عرض عمل": "contract proposal",
        "مقابلة مجدولة": "first interview", "مقابلة أولى": "first interview",
        "مقابلة ثانية": "second interview", "مقبول مبدئياً": "qualification",
        "تأهيل": "qualification", "جديد": "new",
    }
    stages = repository.get_recruitment_stages() if any(
        row["domain"] == "recruitment" and row["fields"].get("status", {}).get("value") for row in rows
    ) else []
    leave_types = repository.get_leave_types() if any(row["domain"] == "timeoff" for row in rows) else []
    planned_refs = {}
    reference_names = {
        key: {ref["id"]: ref.get("name") for ref in records}
        for key, records in (("departments", departments), ("jobs", jobs), ("stages", stages), ("leave_types", leave_types))
    }

    for row in rows:
        if row["final_status"] != "accepted":
            continue
        fields = {key: spec["value"] for key, spec in row["fields"].items()}
        domain = row["domain"]
        resolved = row["resolved_ids"]
        key = row["row_hash"]
        steps = []
        reasons = []

        def add(model, values, name, step_id):
            labels = {}
            for field in values.keys() & _EXCEL_REFS.keys():
                bucket = _EXCEL_REFS[field][1]
                if type(values[field]) is int and (label := reference_names.get(bucket, {}).get(values[field])):
                    labels[field] = label
            steps.append({"id": step_id, "model": model, "values": values, "name": name, "reference_names": labels})
            label = _EXCEL_ENTITIES[model]
            links = ", ".join(f"#{value}" if type(value) is int else str(value["step"]).split(":")[-1]
                              for field, value in values.items() if field in _EXCEL_REFS)
            reasons.append(f"إنشاء {label}: {name}" + (f" · المراجع المعتمدة {links}" if links else ""))
            return {"step": step_id}

        def reference(model, value, matched_id):
            if matched_id:
                return matched_id
            if not value:
                return None
            ref_key = (model, _excel_name(value))
            if ref_key in planned_refs:
                return planned_refs[ref_key]
            ref = add(model, {"name": value, "company_id": company_id}, value, f"{key}:{model}")
            planned_refs[ref_key] = ref
            return ref

        try:
            if domain == "company":
                name = str(fields.get("name_ar") or fields.get("name_en") or fields.get("name") or "").strip()
                if not name:
                    raise ValueError("اسم المنشأة مطلوب.")
                matched = resolved.get("company_id")
                if matched == company_id:
                    reasons.append(f"استخدام المنشأة المعتمدة #{company_id} دون كتابة.")
                elif matched is None:
                    add("res.company", {"name": name}, name, f"{key}:company")
                else:
                    raise ValueError("المنشأة ليست ضمن نطاق هذا الفحص.")
            elif domain in ("employee", "recruitment"):
                company_name = _excel_name(fields.get("company"))
                if (domain == "employee" and company_name and company_name not in company_names
                        and (resolved.get("company_id") != company_id
                             or "default_company_fallback" in row.get("parser_warnings", []))):
                    raise ValueError("يجب اختيار منشأة الموظف القائمة أو تأسيسها أولاً ثم إعادة الفحص لها.")
                if domain == "employee" and resolved.get("company_id") not in (None, company_id):
                    raise ValueError("منشأة الموظف تختلف عن المنشأة المعتمدة.")
                title = str(fields.get("job_title") or fields.get("job") or "").strip()
                department = str(fields.get("department") or fields.get("dept") or "").strip()
                # Bind existing records from this scoped snapshot. A planned create must
                # be explicit even when the same label appears in a later row.
                job_id = reference("hr.job", title, resolved.get("job_id") if any(
                    ref["id"] == resolved.get("job_id") for ref in jobs
                ) else _exact_excel_reference(title, jobs))
                dept_id = reference("hr.department", department, resolved.get("department_id") if any(
                    ref["id"] == resolved.get("department_id") for ref in departments
                ) else _exact_excel_reference(department, departments))
                name = str(fields.get("name") or fields.get("name_en") or "").strip()
                if not name:
                    raise ValueError("الاسم مطلوب للإنشاء.")
                if domain == "employee":
                    values = {"name": name, "company_id": company_id}
                    for dest, val in {
                        "work_email": fields.get("work_email") or fields.get("email"),
                        "mobile_phone": fields.get("mobile_phone") or fields.get("phone"),
                        "job_title": title,
                        "identification_id": fields.get("id_number") or fields.get("iqama"),
                        "birthday": _normalize_iso_date(fields.get("birthday")),
                        "gender": {"male": "male", "ذكر": "male", "m": "male", "female": "female",
                                   "أنثى": "female", "انثى": "female", "f": "female"}.get(_excel_name(fields.get("gender"))),
                        "job_id": job_id, "department_id": dept_id,
                    }.items():
                        if val:
                            values[dest] = val
                    add("hr.employee", values, name, f"{key}:employee")
                else:
                    if not title:
                        raise ValueError("المسمى الوظيفي مطلوب لإنشاء طلب التوظيف.")
                    status = str(fields.get("status") or "").strip()
                    stage_id = _exact_excel_reference(stage_names.get(status, status), stages) if status else None
                    if status and not stage_id:
                        raise ValueError("مرحلة التوظيف المحددة غير متاحة أو غير فريدة.")
                    if not status:
                        reasons.append("لم تُحدَّد مرحلة. يستخدم Odoo مرحلته الافتراضية عند الإنشاء.")
                    item, _, error = _execute_domain_record(
                        domain, fields, None, None, company_id, {}, {}, {}, {}, 0,
                        pinned={"job_id": job_id, "department_id": dept_id, "stage_id": stage_id},
                    )
                    if error or item is None:
                        raise ValueError(error)
                    add(item["model"], item["values"], name, f"{key}:{domain}")
            else:
                employee = resolved.get("employee_match_id")
                if isinstance(employee, str) and employee.startswith("pending_emp_"):
                    employee = {"step": employee.removeprefix("pending_emp_") + ":employee"}
                if not employee:
                    raise ValueError("يلزم تثبيت الموظف في المعاينة.")
                leave_id = 0
                if domain == "timeoff":
                    leave_id = _exact_excel_reference(fields.get("leave_type") or "إجازة سنوية", leave_types)
                    if not leave_id:
                        raise ValueError("نوع الإجازة المحدد غير متاح أو غير فريد.")
                item, _, error = _execute_domain_record(
                    domain, fields, None, None, company_id, {}, {}, {}, {}, leave_id,
                    pinned={"employee_id": employee},
                )
                if error or item is None:
                    raise ValueError(error)
                add(item["model"], item["values"], row["display_name"], f"{key}:{domain}")
        except ValueError as exc:
            # Do not let a rejected row become the producer of a dependent write.
            for step in steps:
                model = step["model"]
                if model in ("hr.job", "hr.department"):
                    planned_refs.pop((model, _excel_name(step["name"])), None)
            row.update(final_status="rejected", failure_code="excel_preview_target_unresolved")
            row["reasons"].append(str(exc))
        else:
            row["approved_writes"] = steps
            row["reasons"].extend(reasons)

    from collections import Counter

    report["summary"]["status_counts"] = dict(Counter(row["final_status"] for row in rows))
    for sheet in report["summary"].get("sheets_processed", []):
        counts = Counter(row["final_status"] for row in rows if row["sheet_name"] == sheet["sheet_name"])
        sheet.update(accepted=counts["accepted"], rejected=counts["rejected"])


def _verify_excel_writes(accepted_rows, repository, company_id):
    """Verify IDs from the preview without resolving labels to new records."""
    from odoo_write_gateway import ALLOWED_WRITE_MODELS, SAFE_WRITE_FIELDS

    if type(company_id) is not int or company_id < 1:
        raise WriterAbort(ABORT_INVALID_COMPANY_ID, "A template report requires a pinned company.")
    references = {}
    planned_names = {}
    producers = {}
    for row in accepted_rows:
        steps = row.get("approved_writes")
        if not isinstance(steps, list) or (not steps and (row.get("domain") != "company"
                or row.get("resolved_ids", {}).get("company_id") != company_id)):
            raise WriterAbort(ABORT_APPROVAL_REPORT_MISMATCH, "The report lacks approved write steps. Create a new preview.")
        for step in steps:
            key, model, values = step["id"], step["model"], step["values"]
            if (key in producers or model not in _EXCEL_ENTITIES or model not in ALLOWED_WRITE_MODELS
                    or values.keys() - SAFE_WRITE_FIELDS):
                raise WriterAbort(ABORT_APPROVAL_REPORT_MISMATCH, "An approved write step is invalid.")
            for field in values.keys() & _EXCEL_REFS.keys():
                ref = values[field]
                ref_model, bucket = _EXCEL_REFS[field]
                if field == "company_id" and (type(ref) is not int or ref != company_id):
                    raise WriterAbort(ABORT_ENVIRONMENT_MISMATCH, "Write target differs from the approved company.")
                if type(ref) is int and ref > 0:
                    references.setdefault(bucket, {})[ref] = step.get("reference_names", {}).get(field)
                elif not isinstance(ref, dict) or set(ref) != {"step"} or producers.get(ref["step"]) != ref_model:
                    raise WriterAbort(ABORT_APPROVAL_REPORT_MISMATCH, "An approved dependency is missing.")
            producers[key] = model
            if model in ("hr.department", "hr.job", "res.company"):
                _, bucket = next(ref for ref in _EXCEL_REFS.values() if ref[0] == model)
                planned_names.setdefault(bucket, set()).add(_excel_name(values["name"]))

    needs_snapshot = bool((references.keys() | planned_names.keys()) & {"companies", "departments", "jobs"})
    snapshot = repository.get_live_reference_snapshot() if needs_snapshot else {}
    if "stages" in references:
        snapshot["stages"] = repository.get_recruitment_stages()
    if "leave_types" in references:
        snapshot["leave_types"] = repository.get_leave_types()
    if "employees" in references:
        snapshot["employees"] = [
            record for employee_id in sorted(references["employees"])
            if (record := repository.get_employee(employee_id)) and _m2o_id(record.get("company_id")) == company_id
        ]
    for bucket, expected in references.items():
        existing = {ref["id"]: ref.get("name") for ref in snapshot.get(bucket, [])
                    if bucket not in ("departments", "jobs")
                    or _m2o_id(ref.get("company_id")) in (None, company_id)}
        if any(ref_id not in existing or (name is not None and existing[ref_id] != name)
               for ref_id, name in expected.items()):
            raise WriterAbort(ABORT_APPROVAL_REPORT_MISMATCH, "An approved reference changed or is unavailable. Create a new preview.")
    for bucket, names in planned_names.items():
        if any(_excel_name(record.get("name")) in names for record in snapshot.get(bucket, [])):
            raise WriterAbort(ABORT_APPROVAL_REPORT_MISMATCH, "A record planned for creation already exists. Create a new preview.")


def execute_master_onboarding_sheets(
    input_path: Optional[Path],
    accepted_rows: List[Dict[str, Any]],
    repository: Any,
    gateway: Any,
    target_company_id: int,
    event_emitter: Any = None,
    operation_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Replay only approved operations, with the same executor for modular and master files."""
    _verify_excel_writes(accepted_rows, repository, target_company_id)
    result: Dict[str, Any] = {
        "created_count": 0, "failed_count": 0, "uncertain_count": 0,
        "created_items": [], "failed_rows": [], "write_issues": [],
        "sheets_execution_summary": {}, "reused_count": 0,
    }
    produced = {}
    for row in accepted_rows:
        sheet = row["sheet_name"]
        domain = row["domain"]
        summaries = result["sheets_execution_summary"]
        if sheet not in summaries:
            summaries[sheet] = {"domain": domain, "created": 0, "failed": 0, "items": []}
            if event_emitter and operation_id:
                event_emitter.emit_event(operation_id=operation_id, agent="katib",
                                         event_type="sheet_execution_started", action=f"execute_sheet_{domain}",
                                         description_ar=f"كاتب ينفّذ الخطوات المعتمدة في ورقة «{sheet}».")
        bucket = summaries[sheet]
        if not row["approved_writes"]:
            result["reused_count"] += 1
            continue
        for step in row["approved_writes"]:
            model, key = step["model"], step["id"]
            issue = {"row": row["excel_row_number"], "model": model}
            try:
                check_execution()
                values = {
                    field: produced[val["step"]] if field in _EXCEL_REFS and isinstance(val, dict) else val
                    for field, val in step["values"].items()
                }
            except KeyError:
                result["write_issues"].append({**issue, "status": "dependency_failed"})
                result["failed_count"] += 1
                bucket["failed"] += 1
                break
            except ExecutionStopped as exc:
                result["stopped"] = exc
                return result

            try:
                if model == "hr.employee":
                    record_id = gateway.create_employee(values)
                else:
                    record_id = gateway.create_record(model, values)
            except ExecutionStopped as exc:
                result["stopped"] = exc
                return result
            except (Fault, EnvironmentGuardError) as exc:
                result["write_issues"].append({**issue, "status": "rejected" if isinstance(exc, Fault) else "not_sent"})
                result["failed_count"] += 1
                bucket["failed"] += 1
                result["failed_rows"].append(f"تعذّر إنشاء {_EXCEL_ENTITIES[model]} في الصف {row.get('excel_row_number')}.")
                break
            except Exception:
                # An unexpected write error is not proof of rejection. Never replay it.
                result["write_issues"].append({**issue, "status": "inconclusive"})
                result["uncertain_count"] += 1
                return result

            if type(record_id) is not int or record_id < 1:
                result["write_issues"].append({**issue, "status": "inconclusive"})
                result["uncertain_count"] += 1
                return result
            expected = {"id": record_id, **values}
            item = {"domain": domain, "model": model, "id": record_id, "name": step["name"]}
            result["created_items"].append(item)
            bucket["items"].append(item)
            try:
                evidence = verify_odoo_readback(
                    lambda: gateway.read_record(model, record_id, list(expected)), expected,
                )
            except ExecutionStopped as exc:
                result["stopped"] = exc
                return result
            item.update(evidence)
            if evidence["readback_verified"] is None:
                result["uncertain_count"] += 1
                result["write_issues"].append({**issue, "status": "readback_unavailable"})
                return result
            if evidence["readback_verified"] is False:
                result["failed_count"] += 1
                bucket["failed"] += 1
                result["write_issues"].append({**issue, "status": "readback_mismatch"})
                break
            produced[key] = record_id
        else:
            result["created_count"] += 1
            bucket["created"] += 1
    return result


@execution_scope()
def run_writer(
    input_xlsx_path,
    report_path,
    approval_path,
    output_dir,
    repository,
    gateway,
    company_id: int,
    max_rows: int = DEFAULT_MAX_ROWS,
    parse_fn: Optional[Callable[[str], Dict[str, Any]]] = None,
    validator_factory: Optional[Callable[[Any], Any]] = None,
    os_user: Optional[str] = None,
    read_retries: int = DEFAULT_READ_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
    *,
    _claimed_report: Optional[Path] = None,
) -> Dict[str, Any]:
    if not isinstance(company_id, int) or isinstance(company_id, bool) or company_id <= 0:
        raise WriterAbort(
            ABORT_INVALID_COMPANY_ID,
            f"company_id must be a positive integer, got: {company_id!r}",
        )
    if parse_fn is None:
        from parser import parse_xlsx as parse_fn
    if validator_factory is None:
        from validator import Validator as validator_factory

    input_path = Path(input_xlsx_path)
    if not input_path.exists():
        samples_cand = Path("samples") / input_path.name
        if samples_cand.exists():
            input_path = samples_cand

    try:
        approval = Approval.load(approval_path)
    except ApprovalExpiredError as exc:
        raise WriterAbort(ABORT_APPROVAL_EXPIRED, str(exc)) from exc
    except ApprovalAlreadyConsumedError as exc:
        raise WriterAbort(ABORT_APPROVAL_CONSUMED, str(exc)) from exc
    except (ApprovalSchemaError, ValueError, OSError) as exc:
        raise WriterAbort(ABORT_APPROVAL_INVALID, str(exc)) from exc
    try:
        report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise WriterAbort(ABORT_REPORT_UNREADABLE, str(exc)) from exc
    try:
        validate_approval_against_report(approval, report, require_report_hash=True)
    except ApprovalReportMismatchError as exc:
        raise WriterAbort(ABORT_APPROVAL_REPORT_MISMATCH, str(exc)) from exc

    if input_path.name != approval.source_file_name:
        raise WriterAbort(
            ABORT_SOURCE_FILE_NAME_MISMATCH,
            f"input file {input_path.name!r} != approved file {approval.source_file_name!r}",
        )

    hashes = approval.approved_row_hashes
    if not hashes:
        raise WriterAbort(ABORT_NO_APPROVED_ROWS, "approval lists no rows.")
    if len(set(hashes)) != len(hashes):
        raise WriterAbort(ABORT_DUPLICATE_APPROVED_HASH, "approved_row_hashes contains repeated values.")
    if len(hashes) > max_rows:
        raise WriterAbort(ABORT_TOO_MANY_ROWS, f"{len(hashes)} approved rows exceed max_rows={max_rows}.")

    try:
        from parser import check_xlsx_size

        if input_path.is_file():
            check_xlsx_size(input_path.stat().st_size)
        parsed = parse_fn(str(input_path))
    except Exception as exc:
        raise WriterAbort(
            ABORT_SOURCE_UNREADABLE,
            f"{type(exc).__name__}: {exc}",
        ) from exc
    report_header = report.get("header", {})
    if (not input_path.is_file()
            or hashlib.sha256(input_path.read_bytes()).hexdigest() != report_header.get("source_hash")
            or parsed.get("source_hash") != report_header.get("source_hash")
            or parsed.get("run_id") != report_header.get("run_id")):
        raise WriterAbort(ABORT_SOURCE_CHANGED, "re-parsed file does not match the dry-run report.")

    from odoo_readonly_repository import approval_connection_identity
    from odoo_config_manager import OdooExecutionScope, current_odoo_scope

    identity = report_header.get("odoo_connection_identity")
    scope = current_odoo_scope()
    if (
        not isinstance(identity, str) or not identity
        or type(report_header.get("target_company_id")) is not int
        or report_header["target_company_id"] != company_id
        or approval_connection_identity(repository) != identity
        or (scope is not None and (scope.identity != identity or scope.company_id != company_id))
        or (getattr(repository, "company_id", company_id) != company_id)
    ):
        raise WriterAbort(ABORT_ENVIRONMENT_MISMATCH, "The dry-run report and repository must prove the same connection and company.")
    if report_header.get("template_type") not in (None, "legacy_employee"):
        raise WriterAbort(ABORT_APPROVAL_REPORT_MISMATCH, "This report requires the approved template import entry point.")

    repo_info = retry_call(repository.get_session_info, max_attempts=read_retries, sleep_fn=sleep_fn)
    gateway_info = gateway.get_session_info()
    gateway_target = OdooExecutionScope(getattr(repository, "_connection_id", "default"), {
        "url": _norm_url(gateway_info.get("odoo_url")),
        "db": gateway_info.get("odoo_db"),
        "username": gateway_info.get("login"),
    })
    if (
        gateway_target.identity != identity or type(repo_info.get("uid")) is not int
        or repo_info["uid"] != gateway_info.get("uid") or repo_info["uid"] != report_header.get("uid")
        or report_header.get("odoo_db") != repo_info.get("odoo_db")
        or _norm_url(report_header.get("odoo_url")) != _norm_url(repo_info.get("odoo_url"))
    ):
        raise WriterAbort(ABORT_ENVIRONMENT_MISMATCH, "The write gateway account differs from the approved preview.")

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        log = _ResultsLog(output_dir / f"writer_results_{approval.run_id}.jsonl")
    except FileExistsError as exc:
        raise WriterAbort(ABORT_RESULTS_FILE_EXISTS, f"{exc.filename} already exists; refusing to re-run.") from exc

    try:
        if _claimed_report is None:
            claim_report_execution(Path(report_path))
        elif _claimed_report != Path(report_path).resolve().with_name(".approval-execution"):
            raise WriterAbort(ABORT_APPROVAL_INVALID, "Report claim does not belong to this report.")
    except ApprovalAlreadyConsumedError as exc:
        raise WriterAbort(ABORT_APPROVAL_CONSUMED, str(exc)) from exc

    # The legacy employee report does not approve rows in other workbook sheets.
    pre_summary = {"company_id": company_id, "company_created": None,
                   "departments_created": [], "jobs_created": []}

    parsed_rows = parsed["rows"]
    by_hash: Dict[str, List[Dict[str, Any]]] = {}
    by_number: Dict[int, Dict[str, Any]] = {}
    for prow in parsed_rows:
        by_hash.setdefault(prow["row_hash"], []).append(prow)
        by_number[prow["excel_row_number"]] = prow
    report_by_hash = {r["row_hash"]: r for r in report.get("rows", [])}

    early: List[Dict[str, Any]] = []
    queue: List[Any] = []
    for h in hashes:
        rep = report_by_hash[h]
        number = rep.get("excel_row_number")
        matches = by_hash.get(h, [])
        if len(matches) > 1:
            early.append(_row_record(number, h, STATUS_FAILED, ROW_HASH_AMBIGUOUS,
                                     [f"{len(matches)} rows in the file share this row_hash."]))
        elif len(matches) == 1:
            queue.append((matches[0]["excel_row_number"], h, matches[0], rep))
        elif number in by_number:
            early.append(_row_record(number, h, STATUS_FAILED, ROW_HASH_CHANGED,
                                     [f"Row {number} exists but its content changed since the dry-run."]))
        else:
            early.append(_row_record(number, h, STATUS_FAILED, ROW_NOT_FOUND,
                                     ["Approved row is absent from the re-parsed file."]))
    queue.sort(key=lambda item: item[0])

    approved_set = set(hashes)
    header = {
        "record_type": "header",
        "run_id": approval.run_id,
        "source_hash": approval.source_hash,
        "source_file_name": approval.source_file_name,
        "approved_by": approval.approved_by,
        "approved_at": approval.approved_at,
        "target_company_id": company_id,
        "odoo_url": gateway_info.get("odoo_url"),
        "odoo_db": gateway_info.get("odoo_db"),
        "uid": gateway_info.get("uid"),
        "version": gateway_info.get("server_version"),
        "executed_by_os_user": os_user or _safe_os_user(),
        "executed_at": _utc_now(),
        "max_rows": max_rows,
        "approved_count": len(hashes),
        "not_approved_rows": sum(1 for r in parsed_rows if r["row_hash"] not in approved_set),
    }

    from seraj_session_manager import current_session_owner

    owner = current_session_owner()
    if owner and scope is not None:
        header.update(
            session_owner=owner, session_target=scope.target_identity,
            connection_id=scope.connection_id, company_id=scope.company_id,
        )

    rows_out: List[Dict[str, Any]] = []
    try:
        log.append(header)
        for record in early:
            log.append(record)
            rows_out.append(record)

        employee_id_map: Dict[str, int] = {}
        stop = False
        for number, h, prow, rep in queue:
            if stop:
                record = _row_record(number, h, STATUS_NOT_ATTEMPTED, ROW_STOPPED,
                                     ["Run stopped after an earlier uncertain or blocked create."])
            else:
                record, stop = _attempt_row(
                    prow,
                    rep,
                    repository,
                    gateway,
                    validator_factory,
                    log,
                    company_id,
                    read_retries=read_retries,
                    sleep_fn=sleep_fn,
                    pre_summary=pre_summary,
                )
            if record.get("status") == STATUS_CREATED and record.get("odoo_employee_id"):
                emp_id = record["odoo_employee_id"]
                prow_f = prow.get("fields", {})
                nm = prow_f.get("name", {}).get("value")
                em = prow_f.get("work_email", {}).get("value")
                id_num = prow_f.get("identification_id", {}).get("value")
                if nm:
                    employee_id_map[str(nm).strip()] = emp_id
                    employee_id_map[str(nm).strip().lower()] = emp_id
                if em:
                    employee_id_map[str(em).strip()] = emp_id
                    employee_id_map[str(em).strip().lower()] = emp_id
                if id_num:
                    employee_id_map[str(id_num).strip()] = emp_id
            log.append(record)
            rows_out.append(record)

        # تأسيس المتطلبات اللاحقة (العقود والبدلات وسجلات الـ HR التخصصية) بعد إنشاء الموظفين
        post_summary = {}

        counts: Dict[str, int] = {}
        for record in rows_out:
            counts[record["status"]] = counts.get(record["status"], 0) + 1
        footer = {
            "record_type": "footer",
            "status_counts": counts,
            "execution_status": writer_execution_status(rows_out),
            "finished_at": _utc_now(),
            "onboarding_summary": {**pre_summary, **post_summary},
        }
        log.append(footer)
    finally:
        log.close()

    return {
        "results_path": str(log.path),
        "header": header,
        "rows": rows_out,
        "footer": footer,
        "onboarding_summary": {**pre_summary, **post_summary},
    }


def _safe_os_user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return "unknown"


@execution_scope()
def main(argv: Optional[List[str]] = None) -> int:
    parser_ = argparse.ArgumentParser(description="Create approved employees in a test Odoo database.")
    parser_.add_argument("--input", required=True)
    parser_.add_argument("--report", required=True)
    parser_.add_argument("--approval", required=True)
    parser_.add_argument("--output-dir", required=True)
    parser_.add_argument(
        "--company-id",
        type=int,
        required=True,
        help="Target company ID for Odoo context and row validation.",
    )
    parser_.add_argument("--max-rows", type=int, default=DEFAULT_MAX_ROWS)
    args = parser_.parse_args(argv)

    from odoo_config_manager import OdooExecutionScope, use_odoo_scope
    from odoo_readonly_repository import CompanyScopedReadonlyRepository
    from odoo_write_gateway import OdooWriteGateway

    try:
        config = {"url": _norm_url(os.environ["ODOO_URL"]), "db": os.environ["ODOO_DB"],
                  "username": os.environ["ODOO_USERNAME"], "api_key": os.environ["ODOO_API_KEY"]}
        scope = OdooExecutionScope("default", config, args.company_id)
        with use_odoo_scope(scope):
            gateway = OdooWriteGateway(config["url"], config["db"], config["username"], config["api_key"])
            repository = CompanyScopedReadonlyRepository(args.company_id, **config)
            result = run_writer(
                args.input, args.report, args.approval, args.output_dir,
                repository, gateway, company_id=args.company_id, max_rows=args.max_rows,
            )
    except KeyError as exc:
        print(f"ABORT: missing environment variable {exc}", file=sys.stderr)
        return 2
    except (WriterAbort, EnvironmentGuardError) as exc:
        print(f"ABORT: {exc}", file=sys.stderr)
        return 2

    print(f"Results: {result['results_path']}")
    print(f"Status counts: {result['footer']['status_counts']}")
    return 0 if result["footer"]["execution_status"] == "completed" else 1


if __name__ == "__main__":
    sys.exit(main())