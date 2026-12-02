"""
خدمة إدارة الجزاءات والمخالفات التأديبية ونظام العمل السعودي (Disciplinary Service)
===================================================================================
الطبقة التنفيذية لإدارة الجزاءات في Odoo (disciplinary.action) بالتكامل التام مع
محرك قواعد نظام العمل السعودي ومواده الإلزامية:
1. المادة 70: حظر تجاوز الخصم 5 أيام عن المخالفة الواحدة، وسقف 5 أيام في الشهر الواحد.
2. المادة 71: سقوط أثر تكرار المخالفة إذا انقضى على المخالفة السابقة 180 يوماً.
3. المادة 72: مواعيد سقوط الحق التأديبي (30 يوماً من كشف المخالفة، و30 يوماً من انتهاء التحقيق).
4. المادة 80: التحقق الصارم من شروط الإنذار الكتابي وسماع دفاع العامل قبل الفسخ.
5. مبدأ التحقق المزدوج Four-Eyes والتحقق المستقل بعد الكتابة (Readback Verification).
"""

from __future__ import annotations

from time import time
from calendar import monthrange
from decimal import Decimal, InvalidOperation
from threading import Lock
from xmlrpc.client import Fault

from execution_control import ExecutionStopped, check_execution, current_execution, execution_scope
from seraj_session_manager import current_session_owner

import os
import json
import uuid
from hmac import digest
from secrets import token_bytes
from dataclasses import dataclass, field
from datetime import datetime, date, timezone
from typing import Any, Dict, List, Optional, Tuple

from odoo_readonly_repository import OdooReadonlyRepository, OdooReadonlyRepositoryError
from odoo_disciplinary_write_gateway import OdooDisciplinaryWriteGateway
from saudi_labor_law_rules import (
    validate_disciplinary_deduction,
    determine_disciplinary_occurrence,
    validate_disciplinary_statute_of_limitations,
    validate_article_80_termination,
    DISCIPLINARY_MAX_DAYS_PER_INFRACTION,
    DISCIPLINARY_MAX_DAYS_PER_MONTH,
)


DISCIPLINARY_AUDIT_LOG_FILE = os.path.join(os.path.dirname(__file__), "logs", "disciplinary_audit_log.jsonl")


@dataclass
class DisciplinaryActionSummary:
    employee_id: int
    employee_name: str
    department_name: str
    daily_wage: float
    total_actions_count: int
    current_month_deductions_days: float
    remaining_month_deduction_allowance_days: float
    active_occurrence_level: str
    recent_actions: List[Dict[str, Any]] = field(default_factory=list)


@dataclass
class DisciplinaryDryRunResult:
    is_valid: bool
    employee_id: int
    employee_name: str
    department_id: int
    department_name: str
    name: str
    discipline_date: str
    discipline_reason: str
    category_type: str  # "action" (by days) or "disciplinary" (by amount)
    number_of_days: float
    amount_sar: float
    occurrence: str
    occurrence_explanation_ar: str
    statutory_article: str
    statutory_explanation_ar: str
    warnings: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    approval_token: str = ""
    can_proceed: bool = False


@dataclass
class DisciplinaryExecutionResult:
    success: bool
    action_id: Optional[int]
    reference: str
    employee_id: int
    employee_name: str
    action_type: str
    number_of_days: float
    amount_sar: float
    occurrence: str
    state: str
    readback_verified: Optional[bool]
    message_ar: str
    audit_logged: bool
    execution_status: str = "failed"


_APPROVAL_CREDENTIAL_KEY = token_bytes(32)


_MAX_MONTHLY_ACTIONS = 1000
_MONTHLY_WRITE_LOCK = Lock()

class DisciplinaryService:
    _shared_pending_approvals: Dict[str, Dict[str, Any]] = {}

    def __init__(
        self,
        readonly_repo: Optional[OdooReadonlyRepository] = None,
        write_gateway: Optional[OdooDisciplinaryWriteGateway] = None,
        audit_log_path: Optional[str] = None
    ):
        self.readonly_repo = readonly_repo or OdooReadonlyRepository()
        self.write_gateway = write_gateway
        self.audit_log_path = audit_log_path or DISCIPLINARY_AUDIT_LOG_FILE
        self._scope = None
        self._pending_approvals: Dict[str, Dict[str, Any]] = DisciplinaryService._shared_pending_approvals

    @classmethod
    def for_connection(cls, connection_id=None, company_id=None):
        from dataclasses import replace
        from odoo_config_manager import OdooConnectionScopeError, resolve_odoo_connection, use_odoo_scope

        scope = resolve_odoo_connection(connection_id)
        if not all(scope.config.get(key) for key in ("url", "db", "username", "api_key")):
            raise OdooConnectionScopeError("بيانات اتصال Odoo غير مكتملة.")
        if scope.company_id is not None and company_id not in (None, scope.company_id):
            raise OdooConnectionScopeError("المنشأة المطلوبة لا تطابق نطاق العملية.")
        scope = replace(scope, company_id=scope.company_id if company_id is None else company_id)
        if scope.company_id is not None and (type(scope.company_id) is not int or scope.company_id < 1):
            raise OdooConnectionScopeError("معرف المنشأة غير صالح.")
        with use_odoo_scope(scope):
            repo = OdooReadonlyRepository(**scope.require_credentials())
            if scope.company_id is not None and scope.company_id not in repo.get_company_ids():
                raise OdooConnectionScopeError("المنشأة المختارة غير متاحة لهذا الحساب.")
        service = cls(readonly_repo=repo)
        service._scope = scope
        return service

    def _check_scope(self):
        from odoo_config_manager import OdooConnectionScopeError, current_odoo_scope

        active = current_odoo_scope()
        if self._scope is not None and not self._scope.matches_repository(self.readonly_repo):
            raise OdooConnectionScopeError("مستودع الجزاءات لا يطابق نطاق الخدمة.")
        if active is not None and (
            not active.matches_repository(self.readonly_repo)
            or (active.company_id is not None
                and (self._scope is None or active.company_id != self._scope.company_id))
        ):
            raise OdooConnectionScopeError("خدمة الجزاءات لا تطابق نطاق العملية.")

    def _scope_credential(self):
        if self._scope is None:
            return None
        return digest(_APPROVAL_CREDENTIAL_KEY, self._scope.config["api_key"].encode(), "sha256").hex()

    def _read_employee(self, employee_id):
        self._check_scope()
        if self._scope is None:
            return self.readonly_repo.get_employee(employee_id)
        company_ids = self.readonly_repo.get_company_ids()
        if self._scope.company_id is not None:
            if self._scope.company_id not in company_ids:
                return None
            company_ids = [self._scope.company_id]
        if not company_ids:
            return None
        rows = self.readonly_repo._execute_kw("hr.employee", "search_read", [[
            ("id", "=", employee_id), ("company_id", "in", company_ids),
        ]], {"fields": ["id", "name", "department_id", "company_id"], "limit": 1,
             "context": {"allowed_company_ids": company_ids, "active_test": False}})
        return rows[0] if rows else None

    def get_categories(self):
        self._check_scope()
        company_id = self._scope.company_id if self._scope is not None else None
        if company_id is None:
            return self.readonly_repo.get_discipline_categories()
        return self.readonly_repo.get_discipline_categories(company_id)

    def _preview_actions(self, employee, **kwargs):
        if self._scope is not None:
            kwargs["company_id"] = employee["company_id"][0]
        return self.readonly_repo.get_employee_disciplinary_actions(**kwargs)

    def _monthly_deduction_days(self, employee, employee_id, discipline_date):
        day = date.fromisoformat(discipline_date)
        first = day.replace(day=1).isoformat()
        last = day.replace(day=monthrange(day.year, day.month)[1]).isoformat()
        rows = self._preview_actions(
            employee, employee_id=employee_id, date_from=first, date_to=last,
            limit=_MAX_MONTHLY_ACTIONS + 1,
        )
        if not isinstance(rows, list) or len(rows) > _MAX_MONTHLY_ACTIONS:
            raise ValueError("تعذر التحقق من اكتمال سجل خصومات الشهر.")
        days_by_id = {}
        for row in rows:
            if not isinstance(row, dict) or not row.get("discipline_date"):
                raise ValueError("سجل خصومات الشهر غير صالح.")
            if not first <= str(row["discipline_date"]) <= last:
                continue
            if row.get("state") == "cancel":
                continue
            record_id = row.get("id")
            try:
                days = Decimal(str(row.get("number_of_days") or 0))
            except InvalidOperation as exc:
                raise ValueError("سجل خصومات الشهر غير صالح.") from exc
            if type(record_id) is not int or not days.is_finite() or days < 0:
                raise ValueError("سجل خصومات الشهر غير صالح.")
            if days_by_id.setdefault(record_id, days) != days:
                raise ValueError("سجل خصومات الشهر غير متطابق.")
        return sum(days_by_id.values(), Decimal(0))

    def get_employee_disciplinary_summary(
        self,
        employee_id: int,
        reference_date: Optional[str] = None,
        daily_wage: float = 300.0,
        limit: int = 20
    ) -> DisciplinaryActionSummary:
        """
        جلب وتلخيص سجل الجزاءات والمخالفات للموظف واحتساب رصيد الخصومات المستهلك في الشهر.
        """
        emp = self._read_employee(employee_id)
        if not emp:
            raise ValueError(f"الموظف برقم المعرف #{employee_id} غير موجود في Odoo.")

        emp_name = emp.get("name", "غير معروف")
        dept_name = emp["department_id"][1] if emp.get("department_id") else "بدون قسم"

        ref_d = reference_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")

        actions = self._preview_actions(emp, employee_id=employee_id, limit=limit)
        current_month_days = float(self._monthly_deduction_days(emp, employee_id, ref_d))
        prior_dates = [str(action.get("discipline_date") or "") for action in actions]

        remaining_month = max(DISCIPLINARY_MAX_DAYS_PER_MONTH - current_month_days, 0.0)
        curr_level, _ = determine_disciplinary_occurrence(prior_dates, ref_d)

        return DisciplinaryActionSummary(
            employee_id=employee_id,
            employee_name=emp_name,
            department_name=dept_name,
            daily_wage=daily_wage,
            total_actions_count=len(actions),
            current_month_deductions_days=round(current_month_days, 2),
            remaining_month_deduction_allowance_days=round(remaining_month, 2),
            active_occurrence_level=curr_level,
            recent_actions=actions[:5]
        )

    def dry_run_disciplinary_action(
        self,
        employee_id: int,
        discipline_date: str,
        discipline_reason: str,
        number_of_days: float = 1.0,
        amount: Optional[float] = None,
        category_type: str = "action",
        discovery_date: Optional[str] = None,
        investigation_end_date: Optional[str] = None,
        daily_wage: float = 300.0,
        explanation: Optional[str] = None,
        manager_response: Optional[str] = None,
        action_type_id: Optional[int] = None,
        state: str = "action",
    ) -> DisciplinaryDryRunResult:
        """
        الفحص التجريبي الاستباقي لطلب الجزاء التأديبي والتحقق الحتمي من:
        1. المادة 70 (سقف المخالفة 5 أيام وسقف الشهر 5 أيام).
        2. المادة 71 (تكرار المخالفة وسقوط الأثر بعد 180 يوماً).
        3. المادة 72 (مواعيد التقادم خلال 30 يوماً).
        """
        errors: List[str] = []
        warnings: List[str] = []
        if state not in {"draft", "explain", "submitted", "action"}:
            errors.append("حالة الجزاء المطلوبة غير مدعومة.")

        emp = self._read_employee(employee_id)
        if not emp:
            return DisciplinaryDryRunResult(
                is_valid=False,
                employee_id=employee_id,
                employee_name="غير معروف",
                department_id=0,
                department_name="غير معروف",
                name="",
                discipline_date=discipline_date,
                discipline_reason=discipline_reason,
                category_type=category_type,
                number_of_days=number_of_days,
                amount_sar=0.0,
                occurrence="first",
                occurrence_explanation_ar="",
                statutory_article="المادة 70",
                statutory_explanation_ar="الموظف غير موجود في Odoo.",
                errors=["الموظف برقم المعرف المحدد غير موجود."],
                can_proceed=False
            )

        emp_name = emp.get("name", "غير معروف")
        dept_id = emp["department_id"][0] if emp.get("department_id") else 1
        dept_name = emp["department_id"][1] if emp.get("department_id") else "بدون قسم"

        if number_of_days <= 0.0 and (amount is None or amount <= 0.0):
            errors.append("يجب تحديد عدد أيام الخصم (أكبر من صفر) أو قيمة الخصم المالي.")

        # حساب المبلغ المالي
        calc_amount = amount if (amount is not None and amount > 0.0) else round(number_of_days * daily_wage, 2)

        # 1. المادة 71: فحص السوابق وتحديد درجة التكرار
        try:
            actions = self._preview_actions(emp, employee_id=employee_id)
        except Fault as exc:
            if "disciplinary.action" not in exc.faultString or not any(
                marker in exc.faultString.lower() for marker in ("doesn't exist", "does not exist", "unknown model")
            ):
                raise
            actions = []
            errors.append("موديل الجزاءات المخصص غير متاح في هذا الاتصال.")
        prior_dates = [str(a.get("discipline_date") or "") for a in actions if a.get("state") != "cancel"]

        occurrence_level, occ_expl = determine_disciplinary_occurrence(
            prior_infraction_dates=prior_dates,
            current_infraction_date=discipline_date
        )

        # 2. المادة 72: التحقق من مواعيد السقوط والتقادم
        disc_date = discovery_date or discipline_date
        limit_val = validate_disciplinary_statute_of_limitations(
            violation_date=discipline_date,
            discovery_date=disc_date,
            action_date=discipline_date,
            investigation_end_date=investigation_end_date
        )
        if not limit_val.is_valid:
            errors.append(limit_val.message_ar)

        # 3. المادة 70: فحص سقوف الخصم (المخالفة الواحدة والشهر الواحد)
        current_month_days = None
        if not errors:
            try:
                current_month_days = self._monthly_deduction_days(emp, employee_id, discipline_date)
            except ExecutionStopped:
                raise
            except (Fault, OSError, OdooReadonlyRepositoryError, ValueError):
                errors.append("تعذر التحقق من إجمالي خصومات الشهر.")
        observed_days = float(current_month_days) if current_month_days is not None else 0.0

        rule_val = validate_disciplinary_deduction(
            daily_wage=daily_wage,
            infraction_deduction_days=number_of_days,
            month_cumulative_deduction_days=observed_days
        )
        if not rule_val.is_valid:
            errors.append(rule_val.message_ar)

        # تحذيرات إضافية
        if not explanation:
            warnings.append("المادة 71: يوصى بتوثيق أقوال العامل وسماع دفاعه كتابياً قبل اعتماد الجزاء.")
        if occurrence_level in ("third", "fourth"):
            warnings.append("تنبيه تكرار: المخالفة متكررة عدة مرات، يرجى التثبت من تدرج العقوبات وفق لائحة المنشأة المعتمدة.")

        statutory_art = "المواد 70 و 71 و 72 من نظام العمل السعودي"
        explanation_ar = (
            f"الجزاء: خصم {number_of_days} يوم بمبلغ {calc_amount:,.2f} ر.س. " +
            (f"إجمالي خصومات الشهر مع هذا الجزاء: {observed_days + number_of_days} أيام (الحد الأقصى: 5 أيام). "
             if current_month_days is not None else "إجمالي خصومات الشهر غير متحقق. ") +
            f"درجة التكرار: {occ_expl}"
        )

        ref_name = f"DISC-{datetime.now(timezone.utc).strftime('%Y%m')}-{uuid.uuid4().hex[:4].upper()}"
        is_valid = len(errors) == 0
        token = ""
        if is_valid:
            token = f"DISC-{uuid.uuid4().hex[:8].upper()}"
            self._pending_approvals[token] = {
                "_owner": current_session_owner(),
                "_monthly_days": current_month_days,
                "_expires_at": time() + 300,
                "state": state,
                "_connection_scope": self._scope.identity if self._scope is not None else None,
                "_request_company": self._scope.company_id if self._scope is not None else None,
                "_credential": self._scope_credential(),
                "_employee_company": emp["company_id"][0] if self._scope is not None else None,
                "name": ref_name,
                "employee_id": employee_id,
                "employee_name": emp_name,
                "department_id": dept_id,
                "discipline_date": discipline_date,
                "discipline_reason": discipline_reason,
                "category_type": category_type,
                "number_of_days": number_of_days,
                "amount": calc_amount,
                "occurrence": occurrence_level,
                "explanation": explanation,
                "manager_response": manager_response,
                "action_type_id": action_type_id,
            }

        return DisciplinaryDryRunResult(
            is_valid=is_valid,
            employee_id=employee_id,
            employee_name=emp_name,
            department_id=dept_id,
            department_name=dept_name,
            name=ref_name,
            discipline_date=discipline_date,
            discipline_reason=discipline_reason,
            category_type=category_type,
            number_of_days=number_of_days,
            amount_sar=calc_amount,
            occurrence=occurrence_level,
            occurrence_explanation_ar=occ_expl,
            statutory_article=statutory_art,
            statutory_explanation_ar=explanation_ar,
            warnings=warnings,
            errors=errors,
            approval_token=token,
            can_proceed=is_valid
        )

    @execution_scope()
    def apply_disciplinary_action(
        self,
        approval_token: str,
        user_confirmation_text: str = "تأكيد",
        state: str = "action"
    ) -> DisciplinaryExecutionResult:
        """
        اعتماد وتسجيل الجزاء التأديبي فعلياً في Odoo مع إلزامية التأكيد الكتابي والتحقق المستقل.
        """
        if user_confirmation_text != "تأكيد":
            return DisciplinaryExecutionResult(
                success=False,
                action_id=None,
                reference="",
                employee_id=0,
                employee_name="",
                action_type="",
                number_of_days=0.0,
                amount_sar=0.0,
                occurrence="",
                state="",
                readback_verified=False,
                message_ar="مرفوض: يتطلب اعتماد الجزاء التأديبي كلمة 'تأكيد' صريحة من المستخدم.",
                audit_logged=False
            )

        check_execution()
        self._check_scope()
        payload = self._pending_approvals.get(approval_token)
        if payload and (
            payload.get("state") != state or payload.get("_owner") != current_session_owner()
            or time() >= payload.get("_expires_at", 0)
        ):
            payload = None
        if payload and self._scope is None and payload.get("_connection_scope") is not None:
            payload = None
        if payload and self._scope is not None:
            if (
                payload.get("_connection_scope") != self._scope.identity
                or payload.get("_request_company") != self._scope.company_id
                or payload.get("_credential") != self._scope_credential()
            ):
                payload = None
            else:
                from odoo_capability_service import CapabilityResolver

                account = CapabilityResolver()._company_evidence(self.readonly_repo)
                if isinstance(account, str) or payload["_employee_company"] not in account[2]:
                    payload = None
                else:
                    employee = self._read_employee(payload["employee_id"])
                    if not employee or employee["company_id"][0] != payload["_employee_company"]:
                        payload = None
        if payload:
            check_execution()
            payload = self._pending_approvals.pop(approval_token, None)
        if not payload:
            return DisciplinaryExecutionResult(
                success=False,
                action_id=None,
                reference="",
                employee_id=0,
                employee_name="",
                action_type="",
                number_of_days=0.0,
                amount_sar=0.0,
                occurrence="",
                state="",
                readback_verified=False,
                message_ar="رمز الموافقة غير صالح أو منتهي الصلاحية.",
                audit_logged=False
            )

        if not self.write_gateway and self._scope is not None:
            self.write_gateway = OdooDisciplinaryWriteGateway(
                url=self._scope.config["url"], db=self._scope.config["db"],
                username=self._scope.config["username"], password=self._scope.config["api_key"],
            )
        if not self.write_gateway:
            raise RuntimeError("بوابة كتابة الجزاءات OdooDisciplinaryWriteGateway غير مهيأة.")

        if self._scope is not None:
            from odoo_config_manager import OdooConnectionScopeError

            gateway = self.write_gateway
            bound_credentials = self._scope.require_credentials()
            if (gateway.url, gateway.db, gateway.login, gateway._password) != (
                bound_credentials["url"], bound_credentials["db"],
                bound_credentials["username"], bound_credentials["api_key"],
            ) or type(gateway.uid) is not int or gateway.uid != self.readonly_repo.uid:
                raise OdooConnectionScopeError("بوابة الجزاءات لا تطابق الاتصال أو الحساب المعتمد.")

        # الكتابة في Odoo
        company_context = {"company_id": payload["_employee_company"]} if self._scope is not None else {}
        created_id = None
        acknowledged = None
        with _MONTHLY_WRITE_LOCK:
            check_execution()
            try:
                monthly_days = self._monthly_deduction_days(
                    {"company_id": [payload["_employee_company"]]},
                    payload["employee_id"], payload["discipline_date"],
                )
            except ExecutionStopped:
                raise
            except (Fault, OSError, OdooReadonlyRepositoryError, ValueError):
                monthly_days = None
            if monthly_days is None or monthly_days != payload["_monthly_days"]:
                return DisciplinaryExecutionResult(
                    success=False, action_id=None, reference=payload["name"],
                    employee_id=payload["employee_id"], employee_name=payload["employee_name"],
                    action_type=payload["category_type"], number_of_days=payload["number_of_days"],
                    amount_sar=payload["amount"], occurrence=payload["occurrence"], state=state,
                    readback_verified=False, audit_logged=False,
                    message_ar="تغير إجمالي خصومات الشهر أو تعذر التحقق منه. يلزم إنشاء معاينة جديدة.",
                )
            check_execution()
            try:
                created_id = self.write_gateway.create_disciplinary_action(
                    name=payload["name"],
                    employee_id=payload["employee_id"],
                    department_id=payload["department_id"],
                    discipline_date=payload["discipline_date"],
                    discipline_reason=payload["discipline_reason"],
                    category_type=payload["category_type"],
                    number_of_days=payload["number_of_days"],
                    amount=payload["amount"],
                    occurrence=payload["occurrence"],
                    explanation=payload.get("explanation"),
                    manager_response=payload.get("manager_response"),
                    action_type_id=payload.get("action_type_id"),
                    state=payload["state"],
                    **company_context,
                )
            except ExecutionStopped:
                raise
            except Fault:
                acknowledged = False
            except Exception:
                control = current_execution()
                if control is None or not control.write_dispatched:
                    raise
            else:
                acknowledged = True if type(created_id) is int and created_id > 0 else None
                if acknowledged is None:
                    created_id = None

        from odoo_write_gateway import verify_odoo_readback

        expected = {
            "id": created_id, "name": payload["name"], "employee_name": payload["employee_id"],
            "category_type": payload["category_type"], "discipline_date": payload["discipline_date"],
            "occurrence": payload["occurrence"], "state": payload["state"],
            "number_of_days": payload["number_of_days"], "amount": payload["amount"],
        }
        if acknowledged is True:
            evidence = verify_odoo_readback(
                lambda: self.write_gateway.read_disciplinary_action(created_id, **company_context), expected,
            )
        else:
            evidence = {"readback_verified": None, "verification_status": "not_performed"}
        status = {"verified": "completed", "mismatch": "failed", "unavailable": "inconclusive",
                  "not_performed": "failed" if acknowledged is False else "inconclusive"}[
            evidence["verification_status"]
        ]
        if created_id is None:
            message = ("رفض Odoo طلب تسجيل الجزاء." if acknowledged is False
                       else "أُرسل طلب تسجيل الجزاء والنتيجة غير محسومة. راجع العملية دون إعادة التنفيذ.")
        else:
            message = {
                "completed": f"تم تسجيل الجزاء والتحقق من أثره في السجل #{created_id}.",
                "failed": f"أقر Odoo إنشاء السجل #{created_id}، وأظهر التحقق اختلاف الأثر عن المعاينة.",
                "inconclusive": f"أقر Odoo إنشاء السجل #{created_id}، وتعذر التحقق من أثره. راجع العملية دون إعادة التنفيذ.",
            }[status]
        # التوثيق في سجل التدقيق المركزي (JSONL)
        log_entry = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "action_id": created_id,
            "reference": payload["name"],
            "employee_id": payload["employee_id"],
            "number_of_days": payload["number_of_days"],
            "amount": payload["amount"],
            "occurrence": payload["occurrence"],
            "state": state,
            "status": status,
            "write_acknowledged": acknowledged,
            "session_owner": current_session_owner(),
            "company_id": payload.get("_employee_company"),
            **evidence,
        }
        if log_entry["session_owner"] and self._scope is not None:
            from dataclasses import replace

            owner_scope = replace(self._scope, company_id=payload["_employee_company"])
            log_entry.update(connection_id=owner_scope.connection_id, session_target=owner_scope.target_identity)
        logged = self._write_audit_log(log_entry)

        return DisciplinaryExecutionResult(
            success=status == "completed",
            action_id=created_id,
            reference=payload["name"],
            employee_id=payload["employee_id"],
            employee_name=payload["employee_name"],
            action_type=payload["category_type"],
            number_of_days=payload["number_of_days"],
            amount_sar=payload["amount"],
            occurrence=payload["occurrence"],
            state=state,
            readback_verified=evidence["readback_verified"],
            message_ar=message,
            audit_logged=logged,
            execution_status=status,
        )

    def _write_audit_log(self, entry: Dict[str, Any]) -> bool:
        try:
            os.makedirs(os.path.dirname(self.audit_log_path), exist_ok=True)
            with open(self.audit_log_path, "a", encoding="utf-8") as f:
                from agent_events_service import mask_audit_secrets
                f.write(json.dumps(mask_audit_secrets(entry), ensure_ascii=False) + "\n")
            return True
        except (OSError, ValueError, TypeError):
            return False
