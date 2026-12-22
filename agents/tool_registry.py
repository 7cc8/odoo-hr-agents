"""
Tool Registry - مدير الأدوات الموحد
====================================
يُدير كل الأدوات المتاحة للوكلاء مع:
- تسجيل الأدوات وتعريفها
- التحقق من الصلاحيات
- تتبع الاستخدام
"""
from __future__ import annotations

import inspect
import json
import logging
import math
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set
from xmlrpc.client import Fault, ProtocolError

from httpx import TransportError
from jsonschema import Draft202012Validator, validators

logger = logging.getLogger("tool_registry")


class ToolNotFound(ValueError):
    """No registered or explicitly supported legacy tool."""


class InvalidToolArguments(ValueError):
    """Arguments do not meet the registered contract."""


HR_CALCULATION_TOOLS = frozenset({
    "calculate_end_of_service", "calculate_gosi", "calculate_overtime",
    "get_annual_leave_entitlement", "validate_probation_period", "validate_loan_deduction",
})
WITHDRAWN_CALCULATION_TOOL = "run_hr_calculation_sandbox"


def parse_tool_arguments(raw: Any, *, tool_name: str = "") -> Dict[str, Any]:
    calculation = isinstance(tool_name, str) and tool_name in HR_CALCULATION_TOOLS
    if calculation and ((isinstance(raw, str) and len(raw) > 4096)
                        or (isinstance(raw, dict) and len(raw) > 5)):
        raise InvalidToolArguments("معاملات الحساب أكبر من الحد المسموح.")

    def reject_constant(value):
        raise ValueError("JSON numbers must be finite")

    def unique_properties(pairs):
        value = dict(pairs)
        if len(pairs) != len(value):
            raise ValueError("Duplicate JSON properties")
        return value

    def bounded_integer(value):
        if len(value.lstrip("-")) > 19:
            raise ValueError("Integer exceeds calculation bounds")
        return int(value)

    def bounded_float(value):
        if len(value) > 64:
            raise ValueError("Number exceeds calculation bounds")
        parsed = float(value)
        mantissa = value.lower().partition("e")[0]
        if not math.isfinite(parsed) or (parsed == 0 and any(c in "123456789" for c in mantissa)):
            raise ValueError("Number is outside the floating-point range")
        return parsed

    hooks = {"parse_int": bounded_integer, "parse_float": bounded_float} if calculation else {}
    try:
        args = json.loads(raw, parse_constant=reject_constant, object_pairs_hook=unique_properties, **hooks) if isinstance(raw, str) else raw
    except (ValueError, RecursionError) as exc:
        raise InvalidToolArguments("معاملات الأداة ليست JSON صالحًا.") from exc
    if not isinstance(args, dict):
        raise InvalidToolArguments("يجب أن تكون معاملات الأداة كائن JSON.")
    if calculation and len(args) > 5:
        raise InvalidToolArguments("معاملات الحساب أكبر من الحد المسموح.")
    return args


STRICT_TOOL_VALIDATOR = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine_many({
        "integer": lambda _, value: type(value) is int,
        "number": lambda _, value: type(value) is int or (type(value) is float and math.isfinite(value)),
        "array": lambda _, value: isinstance(value, (list, tuple)),
    }),
)

# These routes already exist in Fahas and use the same Odoo read policies as the registered functions.
LEGACY_FAHAS_READS = frozenset({
    "list_connections", "list_companies", "describe_model", "count_records", "search_records",
    "read_records", "group_count", "inspect_employee", "inspect_references",
})


CAPABILITY_FAILURE_MESSAGES = {
    "capability_unavailable": "القدرة المطلوبة غير متاحة في هذا النطاق.",
    "missing_model": "الموديل المطلوب غير متاح.",
    "missing_module": "الموديول المطلوب غير مثبت.",
    "authentication_failed": "لم يقبل Odoo بيانات المصادقة.",
    "introspection_restricted": "تعذر إثبات الحقول المطلوبة من المخطط المرئي.",
    "access_probe_unsupported": "لا توجد طريقة فحص صلاحية مدعومة.",
    "schema_incompatible": "مخطط Odoo غير متوافق مع العملية المطلوبة.",
    "schema_drift": "تغير مخطط Odoo المعتمد.",
    "unknown": "لا تتوفر أدلة كافية لإثبات القدرة.",
}


TOOL_ERROR_MESSAGES = {
    **CAPABILITY_FAILURE_MESSAGES,
    "permission_denied": "رفض أمني: لا تملك صلاحية تنفيذ الأداة في هذا النطاق.",
    "service_unavailable": "خدمة الأداة غير متاحة حاليًا.",
    "execution_failure": "تعذّر تنفيذ الأداة. لا توجد نتيجة مؤكدة لهذه المحاولة.",
}


def tool_failure(exc: Exception) -> tuple[str, str]:
    from odoo_config_manager import OdooConnectionScopeError
    from odoo_readonly_repository import OdooReadonlyAuthenticationError

    if isinstance(exc, ToolNotFound):
        return "tool_not_found", "الأداة غير متاحة في هذا المسار."
    if isinstance(exc, InvalidToolArguments):
        return "invalid_arguments", str(exc)
    cause: BaseException | None = exc
    while cause is not None:
        # Odoo /xmlrpc/2 uses 3 for AccessDenied and 4 for AccessError.
        if isinstance(cause, OdooReadonlyAuthenticationError) or (
            isinstance(cause, ProtocolError) and cause.errcode == 401
        ) or (isinstance(cause, Fault) and cause.faultCode == 3):
            return "permission_denied", "رفض أمني: لم يقبل Odoo بيانات المصادقة."
        if isinstance(cause, (PermissionError, OdooConnectionScopeError)) or (
            isinstance(cause, ProtocolError) and cause.errcode == 403
        ) or (isinstance(cause, Fault) and cause.faultCode == 4):
            return "permission_denied", TOOL_ERROR_MESSAGES["permission_denied"]
        if isinstance(cause, (ConnectionError, TimeoutError, TransportError)) or (
            isinstance(cause, ProtocolError) and (cause.errcode == 429 or cause.errcode >= 500)
        ):
            return "service_unavailable", TOOL_ERROR_MESSAGES["service_unavailable"]
        cause = cause.__cause__ or (None if cause.__suppress_context__ else cause.__context__)
    return "execution_failure", TOOL_ERROR_MESSAGES["execution_failure"]


def tool_result_status(name: str, value: Any) -> str:
    """Classify current service contracts, all of which require an explicit return value."""
    from odoo_capability_service import CapabilityProfile

    if isinstance(value, CapabilityProfile):
        if value.status == "available":
            return "success"
        return value.status if value.status in TOOL_ERROR_MESSAGES else "execution_failure"
    if isinstance(value, dict):
        status = value.get("status")
        if isinstance(status, str) and status in CAPABILITY_FAILURE_MESSAGES:
            return status
        if status in ("permission_denied", "forbidden"):
            return "permission_denied"
        if status in ("unavailable", "service_unavailable"):
            return "service_unavailable"
        if status in ("error", "failed", "failure") or value.get("success") is False:
            return "execution_failure"
        if name in {"search_records", "read_records", "inspect_employee", "read_bounded_records"} and value.get("records") == []:
            return "empty_result"
        if name == "get_employee_contract" and value.get("found") is False:
            return "empty_result"
    if name in {"list_companies", "list_connections", "recall_company_policies", "inspect_employee",
                "get_departments", "get_jobs"} and value == []:
        return "empty_result"
    if name == "list_connections" and isinstance(value, list) and value and all(
        isinstance(entry, dict) and entry.get("state") == "error" for entry in value
    ):
        for status in ("permission_denied", "execution_failure", "service_unavailable"):
            if any(entry.get("status", "execution_failure") == status for entry in value):
                return status
        return "execution_failure"
    if value is None:
        # Registered services return an explicit result even for an empty query.
        return "execution_failure"
    return "success"


class ToolDefinition:
    """تعريف أداة"""
    def __init__(
        self,
        name: str,
        description: str,
        function: Callable,
        parameters: Dict[str, Any],
        allowed_agents: Optional[Set[str]] = None,
        requires_approval: bool = False,
        is_read_only: bool = True,
    ):
        self.name = name
        self.description = description
        self.function = function
        self.parameters = {"type": "object", "additionalProperties": False, **parameters}
        self._validator = STRICT_TOOL_VALIDATOR(self.parameters)
        self.allowed_agents = allowed_agents  # None = all agents
        self.requires_approval = requires_approval
        self.is_read_only = is_read_only
        self.call_count = 0
        self.last_called = None
    
    def validate_arguments(self, args: Dict[str, Any]) -> Dict[str, Any]:
        def validate(values):
            error = next(self._validator.iter_errors(values), None)
            if error is not None:
                location = ".".join(map(str, error.absolute_path)) or "arguments"
                raise InvalidToolArguments(f"معاملات الأداة لا تطابق العقد ({location}: {error.validator}).")

        validate(args)
        defaults = {
            key: deepcopy(rule["default"])
            for key, rule in self.parameters.get("properties", {}).items()
            if isinstance(rule, dict) and key not in args and "default" in rule
        }
        if defaults:
            args = {**defaults, **args}
            validate(args)
        return args

    def can_be_used_by(self, agent_name: str) -> bool:
        """التحقق من صلاحية الوكيل لاستخدام الأداة"""
        if self.allowed_agents is None:
            return True
        return agent_name in self.allowed_agents
    
    def to_schema(self) -> Dict[str, Any]:
        """تحويل لصيغة OpenAI function schema"""
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            }
        }


class ToolRegistry:
    """مدير الأدوات المركزي"""
    
    _instance: Optional[ToolRegistry] = None
    
    def __init__(self):
        self.tools: Dict[str, ToolDefinition] = {}
    
    @classmethod
    def get_instance(cls) -> ToolRegistry:
        """Singleton instance"""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance
    
    def register_tool(self, tool: ToolDefinition) -> None:
        """تسجيل أداة جديدة"""
        if tool.name in self.tools:
            logger.warning(f"Tool {tool.name} already registered, overwriting")
        self.tools[tool.name] = tool
        logger.info(f"Registered tool: {tool.name} (read_only={tool.is_read_only})")
    
    def get_tool(self, name: str) -> Optional[ToolDefinition]:
        """الحصول على أداة"""
        return self.tools.get(name)

    def has_tool(self, name: str) -> bool:
        """التحقق من وجود أداة مسجلة"""
        return name in self.tools
    
    def get_tools_for_agent(self, agent_name: str, read_only: bool = True) -> List[ToolDefinition]:
        """الحصول على الأدوات المتاحة لوكيل معين"""
        return [
            tool for tool in self.tools.values()
            if tool.can_be_used_by(agent_name) and (not read_only or tool.is_read_only)
        ]
    
    def get_tools_schema(self, agent_name: str) -> List[Dict[str, Any]]:
        """الحصول على schemas الأدوات لوكيل معين"""
        tools = self.get_tools_for_agent(agent_name)
        return [tool.to_schema() for tool in tools]
    
    def execute_tool(
        self,
        tool_name: str,
        agent_name: str,
        args: Any,
        approved: bool = False,
        *,
        read_only: bool = False,
        legacy_reader: Optional[Callable] = None,
        prefer_legacy: bool = False,
        trusted_scope: Optional[Dict[str, Any]] = None,
    ) -> Any:
        """Authorize and validate once, then invoke exactly one implementation."""
        from execution_control import check_execution, current_execution
        from odoo_config_manager import current_odoo_scope

        check_execution()
        if not isinstance(tool_name, str) or not tool_name:
            raise ToolNotFound("Missing tool name")
        if tool_name == WITHDRAWN_CALCULATION_TOOL:
            raise ToolNotFound("Host source execution is unavailable.")
        tool = self.get_tool(tool_name)
        missing = tool is None
        if missing and read_only and legacy_reader is not None:
            tool = _legacy_read_definition(tool_name)
        if tool is None:
            raise ToolNotFound(f"Tool {tool_name} not found")
        if not tool.can_be_used_by(agent_name) or (read_only and not tool.is_read_only):
            raise PermissionError(f"Agent {agent_name} not allowed to use tool {tool_name}")
        if tool.requires_approval and not approved:
            raise PermissionError(f"Tool {tool_name} requires approval before execution")

        raw_args = parse_tool_arguments(args, tool_name=tool_name)
        if {"session_owner", "target_identity", "connection_identity", "approved", "agent_name"} & raw_args.keys():
            raise PermissionError("هوية التنفيذ والتفويض تُثبت من سياق الخادم.")
        call_args = tool.validate_arguments(raw_args)
        scope = current_odoo_scope()
        pinned = {"connection_id": scope.connection_id, "company_id": scope.company_id} if scope else trusted_scope or {}
        declared = tool.parameters.get("properties", {})
        call_args = dict(call_args)
        for field in ("connection_id", "company_id"):
            if field not in pinned:
                continue
            value = pinned[field]
            if field in call_args and call_args[field] != value:
                raise PermissionError("نطاق الأداة لا يطابق نطاق التنفيذ المثبت.")
            if field in declared and value is not None:
                call_args[field] = value
        tool.validate_arguments(call_args)

        try:
            inspect.signature(tool.function).bind(**call_args)
        except TypeError as exc:
            raise InvalidToolArguments("عقد الأداة لا يطابق معاملات التنفيذ.") from exc

        from count_run import active_count_run

        count_run = active_count_run()
        if count_run is not None:
            count_run.authorize_tool(tool_name, agent_name, tool.is_read_only, tool.requires_approval, call_args)
        control = current_execution()
        if control is not None and control.collaboration is not None and control.fahas_inspection is None:
            raise PermissionError("No tool invocation was admitted for this collaboration step")
        if control is not None and control.fahas_inspection is not None:
            from fahas_inspection import check_inspection_dispatch

            check_inspection_dispatch(tool_name, agent_name, tool.is_read_only, tool.requires_approval, call_args)
        check_execution()
        # The injected reader is selected up front. An execution failure never triggers another call.
        if read_only and legacy_reader is not None and tool_name in LEGACY_FAHAS_READS and (missing or prefer_legacy):
            result = legacy_reader(tool_name, call_args)
        else:
            result = tool.function(**call_args)
        if tool_name in HR_CALCULATION_TOOLS:
            check_execution()
        tool.call_count += 1
        tool.last_called = datetime.now(timezone.utc)
        return result


# ═══════════════════════════════════════════════════════════════
# Tool Registration Helpers
# ═══════════════════════════════════════════════════════════════

def register_all_tools():
    """تسجيل كل الأدوات المتاحة (قراءة واستعلام وخدمات نظام العمل وأدوات المطابقة والتشخيص والكتابة)"""
    register_odoo_read_tools()
    register_fahas_query_tools()
    register_hr_service_tools()
    register_muwaffaq_and_musleh_tools()
    register_seraj_context_tools()
    register_write_tools()


def register_seraj_context_tools():
    from fahas_service import get_fahas_agent
    from seraj_hr_context import recall_company_policies, save_company_policy_fact

    registry = ToolRegistry.get_instance()
    string = {"type": "string"}
    scope = {"connection_id": {"type": ["string", "null"]}, "company_id": {"type": ["integer", "null"]}}
    for name, description, implementation, properties, required, private in (
        ("save_company_policy_fact", "حفظ سياسة منشأة بأمر صريح", save_company_policy_fact,
         {"fact_text": string, "category": string}, ["fact_text"], True),
        ("recall_company_policies", "استرجاع سياسات المنشأة الحالية", recall_company_policies,
         {"query": string}, [], False),
        ("get_employee_contract", "قراءة عقد موظف واحد ضمن المنشأة المصرح بها",
         lambda **kwargs: get_fahas_agent().get_employee_contract(**kwargs),
         {"employee_id_or_name": {"type": ["string", "integer"]}, "company_id": scope["company_id"]},
         ["employee_id_or_name"], True),
    ):
        registry.register_tool(ToolDefinition(
            name, description, implementation, {"type": "object", "properties": {**properties, **scope}, "required": required},
            allowed_agents={"seraj"}, requires_approval=private, is_read_only=name != "save_company_policy_fact",
        ))


def _legacy_read_definition(name: str) -> Optional[ToolDefinition]:
    if name not in LEGACY_FAHAS_READS:
        return None
    import odoo_agent_tools as tools

    for schema in tools.SERAJ_ODOO_TOOLS_SCHEMA:
        definition = schema["function"]
        if definition["name"] == name:
            return ToolDefinition(name, definition["description"], getattr(tools, name), definition["parameters"])
    return None


def register_odoo_read_tools():
    """تسجيل أدوات القراءة من Odoo"""
    try:
        # استيراد من الملف الموجود
        import odoo_agent_tools as tools
        
        registry = ToolRegistry.get_instance()
        
        # الحصول على schema الموجود
        if hasattr(tools, 'SERAJ_ODOO_TOOLS_SCHEMA'):
            for tool_schema in tools.SERAJ_ODOO_TOOLS_SCHEMA:
                fn_def = tool_schema.get("function", {})
                tool_name = fn_def.get("name")
                if not tool_name:
                    continue
                
                # الحصول على الدالة الفعلية أو استدعاء الأداة الموحد
                actual_fn = getattr(tools, tool_name, None)
                if actual_fn is None:
                    continue
                    
                registry.register_tool(ToolDefinition(
                    name=tool_name,
                    description=fn_def.get("description", ""),
                    function=actual_fn,
                    parameters=fn_def.get("parameters", {}),
                    allowed_agents=None,  # متاح لكل الوكلاء (قراءة فقط)
                    is_read_only=True,
                ))
                logger.info(f"Registered read tool: {tool_name}")
        
        registry.register_tool(ToolDefinition(
            name="list_odoo_capabilities",
            description="عرض قدرات القراءة المرتبطة بالمنشأة، بما في ذلك إصدار الخرائط المخصصة المثبتة.",
            function=tools.list_odoo_capabilities, parameters={},
            allowed_agents={"seraj", "fahas"},
        ))
        registry.register_tool(ToolDefinition(
            name="read_bounded_records",
            description=(
                "قراءة مقيدة في المنشأة المحددة عندما لا تغطي أداة القراءة المعروفة الطلب. "
                "اختر الحقول المطلوبة فقط: id وname للوظائف، أو id وdate لمكافآت نهاية الخدمة. "
                "للخرائط المخصصة استخدم الحقول وmapping_revision من list_odoo_capabilities. "
                "استخدم after_id للمتابعة عند ورود next_after_id. "
                "اذكر أن الصفحة جزئية عند وجود مؤشر متابعة، وأن حقولًا اقتُطعت عند تفعيل truncated_fields."
            ),
            function=tools.read_bounded_records,
            parameters=tools.BOUNDED_READ_PARAMETERS,
            allowed_agents={"seraj", "fahas"},
        ))
        logger.info(f"Registered {len(registry.tools)} read tools")
        
    except ImportError as e:
        logger.warning(f"Could not import odoo_agent_tools: {e}")
    except Exception as e:
        logger.error(f"Error registering tools: {e}")


def register_fahas_query_tools():
    """تسجيل أدوات الاستعلام والفحص التخصصية من fahas_service"""
    try:
        from fahas_service import get_fahas_agent
        fahas = get_fahas_agent()
        registry = ToolRegistry.get_instance()

        fahas_tools = [
            ("inspect_employee", "فحص سجلات وتفاصيل موظف محدد بالاسم أو المعرف", lambda **kwargs: fahas.inspect_employee(
                employee_query=kwargs.pop("name_or_id"), **kwargs), {
                "type": "object",
                "properties": {
                    "name_or_id": {"type": "string", "description": "اسم أو رقم الموظف"},
                    "limit": {"type": "integer", "minimum": 1},
                    "company_id": {"type": "integer", "description": "معرف الشركة"},
                    "connection_id": {"type": "string", "description": "معرف الاتصال"},
                },
                "required": ["name_or_id"],
            }),
            ("inspect_references", "فحص السجلات المرجعية الأساسية والأقسام في Odoo", fahas.inspect_references, {
                "type": "object",
                "properties": {
                    "company_val": {"type": "string"},
                    "department_val": {"type": "string"},
                    "job_val": {"type": "string"},
                    "connection_id": {"type": "string", "description": "معرف الاتصال"},
                },
            }),
            ("group_count", "حساب أعداد السجلات مجمعة حسب حقل معين", fahas.group_count, {
                "type": "object",
                "properties": {
                    "model": {"type": "string", "description": "اسم الموديل في Odoo"},
                    "groupby_field": {"type": "string", "description": "حقل التجميع"},
                    "include_archived": {"type": "boolean"},
                    "domain": {"type": "array", "description": "شروط التصفية"},
                    "company_id": {"type": "integer", "description": "معرف الشركة"},
                    "connection_id": {"type": "string", "description": "معرف الاتصال"},
                },
                "required": ["model", "groupby_field"],
            }),
            ("get_departments", "استعراض قائمة الأقسام النشطة", fahas.get_departments, {
                "type": "object",
                "properties": {
                    "connection_id": {"type": "string"},
                    "company_id": {"type": "integer", "description": "معرف الشركة"},
                },
            }),
            ("get_jobs", "استعراض قائمة الوظائف المعتمدة", fahas.get_jobs, {
                "type": "object",
                "properties": {
                    "connection_id": {"type": "string"},
                    "company_id": {"type": "integer", "description": "معرف الشركة"},
                },
            }),
        ]

        for name, desc, fn, params in fahas_tools:
            if name not in registry.tools:
                registry.register_tool(ToolDefinition(
                    name=name,
                    description=desc,
                    function=fn,
                    parameters=params,
                    allowed_agents=None,
                    is_read_only=True,
                ))
    except Exception as e:
        logger.warning(f"Could not register fahas query tools: {e}")


def register_hr_service_tools():
    """تسجيل أدوات واستشارات وخدمات نظام العمل السعودي والتأمينات (16 خدمة تخصصية)"""
    try:
        import saudi_labor_law_rules as sllr
        from agents.mudaqqiq_agent import MudaqqiqAgent
        mudaqqiq = MudaqqiqAgent()
        registry = ToolRegistry.get_instance()

        ceiling = sllr.HR_CALCULATION_ABS_LIMIT
        numeric = {"type": "number", "minimum": -ceiling, "maximum": ceiling}
        hr_services = [
            ("calculate_end_of_service", "حساب مكافأة نهاية الخدمة بالريال وفق المواد 84 و85 و87 من نظام العمل", lambda **kwargs: mudaqqiq.calculate_eosb(
                basic_wage=float(kwargs.get("basic_wage", 0.0)),
                service_years=float(kwargs.get("service_years", 0.0)),
                is_resignation=str(kwargs.get("termination_reason", "resignation")) == "resignation",
                is_saudi=str(kwargs.get("nationality", "saudi")) == "saudi",
                last_gross_wage=float(kwargs.get("gross_wage", kwargs.get("basic_wage", 0.0))),
            ), {
                "type": "object",
                "properties": {
                    "basic_wage": {**numeric, "description": "الأجر الأساسي"},
                    "gross_wage": {**numeric, "description": "الأجر الفعلي الشامل"},
                    "service_years": {**numeric, "description": "مدة الخدمة بالسنوات"},
                    "termination_reason": {"type": "string", "enum": ["resignation", "employer_termination"],
                                           "description": "سبب انتهاء العقد"},
                    "nationality": {"type": "string", "enum": ["saudi", "non_saudi"], "description": "الجنسية"},
                },
                "required": ["basic_wage", "service_years"],
            }),
            ("calculate_gosi", "حساب استقطاعات التأمينات الاجتماعية GOSI وساند للموظف والمنشأة", lambda **kwargs: mudaqqiq.calculate_gosi(
                basic_wage=float(kwargs.get("basic_wage", kwargs.get("wage", 0.0))),
                housing_allowance=float(kwargs.get("housing_allowance", 0.0)),
                is_saudi=str(kwargs.get("nationality", "saudi")) == "saudi",
            ), {
                "type": "object",
                "properties": {
                    "wage": {**numeric, "description": "الأجر الخاضع للاشتراك"},
                    "basic_wage": {**numeric, "description": "الأجر الأساسي"},
                    "housing_allowance": {**numeric, "description": "بدل السكن"},
                    "nationality": {"type": "string", "enum": ["saudi", "non_saudi"], "description": "الجنسية"},
                },
                "required": ["basic_wage"],
            }),
            ("calculate_overtime", "حساب أجر ساعات العمل الإضافي وفق المادة 107 (الأجر الفعلي + 50% من الأساسي)", lambda **kwargs: mudaqqiq.calculate_overtime(
                basic_wage=float(kwargs.get("basic_wage", 0.0)),
                gross_wage=float(kwargs.get("gross_wage", kwargs.get("basic_wage", 0.0))),
                overtime_hours=float(kwargs.get("overtime_hours", 0.0)),
            ), {
                "type": "object",
                "properties": {
                    "basic_wage": {**numeric, "description": "الأجر الأساسي"},
                    "gross_wage": {**numeric, "description": "الأجر الفعلي"},
                    "overtime_hours": {**numeric, "description": "عدد ساعات العمل الإضافي"},
                },
                "required": ["basic_wage", "overtime_hours"],
            }),
            ("get_annual_leave_entitlement", "تحديد استحقاق الإجازة السنوية وفق المادة 109 (21 أو 30 يوماً)", lambda **kwargs: {
                "days": sllr.calculate_annual_leave_entitlement(float(kwargs.get("service_years", 0.0))),
                "article": "المادة 109 من نظام العمل",
            }, {
                "type": "object",
                "properties": {
                    "service_years": {**numeric, "description": "سنوات الخدمة المتصلة"},
                },
                "required": ["service_years"],
            }),
            ("validate_probation_period", "تدقيق فترة التجربة وفق المادة 53 وتعديلات 1446هـ (90 إلى 180 يوماً)", lambda **kwargs: sllr.validate_probation_period(
                probation_days=int(kwargs.get("days", 90)),
                has_written_agreement=bool(kwargs.get("is_extended", False)),
                is_extension=bool(kwargs.get("is_extended", False)),
            ), {
                "type": "object",
                "properties": {
                    "days": {**numeric, "type": "integer", "description": "عدد أيام فترة التجربة"},
                    "is_extended": {"type": "boolean", "description": "هل تم التمديد باتفاق خطي صريح"},
                },
                "required": ["days"],
            }),
            ("validate_loan_deduction", "التحقق من سقف استقطاع قروض صاحب العمل وفق المادة 92 (حد أقصى 10%)", lambda **kwargs: sllr.validate_loan_installment_cap(
                monthly_wage=float(kwargs.get("monthly_wage", 1.0)),
                proposed_installment=float(kwargs.get("installment", 0.0)),
            ), {
                "type": "object",
                "properties": {
                    "installment": {**numeric, "description": "القسط الشهري للسلفة"},
                    "monthly_wage": {**numeric, "anyOf": [{"maximum": 0}, {"minimum": 1e-18}], "description": "الراتب الشهري الفعلي"},
                },
                "required": ["installment", "monthly_wage"],
            }),
            ("consult_labor_law", "استشارة نصوص مواد نظام العمل السعودي ولوائحه التفسيرية عبر مدقق", lambda **kwargs: mudaqqiq.consult_labor_law(
                query=str(kwargs.get("query", "")),
                article_number=int(kwargs["article_number"]) if kwargs.get("article_number") else None,
            ), {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "موضوع أو نص الاستفسار القانوني"},
                    "article_number": {"type": "integer", "description": "رقم المادة النظامية إن عُرف"},
                },
                "required": ["query"],
            }),
        ]

        for name, desc, fn, params in hr_services:
            if name not in registry.tools:
                registry.register_tool(ToolDefinition(
                    name=name,
                    description=desc,
                    function=fn,
                    parameters=params,
                    allowed_agents=None,
                    is_read_only=True,
                ))
    except Exception as e:
        logger.warning(f"Could not register HR service tools: {e}")


def register_muwaffaq_and_musleh_tools():
    """تسجيل أدوات المطابقة الدلالية «موفق» والتشخيص والمعالجة «مصلح»."""
    try:
        from agents.muwaffaq_agent import get_muwaffaq_agent
        from agents.musleh_agent import _generate_suggestion, _is_auto_fixable
        from fahas_service import get_fahas_agent

        registry = ToolRegistry.get_instance()

        def _exec_muwaffaq(query: str, model: str = "hr.department", field_type: str = "entity_name", connection_id: Optional[str] = None) -> Dict[str, Any]:
            fahas = get_fahas_agent()
            fields = ["id", "name", "job_title", "department_id", "company_id", "work_email"] if model == "hr.employee" else ["id", "name"]
            all_recs = fahas.search_records(model=model, domain=[], fields=fields, limit=50, connection_id=connection_id)
            candidates = all_recs.get("records", []) if isinstance(all_recs, dict) else []
            res = get_muwaffaq_agent().find_match({
                "query": query,
                "field_type": field_type,
                "candidates": candidates,
            })
            best = res.get("best_match")
            matched_rec = None
            if best and best.get("id") is not None:
                matched_rec = next((c for c in candidates if str(c.get("id")) == str(best.get("id"))), None)
            return {
                "status": res.get("status"),
                "query": query,
                "model": model,
                "best_match": best,
                "matched_record": matched_rec,
                "alternatives": res.get("alternatives", []),
            }

        def _exec_musleh(target: str = "", fields: Optional[Dict[str, Any]] = None, error_message: str = "") -> Dict[str, Any]:
            f_dict = dict(fields or {})
            missing = []
            for k, lbl in [("work_email", "البريد الإلكتروني"), ("mobile_phone", "رقم الجوال"), ("job_title", "المسمى الوظيفي"), ("department_id", "القسم")]:
                if k in f_dict and not f_dict.get(k):
                    missing.append({"field": k, "label": lbl, "suggestion": _generate_suggestion({"field": k, "message": "missing"}, f_dict)})
            return {
                "target": target,
                "missing_fields": missing,
                "can_auto_fix": _is_auto_fixable({"field": missing[0]["field"] if missing else "", "message": error_message or "missing"}),
                "summary_ar": f"رصد «مصلح» {len(missing)} نواقص في سجل «{target}» وجهّز مقترحات التصحيح" if missing else "البيانات الإدارية الأساسية مكتملة",
            }

        if "resolve_semantic_entities" not in registry.tools:
            registry.register_tool(ToolDefinition(
                name="resolve_semantic_entities",
                description="طلب من موفق: مطابقة دلالية وضبابية للأسماء والأقسام والوظائف عند اختلاف الإملاء أو اللغة",
                function=_exec_muwaffaq,
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "الاسم أو المسمى المراد مطابقته"},
                        "model": {"type": "string", "description": "النموذج في Odoo مثل hr.employee أو hr.department أو hr.job"},
                        "field_type": {"type": "string", "description": "نوع الحقل مثل name أو department أو job_title"},
                        "connection_id": {"type": "string"},
                    },
                    "required": ["query"],
                },
                allowed_agents=None,
                is_read_only=True,
            ))

        if "diagnose_data_errors" not in registry.tools:
            registry.register_tool(ToolDefinition(
                name="diagnose_data_errors",
                description="طلب من مصلح: تشخيص النواقص الإدارية وأخطاء البيانات وتقديم مقترح تصحيح جاهز للاعتماد",
                function=_exec_musleh,
                parameters={
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "description": "اسم الموظف أو السجل المستهدف"},
                        "fields": {"type": "object", "description": "بيانات السجل الحالية للفحص"},
                        "error_message": {"type": "string", "description": "رسالة الخطأ إن وجدت"},
                    },
                    "required": ["target"],
                },
                allowed_agents=None,
                is_read_only=True,
            ))
    except Exception as e:
        logger.warning(f"Could not register Muwaffaq/Musleh tools: {e}")


def register_write_tools():
    """تسجيل أدوات الكتابة والتنفيذ لـ «كاتب» (تتطلب خطة اعتماد مسبقة وموافقة صريحة)"""
    try:
        from katib_service import get_katib_service
        katib = get_katib_service()
        registry = ToolRegistry.get_instance()

        write_tools = [
            ("create_record", "إنشاء سجل جديد في نماذج Odoo المصرح بها بعد الاعتماد", lambda **kwargs: katib.execute_approved_action({
                "action_type": "create",
                "model": kwargs.get("model", "hr.employee"),
                "values": kwargs.get("values", {}),
                "plan_id": kwargs.get("plan_id"),
            }), {
                "type": "object",
                "properties": {
                    "model": {"type": "string", "description": "اسم الموديل في Odoo"},
                    "values": {"type": "object", "description": "بيانات السجل الجديد"},
                    "plan_id": {"type": "string", "description": "معرف خطة الاعتماد الصالحة"},
                },
                "required": ["model", "values", "plan_id"],
            }),
            ("update_record", "تعديل حقول سجل موجود في Odoo بعد الاعتماد", lambda **kwargs: katib.execute_approved_action({
                "action_type": "update",
                "model": kwargs.get("model", "hr.employee"),
                "record_id": int(kwargs.get("record_id", 0)),
                "values": kwargs.get("values", {}),
                "plan_id": kwargs.get("plan_id"),
            }), {
                "type": "object",
                "properties": {
                    "model": {"type": "string", "description": "اسم الموديل في Odoo"},
                    "record_id": {"type": "integer", "description": "معرف السجل المراد تعديله"},
                    "values": {"type": "object", "description": "القيم الجديدة المراد حفظها"},
                    "plan_id": {"type": "string", "description": "معرف خطة الاعتماد الصالحة"},
                },
                "required": ["model", "record_id", "values", "plan_id"],
            }),
            ("archive_record", "أرشفة سجل (إيقاف التنشيط active=False) بعد الاعتماد", lambda **kwargs: katib.execute_approved_action({
                "action_type": "archive",
                "model": kwargs.get("model", "hr.employee"),
                "record_id": int(kwargs.get("record_id", 0)),
                "plan_id": kwargs.get("plan_id"),
            }), {
                "type": "object",
                "properties": {
                    "model": {"type": "string", "description": "اسم الموديل"},
                    "record_id": {"type": "integer", "description": "معرف السجل المراد أرشفته"},
                    "plan_id": {"type": "string", "description": "معرف خطة الاعتماد الصالحة"},
                },
                "required": ["model", "record_id", "plan_id"],
            }),
            ("unarchive_record", "إلغاء أرشفة سجل واستعادته (active=True) بعد الاعتماد", lambda **kwargs: katib.execute_approved_action({
                "action_type": "unarchive",
                "model": kwargs.get("model", "hr.employee"),
                "record_id": int(kwargs.get("record_id", 0)),
                "plan_id": kwargs.get("plan_id"),
            }), {
                "type": "object",
                "properties": {
                    "model": {"type": "string", "description": "اسم الموديل"},
                    "record_id": {"type": "integer", "description": "معرف السجل المراد استرجاعه"},
                    "plan_id": {"type": "string", "description": "معرف خطة الاعتماد الصالحة"},
                },
                "required": ["model", "record_id", "plan_id"],
            }),
            ("delete_record", "حذف سجل مفرد محكوم في Odoo عبر البوابة المعزولة بعد الاعتماد", lambda **kwargs: katib.execute_approved_action({
                "action_type": "delete",
                "model": kwargs.get("model", "hr.employee"),
                "record_id": int(kwargs.get("record_id", 0)),
                "plan_id": kwargs.get("plan_id"),
            }), {
                "type": "object",
                "properties": {
                    "model": {"type": "string", "description": "اسم الموديل"},
                    "record_id": {"type": "integer", "description": "معرف السجل المراد حذفه"},
                    "plan_id": {"type": "string", "description": "معرف خطة الاعتماد الصالحة"},
                },
                "required": ["model", "record_id", "plan_id"],
            }),
        ]

        for name, desc, fn, params in write_tools:
            if name not in registry.tools:
                registry.register_tool(ToolDefinition(
                    name=name,
                    description=desc,
                    function=fn,
                    parameters=params,
                    allowed_agents={"katib"},
                    requires_approval=True,
                    is_read_only=False,
                ))
    except Exception as e:
        logger.warning(f"Could not register write tools: {e}")


# تسجيل تلقائي عند الاستيراد
register_all_tools()
