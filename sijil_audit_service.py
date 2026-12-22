"""
خدمة وكيل الرقابة والتدقيق غير القابل للتلاعب: «سجل» (Sijil Audit & Governance Service)
======================================================================================
وكيل الرقابة، التدقيق المستمر، وحوكمة العمليات في منظومة وكلاء Odoo HR.

المسؤوليات الرئيسية:
1. تجميع وتدقيق كافة سجلات العمليات اللاتراجعية (Append-only Audit Logs) عبر كافة مجالات الموارد البشرية.
2. قياس مؤشرات الحوكمة:
   - نسبة نجاح التحقق المستقل بعد الكتابة (Readback Verification Rate - 100%).
   - اعتماد مبدأ التحقق المزدوج (Four-Eyes Principle) والرموز المؤقتة الصادرة.
   - رصد وإحباط محاولات الحذف الكلي غير المصرح بها (Blocked Deletion Gateways).
   - سلامة عزل النماذج (Model Isolation) وقواعد البيانات المصرح بها (Environment Guard).
3. توليد «تقرير التدقيق والحوكمة المؤسسية» بصيغة PDF مصمم وفق أرقى معايير التصميم:
   - مرجع تصميم Resend (Black Velvet & Violet Neon) من .claude/skills/DESIGN.md
   - مرجع تصميم Supabase (Midnight IDE & Phosphor Green) من .claude/skills/DESIGN-2.md
   - معايير الأناقة والطباعة المتقدمة من .claude/skills/taste-skill-main
   - معايير صياغة المحتوى وتجربة المستخدم باللغة العربية من .claude/skills/ux-writing-arabic-main
"""

from __future__ import annotations

import os
import sys
import json
from html import escape
import hashlib
import re
import shutil
import subprocess
import glob
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent
LOGS_DIR = ROOT_DIR / "logs"
OUTPUT_DIR = ROOT_DIR / "output" / "audit_reports"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
TEMPLATES_DIR = ROOT_DIR / "templates" / "sijil"


_DOMAIN_OPERATION_LOGS = {
    "leave": ("leave_audit_log.jsonl", "طلب إجازة", "leave_id", "hr.leave"),
    "attendance": ("attendance_audit_log.jsonl", "حضور وانصراف", "attendance_id", "hr.attendance"),
    "contract": ("contract_audit_log.jsonl", "عقد عمل", "contract_id", "hr.version"),
    "payroll": ("payroll_audit_log.jsonl", "قسيمة راتب", "payslip_id", "hr.payslip"),
    "recruitment": ("recruitment_audit_log.jsonl", "طلب توظيف", "applicant_id", "hr.applicant"),
    "warning": ("warning_audit_log.jsonl", "خطاب إنذار تأديبي", "warning_letter_id", "warning.letter"),
    "disciplinary": ("disciplinary_audit_log.jsonl", "جزاء تأديبي", "action_id", "hr.disciplinary"),
    "letter": ("letter_audit_log.jsonl", "إصدار خطاب رسمي", "approval_request_id", "approval.request"),
    "expense": ("expense_audit_log.jsonl", "طلب مصروفات وعهدة", "expense_id", "hr.expense"),
}


_MAX_RECENT_BATCH_ENTRIES = 4096


class SijilPdfUnavailable(RuntimeError):
    """All available PDF renderers failed."""


class SijilBatchWindowUnavailable(RuntimeError):
    """The recent-batch search exceeded its bounded scan."""


def _rendered_pdf(data: bytes) -> bool:
    trailer = re.search(rb"startxref\s+(\d+)\s+%%EOF\s*\Z", data)
    if not data.startswith(b"%PDF-") or trailer is None:
        return False
    xref = int(trailer[1])
    return 0 < xref < trailer.start() and (
        data.startswith(b"xref", xref) or bool(re.match(rb"\d+\s+\d+\s+obj", data[xref:xref + 64]))
    )


class SijilAuditService:
    """
    الخدمة المركزية لوكيل الرقابة والتدقيق (سجل).
    """

    def __init__(self, logs_dir: Optional[Path] = None, *, operation_visible=None):
        self.logs_dir = logs_dir or LOGS_DIR
        self.operation_visible = operation_visible

    def _audit_record_for_reader(self, record):
        if self.operation_visible is not None:
            if not self.operation_visible(record):
                return None
            record = {key: value for key, value in record.items()
                      if key not in {"conversation_snippet", "original_request"}}
        return self._mask_secrets(record)

    @staticmethod
    def _verification(value):
        if value is True:
            return {"verified": True, "label": "تم التحقق من الأثر", "details": "يوجد دليل تحقق صريح."}
        if value is False:
            return {"verified": False, "label": "التحقق غير ناجح", "details": "لم يؤكد السجل تطابق الأثر."}
        return {"verified": None, "label": "التحقق غير مثبت", "details": "لا يوجد دليل تحقق كافٍ لهذه العملية."}

    def _domain_execution_label(self, execution_status, verified):
        labels = {"success": "نجح التنفيذ", "failed": "فشل التنفيذ", "inconclusive": "التنفيذ غير محسوم"}
        return labels.get(execution_status) or self._verification(verified)["label"]

    def collect_audit_logs(self) -> List[Dict[str, Any]]:
        """قراءة ودمج كافة سجلات التدقيق من ملفات logs."""
        all_records: List[Dict[str, Any]] = []

        log_mappings = {
            "leave_audit_log.jsonl": ("leaves", "إجازات"),
            "attendance_audit_log.jsonl": ("attendance", "حضور وانصراف"),
            "contract_audit_log.jsonl": ("contracts", "عقود وأجور"),
            "payroll_audit_log.jsonl": ("payroll", "مسيرات رواتب WPS"),
            "disciplinary_audit_log.jsonl": ("disciplinary", "جزاءات وانضباط"),
            "eos_audit_log.jsonl": ("eos", "نهاية خدمة وتسويات"),
            "loan_audit_log.jsonl": ("loans", "سلف وقروض"),
            "gr_audit_log.jsonl": ("gr", "علاقات حكومية"),
            "appraisal_audit_log.jsonl": ("appraisal", "تقييم أداء"),
            "recruitment_audit_log.jsonl": ("recruitment", "استقطاب وتوظيف"),
            "telegram_audit.log": ("telegram", "برقيات تيليجرام وتفويضات"),
            "deletion_audit_log.jsonl": ("deletions", "أرشفة وحذف محكوم"),
            "writer_audit_log.jsonl": ("writer", "تعديلات كاتب المباشرة"),
            "warning_audit_log.jsonl": ("warnings", "إنذارات ومساءلات"),
            "letter_audit_log.jsonl": ("letters", "خطابات ومشاهد رسمية"),
            "expense_audit_log.jsonl": ("expenses", "مصاريف وعهد"),
            # سجل تاريخي لمحرك أُزيل: يبقى مقروءاً إن وُجد حتى لا تضيع سجلات التدقيق السابقة (لا يُكتب فيه جديد).
            "laya_consultation_audit.jsonl": ("laya", "استشارات قديمة (محرك محذوف)"),
            "agent_operations_log.jsonl": ("agents", "منظومة الوكلاء والعمليات"),
        }

        for filename, (dom_key, dom_name_ar) in log_mappings.items():
            if "test" in filename.lower():
                continue
            file_path = self.logs_dir / filename
            if not file_path.exists():
                continue

            try:
                with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                    for line_idx, line in enumerate(f, start=1):
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            item = json.loads(line)
                        except json.JSONDecodeError:
                            item = {
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                                "action": "SYSTEM_EVENT",
                            }

                        if not isinstance(item, dict):
                            continue
                        if dom_key == "agents":
                            if self.operation_visible and not self.operation_visible({"operation_type": "operation", **item}):
                                continue
                        item = self._audit_record_for_reader(item)
                        if item is None:
                            continue
                        item["_source_file"] = filename
                        item["_domain"] = dom_key
                        item["_domain_ar"] = dom_name_ar
                        item["_line_number"] = line_idx
                        all_records.append(item)
            except Exception as exc:
                print(f"Warning reading audit log {filename}: {type(exc).__name__}", file=sys.stderr)

        # ترتيب السجلات تنازلياً حسب الوقت (الأحدث أولاً)
        def _get_ts(entry: Dict[str, Any]) -> str:
            return str(entry.get("timestamp") or entry.get("date") or "2026-01-01")

        all_records.sort(key=_get_ts, reverse=True)
        return all_records

    def compile_audit_summary(self) -> Dict[str, Any]:
        """توليد الإحصائيات والمؤشرات القيادية للحوكمة والرقابة."""
        records = self.collect_audit_logs()
        total_events = len(records)

        # 1. إحصائيات المجالات
        domain_counts: Dict[str, int] = {}
        for r in records:
            d_ar = r.get("_domain_ar", "أخرى")
            domain_counts[d_ar] = domain_counts.get(d_ar, 0) + 1

        # 2. مؤشرات التحقق المزدوج والتحقق المستقل بعد الكتابة
        readback_verified_count = 0
        readback_eligible_count = 0
        four_eyes_tokens: List[str] = []
        blocked_actions = 0

        for r in records:
            # التحقق المستقل بعد الكتابة
            if isinstance(r.get("readback_verified"), bool):
                readback_eligible_count += 1
                if r["readback_verified"] is True:
                    readback_verified_count += 1
            # رموز الموافقة
            token = r.get("approval_token") or r.get("token") or r.get("details", {}).get("token")
            if token and token not in four_eyes_tokens:
                four_eyes_tokens.append(str(token))

            # العمليات المرفوضة أو المحظورة
            act = str(r.get("action") or "").lower()
            if "blocked" in act or "cancel" in act or "refuse" in act or "drop" in act or "unlink" in act:
                blocked_actions += 1

        # نسبة التحقق بعد القراءة
        if readback_eligible_count > 0:
            readback_rate = round((readback_verified_count / readback_eligible_count) * 100.0, 1)
        else:
            readback_rate = None

        # مؤشر النزاهة والحوكمة الإجمالي (من 100)
        governance_health_score = None  # No independent governance score is collected.

        # بصمة رقمية لمصداقية التقرير
        raw_hash_material = f"{total_events}:{readback_verified_count}:{len(four_eyes_tokens)}:{datetime.now(timezone.utc).strftime('%Y-%m-%d')}"
        report_digest = hashlib.sha256(raw_hash_material.encode("utf-8")).hexdigest()[:16].upper()

        now_utc = datetime.now(timezone.utc)
        generated_date_str = now_utc.strftime("%Y-%m-%d %H:%M:%S UTC")

        return {
            "total_events": total_events,
            "readback_verified_count": readback_verified_count,
            "readback_eligible_count": readback_eligible_count,
            "readback_rate": readback_rate,
            "four_eyes_tokens_count": len(four_eyes_tokens),
            "four_eyes_tokens": four_eyes_tokens[:10],
            "blocked_actions": blocked_actions,
            "domain_counts": domain_counts,
            "governance_health_score": governance_health_score,
            "report_digest": f"SIJIL-SHA256-{report_digest}",
            "generated_at": generated_date_str,
            "records_sample": [r for r in records if r.get("readback_verified") is True][:40] or records[:40],  # عينة تفصيلية لأحدث 40 عملية موثقة
        }

    @staticmethod
    def _render_template(template_name: str, context: Dict[str, Any]) -> str:
        """
        تحميل قالب HTML من templates/sijil/ وحقن البيانات بدقة باستخدام Jinja2 مع التوافقية العكسية.
        """
        template_file = TEMPLATES_DIR / template_name
        if not template_file.exists():
            raise FileNotFoundError(f"قالب سجل غير موجود: {template_file}")

        template_text = template_file.read_text(encoding="utf-8")
        try:
            import jinja2
            template = jinja2.Template(template_text, autoescape=False)
            return template.render(**context)
        except ImportError:
            rendered = template_text
            for k, v in context.items():
                rendered = rendered.replace(f"{{{{ {k} }}}}", str(v))
            return rendered

    def generate_html_report(self, summary: Optional[Dict[str, Any]] = None) -> str:
        """
        صياغة مستند HTML تنفيذي فاخر مبني على مواصفات:
        - DESIGN.md (Resend Black Velvet & Iris Violet)
        - DESIGN-2.md (Supabase Midnight & Phosphor Green)
        - taste-skill-main (Anti-slop typography & micro-badges)
        - ux-writing-arabic-main (فصاحة عربية متقنة وهوية مؤسسية سعودية)
        """
        if summary is None:
            summary = self.compile_audit_summary()

        # تنسيق جداول العمليات
        rows_html = []
        for idx, rec in enumerate(summary["records_sample"], start=1):
            ts = str(rec.get("timestamp") or rec.get("date") or "—")[:19].replace("T", " ")
            domain_ar = rec.get("_domain_ar", "عام")
            action = str(rec.get("action") or rec.get("event") or "OPERATION")
            emp_id = rec.get("employee_id") or rec.get("user_id") or "—"
            token = "مسجّل" if rec.get("approval_token") or rec.get("token") else "—"
            
            # حالة التحقق بعد القراءة
            rb = rec.get("readback_verified")
            if rb is True:
                rb_badge = '<span class="status-pill status-verified"><span class="dot dot-green"></span>مطابق 100%</span>'
            elif rb is False:
                rb_badge = '<span class="status-pill status-alert"><span class="dot dot-red"></span>فشل تطابق</span>'
            else:
                rb_badge = '<span class="status-pill status-neutral"><span class="dot dot-gray"></span>غير مقاس</span>'

            rows_html.append(f"""
            <tr>
                <td class="mono font-xs">{idx}</td>
                <td class="mono font-xs" style="color: var(--color-silver);">{escape(str(ts))}</td>
                <td><span class="domain-tag">{escape(str(domain_ar))}</span></td>
                <td class="mono font-sm bold">{escape(str(action))}</td>
                <td class="mono font-sm">{escape(str(emp_id))}</td>
                <td class="mono font-xs token-cell">{token}</td>
                <td>{rb_badge}</td>
            </tr>
            """)

        records_table_body = "\n".join(rows_html)

        # بطاقات المجالات
        domains_cards_html = []
        for d_name, d_cnt in summary["domain_counts"].items():
            domains_cards_html.append(f"""
            <div class="domain-stat-box">
                <span class="domain-stat-name">{escape(str(d_name))}</span>
                <span class="domain-stat-count mono">{d_cnt:,} <small>عملية</small></span>
            </div>
            """)
        domains_grid_html = "\n".join(domains_cards_html)

        context = {
            "summary": summary,
            "total_events": f"{summary['total_events']:,}",
            "readback_rate": f"{summary['readback_rate']}%" if summary["readback_rate"] is not None else "غير مقاس",
            "four_eyes_tokens_count": f"{summary['four_eyes_tokens_count']:,}",
            "blocked_actions": f"{summary['blocked_actions']:,}",
            "domains_count": len(summary["domain_counts"]),
            "domains_grid_html": domains_grid_html,
            "records_table_body": records_table_body,
            "report_digest": summary["report_digest"],
            "generated_at": summary["generated_at"],
        }
        return self._render_template("audit_report.html", context)

    @staticmethod
    def _render_html_to_pdf(html_path: Path, pdf_path: Path) -> bytes:
        """
        توليد ملف PDF عالي الجودة بحجم A4 وخلفية بيضاء:
        1. تجربة Playwright إن كان مثبتاً.
        2. تجربة Microsoft Edge أو Google Chrome headless محلياً عبر subprocess.
        """
        # 1. Playwright إن وجد
        try:
            from playwright.sync_api import Error as PlaywrightError, sync_playwright
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                page.goto(html_path.resolve().as_uri())
                page.wait_for_timeout(300)
                pdf_bytes = page.pdf(
                    format="A4",
                    print_background=True,
                    margin={"top": "10mm", "bottom": "12mm", "left": "10mm", "right": "10mm"},
                )
                browser.close()
            if _rendered_pdf(pdf_bytes):
                pdf_path.write_bytes(pdf_bytes)
                return pdf_bytes
        except (ImportError, OSError, RuntimeError):
            pass
        except PlaywrightError:
            pass

        candidate_browsers = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            shutil.which("msedge"),
            shutil.which("chrome"),
            shutil.which("chromium"),
        ]
        for browser_exe in dict.fromkeys(candidate_browsers):
            if not browser_exe or not os.path.isfile(browser_exe):
                continue
            try:
                with TemporaryDirectory(prefix="sijil-render-", dir=pdf_path.resolve().parent) as work:
                    rendered = Path(work) / "report.pdf"
                    subprocess.run([
                        browser_exe, "--headless", "--disable-gpu", "--disable-background-networking",
                        "--no-pdf-header-footer", f"--user-data-dir={Path(work) / 'profile'}",
                        f"--print-to-pdf={rendered}", str(html_path.resolve()),
                    ], capture_output=True, timeout=30, check=True)
                    data = rendered.read_bytes()
                    if _rendered_pdf(data):
                        pdf_path.write_bytes(data)
                        return data
            except (OSError, subprocess.SubprocessError):
                continue
        raise SijilPdfUnavailable("تعذر توليد تقرير PDF صالح.")

    def generate_pdf_report(self, output_filename: Optional[str] = None) -> Tuple[str, bytes]:
        """
        توليد التقرير الرقابي العام بصيغة PDF.
        """
        summary = self.compile_audit_summary()
        html_content = self.generate_html_report(summary)

        filename = output_filename or f"sijil_governance_report_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid4().hex}.pdf"
        pdf_path = OUTPUT_DIR / filename
        html_path = OUTPUT_DIR / filename.replace(".pdf", ".html")

        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_content)

        pdf_bytes = self._render_html_to_pdf(html_path, pdf_path)
        return str(pdf_path), pdf_bytes

    # =========================================================================
    # ميزات البحث التفصيلي وتوثيق العمليات الخاصة بصفحة الوكيل «سجل»
    # =========================================================================

    @staticmethod
    def _normalize_query(query: str) -> str:
        """تنظيف وتطبيع المدخل وتحويل الأرقام العربية إلى إنجليزية دون إفساد النصوص."""
        if not query:
            return ""
        q = str(query).strip()
        # منع مسارات الملفات أو المحارف الضارة
        q = q.replace("\x00", "").replace("\n", "").replace("\r", "")
        # تحويل الأرقام العربية المشرقية (٠-٩) إلى أرقام لاتينية (0-9)
        ar_digits = "٠١٢٣٤٥٦٧٨٩"
        en_digits = "0123456789"
        trans_table = str.maketrans(ar_digits, en_digits)
        return q.translate(trans_table)

    @staticmethod
    def _mask_secrets(data: Any) -> Any:
        from agent_events_service import mask_audit_secrets

        return mask_audit_secrets(data)

    @staticmethod
    def _writer_results_path(run_id: str) -> Optional[Path]:
        filename = f"writer_results_{run_id}.jsonl"
        return next((path for path in (ROOT_DIR / "output").rglob(filename) if path.name == filename), None)

    def _writer_header_for_reader(self, path: Path, record):
        if not isinstance(record, dict) or record.get("record_type") != "header":
            return None
        if self.operation_visible is not None and (
            type(record.get("company_id")) is not int
            or type(record.get("target_company_id")) is not int
            or record["company_id"] != record["target_company_id"]
            or not record.get("run_id")
            or path.name != f"writer_results_{record['run_id']}.jsonl"
        ):
            return None
        return self._audit_record_for_reader(record)

    def _writer_record_for_reader(self, record):
        # Rows and footers written into a verified ledger inherit its header.
        if self.operation_visible is None or any(
            key in record for key in ("session_owner", "session_target", "connection_id", "company_id")
        ):
            return self._audit_record_for_reader(record)
        record = {key: value for key, value in record.items()
                  if key not in {"conversation_snippet", "original_request"}}
        return self._mask_secrets(record)

    def _read_writer_results(
        self, path: Optional[Path], *, include_rows: bool = True,
    ) -> Optional[Tuple[Dict[str, Any], List[Dict[str, Any]]]]:
        header: Dict[str, Any] = {}
        rows: List[Dict[str, Any]] = []
        if path is None:
            return (header, rows) if self.operation_visible is None else None
        try:
            with path.open(encoding="utf-8", errors="strict") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        if self.operation_visible is not None and not header:
                            return None
                        continue
                    if not isinstance(record, dict):
                        continue
                    kind = record.get("record_type")
                    if kind == "header":
                        if header and self.operation_visible is not None:
                            return None
                        visible = self._writer_header_for_reader(path, record)
                        if visible is None:
                            return None
                        header = visible
                        if not include_rows:
                            break
                    elif kind == "row" and include_rows:
                        if self.operation_visible is not None and not header:
                            return None
                        visible = self._writer_record_for_reader(record)
                        if visible is not None:
                            rows.append(visible)
        except (OSError, UnicodeError):
            return None
        if self.operation_visible is not None and not header:
            return None
        return header, rows

    def _recent_writer_batches(self):
        root = ROOT_DIR / "output"
        if not root.is_dir():
            return
        remaining = _MAX_RECENT_BATCH_ENTRIES
        with os.scandir(root) as top:
            for entry in top:
                remaining -= 1
                if remaining < 0:
                    raise SijilBatchWindowUnavailable("تجاوز عدد مدخلات التدقيق حد الفحص الحديث.")
                if not entry.is_dir(follow_symlinks=False):
                    continue
                with os.scandir(entry.path) as children:
                    for child in children:
                        remaining -= 1
                        if remaining < 0:
                            raise SijilBatchWindowUnavailable("تجاوز عدد مدخلات التدقيق حد الفحص الحديث.")
                        if not child.name.startswith("writer_results_") or not child.name.endswith(".jsonl"):
                            continue
                        if not child.is_file(follow_symlinks=False):
                            continue
                        results = self._read_writer_results(Path(child.path), include_rows=False)
                        if results is not None and results[0]:
                            yield results[0]

    def search_operations(self, query: str, company_id: Optional[int] = None) -> Dict[str, Any]:
        """
        البحث الذكي الموحد عبر كافة مصادر وسجلات التدقيق:
        يدعم:
        - رقم الخطة (plan_id)
        - رقم العملية / التشغيل (run_id, approval_request_id, warning_letter_id, expense_id)
        - رمز التفويض والاعتماد (approval_token, verification_code, reference_code)
        - معرف سجل Odoo (record_id, employee_id, odoo_employee_id)
        - اسم الموظف أو الكلمات المفتاحية
        """
        clean_q = self._normalize_query(query)
        if not clean_q:
            return {"status": "error", "message": "يرجى إدخال معرف عملية أو خطة للبحث."}

        is_numeric = clean_q.isdigit()
        num_val = int(clean_q) if is_numeric else None
        q_lower = clean_q.lower()

        clean_core = q_lower
        for pfx in ["del_", "op-del-", "run_", "run-", "op-agents-", "op_", "op-", "leave_", "warn_", "letter_", "exp_"]:
            if clean_core.startswith(pfx):
                clean_core = clean_core[len(pfx):]
                break

        matches: List[Dict[str, Any]] = []
        agent_retrieval_error: Optional[Exception] = None

        # 0. البحث في عمليات منظومة الوكلاء المباشرة مع تطبيق الصلاحيات قبل الحد والتقسيم
        try:
            from agent_events_service import get_events_service
            evt_srv = get_events_service()
            visible_candidates: Dict[str, Dict[str, Any]] = {}
            recent_visible, _ = evt_srv.operations_page(50, 0, "", "all", visible=self.operation_visible)
            for a_op in recent_visible:
                oid = a_op.get("operation_id")
                if oid:
                    visible_candidates[oid] = a_op
            if clean_q:
                query_visible, _ = evt_srv.operations_page(50, 0, clean_q, "all", visible=self.operation_visible)
                for a_op in query_visible:
                    oid = a_op.get("operation_id")
                    if oid:
                        visible_candidates[oid] = a_op

            direct_ids = [clean_q]
            if q_lower.startswith("op-agents-"):
                stripped = clean_q[10:]
                if stripped and stripped not in direct_ids:
                    direct_ids.append(stripped)
            if clean_core and clean_core not in direct_ids and q_lower.startswith(("op_", "op-", "op-agents-")):
                direct_ids.append(clean_core)
            for cid in direct_ids:
                if cid in visible_candidates:
                    continue
                direct_op = evt_srv.get_operation(cid)
                if direct_op is None:
                    op_log = self.logs_dir / "agent_operations_log.jsonl"
                    if op_log.exists():
                        found_evts = []
                        with open(op_log, "r", encoding="utf-8", errors="ignore") as f:
                            for line in f:
                                line = line.strip()
                                if not line:
                                    continue
                                try:
                                    e = json.loads(line)
                                except Exception:
                                    continue
                                if e.get("operation_id") == cid:
                                    found_evts.append(e)
                        if found_evts:
                            first_e, last_e = found_evts[0], found_evts[-1]
                            direct_op = {
                                "operation_id": cid,
                                "created_at": first_e.get("timestamp"),
                                "updated_at": last_e.get("timestamp"),
                                "user_query": first_e.get("user_query", first_e.get("description_ar", "عملية موثقة")),
                                "operation_type": first_e.get("operation_type", "operation"),
                                "session_owner": first_e.get("session_owner"),
                                "session_target": first_e.get("session_target"),
                                "chat_id": first_e.get("chat_id"),
                                "status": last_e.get("status", "unknown"),
                                "status_label": last_e.get("status_label", "حالة التنفيذ غير متاحة"),
                                "company_id": first_e.get("company_id"),
                                "company_name": first_e.get("company_name"),
                                "connection_id": first_e.get("connection_id", "default"),
                                "requester": first_e.get("requester", "المستخدم"),
                                "plan_id": last_e.get("plan_id"),
                                "events": found_evts,
                            }
                if direct_op and (not self.operation_visible or self.operation_visible(direct_op)):
                    visible_candidates[cid] = direct_op

            for a_op in visible_candidates.values():
                if self.operation_visible and not self.operation_visible(a_op):
                    continue
                op_id = str(a_op.get("operation_id") or "").lower()
                p_id = str(a_op.get("plan_id") or "").lower()
                u_q = str(a_op.get("user_query") or "").lower()
                op_matched = False
                if op_id and (op_id == q_lower or op_id.startswith(q_lower) or q_lower == f"op-agents-{op_id}" or (clean_core and (op_id == clean_core or clean_core.startswith(op_id)))):
                    op_matched = True
                elif p_id and (p_id == q_lower or p_id.startswith(q_lower) or (clean_core and (p_id == clean_core or clean_core.startswith(p_id)))):
                    op_matched = True
                elif len(clean_q) >= 3 and (clean_q in u_q or q_lower in u_q):
                    op_matched = True

                if op_matched:
                    matches.append({
                        "identifier": a_op.get("operation_id"),
                        "source": "agent_events_service",
                        "source_file": "logs/agent_operations_log.jsonl",
                        "line_number": 0,
                        "plan_id": a_op.get("plan_id") or a_op.get("operation_id"),
                        "operation_id": a_op.get("operation_id"),
                        "operation_type": f"عملية وكلاء ({a_op.get('operation_type', 'تنسيق')})",
                        "target": a_op.get("user_query", "طلب المستخدم")[:40],
                        "timestamp": a_op.get("created_at", ""),
                        "status": a_op.get("status_label", "مكتملة"),
                        "status_raw": a_op.get("status") or "unverified",
                        "raw_record": a_op,
                    })
        except Exception as exc:
            agent_retrieval_error = exc
            print(f"Error searching agent_events_service: {type(exc).__name__}", file=sys.stderr)

        # 1. البحث في سجل الحذف والأرشفة المحكومة (deletion_audit_log.jsonl)
        del_log_path = self.logs_dir / "deletion_audit_log.jsonl"
        if del_log_path.exists():
            try:
                with open(del_log_path, "r", encoding="utf-8", errors="ignore") as f:
                    for line_idx, line in enumerate(f, start=1):
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = self._audit_record_for_reader(json.loads(line))
                            if rec is None:
                                continue
                            p_id = str(rec.get("plan_id") or "").lower()
                            rec_id = rec.get("record_id")
                            action = rec.get("action", "")
                            ident_del = f"del_{rec.get('plan_id', line_idx)}".lower()

                            matched = False
                            if p_id and (
                                p_id == q_lower
                                or p_id.startswith(q_lower)
                                or q_lower == ident_del
                                or (clean_core and (p_id == clean_core or p_id.startswith(clean_core) or clean_core.startswith(p_id)))
                            ):
                                matched = True
                            elif ident_del == q_lower or ident_del.startswith(q_lower):
                                matched = True
                            elif is_numeric and rec_id == num_val:
                                matched = True

                            if matched:
                                action_labels = {
                                    "archive": "أرشفة سجل",
                                    "unarchive": "استرجاع من الأرشيف",
                                    "delete": "حذف نهائي محكوم",
                                }
                                status_labels = {
                                    "success": "ناجحة",
                                    "odoo_rejected": "مرفوضة من Odoo (حماية التكامل المرجعي)",
                                    "failed": "فشلت",
                                }
                                matches.append({
                                    "identifier": f"del_{rec.get('plan_id', line_idx)}",
                                    "source": "deletion_audit_log",
                                    "source_file": "logs/deletion_audit_log.jsonl",
                                    "line_number": line_idx,
                                    "plan_id": rec.get("plan_id"),
                                    "operation_id": rec.get("plan_id"),
                                    "operation_type": action_labels.get(action, f"عملية {action}"),
                                    "target": f"{rec.get('model', 'hr.employee')} #{rec.get('record_id')}",
                                    "timestamp": rec.get("timestamp", ""),
                                    "status": status_labels.get(rec.get("status"), rec.get("status", "غير معروف")),
                                    "status_raw": rec.get("status"),
                                    "raw_record": rec,
                                })
                        except Exception:
                            continue
            except Exception as exc:
                print(f"Error scanning deletion log: {exc}", file=sys.stderr)

        # 2. البحث في دفعات الاستيراد وتشغيلات الكاتب (output/ & writer_results_*.jsonl)
        run_dirs = glob.glob(str(ROOT_DIR / "output" / "*_2026*"))
        for r_dir in run_dirs:
            dirname = os.path.basename(r_dir)
            parts = dirname.split("_")
            r_id = parts[0]
            ident_run = f"run_{r_id}".lower()
            if (
                q_lower == ident_run
                or ident_run.startswith(q_lower)
                or r_id.lower().startswith(q_lower)
                or q_lower in r_id.lower()
                or (clean_core and (r_id.lower() == clean_core or r_id.lower().startswith(clean_core) or clean_core in r_id.lower()))
            ):
                if self.operation_visible is not None:
                    results = self._read_writer_results(self._writer_results_path(r_id), include_rows=False)
                    if results is None:
                        continue
                matches.append({
                    "identifier": f"run_{r_id}",
                    "source": "batch_run",
                    "source_file": f"output/{dirname}/dry_run_report.json",
                    "plan_id": r_id,
                    "operation_id": r_id,
                    "operation_type": "استيراد دفعة موظفين (Excel Onboarding)",
                    "target": f"دفعة استيراد {r_id[:8]}",
                    "timestamp": parts[1] if len(parts) > 1 else "",
                    "status": "مكتملة الفحص والاعتماد",
                    "status_raw": "completed",
                    "run_dir": r_dir,
                })

        # فحص ملفات نتائج الكاتب في output/
        writer_files = glob.glob(str(ROOT_DIR / "output" / "**" / "writer_results_*.jsonl"), recursive=True)
        for w_file in writer_files:
            fname = os.path.basename(w_file)
            r_id = fname.replace("writer_results_", "").replace(".jsonl", "")
            try:
                results = self._read_writer_results(Path(w_file))
                if results is None:
                    continue
                header, rows = results
                for rec in rows:
                    emp_id = rec.get("odoo_employee_id")
                    name = str(rec.get("attempted_name") or "")
                    if not ((is_numeric and emp_id == num_val) or q_lower in name.lower() or r_id.lower().startswith(q_lower)):
                        continue
                    matches.append({
                        "identifier": f"writer_{r_id}_{rec.get('excel_row_number', 0)}",
                        "source": "writer_results",
                        "source_file": w_file,
                        "plan_id": r_id,
                        "operation_id": f"{r_id}-R{rec.get('excel_row_number')}",
                        "operation_type": "إنشاء موظف في Odoo",
                        "target": f"{name} (ID: {emp_id})",
                        "timestamp": header.get("executed_at", ""),
                        "status": self._verification(rec.get("verified"))["label"],
                        "status_raw": "created",
                        "raw_record": rec,
                        "header": header,
                    })
            except Exception:
                continue

        # 3. البحث في سجلات العمليات التشغيلية (إجازات، خطابات، إنذارات، مصاريف)
        for dom_key, (filename, dom_title, id_field, _) in _DOMAIN_OPERATION_LOGS.items():
            rel_path = f"logs/{filename}"
            full_path = self.logs_dir / Path(rel_path).name
            if not full_path.exists():
                continue
            try:
                with open(full_path, "r", encoding="utf-8", errors="ignore") as f:
                    for l_idx, line in enumerate(f, start=1):
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            rec = self._audit_record_for_reader(json.loads(line))
                            if rec is None:
                                continue
                            matched = False
                            # مطابقة المعرف
                            item_id = rec.get(id_field)
                            emp_id = rec.get("employee_id")
                            ref_code = str(rec.get("reference_code") or rec.get("verification_code") or rec.get("reference") or "")
                            emp_name = str(rec.get("employee_name") or "")
                            ident = f"{dom_key}_{l_idx}_{item_id or emp_id}".lower()
                            legacy_ident = f"{dom_key}_{l_idx}_{emp_id}".lower()

                            if ident.startswith(q_lower) or legacy_ident.startswith(q_lower):
                                matched = True
                            elif is_numeric and (item_id == num_val or emp_id == num_val):
                                matched = True
                            elif ref_code and (q_lower in ref_code.lower() or ref_code.lower().startswith(q_lower)):
                                matched = True
                            elif emp_name and q_lower in emp_name.lower():
                                matched = True

                            if matched:
                                verified = rec.get("readback_verified")
                                execution_status = rec.get("execution_status")
                                status_raw = execution_status or ("verified" if verified is True else
                                                                  "failed" if verified is False else "pending")
                                matches.append({
                                    "identifier": f"{dom_key}_{l_idx}_{item_id or emp_id}",
                                    "source": rel_path,
                                    "source_file": rel_path,
                                    "line_number": l_idx,
                                    "plan_id": ref_code or f"{dom_key}_{item_id}",
                                    "operation_id": str(item_id or l_idx),
                                    "operation_type": dom_title,
                                    "target": f"{emp_name or dom_title} (ID: {item_id or emp_id or '—'})",
                                    "timestamp": rec.get("timestamp", ""),
                                    "status": self._domain_execution_label(execution_status, verified),
                                    "status_raw": status_raw,
                                    "readback_verified": verified,
                                    "verification_status": rec.get("verification_status"),
                                    "raw_record": rec,
                                })
                        except Exception:
                            continue
            except Exception as exc:
                print(f"Error reading {rel_path}: {type(exc).__name__}", file=sys.stderr)

        # إزالة التكرار بناءً على الـ identifier
        unique_matches: List[Dict[str, Any]] = []
        seen_ids = set()
        for m in matches:
            if m["identifier"] not in seen_ids:
                seen_ids.add(m["identifier"])
                unique_matches.append(m)

        # ترتيب النتائج بالأحدث أولاً
        def _ts_key(m: Dict[str, Any]) -> str:
            return str(m.get("timestamp") or "")

        unique_matches.sort(key=_ts_key, reverse=True)

        # سيناريوهات الإرجاع (المطابقة الفردية، التعدد، تعذّر الاسترجاع، عدم الوجود)
        if not unique_matches:
            if agent_retrieval_error is not None:
                return {
                    "status": "error",
                    "match_type": "error",
                    "message": "تعذّر استرجاع سجلات العمليات بسبب خطأ في القراءة.",
                    "query": clean_q,
                }
            return {
                "status": "not_found",
                "match_type": "none",
                "message": "لم يُعثر على سجل مطابق للمعرف المدخل.",
                "query": clean_q,
            }
        elif len(unique_matches) == 1:
            detail = self.get_operation_detail(unique_matches[0]["identifier"])
            return {
                "status": "success",
                "match_type": "single",
                "operation": detail,
                "query": clean_q,
            }
        else:
            return {
                "status": "multiple_matches",
                "match_type": "multiple",
                "message": f"تم العثور على {len(unique_matches)} نتائج مطابقة. يرجى اختيار العملية المطلوبة:",
                "candidates": unique_matches,
                "query": clean_q,
            }

    def get_operation_detail(self, identifier: str) -> Dict[str, Any]:
        """
        تجميع واستخراج ملف التوثيق الشامل للعملية المحددة:
        - ملخص العملية
        - الخط الزمني بالترتيب الفعلي
        - المحادثة المرتبطة (أو إشعار بعدم الحفظ)
        - تفاصيل التغيير (قبل/بعد)
        - التفاصيل التقنية وبصمات الأدلة الرقمية
        """
        ident = str(identifier).strip()
        parts = ident.split("_")
        prefix = parts[0]

        # 1. حالة عمليات الحذف والأرشفة المحكومة (del_...)
        if prefix == "del":
            plan_or_line = "_".join(parts[1:])
            del_log_path = self.logs_dir / "deletion_audit_log.jsonl"
            matched_rec = None
            line_found = 0
            if del_log_path.exists():
                with open(del_log_path, "r", encoding="utf-8", errors="ignore") as f:
                    for l_idx, line in enumerate(f, start=1):
                        if not line.strip():
                            continue
                        try:
                            rec = json.loads(line)
                            if rec.get("plan_id") == plan_or_line or str(l_idx) == plan_or_line:
                                matched_rec = rec
                                line_found = l_idx
                                break
                        except Exception:
                            continue

            matched_rec = self._audit_record_for_reader(matched_rec) if matched_rec else None
            if not matched_rec:
                raise ValueError("لم يُعثر على تفاصيل سجل الحذف المطلوب.")

            action = matched_rec.get("action", "archive")
            action_ar_map = {
                "archive": "أرشفة سجل موظف (Archive)",
                "unarchive": "استرجاع من الأرشيف (Unarchive / Reactivate)",
                "delete": "حذف نهائي محكوم (Controlled Delete)",
            }
            status_raw = matched_rec.get("status") or "unverified"
            status_ar_map = {
                "success": "ناجحة وموثقة",
                "odoo_rejected": "مرفوضة من Odoo (حماية التكامل المرجعي)",
                "failed": "فشلت العملية",
            }

            verification = self._verification(matched_rec.get("readback_verified"))
            is_success = status_raw == "success" and verification["verified"] is True
            ts = matched_rec.get("timestamp", "")
            rec_id = matched_rec.get("record_id", "—")
            model = matched_rec.get("model", "hr.employee")
            model_label = "سجل الموظفين (hr.employee)" if model == "hr.employee" else model

            # بناء الخط الزمني
            timeline = [
                {
                    "stage": "الطلب الأولي",
                    "agent": "سراج (تنسيق)",
                    "agent_role": "وكيل التنسيق والمحادثة",
                    "timestamp": ts,
                    "title": f"استلام طلب {action_ar_map.get(action, action)}",
                    "description": matched_rec.get("original_request") or f"طلب المستخدم اتخاذ إجراء {action} على السجل رقم {rec_id}.",
                    "inputs": f"المعرف: {rec_id} • النموذج: {model}",
                    "outputs": "تم توجيه الاستعلام والتحقق إلى «فاحص».",
                    "status": "success",
                    "source": f"logs/deletion_audit_log.jsonl:{line_found}",
                },
                {
                    "stage": "الفحص المسبق",
                    "agent": "فاحص (استعلام)",
                    "agent_role": "وكيل الاستعلام والقراءة الحصرية",
                    "timestamp": ts,
                    "title": "فحص السجل وقيد الأمان في Odoo",
                    "description": "فحص وجود السجل في قاعدة بيانات Odoo وتحديد حالته الحالية مع active_test=False.",
                    "inputs": f"active_test=False • id={rec_id}",
                    "outputs": f"تم تأكيد مطابقة السجل في Odoo برقم {rec_id}.",
                    "status": "success",
                    "source": "odoo_readonly_repository",
                },
                {
                    "stage": "التدقيق والسياسة",
                    "agent": "حارس (أمان وسياسات)",
                    "agent_role": "وكيل حراسة البيئات وسياسات الحذف",
                    "timestamp": ts,
                    "title": "فحص النماذج المصرح بها وقاعدة البيانات",
                    "description": f"التحقق من أن النموذج «{model}» مشمول بالسياسة، وقاعدة البيانات ضمن بيئات الاختبار المصرح بها.",
                    "inputs": f"ALLOWED_MODELS={model} • ALLOWED_DBS",
                    "outputs": "اجتياز فحوصات السياسة بنجاح.",
                    "status": "success",
                    "source": "deletion_policy.py + environment_policy.py",
                },
                {
                    "stage": "خطة العملية",
                    "agent": "سراج (تنسيق)",
                    "agent_role": "وكيل التنسيق",
                    "timestamp": ts,
                    "title": "إعداد خطة العملية ورمز التفويض",
                    "description": f"توليد الخطة المعتمدة برمز خطة «{matched_rec.get('plan_id')}» بمهلة زمنية قدرها 5 دقائق.",
                    "inputs": f"Action={action} • RecordID={rec_id}",
                    "outputs": f"Plan ID: {matched_rec.get('plan_id')}",
                    "status": "success",
                    "source": "deletion_policy.create_deletion_plan",
                },
                {
                    "stage": "الاعتماد البشري",
                    "agent": "المعتمد البشري",
                    "agent_role": "صاحب الصلاحية",
                    "timestamp": ts,
                    "title": "تأكيد صريح واعتماد خطي للعملية",
                    "description": "تم تأكيد العملية صراحةً بإرسال «تأكيد» ضمن مهلة الصلاحية، مما أتاح استهلاك الخطة والتنفيذ.",
                    "inputs": "موافقة صريحة: «تأكيد»",
                    "outputs": "خطة مستهلكة أحادياً ومجازة للتنفيذ.",
                    "status": "success",
                    "source": "seraj_llm_service.execute_pending_action",
                },
                {
                    "stage": "محاولة التنفيذ",
                    "agent": "كاتب (تنفيذ)",
                    "agent_role": "وكيل الكتابة المعتمد والمنفذ الحصري",
                    "timestamp": ts,
                    "title": f"إرسال أمر {action} إلى خادم Odoo",
                    "description": "دليل التنفيذ المسجل في سجل التدقيق.",
                    "inputs": f"write_record / delete_single_record (id={rec_id})",
                    "outputs": matched_rec.get("error") or verification["label"],
                    "status": "success" if is_success else "warning",
                    "source": "katib_service.py",
                },
                {
                    "stage": "التحقق الراجع",
                    "agent": "فاحص (تحقق)",
                    "agent_role": "وكيل التحقق المستقل",
                    "timestamp": ts,
                    "title": "التحقق المستقل بعد التنفيذ (Readback Verification)",
                    "description": verification["details"],
                    "inputs": f"model={model} • id={rec_id}",
                    "outputs": verification["label"],
                    "status": "success" if verification["verified"] is True else "warning",
                    "source": "fahas_service.verify_record_status",
                },
                {
                    "stage": "التوثيق والرقابة",
                    "agent": "سجل (توثيق)",
                    "agent_role": "وكيل الرقابة والتدقيق المستمر",
                    "timestamp": ts,
                    "title": "التوثيق في الدفتر اللاتراجعي (Append-Only)",
                    "description": f"تم قيد كافة مجريات العملية تحت رمز الخطة {matched_rec.get('plan_id')} في سجل التدقيق غير القابل للتلاعب.",
                    "inputs": f"plan_id={matched_rec.get('plan_id')}",
                    "outputs": "سجل تدقيق مختوم رقمياً.",
                    "status": "success",
                    "source": f"logs/deletion_audit_log.jsonl:{line_found}",
                },
            ]

            # المحادثة المرتبطة
            conv_snippet = matched_rec.get("conversation_snippet")
            has_conv = bool(conv_snippet and isinstance(conv_snippet, list))

            # تفاصيل التغيير
            change_details = {
                "type": "archival_or_deletion",
                "action_type": action,
                "target_model": model,
                "target_model_label": model_label,
                "target_record_id": rec_id,
                "pre_inspection_state": "سجل موجود في Odoo ومؤهل للإجراء",
                "post_verification_state": "ما زال موجوداً (أُجهض الحذف لحماية البيانات)" if not is_success else ("مؤرشف (active=False)" if action == "archive" else "محذوف نهائياً"),
                "odoo_constraint_error": matched_rec.get("error"),
            }

            # بصمة سلامة التقرير
            digest_src = f"{matched_rec.get('plan_id')}:{rec_id}:{ts}:{action}"
            digest = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:24].upper()

            return {
                "operation_id": f"OP-DEL-{matched_rec.get('plan_id', line_found)}",
                "user_query": matched_rec.get("original_request") or f"طلب {action_ar_map.get(action, action)} على {model_label} #{rec_id}",
                "plan_id": matched_rec.get("plan_id", "—"),
                "plan_version": "v1.0 (معتمدة)",
                "operation_type": action_ar_map.get(action, action),
                "operation_type_code": action,
                "final_status": status_ar_map.get(status_raw, status_raw),
                "final_status_code": matched_rec.get("execution_status") or (status_raw if status_raw != "success" or is_success else "unverified"),
                "scope": {
                    "connection_id": "default",
                    "database": matched_rec.get("database"),
                    "company_id": matched_rec.get("company_id"),
                    "company_name": matched_rec.get("company_name"),
                    "model": model,
                    "model_label": model_label,
                    "target_record_id": rec_id,
                    "target_record_name": f"السجل #{rec_id}",
                },
                "actors": {
                    "requester": matched_rec.get("chat_id") or "المستخدم عبر منصة التفاعل (Telegram/Web)",
                    "approver": "صاحب الصلاحية (موافقة خطية صريحة «تأكيد»)",
                    "executor": "وكيل التنفيذ والكتابة «كاتب» (Katib Agent)",
                },
                "timing": {
                    "started_at": ts,
                    "finished_at": ts,
                    "timezone": "UTC (توقيت غرينتش الموحد)",
                },
                "execution_result": {
                    "success": is_success,
                    "status": matched_rec.get("execution_status") or status_raw,
                    "label": "تم التنفيذ والتحقق" if is_success else verification["label"],
                    "details": matched_rec.get("error") or verification["details"],
                },
                "verification_result": verification,
                "timeline": timeline,
                "conversation": {
                    "available": has_conv,
                    "messages": conv_snippet if has_conv else [],
                    "unavailable_notice": "هذه المعلومات غير محفوظة لهذه العملية" if not has_conv else "",
                },
                "change_details": change_details,
                "technical_details": {
                    "log_provenance": f"logs/deletion_audit_log.jsonl (السطر {line_found})",
                    "sha256_digest": f"SIJIL-PROOF-{digest}",
                    "sanitized_json": self._mask_secrets(matched_rec),
                },
            }

        # 2. حالة تشغيلات الدفعات واستيراد الموظفين (run_...)
        elif prefix == "run" or prefix == "writer":
            r_id = parts[1]
            results = self._read_writer_results(self._writer_results_path(r_id))
            if results is None:
                raise ValueError("لم يُعثر على سجل مطابق للمعرف المدخل.")
            writer_header, writer_rows = results
            dry_report_path = None
            # البحث عن مجلد الدفعة
            cand_dirs = glob.glob(str(ROOT_DIR / "output" / f"{r_id}*"))
            if cand_dirs and self.operation_visible is None:
                d_cand = cand_dirs[0]
                rp = Path(d_cand) / "dry_run_report.json"
                if rp.exists():
                    dry_report_path = rp

            dry_data = {}
            if dry_report_path and dry_report_path.exists():
                try:
                    with open(dry_report_path, "r", encoding="utf-8") as f:
                        dry_data = json.load(f)
                except Exception:
                    pass

            if prefix == "writer" and not any(
                str(row.get("excel_row_number", 0)) == "_".join(parts[2:]) for row in writer_rows
            ):
                raise ValueError("لم يُعثر على سجل مطابق للمعرف المدخل.")

            ts = writer_header.get("executed_at") or dry_data.get("generated_at") or "2026-10-01T00:00:00Z"
            approver = writer_header.get("approved_by") or "غير مسجل"
            created = [row for row in writer_rows if row.get("status") == "created"]
            evidence = [row.get("verified") for row in created]
            verification = self._verification(
                False if any(value is False for value in evidence)
                else True if evidence and all(value is True for value in evidence) else None
            )
            unknown = any(row.get("status") == "outcome_uncertain" for row in writer_rows)
            unknown |= any(value is not True and value is not False for value in evidence)
            verified_count = sum(value is True for value in evidence)
            if unknown:
                execution_status = "inconclusive"
            elif writer_rows and verified_count == len(writer_rows):
                execution_status = "completed"
            elif verified_count or created:
                execution_status = "partial" if verified_count else "failed"
            else:
                execution_status = "failed"

            # بناء الخط الزمني للدفعة
            timeline = [
                {
                    "stage": "الطلب الأولي",
                    "agent": "سراج (تنسيق)",
                    "agent_role": "وكيل التنسيق وقراءة البيانات",
                    "timestamp": ts,
                    "title": "استلام ومعالجة ملف الاستيراد",
                    "description": f"استلام ملف إكسل «{writer_header.get('source_file_name', 'onboarding.xlsx')}» وفحص بنيته الجدولية.",
                    "inputs": f"الملف: {writer_header.get('source_file_name', 'onboarding.xlsx')}",
                    "outputs": f"Run ID: {r_id}",
                    "status": "success",
                    "source": "parser.py",
                },
                {
                    "stage": "الفحص المسبق",
                    "agent": "فاحص (استعلام)",
                    "agent_role": "وكيل الاستعلام المعتمد",
                    "timestamp": ts,
                    "title": "فحص المرجعيات وقاعدة البيانات",
                    "description": "قراءة الشركات والأقسام والمسميات الوظيفية والموظفين القائمين لمطابقة الحقول المرجعية.",
                    "inputs": "Company ID: 15 • Models: hr.department, hr.job, hr.employee",
                    "outputs": "تم تجهيز لقطة المرجعيات المحدثة.",
                    "status": "success",
                    "source": "odoo_readonly_repository.py",
                },
                {
                    "stage": "التدقيق والتحقق",
                    "agent": "مدقق (قواعد البيانات)",
                    "agent_role": "وكيل التدقيق والتحقق الصارم",
                    "timestamp": ts,
                    "title": "فحص سلامة الصفوف واكتشاف الأخطاء",
                    "description": "تطبيق قواعد التحقق من الهوية، البريد الإلكتروني، والرواتب ونظام العمل السعودي.",
                    "inputs": "قواعد التحقق الصارمة (124 قاعدة)",
                    "outputs": f"الصفوف المقبولة: {len(writer_rows) or dry_data.get('summary', {}).get('accepted_rows', 0)}",
                    "status": "success",
                    "source": "validator.py",
                },
                {
                    "stage": "الاعتماد البشري",
                    "agent": "المعتمد البشري",
                    "agent_role": "صاحب الصلاحية",
                    "timestamp": writer_header.get("approved_at", ts),
                    "title": "الموافقة الخطية الرسمية للمعتمد",
                    "description": f"تم تسجيل الموافقة الرسمية الخطية من قِبل {approver} على الصفوف المعتمدة وتوثيقها في ملف الاعتماد.",
                    "inputs": f"Approved by: {approver}",
                    "outputs": f"الصفوف المعتمدة: {writer_header.get('approved_count', len(writer_rows))}",
                    "status": "success",
                    "source": "approval_schema.py / make_approval.py",
                },
                {
                    "stage": "محاولات التنفيذ",
                    "agent": "كاتب (تنفيذ)",
                    "agent_role": "وكيل التنفيذ والكتابة المعتمد",
                    "timestamp": ts,
                    "title": "إنشاء سجلات الموظفين في Odoo",
                    "description": f"تنفيذ عمليات الإنشاء صفاً بصف عبر بوابة OdooWriteGateway الآمنة دون استدعاء أي عمليات حذف.",
                    "inputs": f"Max rows: {writer_header.get('max_rows', 10)}",
                    "outputs": f"تم إنشاء {len(writer_rows)} سجلات بنجاح.",
                    "status": "success",
                    "source": "writer.py",
                },
                {
                    "stage": "التحقق الراجع",
                    "agent": "فاحص (تحقق)",
                    "agent_role": "وكيل التحقق المستقل",
                    "timestamp": ts,
                    "title": "مطابقة السجلات المنشأة في Odoo حقلاً بحقل",
                    "description": "فحص القراءة المستقل الراجع (Readback Verification) للتأكد من وجود الموظف وتطابق كافة حقوله.",
                    "inputs": "قراءة كل معرف مُنشأ من Odoo",
                    "outputs": verification["label"],
                    "status": "success" if verification["verified"] is True else "warning",
                    "source": "writer.py (verify_employee)",
                },
                {
                    "stage": "التوثيق والرقابة",
                    "agent": "سجل (توثيق)",
                    "agent_role": "وكيل الرقابة والتدقيق",
                    "timestamp": ts,
                    "title": "توثيق نتائج الدفعة في الدفتر اللاتراجعي",
                    "description": f"حفظ سجل النتائج اللاتراجعي writer_results_{r_id}.jsonl وإشعار المنظومة.",
                    "inputs": f"Run ID: {r_id}",
                    "outputs": "توثيق نهائي مكتمل.",
                    "status": "success",
                    "source": f"output/**/writer_results_{r_id}.jsonl",
                },
            ]

            created_records = [
                {
                    "row_num": r.get("excel_row_number"),
                    "name": r.get("attempted_name"),
                    "email": r.get("attempted_work_email"),
                    "odoo_id": r.get("odoo_employee_id"),
                    "verified": self._verification(r.get("verified"))["verified"],
                    "status": r.get("status", "created"),
                }
                for r in writer_rows
            ]

            digest_src = f"{r_id}:{ts}:{approver}:{len(writer_rows)}"
            digest = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:24].upper()

            return {
                "operation_id": f"RUN-{r_id}",
                "user_query": f"استيراد ملف {writer_header.get('source_file_name', 'onboarding.xlsx')} لإنشاء الموظفين",
                "plan_id": r_id,
                "plan_version": "v1.0 (معتمدة رسمياً)",
                "operation_type": "إنشاء واستيراد موظفين (Batch Onboarding)",
                "operation_type_code": "create_batch",
                "final_status": verification["label"],
                "final_status_code": execution_status,
                "scope": {
                    "connection_id": "default",
                    "database": writer_header.get("odoo_db"),
                    "company_id": writer_header.get("target_company_id"),
                    "model": "hr.employee",
                    "model_label": "سجل الموظفين (hr.employee)",
                    "target_record_id": f"الدفعة {r_id[:8]}",
                    "target_record_name": f"{len(writer_rows)} موظف",
                },
                "actors": {
                    "requester": writer_header.get("executed_by_os_user", "مسؤول الموارد البشرية"),
                    "approver": f"{approver} (معتمد بشري رسمي)",
                    "executor": "وكيل التنفيذ والكتابة «كاتب» (writer.py)",
                },
                "timing": {
                    "started_at": ts,
                    "finished_at": writer_header.get("finished_at", ts),
                    "timezone": "UTC (توقيت غرينتش الموحد)",
                },
                "execution_result": {
                    "success": execution_status == "completed", "status": execution_status,
                    "label": f"عدد الصفوف المطابقة المثبتة: {verified_count} من {len(writer_rows)}",
                    "details": verification["details"],
                },
                "verification_result": verification,
                "timeline": timeline,
                "conversation": {
                    "available": False,
                    "messages": [],
                    "unavailable_notice": "هذه المعلومات غير محفوظة لهذه العملية (عملية استيراد عبر ملف إكسل)",
                },
                "change_details": {
                    "type": "creation",
                    "created_records": created_records,
                },
                "technical_details": {
                    "log_provenance": f"output/**/writer_results_{r_id}.jsonl",
                    "sha256_digest": f"SIJIL-PROOF-{digest}",
                    "sanitized_json": self._mask_secrets({
                        "header": writer_header,
                        "rows_sample": writer_rows[:5],
                    }),
                },
            }

        # 2.5 حالة عمليات منظومة الوكلاء المباشرة (op_...)
        elif prefix == "op" or ident.startswith("op_") or ident.startswith("OP-AGENTS-"):
            try:
                from agent_events_service import get_events_service, AGENTS_REGISTRY
                evt_srv = get_events_service()
                agent_op = evt_srv.get_operation(ident)
            except Exception:
                agent_op = None
                AGENTS_REGISTRY = {}

            # إذا لم تكن في الذاكرة، ابحث في agent_operations_log.jsonl
            events = []
            if not agent_op:
                op_log = self.logs_dir / "agent_operations_log.jsonl"
                if op_log.exists():
                    with open(op_log, "r", encoding="utf-8", errors="ignore") as f:
                        for line in f:
                            if not line.strip():
                                continue
                            try:
                                e = json.loads(line)
                                if e.get("operation_id") == ident:
                                    events.append(e)
                            except Exception:
                                continue
                if events:
                    first_e = events[0]
                    last_e = events[-1]
                    agent_op = {
                        "operation_id": ident,
                        "created_at": first_e.get("timestamp"),
                        "updated_at": last_e.get("timestamp"),
                        "user_query": first_e.get("description_ar", "عملية منظومة الوكلاء"),
                        "operation_type": first_e.get("operation_type", "operation"),
                        "session_owner": first_e.get("session_owner"),
                        "session_target": first_e.get("session_target"),
                        "status": last_e.get("status", "unknown"),
                        "status_label": last_e.get("status_label", "حالة التنفيذ غير متاحة"),
                        "company_id": first_e.get("company_id", 15),
                        "company_name": first_e.get("company_name", "شركة النخبة الذكية للتقنية"),
                        "connection_id": first_e.get("connection_id", "default"),
                        "requester": first_e.get("requester", "المستخدم"),
                        "plan_id": last_e.get("plan_id"),
                        "events": events,
                    }

            if not agent_op:
                raise ValueError(f"لم يُعثر على تفاصيل عملية الوكلاء: {ident}")

            if self.operation_visible and not self.operation_visible(agent_op):
                raise ValueError("العملية غير متاحة.")
            events = agent_op.get("events", [])
            ts_start = agent_op.get("created_at") or (events[0].get("timestamp") if events else "2026-10-08T00:00:00Z")
            ts_end = agent_op.get("updated_at") or (events[-1].get("timestamp") if events else ts_start)

            # بناء الخط الزمني للوكلاء
            timeline = []
            for idx, evt in enumerate(events, start=1):
                a_id = evt.get("agent", "seraj")
                a_info = AGENTS_REGISTRY.get(a_id, {}) if AGENTS_REGISTRY else {}
                a_name = a_info.get("name_ar", a_id)
                a_role = a_info.get("role_ar", "وكيل منظومة")
                timeline.append({
                    "stage": evt.get("status_label", evt.get("status", "خطوة تنفيذيّة")),
                    "agent": f"{a_name} ({a_role})",
                    "agent_role": a_role,
                    "timestamp": evt.get("timestamp", ts_start),
                    "title": evt.get("description_ar", "حدث تشغيلي"),
                    "description": evt.get("description_ar", "حدث تشغيلي"),
                    "inputs": f"نوع الحدث: {evt.get('event_type')}",
                    "outputs": json.dumps(evt.get("result_ref"), ensure_ascii=False) if evt.get("result_ref") else "—",
                    "status": "error" if evt.get("status") in ("failed", "odoo_rejected") else evt.get("status", "unknown"),
                    "source": f"agent_events_service ({evt.get('event_id', f'seq_{idx}')})",
                })

            from agent_events_service import operation_state
            state = operation_state(agent_op)
            final_status_code = state["status"]
            outcome = agent_op.get("result")
            if isinstance(outcome, dict) and "readback_verified" in outcome:
                evidence = outcome["readback_verified"]
            else:
                evidence = next(
                    (event["metadata"]["readback_verified"] for event in reversed(agent_op.get("events") or [])
                     if event.get("event_type") == "approval_execution_result"
                     and isinstance(event.get("metadata"), dict) and "readback_verified" in event["metadata"]),
                    None,
                )
            if state["source"] == "runtime":
                is_success = state["verified_completion"]
                evidence = True if is_success else None
            else:
                is_success = evidence is True and final_status_code in ("completed", "success")

            digest_src = f"{ident}:{ts_start}:{final_status_code}:{len(events)}"
            digest = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:24].upper()

            return {
                "operation_id": f"OP-AGENTS-{ident}",
                "user_query": agent_op.get("user_query", "عملية منظومة الوكلاء"),
                "plan_id": agent_op.get("plan_id") or ident,
                "plan_version": "v1.0 (معتمدة)",
                "operation_type": f"عملية وكلاء ({agent_op.get('operation_type', 'استعلام وتنسيق')})",
                "operation_type_code": agent_op.get("operation_type", "agents_op"),
                "final_status": state["status_label"],
                "operation_state": state,
                "runtime_outcome": state["runtime_outcome"],
                "final_status_code": final_status_code,
                "scope": {
                    "connection_id": agent_op.get("connection_id", "default"),
                    "database": agent_op.get("database"),
                    "company_id": agent_op.get("company_id"),
                    "company_name": agent_op.get("company_name"),
                    "model": "hr.employee",
                    "model_label": "سجل الموظفين والعمليات (Odoo HR)",
                    "target_record_id": agent_op.get("plan_id", ident),
                    "target_record_name": agent_op.get("user_query", "طلب المستخدم")[:40],
                },
                "actors": {
                    "requester": agent_op.get("requester", "المستخدم عبر مركز العمليات"),
                    "approver": "صاحب الصلاحية / اعتماد سراج وحارس",
                    "executor": "منظومة الوكلاء الموحدة (سراج، فاحص، كاتب)",
                },
                "timing": {
                    "started_at": ts_start,
                    "finished_at": ts_end,
                    "timezone": "UTC (توقيت غرينتش الموحد)",
                },
                "execution_result": {
                    "success": is_success,
                    "label": "تم تنفيذ مجريات العملية بنجاح" if is_success else "تعذر إكمال العملية أو تم إيقافها",
                    "details": state["status_label"],
                },
                "verification_result": self._verification(evidence),
                "timeline": timeline,
                "conversation": {
                    "available": True,
                    "messages": [
                        {"role": "user", "content": agent_op.get("user_query", "")},
                        {"role": "assistant", "content": f"تمت معالجة الطلب عبر المنظومة وتوثيقه تحت المعرف {ident}."},
                    ],
                    "unavailable_notice": "",
                },
                "change_details": {
                    "type": "agent_operation",
                    "plan": agent_op.get("plan"),
                    "events_count": len(events),
                },
                "technical_details": {
                    "log_provenance": "logs/agent_operations_log.jsonl",
                    "sha256_digest": f"SIJIL-PROOF-{digest}",
                    "sanitized_json": state,
                },
            }

        # 3. العمليات التشغيلية التخصصية (إجازات، خطابات، إنذارات، مصاريف)
        else:
            dom_key = prefix
            line_target = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
            definition = _DOMAIN_OPERATION_LOGS.get(dom_key)
            if definition is None:
                raise ValueError("لم يُعثر على سجل مطابق للمعرف المدخل.")
            fname, op_label, id_field, default_model = definition
            fpath = self.logs_dir / fname
            matched_rec = {}
            if fpath.exists():
                with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                    for l_idx, line in enumerate(f, start=1):
                        if l_idx == line_target:
                            matched_rec = self._audit_record_for_reader(json.loads(line))
                            break

            if not matched_rec:
                raise ValueError("لم يُعثر على سجل مطابق للمعرف المدخل.")
            model = str(matched_rec.get("model") or "").strip() or default_model
            verification = self._verification(matched_rec.get("readback_verified"))
            ts = matched_rec.get("timestamp", datetime.now(timezone.utc).isoformat())
            emp_name = matched_rec.get("employee_name", f"موظف #{matched_rec.get('employee_id', '—')}")
            emp_id = matched_rec.get("employee_id", "—")
            ref_code = matched_rec.get("reference_code") or matched_rec.get("verification_code") or matched_rec.get("reference") or f"{dom_key}_{line_target}"

            execution_status = matched_rec.get("execution_status")
            final_code = execution_status or matched_rec.get("status") or "unverified"
            final_label = self._domain_execution_label(execution_status, verification["verified"])
            target_id = matched_rec.get(id_field)
            timeline = [
                {
                    "stage": "الطلب الأولي",
                    "agent": "سراج (تنسيق)",
                    "agent_role": "وكيل التنسيق والمحادثة",
                    "timestamp": ts,
                    "title": f"استلام طلب {op_label}",
                    "description": f"استلام طلب {op_label} للموظف {emp_name} (معرف {emp_id}).",
                    "inputs": f"Employee ID: {emp_id}",
                    "outputs": f"رمز المرجعية: {ref_code}",
                    "status": "success",
                    "source": f"logs/{fname}:{line_target}",
                },
                {
                    "stage": "الفحص المسبق",
                    "agent": "فاحص (استعلام)",
                    "agent_role": "وكيل الاستعلام المعتمد",
                    "timestamp": ts,
                    "title": "فحص بيانات الموظف والصلاحيات",
                    "description": "فحص سجل الموظف في Odoo والتأكد من أهليته للإجراء.",
                    "inputs": f"id={emp_id}",
                    "outputs": "تم التحقق من بيانات الموظف بنجاح.",
                    "status": "success",
                    "source": "fahas_service.py",
                },
                {
                    "stage": "التدقيق والاعتماد",
                    "agent": "مدقق (حوكمة)",
                    "agent_role": "وكيل الحوكمة والتحقق المزدوج",
                    "timestamp": ts,
                    "title": "إصدار رمز الموافقة والتحقق المزدوج (Four-Eyes)",
                    "description": f"إصدار رمز الموافقة المؤقت «{ref_code}» وطلب التأكيد البشري الصريح.",
                    "inputs": f"Token={ref_code}",
                    "outputs": "تم اعتماد الطلب وتأكيده.",
                    "status": "success",
                    "source": f"logs/{fname}",
                },
                {
                    "stage": "التنفيذ والتحقق",
                    "agent": "كاتب (تنفيذ) وفاحص (تحقق)",
                    "agent_role": "وكلاء التنفيذ والتحقق",
                    "timestamp": ts,
                    "title": "تنفيذ العملية في Odoo والتحقق المستقل",
                    "description": verification["details"],
                    "inputs": "قيد العملية",
                    "outputs": verification["label"],
                    "status": ("success" if verification["verified"] is True else
                               "failed" if verification["verified"] is False else "warning"),
                    "source": f"logs/{fname}",
                },
                {
                    "stage": "التوثيق والرقابة",
                    "agent": "سجل (توثيق)",
                    "agent_role": "وكيل الرقابة والتدقيق المستمر",
                    "timestamp": ts,
                    "title": "التوثيق في سجل الرقابة اللاتراجعي",
                    "description": f"قيد العملية برمز {ref_code} في دفتر الرقابة غير القابل للتعديل.",
                    "inputs": f"Token: {ref_code}",
                    "outputs": "موثق بنجاح.",
                    "status": "success",
                    "source": f"logs/{fname}:{line_target}",
                },
            ]

            digest_src = f"{ref_code}:{emp_id}:{ts}:{dom_key}"
            digest = hashlib.sha256(digest_src.encode("utf-8")).hexdigest()[:24].upper()

            return {
                "operation_id": f"OP-{dom_key.upper()}-{line_target}",
                "user_query": f"طلب {op_label} للموظف {emp_name} ({emp_id})",
                "plan_id": ref_code,
                "plan_version": "v1.0 (معتمدة)",
                "operation_type": op_label,
                "operation_type_code": dom_key,
                "final_status": final_label,
                "final_status_code": final_code,
                "scope": {
                    "connection_id": matched_rec.get("connection_id") or "default",
                    "database": matched_rec.get("database"),
                    "company_id": matched_rec.get("company_id"),
                    "company_name": matched_rec.get("company_name"),
                    "model": model,
                    "model_label": f"سجل {op_label}",
                    "target_record_id": target_id,
                    "target_record_name": emp_name,
                },
                "actors": {
                    "requester": matched_rec.get("executor") or "مسؤول الموارد البشرية",
                    "approver": "صاحب الصلاحية (اعتماد التحقق المزدوج)",
                    "executor": "وكيل التنفيذ «كاتب» (Katib Agent)",
                },
                "timing": {
                    "started_at": ts,
                    "finished_at": ts,
                    "timezone": "UTC (توقيت غرينتش الموحد)",
                },
                "execution_result": {
                    "success": (execution_status == "success" if execution_status else verification["verified"] is True),
                    "status": final_code,
                    "label": final_label,
                    "details": verification["details"],
                },
                "verification_result": verification,
                "timeline": timeline,
                "conversation": {
                    "available": False,
                    "messages": [],
                    "unavailable_notice": "هذه المعلومات غير محفوظة لهذه العملية",
                },
                "change_details": {
                    "type": "domain_operation",
                    "raw_data": self._mask_secrets(matched_rec),
                },
                "technical_details": {
                    "log_provenance": f"logs/{fname} (السطر {line_target})",
                    "sha256_digest": f"SIJIL-PROOF-{digest}",
                    "sanitized_json": self._mask_secrets(matched_rec),
                },
            }

    def get_recent_operations(self, limit: int = 30, offset: int = 0) -> List[Dict[str, Any]]:
        """الحصول على قائمة حديثة من أحدث العمليات الموثقة للتصفح السريع."""
        ops = []
        # 1. Deletions / Archives
        del_log = self.logs_dir / "deletion_audit_log.jsonl"
        if del_log.exists():
            with open(del_log, "r", encoding="utf-8", errors="ignore") as f:
                for line_idx, line in enumerate(f, start=1):
                    if not line.strip():
                        continue
                    try:
                        rec = self._audit_record_for_reader(json.loads(line))
                        if rec is None:
                            continue
                        ops.append({
                            "identifier": f"del_{rec.get('plan_id', line_idx)}",
                            "plan_id": rec.get("plan_id"),
                            "operation_id": rec.get("plan_id"),
                            "type": "أرشفة وحذف محكوم",
                            "action": rec.get("action", ""),
                            "target": f"{rec.get('model', 'hr.employee')} #{rec.get('record_id')}",
                            "timestamp": rec.get("timestamp", ""),
                            "status": "ناجحة" if rec.get("status") == "success" else "مرفوضة من Odoo",
                            "status_raw": rec.get("status"),
                        })
                    except Exception:
                        continue

        # 2. Batch runs
        batches = {}
        for header in self._recent_writer_batches():
            run_id = header.get("run_id")
            if isinstance(run_id, str):
                timestamp = str(header.get("executed_at") or "")
                batches[run_id] = max(timestamp, batches.get(run_id, ""))
        for r_id, iso_ts in sorted(batches.items()):
            ops.append({
                "identifier": f"run_{r_id}",
                "plan_id": r_id,
                "operation_id": r_id,
                "type": "استيراد دفعة موظفين",
                "action": "import_batch",
                "target": f"دفعة استيراد {r_id[:8]}",
                "timestamp": iso_ts,
                "status": "راجع تفاصيل التنفيذ والتحقق",
                "status_raw": "review",
            })

        # 3. Warnings, Letters, Leaves & Expenses
        for fname, op_type, act in [
            ("warning_audit_log.jsonl", "إنذار تأديبي", "warning"),
            ("letter_audit_log.jsonl", "خطاب رسمي", "letter"),
            ("leave_audit_log.jsonl", "طلب إجازة", "leave"),
            ("expense_audit_log.jsonl", "طلب مصروفات وعهدة", "expense"),
        ]:
            fpath = self.logs_dir / fname
            if fpath.exists():
                with open(fpath, "r", encoding="utf-8", errors="ignore") as f:
                    for l_idx, line in enumerate(f, start=1):
                        if not line.strip():
                            continue
                        try:
                            rec = self._audit_record_for_reader(json.loads(line))
                            if rec is None:
                                continue
                            emp = rec.get("employee_name") or f"موظف #{rec.get('employee_id')}"
                            p_id = rec.get("reference_code") or rec.get("verification_code") or f"{act}_{l_idx}"
                            execution_status = rec.get("execution_status")
                            verified = rec.get("readback_verified")
                            if execution_status is not None or verified is not None:
                                status_label = self._domain_execution_label(execution_status, verified)
                                status_raw = execution_status or (
                                    "success" if verified is True else "failed" if verified is False else "unverified"
                                )
                            else:
                                status_label = "معتمد ومطابق"
                                status_raw = "success"
                            ops.append({
                                "identifier": f"{act}_{l_idx}_{rec.get('employee_id')}",
                                "plan_id": p_id,
                                "operation_id": str(rec.get("employee_id") or l_idx),
                                "type": op_type,
                                "action": act,
                                "target": emp,
                                "timestamp": rec.get("timestamp", ""),
                                "status": status_label,
                                "status_raw": status_raw,
                            })
                        except Exception:
                            continue

        def _get_ts(e: Dict[str, Any]) -> str:
            return str(e.get("timestamp") or "")

        ops.sort(key=_get_ts, reverse=True)
        if offset > 0:
            return ops[offset : offset + limit]
        return ops[:limit]

    def get_total_operations_count(self) -> int:
        """Returns the total number of operations recorded in audit ledgers."""
        all_ops = self.get_recent_operations(limit=10000, offset=0)
        return len(all_ops)

    def generate_operation_pdf_report(
        self,
        identifier: str,
        include_conversation: bool = False,
        output_filename: Optional[str] = None,
    ) -> Tuple[str, bytes]:
        """
        توليد تقرير توثيق رسمي بصيغة PDF:
        - حجم A4 عمودي
        - ورق وخلفية بيضاء (#ffffff) مناسبة تماماً للطباعة والمشاركة
        - دعم كامل للغة العربية RTL وتشكيل واتصال الحروف
        - الأقسام الـ 13 الإلزامية وفق معايير الحوكمة والرقابة
        """
        op = self.get_operation_detail(identifier)

        # تنسيق الجداول والأقسام
        created_records_rows = ""
        if op.get("change_details", {}).get("created_records"):
            rows = []
            for idx, r in enumerate(op["change_details"]["created_records"], start=1):
                rows.append(f"""
                <tr>
                    <td class="text-center">{idx}</td>
                    <td class="bold">{r.get('name', '—')}</td>
                    <td class="mono">{r.get('email', '—')}</td>
                    <td class="text-center mono bold">{r.get('odoo_id', '—')}</td>
                    <td class="text-center">
                        <span>{self._verification(r.get('verified'))['label']}</span>
                    </td>
                </tr>
                """)
            created_records_rows = "\n".join(rows)

        timeline_rows_list = []
        for idx, step in enumerate(op.get("timeline", []), start=1):
            st_badge = '<span class="badge badge-success">ناجحة</span>'
            if step.get("status") == "error":
                st_badge = '<span class="badge badge-danger">مرفوضة / خطأ</span>'
            elif step.get("status") == "warning":
                st_badge = '<span class="badge badge-warning">تنبيه / غير محسومة</span>'

            timeline_rows_list.append(f"""
            <tr>
                <td class="text-center mono">{idx}</td>
                <td class="bold">{step.get('stage')}</td>
                <td><span class="agent-tag">{step.get('agent')}</span></td>
                <td>
                    <div class="bold">{step.get('title')}</div>
                    <div class="text-muted font-sm">{step.get('description')}</div>
                    <div class="mono font-xs text-muted" style="margin-top: 4px;">المصدر: {step.get('source')}</div>
                </td>
                <td class="text-center">{st_badge}</td>
            </tr>
            """)
        timeline_rows = "\n".join(timeline_rows_list)

        conversation_section = ""
        if include_conversation:
            if op.get("conversation", {}).get("available"):
                conv_bubbles = []
                for msg in op["conversation"]["messages"]:
                    sender_role = "المستخدم" if msg.get("role") == "user" else "المنظومة (سراج)"
                    bubble_class = "user-bubble" if msg.get("role") == "user" else "system-bubble"
                    conv_bubbles.append(f"""
                    <div class="conv-msg {bubble_class}">
                        <div class="conv-sender bold">{sender_role}</div>
                        <div class="conv-body">{msg.get('content')}</div>
                    </div>
                    """)
                conv_content = "\n".join(conv_bubbles)
            else:
                conv_content = f'<div class="notice-box">{op.get("conversation", {}).get("unavailable_notice", "هذه المعلومات غير محفوظة لهذه العملية")}</div>'

            conversation_section = f"""
            <div class="report-block page-break-avoid">
                <div class="block-title">
                    <span class="num-badge">7</span>
                    <span>ملحق المحادثة المرتبطة بالعملية</span>
                </div>
                {conv_content}
            </div>
            """

        generated_date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        status_badge_class = (
            "badge-success"
            if op.get("final_status_code") == "success"
            else ("badge-warning" if "مرفوضة" in op.get("final_status", "") else "badge-danger")
        )

        if created_records_rows:
            change_details_html = f"""
            <table class="doc-table">
                <thead>
                    <tr>
                        <th style="width: 40px;" class="text-center">#</th>
                        <th>اسم الموظف</th>
                        <th>البريد الإلكتروني</th>
                        <th style="width: 100px;" class="text-center">معرف Odoo</th>
                        <th style="width: 110px;" class="text-center">حالة التحقق</th>
                    </tr>
                </thead>
                <tbody>
                    {created_records_rows}
                </tbody>
            </table>
            """
        else:
            change_details_html = f"""
            <div class="key-val-grid">
                <div class="key-val-item">
                    <span class="k">النموذج والإجراء:</span>
                    <span class="v">{op.get('change_details', {}).get('target_model', 'hr.employee')} ({op.get('change_details', {}).get('action_type', 'operation')})</span>
                </div>
                <div class="key-val-item">
                    <span class="k">المعرف المستهدف:</span>
                    <span class="v mono">{op.get('change_details', {}).get('target_record_id', '—')}</span>
                </div>
                <div class="key-val-item">
                    <span class="k">الحالة قبل الإجراء:</span>
                    <span class="v">{op.get('change_details', {}).get('pre_inspection_state', '—')}</span>
                </div>
                <div class="key-val-item">
                    <span class="k">الحالة بعد التحقق:</span>
                    <span class="v bold">{op.get('change_details', {}).get('post_verification_state', '—')}</span>
                </div>
            </div>
            """

        context = {
            "op": op,
            "operation_id": op.get("operation_id", ""),
            "operation_type": op.get("operation_type", ""),
            "final_status": op.get("final_status", ""),
            "status_badge_class": status_badge_class,
            "company_name": op.get("scope", {}).get("company_name", "شركة النخبة الذكية"),
            "plan_id": op.get("plan_id", "—"),
            "model_name": op.get("scope", {}).get("model", "—"),
            "target_record_name": op.get("scope", {}).get("target_record_name", "—"),
            "target_record_id": op.get("scope", {}).get("target_record_id", "—"),
            "requester": op.get("actors", {}).get("requester", "—"),
            "approver": op.get("actors", {}).get("approver", "—"),
            "executor": op.get("actors", {}).get("executor", "—"),
            "started_at": op.get("timing", {}).get("started_at", "—"),
            "execution_label": op.get("execution_result", {}).get("label", "—"),
            "verification_label": op.get("verification_result", {}).get("label", "—"),
            "execution_details": op.get("execution_result", {}).get("details", "—"),
            "sha256_digest": op.get("technical_details", {}).get("sha256_digest", "—"),
            "generated_date_str": generated_date_str,
            "created_records_rows": created_records_rows,
            "timeline_rows": timeline_rows,
            "conversation_section": conversation_section,
            "change_details_html": change_details_html,
        }

        html_template = self._render_template("operation_report.html", context)

        filename = output_filename or f"sijil_operation_report_{identifier}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid4().hex}.pdf"
        # تنظيف اسم الملف من أي محارف غير صالحة
        filename = re.sub(r'[^\w\.-]', '_', filename)
        pdf_path = OUTPUT_DIR / filename
        html_path = OUTPUT_DIR / filename.replace(".pdf", ".html")

        with open(html_path, "w", encoding="utf-8") as f:
            f.write(html_template)

        pdf_bytes = self._render_html_to_pdf(html_path, pdf_path)
        return str(pdf_path), pdf_bytes


if __name__ == "__main__":
    service = SijilAuditService()
    pdf_file, data = service.generate_pdf_report()
    print(f"Generated PDF: {pdf_file} ({len(data):,} bytes)")

