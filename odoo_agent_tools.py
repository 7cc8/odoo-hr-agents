"""
مواصفات مهام وأدوات الاستعلام الحصرية لـ «فاحص» بتنسيق «سراج» (Strict Read-Only Odoo Agent Tools)
=================================================================================================
يوفر هذا الملف:
1. مواصفات استدعاء الأدوات (SERAJ_ODOO_TOOLS_SCHEMA) التي يستخدمها «سراج» لتنسيق مهام الاستعلام.
2. بوابة تفويض المهام المباشرة إلى وكيل الاستعلام والقراءة والتحقق المعتمد «فاحص» (FahasAgent).
3. لا ينفذ سراج أي استعلامات مباشرة أو مسار قراءة موازٍ، بل يفوّض المهام حصرياً إلى «فاحص».

المهام الـ 6 المعتمدة لدى «فاحص»:
1. list_connections: استعراض الاتصالات المتاحة والمصرح بها
2. list_companies: استعراض الشركات المصرح بها ضمن الاتصال المحدد
3. describe_model: فحص حقول الموديل وأنواعها والوصف عبر fields_get
4. count_records: حساب عدد السجلات المطابقة للشروط عبر search_count
5. search_records: استعلام السجلات وجلب حقول محددة عبر search_read
6. read_records: قراءة سجلات محددة بالمعرفات عبر read

الضوابط الأمنية:
- لا وجود لأي أداة كتابة (create) أو تعديل (write) أو حذف (unlink).
- لا وجود لـ execute_kw عام أو مفتوح.
- التحقق الصارم من أسماء الموديلات المصرح بقراءتها عبر فاحص.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fahas_service import (
    BOUNDED_PAGE_LIMIT,
    FahasAgent,
    FahasExecutionError,
    FahasSecurityError,
    FORBIDDEN_OPERATIONS,
    SAFE_MODEL_PREFIXES,
    get_fahas_agent,
    validate_model_name,
)
from odoo_readonly_repository import OdooReadonlyRepository, OdooReadonlyRepositoryError
from odoo_verified_mapping import CUSTOM_MODEL_PATTERN, REFERENCE_FIELDS

logger = logging.getLogger("odoo_agent_tools")

# إعادة تصدير الأخطاء للتوافق البرمجي الكامل مع الاختبارات القديمة
OdooToolSecurityError = FahasSecurityError
OdooToolExecutionError = FahasExecutionError
_validate_model_name = validate_model_name


def _get_repository(connection_id: Optional[str] = None) -> OdooReadonlyRepository:
    """جلب مستودع القراءة الأساسي المستخدم لدى فاحص (يدعم التعديل أثناء الاختبارات mock)."""
    from odoo_config_manager import resolve_odoo_connection

    scope = resolve_odoo_connection(connection_id)
    repo = OdooReadonlyRepository(**scope.require_credentials())
    repo._connection_id = scope.connection_id
    repo.connect()
    return repo


# =============================================================================
# 1. دوال تفويض مهام الاستعلام والقراءة حصرياً إلى وكيل «فاحص»
# =============================================================================

def list_odoo_capabilities():
    return get_fahas_agent().list_odoo_capabilities()


def read_bounded_records(
    model: str, fields: list[str], limit: int = BOUNDED_PAGE_LIMIT, after_id: int = 0,
    mapping_revision: str | None = None,
):
    return get_fahas_agent().read_bounded_records(model, fields, limit, after_id, mapping_revision)


BOUNDED_READ_PARAMETERS = {
    "properties": {
        "model": {
            "type": "string",
            "anyOf": [
                {"enum": ["hr.job", "hr.end.service.benefit"]},
                {"pattern": CUSTOM_MODEL_PATTERN},
            ],
        },
        "fields": {
            "type": "array", "minItems": 1, "maxItems": 2, "uniqueItems": True,
            "items": {"type": "string", "enum": ["id", "date", *REFERENCE_FIELDS]},
        },
        "limit": {"type": "integer", "minimum": 1, "maximum": BOUNDED_PAGE_LIMIT},
        "after_id": {"type": "integer", "minimum": 0, "maximum": 2**31 - 1},
        "mapping_revision": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
    },
    "required": ["model", "fields"],
    "if": {"properties": {"model": {"pattern": CUSTOM_MODEL_PATTERN}}},
    "then": {"required": ["mapping_revision"]},
}


def list_connections() -> List[Dict[str, Any]]:
    """استعراض الاتصالات المتاحة والمصرح بها بقاعدة بيانات Odoo عبر فاحص."""
    return get_fahas_agent().list_connections()


def list_companies(connection_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """استعراض الشركات المصرح بها للمستخدم ضمن الاتصال المحدد عبر فاحص دون تثبيت أي شركة."""
    return get_fahas_agent().list_companies(connection_id=connection_id)


def describe_model(
    model: str,
    fields: Optional[List[str]] = None,
    connection_id: Optional[str] = None,
) -> Dict[str, Any]:
    """فحص حقول الموديل وأنواعها وتسمياتها عبر فاحص للمساعدة في بناء الاستعلامات الصحيحة."""
    return get_fahas_agent().describe_model(
        model=model,
        fields=fields,
        connection_id=connection_id,
    )


def count_records(
    model: str,
    domain: Optional[List[Any]] = None,
    company_id: Optional[int] = None,
    include_archived: bool = False,
    connection_id: Optional[str] = None,
) -> Dict[str, Any]:
    """حساب عدد السجلات المطابقة للشروط عبر search_count بواسطة وكيل فاحص بدقة وأمان."""
    return get_fahas_agent().count_records(
        model=model,
        domain=domain,
        company_id=company_id,
        include_archived=include_archived,
        connection_id=connection_id,
    )


def search_records(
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
    """البحث في السجلات وجلب الحقول المطلوبة عبر search_read بواسطة فاحص ضمن سقف أمان أقصى 50 سجلاً."""
    return get_fahas_agent().search_records(
        model=model,
        domain=domain,
        fields=fields,
        limit=limit,
        offset=offset,
        order=order,
        company_id=company_id,
        include_archived=include_archived,
        connection_id=connection_id,
    )


def read_records(
    model: str,
    ids: List[int],
    fields: Optional[List[str]] = None,
    connection_id: Optional[str] = None,
    company_id: Optional[int] = None,
) -> Dict[str, Any]:
    """قراءة تفاصيل سجلات محددة بأرقام معرفاتها عبر read بواسطة وكيل فاحص."""
    return get_fahas_agent().read_records(
        model=model,
        ids=ids,
        fields=fields,
        connection_id=connection_id,
        company_id=company_id,
    )


# =============================================================================
# 2. تعريف مواصفات المهام والأدوات بصيغة Tool Calling لسراج
# =============================================================================

SERAJ_ODOO_TOOLS_SCHEMA: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_connections",
            "description": "طلب من فاحص: استعراض اتصالات Odoo المتاحة والمصرح بها حالياً في النظام.",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_companies",
            "description": "طلب من فاحص: استعراض قائمة الشركات والمنشآت المتاحة والمصرح بها في قاعدة بيانات Odoo.",
            "parameters": {
                "type": "object",
                "properties": {
                    "connection_id": {
                        "type": "string",
                        "description": "معرف الاتصال الاختياري (افتراضياً: default)",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "describe_model",
            "description": "طلب من فاحص: فحص حقول الموديل المعتمدة (مثل hr.employee أو res.company) ومعرفة أسمائها وأنواعها.",
            "parameters": {
                "type": "object",
                "properties": {
                    "model": {
                        "type": "string",
                        "description": "اسم الموديل المطلوب فحصه (مثل: hr.employee, hr.department, hr.job)",
                    },
                    "fields": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "قائمة اختيارية بأسماء حقول معينة لفحصها بدلاً من جلب كل الحقول",
                    },
                    "connection_id": {
                        "type": "string",
                        "description": "معرف الاتصال الاختياري",
                    },
                },
                "required": ["model"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "count_records",
            "description": "طلب من فاحص: حساب العدد الدقيق للسجلات في Odoo المطابقة لشروط معينة (مثل: كم عدد الموظفين؟). ممنوع البحث بالاسم عند طلب العدد.",
            "parameters": {
                "type": "object",
                "properties": {
                    "model": {
                        "type": "string",
                        "description": "اسم الموديل (مثل: hr.employee)",
                    },
                    "domain": {
                        "type": "array",
                        "description": "شروط التصفية بتنسيق Odoo Domain (مثل: [['active', '=', True]])",
                        "items": {"anyOf": [{"type": "array"}, {"enum": ["&", "|", "!"]}]},
                    },
                    "company_id": {
                        "type": "integer",
                        "description": "معرف المنشأة أو الشركة لتصفية السجلات بها حصراً إن طُلب ذلك",
                    },
                    "include_archived": {
                        "type": "boolean",
                        "description": "تفعيل البحث في السجلات غير النشطة والمؤرشفة (active=False)",
                    },
                    "connection_id": {
                        "type": "string",
                        "description": "معرف الاتصال الاختياري",
                    },
                },
                "required": ["model"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_records",
            "description": "طلب من فاحص: البحث والاستعلام في سجلات Odoo واستخراج حقول محددة (مثل: ابحث عن موظف اسمه أحمد، قائمة الأقسام، إلخ).",
            "parameters": {
                "type": "object",
                "properties": {
                    "model": {
                        "type": "string",
                        "description": "اسم الموديل (مثل: hr.employee, hr.department, hr.job)",
                    },
                    "domain": {
                        "type": "array",
                        "description": "شروط البحث كـ Odoo Domain (مثل: [['name', 'ilike', 'أحمد']])",
                        "items": {"anyOf": [{"type": "array"}, {"enum": ["&", "|", "!"]}]},
                    },
                    "fields": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "قائمة الحقول المحددة المراد جلبها في Odoo (ملاحظة: الحقول المرجعية تنتهي بـ _id مثل: ['id', 'name', 'work_email', 'job_id', 'department_id', 'company_id'] ولا يوجد department_name)",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                        "description": "الحد الأقصى للسجلات المرجعة (الافتراضي 15، والحد الأقصى 50)",
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "إزاحة النتائج للصفحات المتتالية",
                    },
                    "order": {
                        "type": "string",
                        "description": "ترتيب النتائج (مثل: 'name asc' أو 'id desc')",
                    },
                    "company_id": {
                        "type": "integer",
                        "description": "معرف الشركة لتصفية النتائج",
                    },
                    "include_archived": {
                        "type": "boolean",
                        "description": "البحث في السجلات المؤرشفة وغير النشطة",
                    },
                    "connection_id": {
                        "type": "string",
                        "description": "معرف الاتصال الاختياري",
                    },
                },
                "required": ["model"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_records",
            "description": "طلب من فاحص: قراءة وتفصيل سجلات محددة بأرقام معرّفاتها (IDs) المعروفة مسبقاً.",
            "parameters": {
                "type": "object",
                "properties": {
                    "model": {
                        "type": "string",
                        "description": "اسم الموديل (مثل: hr.employee)",
                    },
                    "ids": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "قائمة بأرقام معرّفات السجلات المراد قراءتها (مثال: [15, 147])",
                    },
                    "fields": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "قائمة الحقول المراد قراءتها (مثل: ['id', 'name', 'department_id', 'job_id'])",
                    },
                    "company_id": {"type": "integer", "description": "معرف الشركة"},
                    "connection_id": {
                        "type": "string",
                        "description": "معرف الاتصال الاختياري",
                    },
                },
                "required": ["model", "ids"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "consult_mudaqqiq_labor_law",
            "description": "طلب استشارة نظامية وقانونية حصرية من وكيل التدقيق والامتثال «مدقق»: استعلام نصوص مواد نظام العمل السعودي واللوائح التنفيذية، مثل ساعات العمل الرسمية (بما فيها شهر رمضان للمسلمين بالمادة 98)، فترات التجربة (المادة 53)، مكافأة نهاية الخدمة (المادة 84)، الإجازات، والضوابط النظامية.",
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": "موضوع الاستفسار أو الكلمات المفتاحية (مثل: ساعات العمل في رمضان للمسلمين، فترة التجربة، إجازة الوضع، نهاية الخدمة)",
                    },
                    "article_number": {
                        "type": "integer",
                        "description": "رقم المادة القانونية في نظام العمل إن كان محدداً (مثل: 98 أو 53)",
                    },
                },
                "required": ["topic"],
            },
        },
    },
]


def consult_mudaqqiq_labor_law(
    topic: str = "",
    article_number: Optional[int] = None,
    query: Optional[str] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """استشارة وكيل التدقيق وامتثال نظام العمل السعودي (مدقق)."""
    from agents.mudaqqiq_agent import get_mudaqqiq_agent
    mudaqqiq = get_mudaqqiq_agent()
    effective_topic = topic or query or kwargs.get("subject", "")
    return mudaqqiq.consult_labor_law(query=effective_topic, article_number=article_number)


def execute_tool_call(tool_name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
    """
    تنفيذ استدعاء الأداة وتوجيهه للوكيل المختص:
    - الأدوات القانونية ونظام العمل -> وكيل التدقيق «مدقق» (Mudaqqiq).
    - أدوات قراءة واستعلام Odoo -> وكيل الفحص «فاحص» (Fahas).
    """
    from agents.tool_registry import ToolRegistry

    if any(operation in tool_name.lower() for operation in FORBIDDEN_OPERATIONS):
        raise OdooToolSecurityError("فاحص مختص بالقراءة فقط.")
    try:
        return ToolRegistry.get_instance().execute_tool(
            tool_name, "seraj", arguments, read_only=True,
        )
    except PermissionError as exc:
        if isinstance(exc, OdooToolSecurityError):
            raise
        raise OdooToolSecurityError(str(exc)) from exc
