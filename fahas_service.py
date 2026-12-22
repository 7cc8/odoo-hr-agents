"""
خدمة وكيل الاستعلام والقراءة والتحقق المعتمد «فاحص» (Fahas Inspection & Query Service)
====================================================================================
«فاحص» (Fahas) هو الوكيل الحصري المسؤول عن:
1. القراءة والاستعلام والتحقق من البيانات الفعلية في Odoo (سجلات حية ومؤرشفة).
2. تنفيذ مهام الاستعلام المحددة المرسلة إليه من وكيل التنسيق «سراج» (execute_query_task).
3. إرجاع نتائج منظمة وموثقة أو أخطاء تقنية واضحة وصريحة دون تخمين أو تضليل.
4. التحقق المرجعي من سجلات الموظفين والأقسام والشركات والوظائف.

حدود وضوابط «فاحص»:
- لا يدير المحادثة ولا يتعامل مع فهم سياق المستخدم باللغة الطبيعية (هذه مسؤولية سراج).
- لا يرد على المستخدم مباشرة بل يعيد البيانات المنظمة إلى سراج لعرضها وشرحها.
- لا يملك أي صلاحيات كتابة (create) أو تعديل (write) أو حذف (unlink) أو اعتماد (approve).
- محمي بحاجز أمني صارم يمنع الوصول لأي نماذج خارج نطاق الموارد البشرية والبيانات العامة.
"""

from __future__ import annotations

from execution_control import ExecutionStopped, check_execution, external_call

from dataclasses import replace
from datetime import date
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from odoo_capability_service import (
    _RPC_FAILURES,
    CapabilityProfile,
    CapabilityRequirement,
    CapabilityResolver,
    RequiredField,
    classify_read_failure,
)
from odoo_config_manager import current_odoo_scope
from odoo_readonly_repository import OdooReadonlyRepository, OdooReadonlyRepositoryError

logger = logging.getLogger("fahas_service")

# Descriptions recorded as departments in legacy imports.
DISCIPLINARY_DEPARTMENT_MARKERS = (
    "إهمال في المهام",
    "اهمال في المهام",
    "الإخلال بسرية",
    "الاخلال بسرية",
    "التأخر المتكرر",
    "التاخر المتكرر",
    "تكرار التأخر",
    "تكرار التاخر",
    "متتالية بدون عذر",
    "مخالفة سياسة",
    "بند لائحة الجزاءات",
)


# P5-S12: تضييق نطاق النماذج المصرح لـ «فاحص» بقراءتها
# إزالة النماذج الواسعة (res.*, mail.*) - فقط HR والشركات والوظائف
SAFE_MODEL_PREFIXES = (
    "hr.employee",
    "hr.department",
    "hr.job",
    "hr.contract",
    "hr.leave",
    "hr.leave.type",
    "hr.attendance",
    "hr.applicant",
    "res.company",  # معلومات الشركة فقط (ليس كل res.*)
    "res.partner",  # بيانات الشركاء المرتبطة بالموظفين فقط
)

# P5-S12: حقول محظورة - لا يمكن قراءتها من fahas
FORBIDDEN_READ_FIELDS = frozenset({
    "password", "password_crypt", "api_key", "access_token", "refresh_token",
    "bank_account_id", "iban", "acc_number",  # بيانات مالية حساسة
    "salary", "wage", "hourly_cost",  # رواتب
    "identification_id", "passport_id", "iqama_id",  # هويات (ما لم تُطلب صراحةً)
})

# العمليات المحظورة قطعياً على فاحص وسراج (قراءة فقط)
FORBIDDEN_OPERATIONS = frozenset({
    "create", "write", "unlink", "delete", "drop", "update", "insert",
    "create_record", "unlink_records", "write_record", "delete_record",
})

# خرائط الحقول لتصحيح هلوسة النماذج (مثل طلب department_name بدلاً من department_id)
MODEL_FIELD_ALIASES = {
    "hr.employee": {
        "department_name": "department_id",
        "department": "department_id",
        "job_name": "job_id",
        "job": "job_id",
        "company_name": "company_id",
        "company": "company_id",
        "manager_name": "parent_id",
        "manager": "parent_id",
        "email": "work_email",
        "phone": "work_phone",
    },
    "hr.department": {
        "manager_name": "manager_id",
        "manager": "manager_id",
        "company_name": "company_id",
        "company": "company_id",
    },
    "hr.job": {
        "department_name": "department_id",
        "department": "department_id",
        "company_name": "company_id",
        "company": "company_id",
    },
}


def sanitize_model_fields(model: str, fields: Optional[List[str]]) -> List[str]:
    """تصحيح واستبدال أسماء الحقول الشائعة التي قد يطلبها النموذج بالخطأ إلى حقول Odoo الفعلية."""
    if not fields or not isinstance(fields, list):
        return []
    aliases = MODEL_FIELD_ALIASES.get(model, {})
    sanitized = []
    seen = set()
    for f in fields:
        if not isinstance(f, str):
            continue
        actual = aliases.get(f.strip(), f.strip())
        if actual not in seen:
            sanitized.append(actual)
            seen.add(actual)
    return sanitized


# P5-S12 (تنفيذ فعلي): FORBIDDEN_READ_FIELDS كانت معرّفة ولا يُشار إليها في أي مكان، فكانت الأدوات
# تمرّر هذه الحقول إلى Odoo. تُطبَّق الآن القائمة نفسها كما كتبها أصحاب المشروع، بلا إضافات:
# على الحقول المطلوبة، وعلى التصفية (domain)، والفرز (order)، والتجميع (groupby)، وعلى المخرجات.
# أي حقل حساس آخر في نسخة Odoo لديك (مثل بدلات أو رواتب في نموذج آخر) لا يُمنع إلا بإضافته
# صراحةً إلى FORBIDDEN_READ_FIELDS؛ لا نخمّن أسماء الحقول.


def is_forbidden_read_field(path: Any) -> bool:
    """True if a segment of a field path ("contract_id.wage", "create_date:month", "wage desc") is listed."""
    return any(
        segment in FORBIDDEN_READ_FIELDS for segment in re.split(r"[.:\s]+", str(path or "").strip()) if segment
    )


def assert_read_policy(
    *,
    fields: Optional[List[Any]] = None,
    domain: Optional[List[Any]] = None,
    order: Optional[str] = None,
    groupby_field: Optional[str] = None,
) -> None:
    """Refuse reads that name, filter, sort or group by a forbidden field."""
    named: List[str] = [f for f in (fields or []) if isinstance(f, str)]
    for cond in domain or []:
        if isinstance(cond, (list, tuple)) and cond and isinstance(cond[0], str):
            named.append(cond[0])
    if order:
        named.extend(part.strip() for part in str(order).split(","))
    if groupby_field:
        named.append(str(groupby_field))
    blocked = sorted({n for n in named if is_forbidden_read_field(n)})
    if blocked:
        raise FahasSecurityError(
            f"P5-S12: الحقول {blocked} ضمن FORBIDDEN_READ_FIELDS ومحظورة عبر فاحص؛ "
            "لا قراءة ولا تصفية ولا فرز ولا تجميع حسبها."
        )


def default_read_fields(model: str) -> List[str]:
    """Fields returned when the caller names none (never "all fields")."""
    if model == "hr.employee":
        return ["id", "name", "work_email", "job_title", "department_id", "company_id", "active"]
    return ["id", "name"]


def strip_forbidden_keys(records: Any) -> Any:
    """Belt and braces: drop forbidden keys from whatever Odoo returned."""
    if isinstance(records, list):
        return [
            {k: v for k, v in rec.items() if not is_forbidden_read_field(k)} if isinstance(rec, dict) else rec
            for rec in records
        ]
    return records


def enrich_records_with_aliases(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """إثراء السجلات بأسماء الحقول المقروءة لتسهيل استيعاب النموذج للنتائج."""
    for rec in records:
        if not isinstance(rec, dict):
            continue
        if "department_id" in rec and isinstance(rec["department_id"], (list, tuple)) and len(rec["department_id"]) >= 2:
            rec.setdefault("department_name", rec["department_id"][1])
        if "job_id" in rec and isinstance(rec["job_id"], (list, tuple)) and len(rec["job_id"]) >= 2:
            rec.setdefault("job_name", rec["job_id"][1])
        if "company_id" in rec and isinstance(rec["company_id"], (list, tuple)) and len(rec["company_id"]) >= 2:
            rec.setdefault("company_name", rec["company_id"][1])
        if "parent_id" in rec and isinstance(rec["parent_id"], (list, tuple)) and len(rec["parent_id"]) >= 2:
            rec.setdefault("manager_name", rec["parent_id"][1])
    return records


def check_consistency(groups: List[Dict[str, Any]], total: int) -> Dict[str, Any]:
    """
    فحص اتساق البيانات: مجموع عدد الشركات يجب أن يساوي الإجمالي
    دالة حتمية خارج الوكلاء
    """
    if not groups:
        return {
            "is_consistent": True,
            "message": "لا توجد مجموعات للفحص",
            "groups_sum": 0,
            "total": total,
        }
    
    groups_sum = sum(group.get("count", 0) for group in groups)
    is_consistent = groups_sum == total
    
    return {
        "is_consistent": is_consistent,
        "message": f"مجموع الشركات ({groups_sum}) {'=' if is_consistent else '≠'} الإجمالي ({total})",
        "groups_sum": groups_sum,
        "total": total,
        "difference": abs(groups_sum - total),
    }


class FahasSecurityError(PermissionError):
    """خطأ أمني عند محاولة طلب عملية كتابة أو موديل محظور لدى فاحص."""
    pass


class FahasExecutionError(RuntimeError):
    """خطأ تنفيذي أثناء استعلام فاحص لبيانات Odoo."""
    pass


def validate_model_name(model: str) -> str:
    """التحقق من سلامة اسم الموديل ومنع أي محاولة تجاوز لنطاق القراءة المعتمد لفاحص."""
    if not model or not isinstance(model, str):
        raise FahasSecurityError("اسم الموديل غير محدد أو غير صالح.")
    model_clean = model.strip()
    if not re.match(r"^[a-zA-Z0-9_\.]+$", model_clean):
        raise FahasSecurityError(f"اسم الموديل غير صالح أمنياً: {model_clean}")
    
    # P5-S12: تحقق دقيق - النموذج يجب أن يكون في القائمة أو يبدأ بها
    is_allowed = False
    for allowed_model in SAFE_MODEL_PREFIXES:
        if model_clean == allowed_model or model_clean.startswith(allowed_model + "."):
            is_allowed = True
            break
    
    if not is_allowed:
        raise FahasSecurityError(
            f"P5-S12: الموديل «{model_clean}» غير مصرح بقراءته عبر فاحص. "
            f"المسموح: {', '.join(SAFE_MODEL_PREFIXES)}"
        )
    
    return model_clean


# Matches the direct company ownership used by the job reader and EOS gateway.
# The EOS date is exposed without amounts, employee references or free text.
_BOUNDED_FIELDS = {
    "hr.job": {"name": RequiredField("name", "char", stored=True)},
    "hr.end.service.benefit": {"date": RequiredField("date", "date", stored=True)},
}
_BOUNDED_ID = RequiredField("id", "integer")
_BOUNDED_COMPANY = RequiredField("company_id", "many2one", "res.company", stored=True)
BOUNDED_PAGE_LIMIT = 10
_BOUNDED_TEXT_LIMIT = 200
_bounded_resolver = CapabilityResolver()


class FahasAgent:
    """
    وكيل الاستعلام والقراءة والتحقق المعتمد من Odoo (Strict Read-Only Inspection Agent).
    يستقبل المهام من «سراج»، وينفذها في Odoo، ويعيد نتائج منظمة خالية من التخمين.
    """

    _instance: Optional[FahasAgent] = None

    def __init__(self, repository: Optional[OdooReadonlyRepository] = None) -> None:
        self._custom_repo = repository

    @classmethod
    def get_instance(cls) -> FahasAgent:
        """الحصول على النسخة المشتركة من وكيل فاحص."""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def get_repository(self, connection_id: Optional[str] = None) -> OdooReadonlyRepository:
        """الحصول على مستودع Odoo المعتمد للقراءة المباشرة."""
        from odoo_config_manager import OdooConnectionScopeError, resolve_odoo_connection, use_odoo_scope
        from odoo_agent_tools import _get_repository

        try:
            scope = resolve_odoo_connection(connection_id)
            if self._custom_repo is not None:
                if scope.connection_id != "default":
                    raise OdooConnectionScopeError("المستودع المخصص لا يخص الاتصال المحدد.")
                return self._custom_repo
            with use_odoo_scope(scope):
                return _get_repository(connection_id)
        except OdooConnectionScopeError as exc:
            raise FahasSecurityError(str(exc)) from exc

    @staticmethod
    def _read_company(repo, company_id=None):
        from odoo_config_manager import current_odoo_scope

        scope = current_odoo_scope()
        if scope is not None and scope.company_id is not None:
            if company_id is not None and company_id != scope.company_id:
                raise FahasSecurityError("المنشأة المطلوبة لا تطابق نطاق العملية.")
            company_id = scope.company_id
        if company_id is not None and company_id not in repo.get_company_ids():
            raise FahasSecurityError("المنشأة المختارة غير متاحة لهذا الحساب.")
        return company_id

    @staticmethod
    def _company_domain(model, domain, company_id):
        if company_id is None:
            return domain
        if model == "res.company":
            field = "id"
        elif model == "hr.attendance":
            field = "employee_id.company_id"
        elif model in {"hr.employee", "hr.department", "hr.job", "hr.contract", "hr.version", "hr.leave", "hr.payslip", "hr.applicant", "res.partner"}:
            field = "company_id"
        else:
            # Odoo still applies its own record rules under the narrowed company context.
            return domain
        condition = (field, "=", company_id)
        return ["&", condition, *domain] if domain else [condition]

    def execute_query_task(self, task_type: str, params: Dict[str, Any]) -> Dict[str, Any]:
        """
        نقطة الدخول الرئيسية لتنفيذ المهام المحددة المرسلة من «سراج»:
        - يتحقق من أمان المهمة وخلوها من محاولات التعديل أو الحذف.
        - يوجه المهمة إلى طريقة الاستعلام المناسبة.
        - يرجع نتيجة منظمة أو يثير خطأً واضحاً.
        """
        clean_task = (task_type or "").strip()
        if any(forbid in clean_task.lower() for forbid in FORBIDDEN_OPERATIONS):
            raise FahasSecurityError(
                f"العملية «{clean_task}» محظورة على فاحص. اختصاص فاحص محصور في القراءة والاستعلام والتحقق فقط."
            )

        dispatch_map = {
            "list_connections": lambda p: self.list_connections(),
            "list_companies": lambda p: self.list_companies(connection_id=p.get("connection_id")),
            "describe_model": lambda p: self.describe_model(
                model=p.get("model", ""),
                fields=p.get("fields"),
                connection_id=p.get("connection_id"),
            ),
            "count_records": lambda p: self.count_records(
                model=p.get("model", ""),
                domain=p.get("domain"),
                company_id=p.get("company_id"),
                include_archived=p.get("include_archived", False),
                connection_id=p.get("connection_id"),
            ),
            "group_count": lambda p: self.group_count(
                model=p.get("model", ""),
                groupby_field=p.get("groupby_field", "company_id"),
                domain=p.get("domain"),
                include_archived=p.get("include_archived", False),
                connection_id=p.get("connection_id"),
                company_id=p.get("company_id"),
            ),
            "search_records": lambda p: self.search_records(
                model=p.get("model", ""),
                domain=p.get("domain"),
                fields=p.get("fields"),
                limit=p.get("limit", 15),
                offset=p.get("offset", 0),
                order=p.get("order"),
                company_id=p.get("company_id"),
                include_archived=p.get("include_archived", False),
                connection_id=p.get("connection_id"),
            ),
            "read_records": lambda p: self.read_records(
                model=p.get("model", ""),
                ids=p.get("ids", []),
                fields=p.get("fields"),
                connection_id=p.get("connection_id"),
                company_id=p.get("company_id"),
            ),
            "inspect_employee": lambda p: self.inspect_employee(
                employee_query=p.get("query") or p.get("name_or_id", ""),
                limit=p.get("limit", 20),
                connection_id=p.get("connection_id"),
                company_id=p.get("company_id"),
            ),
            "inspect_references": lambda p: self.inspect_references(
                company_val=p.get("company_val", p.get("company")),
                department_val=p.get("department_val", p.get("department")),
                job_val=p.get("job_val", p.get("job")),
                connection_id=p.get("connection_id"),
            ),
        }

        handler = dispatch_map.get(clean_task)
        if not handler:
            raise FahasSecurityError(f"مهمة الاستعلام «{clean_task}» غير معروفة أو غير مصرح بها لدى فاحص.")

        return handler(params)

    # -------------------------------------------------------------------------
    # 1. استعراض الاتصالات والشركات والموديلات
    # -------------------------------------------------------------------------
    def list_connections(self) -> List[Dict[str, Any]]:
        """استعراض اتصالات Odoo المتاحة والمصرح بها."""
        from agents.tool_registry import tool_failure
        from odoo_config_manager import current_odoo_scope

        scope = current_odoo_scope()
        connection_id = scope.connection_id if scope is not None else "default"
        display_name = "الاتصال الأساسي بنظام Odoo" if connection_id == "default" else "اتصال Odoo المحدد"
        try:
            repo = self.get_repository()
            return [
                {
                    "connection_id": connection_id,
                    "name": display_name,
                    "database": repo.db,
                    "url": repo.url,
                    "authenticated_user": repo.username,
                    "uid": repo.uid,
                    "state": "connected",
                }
            ]
        except FahasSecurityError:
            raise
        except Exception as exc:
            status, message = tool_failure(exc)
            return [
                {
                    "connection_id": connection_id,
                    "name": display_name,
                    "state": "error",
                    "status": status,
                    "error": message,
                }
            ]

    def list_companies(self, connection_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """استعراض المنشآت والشركات المصرح بها في النظام."""
        repo = self.get_repository(connection_id)
        try:
            company_id = self._read_company(repo)
            companies = repo.get_accessible_companies()
            return companies if company_id is None else [row for row in companies if row["id"] == company_id]
        except Exception as exc:
            logger.error("فاحص: فشل جلب الشركات: %s", exc)
            raise FahasExecutionError(f"فشل جلب قائمة الشركات من Odoo عبر فاحص: {exc}")

    def describe_model(
        self,
        model: str,
        fields: Optional[List[str]] = None,
        connection_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """فحص حقول الموديل وأنواعها وتسمياتها للمساعدة في بناء الاستعلامات الصحيحة."""
        model_clean = validate_model_name(model)
        repo = self.get_repository(connection_id)
        try:
            attrs = ["string", "type", "help", "relation", "required", "readonly"]
            fields_arg = fields if fields and isinstance(fields, list) else []
            meta = external_call(repo._models.execute_kw,
                repo.db,
                repo.uid,
                repo.api_key,
                model_clean,
                "fields_get",
                [fields_arg],
                {"attributes": attrs},
            )
            return {
                "model": model_clean,
                "fields_count": len(meta),
                "fields": meta,
            }
        except Exception as exc:
            logger.error("فاحص: فشل فحص حقول الموديل %s: %s", model_clean, exc)
            raise FahasExecutionError(f"فشل فحص حقول الموديل «{model_clean}» عبر فاحص: {exc}")

    # -------------------------------------------------------------------------
    # 2. حساب السجلات والبحث والقراءة
    # -------------------------------------------------------------------------
    def count_records(
        self,
        model: str,
        domain: Optional[List[Any]] = None,
        company_id: Optional[int] = None,
        include_archived: bool = False,
        connection_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """حساب عدد السجلات الفعلية المطابقة للشروط عبر search_count."""
        model_clean = validate_model_name(model)
        assert_read_policy(domain=domain)
        repo = self.get_repository(connection_id)

        company_id = self._read_company(repo, company_id)
        query_domain, context = self.count_query(model_clean, domain, company_id, include_archived)
        operation = "search_count"

        try:
            kwargs: Dict[str, Any] = {}
            if context:
                kwargs["context"] = context

            count = external_call(repo._models.execute_kw,
                repo.db,
                repo.uid,
                repo.api_key,
                model_clean,
                operation,
                [query_domain],
                kwargs,
            )
            if type(count) is not int or count < 0:
                raise FahasExecutionError("استجابة تعداد السجلات غير صالحة.")
            from count_evidence import record_count

            record_count(model_clean, operation, company_id, query_domain, context, count)
            return {
                "model": model_clean,
                "count": count,
                "domain": query_domain,
                "company_id": company_id,
                "context": context,
            }
        except ExecutionStopped:
            raise
        except Exception as exc:
            logger.error("فاحص: فشل حساب عدد السجلات في %s: %s", model_clean, type(exc).__name__)
            raise FahasExecutionError(f"فشل حساب عدد السجلات في «{model_clean}» عبر فاحص.") from exc

    @staticmethod
    def count_query(model, domain, company_id, include_archived=False):
        query_domain = FahasAgent._company_domain(model, list(domain) if isinstance(domain, list) else [], company_id)
        context = {}
        if company_id is not None:
            context["allowed_company_ids"] = [company_id]
        if include_archived or any(
            isinstance(clause, (list, tuple)) and clause and clause[0] == "active" for clause in query_domain
        ):
            context["active_test"] = False
        return query_domain, context

    def search_records(
        self,
        model: str,
        domain: Optional[List[Any]] = None,
        fields: Optional[List[str]] = None,
        limit: int = 15,
        offset: int = 0,
        order: Optional[str] = None,
        company_id: Optional[int] = None,
        include_archived: bool = False,
        connection_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """البحث في السجلات وجلب حقول محددة عبر search_read ضمن سقف أمان أقصى 50 سجلاً."""
        model_clean = validate_model_name(model)
        assert_read_policy(fields=fields, domain=domain, order=order)
        repo = self.get_repository(connection_id)

        # ✅ limit=0 يعني "الكل" (حتى 50)
        safe_limit = 50 if limit == 0 else max(1, min(int(limit), 50))
        query_domain = list(domain) if domain and isinstance(domain, list) else []
        if model_clean == "hr.department":
            # Apply after the caller's complete domain, including prefix OR expressions.
            query_domain.extend(("name", "not ilike", marker) for marker in DISCIPLINARY_DEPARTMENT_MARKERS)

        company_id = self._read_company(repo, company_id)
        query_domain = self._company_domain(model_clean, query_domain, company_id)

        context: Dict[str, Any] = {}
        if company_id is not None:
            context["allowed_company_ids"] = [company_id]
        if include_archived or any(isinstance(cond, (list, tuple)) and len(cond) >= 1 and cond[0] == "active" for cond in query_domain):
            context["active_test"] = False

        if fields and isinstance(fields, list):
            safe_fields = sanitize_model_fields(model_clean, fields)
        else:
            safe_fields = default_read_fields(model_clean)
        assert_read_policy(fields=safe_fields)  # بعد تصحيح الأسماء المستعارة

        try:
            kwargs: Dict[str, Any] = {
                "fields": safe_fields,
                "limit": safe_limit,
                "offset": max(0, int(offset)),
            }
            if order:
                kwargs["order"] = str(order)
            if context:
                kwargs["context"] = context

            records = external_call(repo._models.execute_kw,
                repo.db,
                repo.uid,
                repo.api_key,
                model_clean,
                "search_read",
                [query_domain],
                kwargs,
            )
            records = enrich_records_with_aliases(strip_forbidden_keys(records))
            return {
                "model": model_clean,
                "records_count": len(records),
                "records": records,
                "company_id": company_id,
                "domain": query_domain,
            }
        except Exception as exc:
            logger.error("فاحص: فشل البحث في سجلات %s: %s", model_clean, exc)
            raise FahasExecutionError(f"فشل البحث في سجلات «{model_clean}» عبر فاحص: {exc}")

    def list_odoo_capabilities(self):
        """Project fresh evidence for the current scope without returning schema metadata."""
        from odoo_verified_mapping import reference_requirement, verified_mappings

        scope = current_odoo_scope()
        if scope is None or type(scope.company_id) is not int or scope.company_id < 1:
            return {"status": "permission_denied", "items": [], "review_available": False}
        custom = verified_mappings(scope)
        try:
            repository = self.get_repository(scope.connection_id)
        except _RPC_FAILURES as exc:
            return {"status": classify_read_failure(exc, ""), "items": [], "review_available": False}

        items = []
        for model, fields in _BOUNDED_FIELDS.items():
            requirement = CapabilityRequirement(model, (_BOUNDED_ID, _BOUNDED_COMPANY, *fields.values()))
            profile = _bounded_resolver.discover(requirement, scope=scope, repository=repository, use_cache=False)
            items.append({"model": model, "fields": ["id", *fields], "kind": "confirmed", "status": profile.status})
        for mapping in custom:
            if mapping.uid != repository.uid:
                continue
            requirement = reference_requirement(mapping.model, mapping.label_field)
            profile = _bounded_resolver.discover(requirement, scope=scope, repository=repository, use_cache=False)
            status = profile.status
            if status == "available" and not mapping.matches_profile(profile, repository):
                status = "schema_drift"
            if mapping not in verified_mappings(scope):
                continue
            items.append({"model": mapping.model, "fields": ["id", mapping.label_field], "kind": "verified_custom",
                          "status": status, "revision": mapping.revision, "version": mapping.version})
        check_execution()
        return {"status": "available", "items": items, "review_available": False}

    def read_bounded_records(
        self, model: str, fields: list[str], limit: int = BOUNDED_PAGE_LIMIT, after_id: int = 0,
        mapping_revision: str | None = None,
    ) -> dict[str, Any] | CapabilityProfile:
        """Read only the selected fields of a reviewed, company-owned model."""
        check_execution()
        from odoo_verified_mapping import mapping_for_model, reference_requirement

        scope = current_odoo_scope()
        allowed = _BOUNDED_FIELDS.get(model, {})
        mapping = None
        if not allowed:
            mapping = mapping_for_model(scope, model)
            if mapping is None:
                return {"status": "capability_unavailable"}
            if mapping.revision != mapping_revision:
                return {"status": "schema_drift"}
            allowed = {mapping.label_field: RequiredField(mapping.label_field, "char", stored=True)}
        elif mapping_revision is not None:
            raise FahasSecurityError("الإصدار مخصص للخرائط المثبتة.")
        projection = {"id": _BOUNDED_ID, **allowed} if allowed else {}
        if not fields or len(set(fields)) != len(fields) or any(field not in projection for field in fields):
            raise FahasSecurityError("النموذج أو الحقول خارج سياسة القراءة المقيدة.")
        assert_read_policy(fields=fields)
        if type(limit) is not int or not 1 <= limit <= BOUNDED_PAGE_LIMIT:
            raise ValueError("Invalid bounded page limit")
        if type(after_id) is not int or not 0 <= after_id <= 2**31 - 1:
            raise ValueError("Invalid bounded ID cursor")

        requirement = CapabilityRequirement(model, (
            _BOUNDED_ID, _BOUNDED_COMPANY, *(allowed[field] for field in fields if field != "id"),
        ))
        if mapping is not None:
            requirement = reference_requirement(model, mapping.label_field)
        if scope is None or type(scope.company_id) is not int or scope.company_id <= 0:
            return CapabilityProfile(requirement, status="permission_denied")
        company = scope.company_id
        try:
            repo = self.get_repository(scope.connection_id)
            if mapping is not None and mapping.uid != repo.uid:
                return {"status": "permission_denied"}
            profile = _bounded_resolver.discover(requirement, scope=scope, repository=repo, use_cache=False)
            if profile.status != "available":
                return profile
            if mapping is not None and (
                not mapping.matches_profile(profile, repo) or mapping_for_model(scope, model) != mapping
            ):
                return {"status": "schema_drift"}
            check_execution()
            query = [["company_id", "=", company], ["id", ">", after_id]]
            options = {
                "context": {"allowed_company_ids": [company]},
                "fields": [field.name for field in requirement.fields],
                "limit": limit + 1,
                "order": "id asc",
            }
            rows = repo._execute_kw(model, "search_read", [query], options)
        except _RPC_FAILURES as exc:
            return CapabilityProfile(requirement, status=classify_read_failure(exc, model))

        check_execution()
        if mapping is not None and mapping_for_model(scope, model) != mapping:
            return {"status": "schema_drift"}
        if not isinstance(rows, list) or len(rows) > limit + 1:
            return replace(profile, status="unknown")
        records: list[dict[str, Any]] = []
        trimmed = False
        previous_id = after_id
        next_after_id = None
        for row in rows:
            if not isinstance(row, dict):
                return replace(profile, status="schema_incompatible")
            owner = row.get("company_id")
            if not isinstance(owner, (list, tuple)) or len(owner) != 2 or type(owner[0]) is not int or owner[0] != company:
                return replace(profile, status="permission_denied")
            row_id = row.get("id")
            if type(row_id) is not int or not previous_id < row_id <= 2**31 - 1:
                return replace(profile, status="schema_incompatible")
            previous_id = row_id
            record: dict[str, Any] = {}
            for field in fields:
                value = row.get(field)
                if field != "id" and value is not False:
                    if not isinstance(value, str):
                        return replace(profile, status="schema_incompatible")
                    if projection[field].type == "date":
                        try:
                            if date.fromisoformat(value).isoformat() != value:
                                return replace(profile, status="schema_incompatible")
                        except ValueError:
                            return replace(profile, status="schema_incompatible")
                    else:
                        if len(records) < limit:
                            trimmed |= len(value) > _BOUNDED_TEXT_LIMIT
                        value = " ".join(value[:_BOUNDED_TEXT_LIMIT].splitlines())
                record[field] = value
            if len(records) == limit:
                continue
            records.append(record)
            next_after_id = row_id
        result = {
            "model": model,
            "records": records,
            "next_after_id": next_after_id if len(rows) > limit else None,
            "truncated_fields": trimmed,
        }
        from execution_control import current_execution

        control = current_execution()
        if control is not None and control.fahas_inspection is not None:
            from fahas_inspection import record_inspection_page

            record_inspection_page(model, {"domain": query, "options": options}, result)
        return result

    def count_employee_contract_coverage(self, company_id, connection_id=None):
        """Count active employees and contract coverage without reading individual contracts."""
        repo = self.get_repository(connection_id)
        company_id = self._read_company(repo, company_id)
        if company_id is None:
            company_id = self._read_company(repo, repo.get_default_company()["id"])

        options = {"context": {"allowed_company_ids": [company_id], "active_test": True}}
        fields = ["contract_date_start", "contract_ids", "contract_id"]
        schema = repo._execute_kw("hr.employee", "fields_get", [fields], {
            **options, "attributes": ["searchable"],
        })
        contract_field = next((field for field in fields if schema.get(field, {}).get("searchable")), None)
        if contract_field is None:
            raise FahasExecutionError("لا تتوفر بيانات العقود في سجلات الموظفين على إصدار Odoo المتصل.")

        employees = [("company_id", "=", company_id), ("active", "=", True)]
        total = repo._execute_kw("hr.employee", "search_count", [employees], options)
        with_contract = repo._execute_kw(
            "hr.employee", "search_count", [employees + [(contract_field, "!=", False)]], options,
        )
        return total, with_contract

    def get_employee_contract(self, employee_id_or_name, company_id, connection_id=None):
        """Read the contract for one verified employee via the operator-only tool."""
        from datetime import date
        from xmlrpc.client import Fault

        repo = self.get_repository(connection_id)
        if not company_id or company_id not in repo.get_company_ids():
            raise FahasSecurityError("لا يمكن قراءة العقد خارج المنشأة المصرح بها.")
        reference = str(employee_id_or_name).strip()
        by_id = reference.isdecimal()
        domain = [("id", "=", int(reference))] if by_id else [("name", "=ilike", reference)]
        employees = self.search_records("hr.employee", domain, ["id", "name"], limit=2,
                                        company_id=company_id, connection_id=connection_id)["records"]
        if len(employees) != 1:
            return {"found": False, "message": "لم تُحدد نتيجة واحدة لموظف في المنشأة المختارة."}
        employee = employees[0]
        aliases = {
            "wage": ("wage",), "date_start": ("contract_date_start", "date_start"),
            "date_end": ("contract_date_end", "date_end"), "state": ("state",),
            "housing_allowance": ("housing_allowance", "l10n_sa_housing_allowance"),
            "transport_allowance": ("transport_allowance", "transportation_allowance", "l10n_sa_transportation_allowance"),
        }
        accessible_model = False
        for model in ("hr.contract", "hr.version"):
            try:
                schema = repo._execute_kw(model, "fields_get", [["employee_id", *{field for names in aliases.values() for field in names}]])
            except Fault as exc:
                if "doesn't exist" in exc.faultString.lower() or "does not exist" in exc.faultString.lower() or "invalid model" in exc.faultString.lower():
                    continue
                raise
            if "employee_id" not in schema:
                continue
            accessible_model = True
            fields = {key: next((field for field in names if field in schema), None) for key, names in aliases.items()}
            cols = list(dict.fromkeys(field for field in fields.values() if field))
            order = f"{fields['date_start']} desc, id desc" if fields["date_start"] else "id desc"
            records = repo._execute_kw(model, "search_read", [[("employee_id", "=", employee["id"])]], {
                "fields": cols, "context": {"allowed_company_ids": [company_id]}, "order": order, "limit": 20,
            })
            if records:
                today = date.today().isoformat()
                current = next((row for row in records if row.get(fields["state"]) == "open" or (
                    row.get(fields["date_start"]) and row[fields["date_start"]] <= today
                    and (not row.get(fields["date_end"]) or row[fields["date_end"]] >= today)
                )), records[0])
                return {"found": True, "employee_name": employee["name"], "employee_id": employee["id"],
                        **{key: current.get(field) if field else None for key, field in fields.items()}}
        return {"found": False, "employee_name": employee["name"], "message": (
            f"لا يوجد عقد مسجّل للموظف «{employee['name']}» في Odoo." if accessible_model
            else "تعذّرت قراءة العقود في قاعدة Odoo المتصلة."
        )}

    def group_count(
        self,
        model: str,
        groupby_field: str = "company_id",
        domain: Optional[List[Any]] = None,
        include_archived: bool = False,
        connection_id: Optional[str] = None,
        company_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        حساب عدد السجلات مجمعة حسب الحقل المحدد (company_id افتراضياً).
        يستخدم formatted_read_group (Odoo 19) أو read_group (الإصدارات الأقدم).
        يكمل الشركات الفارغة بالصفر.
        """
        model_clean = validate_model_name(model)
        assert_read_policy(domain=domain, groupby_field=groupby_field)
        repo = self.get_repository(connection_id)

        selected_company = self._read_company(repo, company_id)
        query_domain = list(domain) if isinstance(domain, list) else []
        query_domain = self._company_domain(model_clean, query_domain, selected_company)

        # معالجة المؤرشفين
        context: Dict[str, Any] = {}
        if selected_company is not None:
            context["allowed_company_ids"] = [selected_company]
        is_archived_query = include_archived or any(
            isinstance(cond, (list, tuple)) and len(cond) >= 1 and cond[0] == "active"
            for cond in query_domain
        )
        if is_archived_query:
            context["active_test"] = False

        try:
            kwargs: Dict[str, Any] = {}
            if context:
                kwargs["context"] = context

            # محاولة formatted_read_group أولاً (Odoo 19+)
            groups = []
            try:
                groups = external_call(repo._models.execute_kw,
                    repo.db,
                    repo.uid,
                    repo.api_key,
                    model_clean,
                    "formatted_read_group",
                    [query_domain, [groupby_field], [groupby_field]],
                    kwargs,
                )
            except Exception:
                # العودة إلى read_group التقليدي
                groups = external_call(repo._models.execute_kw,
                    repo.db,
                    repo.uid,
                    repo.api_key,
                    model_clean,
                    "read_group",
                    [query_domain, ["__count"], [groupby_field]],
                    kwargs,
                )

            # تنسيق النتائج
            company_counts = {}
            total = 0

            for group in groups:
                if groupby_field == "company_id":
                    # group["company_id"] قد يكون tuple (id, name) أو int أو False
                    company_info = group.get("company_id")
                    if isinstance(company_info, (list, tuple)) and len(company_info) >= 2:
                        group_id = company_info[0]
                        company_name = company_info[1]
                    elif isinstance(company_info, int):
                        group_id = company_info
                        company_name = f"Company {group_id}"
                    else:
                        group_id = None
                        company_name = "بدون شركة"
                else:
                    group_id = group.get(groupby_field)
                    company_name = str(group_id)

                count = group.get("__count", group.get(f"{groupby_field}_count", 0))
                company_counts[group_id] = {
                    "id": group_id,
                    "name": company_name,
                    "count": int(count)
                }
                total += int(count)

            # إضافة الشركات المفقودة بالصفر (إذا كان groupby_field هو company_id)
            if groupby_field == "company_id":
                all_companies = repo.get_accessible_companies()
                if selected_company is not None:
                    all_companies = [row for row in all_companies if row["id"] == selected_company]
                for company in all_companies:
                    company_id = company["id"]
                    if company_id not in company_counts:
                        company_counts[company_id] = {
                            "id": company_id,
                            "name": company.get("name", f"Company {company_id}"),
                            "count": 0
                        }

            return {
                "model": model_clean,
                "groupby_field": groupby_field,
                "groups": list(company_counts.values()),
                "total": total,
                "domain": query_domain,
                "context": context,
            }

        except Exception as exc:
            logger.error("فاحص: فشل تجميع السجلات في %s: %s", model_clean, exc)
            raise FahasExecutionError(f"فشل تجميع السجلات في «{model_clean}» عبر فاحص: {exc}")

    def read_records(
        self,
        model: str,
        ids: List[int],
        fields: Optional[List[str]] = None,
        connection_id: Optional[str] = None,
        company_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """قراءة تفاصيل سجلات محددة بأرقام معرفاتها عبر read."""
        model_clean = validate_model_name(model)
        assert_read_policy(fields=fields)
        repo = self.get_repository(connection_id)

        if not ids or not isinstance(ids, list):
            raise FahasExecutionError("يلزم تمرير قائمة معرّفات (ids) صحيحة لقراءتها.")

        clean_ids = [int(i) for i in ids[:50]]
        safe_fields = sanitize_model_fields(model_clean, fields) if fields and isinstance(fields, list) else []
        if not safe_fields:  # بلا حقول يعيد Odoo كل الحقول (رواتب وهويات): نستخدم الافتراضي الآمن
            safe_fields = default_read_fields(model_clean)
        assert_read_policy(fields=safe_fields)

        company_id = self._read_company(repo, company_id)
        method = "read"
        arguments = [clean_ids]
        options: Dict[str, Any] = {"fields": safe_fields}
        if company_id is not None:
            method = "search_read"
            arguments = [self._company_domain(model_clean, [("id", "in", clean_ids)], company_id)]
            options["context"] = {"allowed_company_ids": [company_id], "active_test": False}
        try:
            records = external_call(repo._models.execute_kw,
                repo.db,
                repo.uid,
                repo.api_key,
                model_clean,
                method,
                arguments,
                options,
            )
            records = enrich_records_with_aliases(strip_forbidden_keys(records))
            return {
                "model": model_clean,
                "records_count": len(records),
                "records": records,
            }
        except Exception as exc:
            logger.error("فاحص: فشل قراءة سجلات %s: %s", model_clean, exc)
            raise FahasExecutionError(f"فشل قراءة السجلات في «{model_clean}» عبر فاحص: {exc}")

    # -------------------------------------------------------------------------
    # 3. التحقق المرجعي وفحص الموظفين والأقسام
    # -------------------------------------------------------------------------
    def inspect_employee(
        self,
        employee_query: str,
        limit: int = 20,
        connection_id: Optional[str] = None,
        company_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """البحث الشامل والتحقق من سجل الموظف في Odoo بالاسم أو المعرف أو البريد."""
        repo = self.get_repository(connection_id)
        selected_company = self._read_company(repo, company_id)
        try:
            if selected_company is None:
                return strip_forbidden_keys(repo.search_employee_candidates(employee_query, limit=limit))
            return strip_forbidden_keys(repo.search_employee_candidates(
                employee_query, limit=limit, company_id=selected_company
            ))
        except Exception as exc:
            logger.error("فاحص: فشل فحص الموظف: %s", exc)
            raise FahasExecutionError(f"فشل فحص بيانات الموظف عبر فاحص: {exc}")

    def inspect_references(
        self,
        company_val: Optional[str] = None,
        department_val: Optional[str] = None,
        job_val: Optional[str] = None,
        connection_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        فحص السجلات المباشرة والمؤرشفة لمطابقة المراجع (الشركة، القسم، المسمى)،
        وفق تنفيذ فاحص المعتمد في منظومة المعالجة والاستشارة التشخيصية.
        """
        repo = self.get_repository(connection_id)
        try:
            companies = repo.get_accessible_companies()
            selected_company = self._read_company(repo)
            company_ids = [selected_company] if selected_company is not None else repo.get_company_ids()
            companies = [c for c in companies if c["id"] in company_ids]
            departments = repo.get_departments(company_ids=company_ids)
            jobs = repo.get_jobs(company_ids=company_ids)

            def match_key(s: str) -> str:
                return re.sub(r"\s+", "", (s or "").strip().lower())

            report: Dict[str, Any] = {
                "company_exists": False,
                "company_archived": False,
                "matched_company_id": None,
                "department_exists": False,
                "department_archived": False,
                "job_exists": False,
                "job_archived": False,
            }

            if company_val:
                for c in companies:
                    if match_key(c.get("name") or "") == match_key(company_val):
                        report["company_exists"] = True
                        report["company_archived"] = (c.get("active") is False)
                        report["matched_company_id"] = c.get("id")
                        break

            comp_id = report["matched_company_id"]

            if department_val:
                for d in departments:
                    d_comp = d.get("company_id")
                    d_cid = d_comp[0] if isinstance(d_comp, (list, tuple)) else d_comp
                    if comp_id and d_cid and d_cid != comp_id:
                        continue
                    if match_key(d.get("complete_name") or "") == match_key(department_val) or match_key(d.get("name") or "") == match_key(department_val):
                        report["department_exists"] = True
                        report["department_archived"] = (d.get("active") is False)
                        break

            if job_val:
                for j in jobs:
                    j_comp = j.get("company_id")
                    j_cid = j_comp[0] if isinstance(j_comp, (list, tuple)) else j_comp
                    if comp_id and j_cid and j_cid != comp_id:
                        continue
                    if match_key(j.get("name") or "") == match_key(job_val):
                        report["job_exists"] = True
                        report["job_archived"] = (j.get("active") is False)
                        break

            return report
        except Exception as exc:
            logger.error("فاحص: فشل فحص المراجع: %s", exc)
            raise FahasExecutionError(f"فشل فحص المراجع عبر فاحص: {exc}")

    def get_departments(
        self,
        company_ids: Optional[List[int]] = None,
        connection_id: Optional[str] = None,
        *,
        company_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """استرجاع قائمة الأقسام من Odoo."""
        repo = self.get_repository(connection_id)
        company_id = self._read_company(repo, company_id)
        if company_id is not None:
            company_ids = [company_id]
        return [
            record for record in repo.get_departments(company_ids=company_ids)
            if not any(marker in (record.get("name") or "") for marker in DISCIPLINARY_DEPARTMENT_MARKERS)
        ]

    def get_jobs(
        self,
        company_ids: Optional[List[int]] = None,
        connection_id: Optional[str] = None,
        *,
        company_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """استرجاع قائمة الوظائف من Odoo."""
        repo = self.get_repository(connection_id)
        selected_company = self._read_company(repo, company_id)
        return repo.get_jobs(company_ids=[selected_company] if selected_company is not None else company_ids)

    def verify_record_status(
        self,
        model: str,
        record_id: int,
        expected_state: str,
        connection_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        التحقق المستقل بعد التنفيذ بواسطة فاحص:
        - للأرشفة (archived): التحقق من وجود السجل مع حالة active=False.
        - للحذف (deleted): التحقق من غياب السجل تماماً حتى مع active_test=False (include_archived=True).
        - أخطاء الاتصال أو الصلاحيات لا تعتبر دليلاً على غياب السجل؛ تعيد state="inconclusive".
        """
        model_clean = validate_model_name(model)
        try:
            if expected_state == "archived":
                res = self.search_records(
                    model=model_clean,
                    domain=[("id", "=", record_id)],
                    fields=["id", "name", "active"],
                    include_archived=True,
                    connection_id=connection_id,
                )
                records = res.get("records", [])
                if not records:
                    return {"verified": False, "state": "not_found", "message": "لم يتم العثور على السجل في Odoo."}
                rec = records[0]
                is_active = rec.get("active", True)
                if not is_active:
                    return {"verified": True, "state": "archived", "record": rec}
                return {"verified": False, "state": "still_active", "record": rec}

            elif expected_state in ("active", "unarchived"):
                res = self.search_records(
                    model=model_clean,
                    domain=[("id", "=", record_id)],
                    fields=["id", "name", "active"],
                    include_archived=True,
                    connection_id=connection_id,
                )
                records = res.get("records", [])
                if not records:
                    return {"verified": False, "state": "not_found", "message": "لم يتم العثور على السجل في Odoo."}
                rec = records[0]
                is_active = rec.get("active", False)
                if is_active:
                    return {"verified": True, "state": "active", "record": rec}
                return {"verified": False, "state": "still_archived", "record": rec}

            elif expected_state == "deleted":
                res = self.count_records(
                    model=model_clean,
                    domain=[("id", "=", record_id)],
                    include_archived=True,
                    connection_id=connection_id,
                )
                count = res.get("count")
                if type(count) is not int or count < 0:
                    return {"verified": False, "state": "inconclusive"}
                if count == 0:
                    return {"verified": True, "state": "deleted"}
                return {"verified": False, "state": "still_exists", "count": count}

            return {"verified": False, "state": "unknown_expected_state"}

        except ExecutionStopped:
            raise
        except Exception as exc:
            logger.warning("فاحص: تعذر التحقق المستقل من حالة السجل %s: %s", record_id, type(exc).__name__)
            return {
                "verified": False,
                "state": "inconclusive",
                "error": type(exc).__name__,
                "message": "نتيجة التحقق غير محسومة بسبب تعذر الاتصال أو نقص الصلاحيات؛ لا يمكن إعلان النجاح.",
            }


# توفير اسم مرادف للتوافق: FahasService هي الخدمة الإجرائية، بينما FahasAgent المعتمد هو مشتق BaseAgent في agents.fahas_agent
FahasService = FahasAgent


def get_fahas_agent() -> FahasAgent:
    """الحصول على النسخة الحالية لخدمة فاحص الإجرائية."""
    return FahasAgent.get_instance()


get_fahas_service = get_fahas_agent
