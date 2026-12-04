from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Tuple
from zipfile import ZipFile

from openpyxl import load_workbook

from normalization import (
    clean_value_text, to_text_preserve, normalize_header, normalize_date_text,
    email_match_key, name_match_key, reference_match_key, phone_match_key,
)
from cleaning import clean_field

MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB (كان 2 MB)
MAX_ROWS = 10000  # 10,000 صف (كان 1,000)
REQUIRED_SHEET = "Employees"  # fallback - الآن يدعم أي sheet
REQUIRED_HEADERS = ["name", "work_email", "work_phone", "mobile_phone", "job_title", "company", "department", "job"]
OPTIONAL_HEADERS = ["hiring_date"]
ALL_HEADERS = REQUIRED_HEADERS + OPTIONAL_HEADERS
PHONE_HEADERS = {"work_phone", "mobile_phone"}

# Values of the example row shipped in the modular Employees template
# (scripts/generate_all_hr_templates.py). Matched EXACTLY so a real employee
# whose name merely contains "عبدالله" is never skipped.
TEMPLATE_EXAMPLE_ID = "1088776655"
TEMPLATE_EXAMPLE_NAME = "عبدالله بن محمد الغامدي"

# Example row (row 2, header on row 1) of the official Employees template written by
# generate_employee_template.py. Skipped only when BOTH values match exactly, so an edited
# row (or a real employee with the same name but another e-mail) is never dropped.
OFFICIAL_TEMPLATE_EXAMPLE_NAME = "أحمد محمد العتيبي"
OFFICIAL_TEMPLATE_EXAMPLE_EMAIL = "ahmed@company.com"


# Canonical mapping of Arabic, English, and bilingual column headers.
# Specific variants (e.g. English name, company en) MUST appear before generic ones.
HEADER_MAPPING_RULES = [
    # Explicit secondary / English columns
    ("اسم الموظف بالانجليزي", "name_en"),
    ("اسم الموظف بالإنجليزي", "name_en"),
    ("اسم الموظف باللغة الإنجليزية", "name_en"),
    ("اسم الموظف باللغة الانجليزية", "name_en"),
    ("الاسم بالإنجليزي", "name_en"),
    ("الاسم بالانجليزي", "name_en"),
    ("employee name en", "name_en"),
    ("employee name (english)", "name_en"),
    ("employee english name", "name_en"),
    ("name en", "name_en"),
    ("name_en", "name_en"),
    ("المنشأة بالإنجليزي", "company_en"),
    ("الشركة بالإنجليزي", "company_en"),
    ("company en", "company_en"),
    ("company_en", "company_en"),
    ("المسمى الوظيفي بالإنجليزي", "job_title_en"),
    ("المسمى الوظيفي بالانجليزي", "job_title_en"),
    ("الوظيفة بالإنجليزي", "job_title_en"),
    ("job title en", "job_title_en"),
    ("job_title_en", "job_title_en"),
    ("القسم بالإنجليزي", "department_en"),
    ("department en", "department_en"),
    ("department_en", "department_en"),

    # National ID / Iqama
    ("رقم الهوية الوطنية / الإقامة (10 أرقام)", "national_id"),
    ("رقم الهوية الوطنية / الإقامة", "national_id"),
    ("رقم الهوية الوطنية / الاقامة", "national_id"),
    ("الهوية الوطنية / الإقامة", "national_id"),
    ("رقم الهوية الوطنية", "national_id"),
    ("الهوية الوطنية", "national_id"),
    ("رقم الهوية", "national_id"),
    ("رقم الإقامة", "national_id"),
    ("رقم الاقامة", "national_id"),
    ("الهوية / الإقامة", "national_id"),
    ("national id", "national_id"),
    ("national_id", "national_id"),
    ("iqama", "national_id"),

    # Employee Name (Arabic & Bilingual & General)
    ("اسم الموظف الكامل بالعربي", "name"),
    ("اسم الموظف بالعربي", "name"),
    ("اسم الموظف الكامل", "name"),
    ("اسم الموظف / employee name", "name"),
    ("الاسم الكامل / full name", "name"),
    ("الاسم / name", "name"),
    ("اسم الموظف", "name"),
    ("الاسم الكامل", "name"),
    ("employee name", "name"),
    ("employee full name", "name"),
    ("full name", "name"),
    ("name", "name"),

    # Email
    ("البريد الإلكتروني للعمل", "work_email"),
    ("البريد الالكتروني للعمل", "work_email"),
    ("البريد الإلكتروني / work email", "work_email"),
    ("البريد الالكتروني / work email", "work_email"),
    ("البريد الإلكتروني / email", "work_email"),
    ("البريد الالكتروني / email", "work_email"),
    ("البريد / email", "work_email"),
    ("البريد الإلكتروني", "work_email"),
    ("البريد الالكتروني", "work_email"),
    ("بريد العمل", "work_email"),
    ("work email", "work_email"),
    ("work_email", "work_email"),
    ("email", "work_email"),

    # Phone numbers
    ("هاتف العمل / work phone", "work_phone"),
    ("هاتف العمل", "work_phone"),
    ("work phone", "work_phone"),
    ("work_phone", "work_phone"),
    ("رقم الجوال (05xxxxxxxx)", "mobile_phone"),
    ("رقم الجوال / mobile phone", "mobile_phone"),
    ("رقم الجوال / mobile", "mobile_phone"),
    ("الجوال / mobile", "mobile_phone"),
    ("رقم الجوال", "mobile_phone"),
    ("رقم الهاتف المحمول", "mobile_phone"),
    ("الجوال", "mobile_phone"),
    ("mobile phone", "mobile_phone"),
    ("mobile_phone", "mobile_phone"),
    ("mobile", "mobile_phone"),
    ("phone", "work_phone"),

    # Job Title / Job
    ("المسمى الوظيفي / job title", "job_title"),
    ("المسمى الوظيفي / job", "job_title"),
    ("الوظيفة / job title", "job_title"),
    ("الوظيفة / job", "job"),
    ("المسمى الوظيفي", "job_title"),
    ("مسمى الوظيفة", "job_title"),
    ("الوظيفة", "job"),
    ("job title", "job_title"),
    ("job_title", "job_title"),
    ("job", "job"),

    # Company
    ("المنشأة التابع لها", "company"),
    ("المنشأة / company", "company"),
    ("الشركة / company", "company"),
    ("اسم المنشأة", "company"),
    ("اسم الشركة", "company"),
    ("المنشأة", "company"),
    ("المنشاه", "company"),
    ("الشركة", "company"),
    ("الشركه", "company"),
    ("company", "company"),

    # Department
    ("القسم / الإدارة", "department"),
    ("القسم / الادارة", "department"),
    ("القسم / department", "department"),
    ("الإدارة / department", "department"),
    ("الادارة / department", "department"),
    ("اسم القسم", "department"),
    ("اسم الإدارة", "department"),
    ("القسم", "department"),
    ("الإدارة", "department"),
    ("الادارة", "department"),
    ("department", "department"),

    # Hiring Date
    ("تاريخ المباشرة / hiring date", "hiring_date"),
    ("تاريخ المباشرة / hire date", "hiring_date"),
    ("تاريخ التعيين / hiring date", "hiring_date"),
    ("تاريخ التعيين / hire date", "hiring_date"),
    ("تاريخ المباشرة", "hiring_date"),
    ("تاريخ التعيين", "hiring_date"),
    ("تاريخ الالتحاق", "hiring_date"),
    ("تاريخ بدء العمل", "hiring_date"),
    ("hiring date", "hiring_date"),
    ("hiring_date", "hiring_date"),
    ("hire date", "hiring_date"),
    ("hire_date", "hiring_date"),
    ("joining date", "hiring_date"),
    ("joining_date", "hiring_date"),
]


class ParserError(Exception):
    pass


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_run_id(source_hash: str) -> str:
    return source_hash[:16]


def row_hash(normalized: Dict[str, Dict[str, Any]]) -> str:
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _match_key_for(header: str, value_text: str):
    if header == "work_email":
        return email_match_key(value_text)
    if header in PHONE_HEADERS:
        return phone_match_key(value_text)
    if header == "name":
        return name_match_key(value_text)
    return reference_match_key(value_text)


def _xlsx_has_formulas_or_merged_or_hidden(path: Path):
    warnings = []
    with ZipFile(path, "r") as zf:
        workbook_xml = zf.read("xl/workbook.xml").decode("utf-8", errors="ignore")
        if 'state="hidden"' in workbook_xml:
            warnings.append("hidden_sheet_present")
    wb = load_workbook(path, data_only=False)
    for ws in wb.worksheets:
        if ws.merged_cells.ranges:
            warnings.append(f"merged_cells:{ws.title}")
        hidden_rows = [idx for idx, dim in ws.row_dimensions.items() if getattr(dim, "hidden", False)]
        if hidden_rows:
            warnings.append(f"hidden_rows:{ws.title}:{','.join(map(str, hidden_rows[:20]))}")
        for row in ws.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and cell.value.startswith("="):
                    warnings.append(f"formula_present:{ws.title}:{cell.coordinate}")
                    return sorted(set(warnings))
    return sorted(set(warnings))


def check_xlsx_size(size: int) -> None:
    if size > MAX_FILE_SIZE_BYTES:
        raise ParserError("file_too_large")


def xlsx_size_limit_message() -> str:
    return f"حجم الملف يتجاوز الحد الأقصى المسموح به ({MAX_FILE_SIZE_BYTES} بايت)."


def parse_xlsx(file_path: str) -> Dict[str, Any]:
    path = Path(file_path)
    if path.suffix.lower() != ".xlsx":
        raise ParserError("only_xlsx_supported")
    if not path.exists():
        raise ParserError("file_not_found")
    size = path.stat().st_size
    check_xlsx_size(size)

    source_hash = sha256_bytes(path.read_bytes())
    run_id = make_run_id(source_hash)

    workbook = load_workbook(path, data_only=True)
    warnings = _xlsx_has_formulas_or_merged_or_hidden(path)

    target_sheet = REQUIRED_SHEET
    if target_sheet not in workbook.sheetnames:
        # Check for alternative data sheet (استبعاد كافة أوراق التعليمات والمراجع بكل أشكالها)
        def _is_aux_sheet(s_name: str) -> bool:
            clean = s_name.strip().lower()
            return any(k in clean for k in ("instruction", "تعليمات", "reference", "مراجع", "دليل")) or clean.startswith("0_")

        candidates = [s for s in workbook.sheetnames if not _is_aux_sheet(s)]
        emp_cand = [s for s in candidates if any(k in s.lower() for k in ("employee", "موظف", "الموظفين", "الموظفون", "2_employees"))]
        if emp_cand:
            target_sheet = emp_cand[0]
        elif candidates:
            target_sheet = candidates[0]
        else:
            raise ParserError("missing_employees_sheet")

    ws = workbook[target_sheet]
    if ws.max_row - 1 > MAX_ROWS:
        raise ParserError("too_many_rows")

    header_row_idx = 1
    row1_non_empty = [c.value for c in ws[1] if c.value is not None]
    if len(row1_non_empty) <= 2 and ws.max_row >= 2:
        row2_non_empty = [c.value for c in ws[2] if c.value is not None]
        if len(row2_non_empty) >= 3:
            header_row_idx = 2

    header_cells = [cell.value for cell in ws[header_row_idx]]
    # Strip trailing empty/None/whitespace/unnamed headers
    while header_cells and (
        header_cells[-1] is None
        or str(header_cells[-1]).strip() == ""
        or str(header_cells[-1]).strip().lower().startswith("unnamed:")
    ):
        header_cells.pop()

    headers_norm = [normalize_header(to_text_preserve(v)) for v in header_cells]

    # Map Arabic, English, and bilingual headers according to canonical priority rules
    for idx, h in enumerate(headers_norm):
        if not h or h.startswith("unnamed:"):
            headers_norm[idx] = ""
            continue
        matched_key = None
        # 1. Exact match against rule target or pattern
        for pat, key in HEADER_MAPPING_RULES:
            pat_norm = normalize_header(pat)
            if h == pat_norm:
                matched_key = key
                break
        # 2. Substring match (specific patterns are checked first in list)
        if not matched_key:
            for pat, key in HEADER_MAPPING_RULES:
                pat_norm = normalize_header(pat)
                if pat_norm in h:
                    matched_key = key
                    break
        if matched_key:
            headers_norm[idx] = matched_key

    # Gracefully disambiguate duplicate headers rather than crashing
    seen_headers: Dict[str, int] = {}
    for idx, h in enumerate(headers_norm):
        if not h:
            continue
        if h in seen_headers:
            seen_headers[h] += 1
            disambiguated = f"{h}_{seen_headers[h]}"
            warnings = sorted(set(warnings) | {f"duplicate_header_disambiguated:{disambiguated}"})
            headers_norm[idx] = disambiguated
        else:
            seen_headers[h] = 1

    header_map = {h: idx + 1 for idx, h in enumerate(headers_norm) if h}
    if "job_title" in header_map and "job" not in header_map:
        header_map["job"] = header_map["job_title"]
    elif "job" in header_map and "job_title" not in header_map:
        header_map["job_title"] = header_map["job"]

    if "mobile_phone" in header_map and "work_phone" not in header_map:
        header_map["work_phone"] = header_map["mobile_phone"]
    elif "work_phone" in header_map and "mobile_phone" not in header_map:
        header_map["mobile_phone"] = header_map["work_phone"]

    if target_sheet == REQUIRED_SHEET or "employee" in target_sheet.lower():
        missing = [h for h in REQUIRED_HEADERS if h not in header_map]
        if missing:
            raise ParserError("missing_required_columns:" + ",".join(missing))

    rows = []
    duplicate_counts = {}
    possible_duplicate_counts = {}

    data_start_row = header_row_idx + 1
    from template_localizer import template_example_matches

    example_matches = template_example_matches(ws, data_start_row) if header_row_idx == 2 else None
    if example_matches:
        data_start_row += 1
        warnings = sorted(set(warnings) | {"template_example_row_skipped:3"})
    elif example_matches is None and header_row_idx == 2 and ws.max_row > 3:
        # Check if row 3 is the template example row
        row3_vals = [to_text_preserve(cell.value).strip() for cell in ws[3] if cell.value is not None]
        if row3_vals and (TEMPLATE_EXAMPLE_ID in row3_vals or row3_vals[0] == TEMPLATE_EXAMPLE_NAME):
            data_start_row = 4
            warnings = sorted(set(warnings) | {"template_example_row_skipped:3"})
    elif header_row_idx == 1 and ws.max_row >= 2 and "name" in header_map and "work_email" in header_map:
        example_name = clean_value_text(to_text_preserve(ws.cell(row=2, column=header_map["name"]).value))
        example_email = clean_value_text(to_text_preserve(ws.cell(row=2, column=header_map["work_email"]).value)).lower()
        if example_name == OFFICIAL_TEMPLATE_EXAMPLE_NAME and example_email == OFFICIAL_TEMPLATE_EXAMPLE_EMAIL:
            data_start_row = 3
            warnings = sorted(set(warnings) | {"template_example_row_skipped:2"})

    for excel_row in range(data_start_row, ws.max_row + 1):
        row_raw, row_value, row_match = {}, {}, {}
        flags = []
        corrections, cleaning_issues = [], []
        is_all_empty = True

        for header in ALL_HEADERS:
            if header in header_map:
                cell = ws.cell(row=excel_row, column=header_map[header])
                raw_text = to_text_preserve(cell.value)
                value_text = clean_value_text(raw_text)
                before_value, applied_rules = value_text, []
                if header == "hiring_date":
                    normalized_date = normalize_date_text(value_text)
                    if normalized_date != value_text:
                        applied_rules.append("normalize_date_text")
                    value_text = normalized_date
                cleaned = clean_field(header, value_text)
                value_text = cleaned.value
                applied_rules.extend(cleaned.rules)
                if value_text != before_value:
                    corrections.append({"field": header, "before": before_value, "after": value_text, "rules": applied_rules})
                for issue_code in cleaned.issues:
                    cleaning_issues.append({"field": header, "code": issue_code, "value": value_text})
                match_text = _match_key_for(header, value_text)

                if header in PHONE_HEADERS and cell.data_type == "n" and raw_text:
                    flags.append("numeric_cell_in_text_column")
            else:
                raw_text = ""
                value_text = ""
                match_text = None

            row_raw[header] = raw_text
            row_value[header] = value_text
            row_match[header] = match_text
            if value_text != "" and header in REQUIRED_HEADERS:
                is_all_empty = False

        if is_all_empty:
            continue

        if header_map.get("work_phone") == header_map.get("mobile_phone"):
            # work_phone is an alias of the mobile column: report each change once, under mobile_phone
            corrections = [c for c in corrections if c["field"] != "work_phone"]
            cleaning_issues = [i for i in cleaning_issues if i["field"] != "work_phone"]

        duplicate_key = row_match["work_email"] if row_match["work_email"] else None
        possible_duplicate_key = None
        if not duplicate_key and row_match["name"] and row_match["mobile_phone"]:
            possible_duplicate_key = row_match["name"] + "|" + row_match["mobile_phone"]

        if duplicate_key:
            duplicate_counts[duplicate_key] = duplicate_counts.get(duplicate_key, 0) + 1
        if possible_duplicate_key:
            possible_duplicate_counts[possible_duplicate_key] = possible_duplicate_counts.get(possible_duplicate_key, 0) + 1

        normalized_payload = {k: {"raw": row_raw[k], "value": row_value[k], "match_key": row_match[k]} for k in ALL_HEADERS}

        rows.append({
            "excel_row_number": excel_row,
            "run_id": run_id,
            "source_hash": source_hash,
            "row_hash": row_hash(normalized_payload),
            "fields": normalized_payload,
            "duplicate_key": duplicate_key,
            "possible_duplicate_key": possible_duplicate_key,
            "parser_flags": flags,
            "corrections": corrections,
            "cleaning_issues": cleaning_issues,
        })

    for row in rows:
        if row["duplicate_key"] and duplicate_counts.get(row["duplicate_key"], 0) > 1:
            row["parser_flags"].append("duplicate_in_file")
        if row["possible_duplicate_key"] and possible_duplicate_counts.get(row["possible_duplicate_key"], 0) > 1:
            row["parser_flags"].append("possible_duplicate_in_file")

    return {
        "run_id": run_id, "source_hash": source_hash, "file_size_bytes": size,
        "warnings": warnings, "row_count": len(rows), "rows": rows,
    }


def parse_master_workbook(file_path: str) -> Dict[str, Any]:
    """
    قراءة وتطبيع كافة الأوراق الوظيفية الـ 13 المعبأة في مصنف الماستر الشامل
    وفق ترتيب التبعيات (1_Company_Setup -> 2_Employees -> 3_Contracts -> 4..13)
    مع تخطي Instructions و Reference والأوراق الفارغة.
    """
    from excel_template_validator import (
        MASTER_SHEET_ORDER,
        TEMPLATE_SPECS,
        _detect_header_and_data_rows,
        _map_columns_to_keys,
        _resolve_sheet_domain,
        is_auxiliary_sheet,
        row_hash_dict,
    )

    path = Path(file_path)
    if path.suffix.lower() != ".xlsx":
        raise ParserError("only_xlsx_supported")
    if not path.exists():
        raise ParserError("file_not_found")

    raw_bytes = path.read_bytes()
    source_hash = sha256_bytes(raw_bytes)
    run_id = make_run_id(source_hash)
    wb = load_workbook(path, data_only=True)

    data_sheets = [s for s in wb.sheetnames if not is_auxiliary_sheet(s)]
    ordered_sheets: List[Tuple[str, str]] = []
    seen_sheets = set()
    for dom_key, _ in MASTER_SHEET_ORDER:
        for s_name in data_sheets:
            if s_name in seen_sheets:
                continue
            if _resolve_sheet_domain(s_name) == dom_key:
                ordered_sheets.append((s_name, dom_key))
                seen_sheets.add(s_name)
    for s_name in data_sheets:
        if s_name not in seen_sheets:
            dom = _resolve_sheet_domain(s_name) or "employee"
            ordered_sheets.append((s_name, dom))

    sheets_out: Dict[str, Dict[str, Any]] = {}
    sheet_order: List[str] = []
    total_rows = 0

    for s_name, dom_key in ordered_sheets:
        ws = wb[s_name]
        spec = TEMPLATE_SPECS.get(dom_key, TEMPLATE_SPECS["employee"])
        header_row_idx, data_start_row = _detect_header_and_data_rows(ws, spec)
        header_cells = [c.value for c in ws[header_row_idx]]
        col_map = _map_columns_to_keys(header_cells, spec)
        if not col_map:
            continue

        parsed_sheet_rows = []
        for r_idx in range(data_start_row, ws.max_row + 1):
            row_vals: Dict[str, str] = {}
            is_empty = True
            for key, _ in spec["key_columns"]:
                if key in col_map:
                    cell_val = clean_value_text(to_text_preserve(ws.cell(row=r_idx, column=col_map[key]).value))
                    if cell_val.startswith("="):
                        cell_val = ""
                    if dom_key == "employee" and key == "hiring_date":
                        cell_val = normalize_date_text(cell_val)
                    elif key in ("start_date", "end_date", "date", "hire_date", "term_date", "violation_date", "investigation_date", "iqama_greg", "passport_exp"):
                        cell_val = normalize_date_text(cell_val)
                    row_vals[key] = cell_val
                    if cell_val:
                        is_empty = False
                else:
                    row_vals[key] = ""
            if is_empty:
                continue
            r_hash = row_hash_dict({"sheet": s_name, "row": r_idx, **row_vals})
            parsed_sheet_rows.append({
                "excel_row_number": r_idx,
                "sheet_name": s_name,
                "domain": dom_key,
                "run_id": run_id,
                "source_hash": source_hash,
                "row_hash": r_hash,
                "fields": {k: {"raw": row_vals[k], "value": row_vals[k]} for k in row_vals},
            })

        if parsed_sheet_rows:
            sheets_out[s_name] = {
                "domain": dom_key,
                "title_ar": spec.get("title_ar", s_name),
                "rows": parsed_sheet_rows,
            }
            sheet_order.append(s_name)
            total_rows += len(parsed_sheet_rows)

    return {
        "run_id": run_id,
        "source_hash": source_hash,
        "file_size_bytes": path.stat().st_size,
        "sheet_order": sheet_order,
        "sheets": sheets_out,
        "row_count": total_rows,
    }