from __future__ import annotations

import xmlrpc.client
from datetime import UTC, datetime
from math import isclose
from typing import Any, Dict, List, Optional

from environment_policy import ALLOWED_TEST_DBS, ALLOWED_DEV_DBS

# P5-S10: Environment guard consistency - allow both TEST and DEV
ALLOWED_WRITE_DBS = ALLOWED_TEST_DBS | ALLOWED_DEV_DBS

EMPLOYEE_MODEL = "hr.employee"
ALLOWED_WRITE_MODELS = frozenset({
    "hr.employee",
    "hr.department",
    "hr.job",
    "hr.applicant",
    "hr.leave.type",
    "res.company",
    "hr.contract",
    "hr.leave",
    "hr.attendance",
    "hr.loan",
    "hr.payslip",
    "hr.appraisal",
    "hr.disciplinary",
})

# P5-S11: Safe fields whitelist - prevent writing sensitive/system fields
SAFE_WRITE_FIELDS = frozenset({
    # hr.employee safe fields
    "name", "work_email", "work_phone", "mobile_phone", "job_id", "department_id",
    "company_id", "parent_id", "coach_id", "work_location_id", "address_id",
    "barcode", "badge", "pin", "work_permit_no", "visa_no", "visa_expire",
    "work_permit_expiration_date", "certificate", "study_field", "study_school",
    "emergency_contact", "emergency_phone", "km_home_work", "gender", "birthday",
    "place_of_birth", "country_of_birth", "marital", "children", "notes",
    "color", "image_1920", "image_1024", "image_512", "image_256", "image_128",
    "active",  # for archive/unarchive
    "identification_id", "job_title", "phone", "email",
    
    # hr.department safe fields
    "department_id", "manager_id", "parent_id", "note", "color",
    
    # hr.job safe fields
    "expected_employees", "no_of_employee", "description",
    
    # hr.applicant safe fields
    "partner_name", "email_from", "partner_phone", "partner_mobile", "salary_expected", "stage_id", "priority",

    # hr.contract safe fields
    "employee_id", "wage", "date_start", "date_end", "state", "structure_type_id",
    "trial_date_end", "advantages",

    # hr.leave safe fields
    "holiday_status_id", "request_date_from", "request_date_to", "number_of_days",

    # hr.attendance safe fields
    "check_in", "check_out",

    # hr.loan safe fields
    "loan_amount", "installment", "date",

    # hr.payslip / hr.appraisal safe fields
    "date_from", "date_to", "date_close",

    # Common safe fields
    "note", "description", "sequence", "color", "currency_id", "vat",
})

# P5-S11: Sensitive fields - require special approval (not in safe list)
SENSITIVE_FIELDS = frozenset({
    "passport_id", "iqama_id", "bank_account_id",
    "salary", "hourly_cost", "attendance_ids", "leave_ids", "contract_ids",
    "user_id", "resource_id", "resource_calendar_id",  # system fields
})

_ALLOWED_METHODS = frozenset({"create", "read", "write"})


def verify_odoo_readback(read, expected: Dict[str, Any]) -> Dict[str, Any]:
    """Compare only the effect required by the approved operation."""
    from execution_control import ExecutionStopped

    try:
        stored = read()
    except ExecutionStopped:
        raise
    except Exception as exc:
        return {"readback_verified": None, "verification_status": "unavailable",
                "error_type": type(exc).__name__}
    if not isinstance(stored, dict) or not expected or expected.keys() - stored.keys():
        return {"readback_verified": None, "verification_status": "unavailable"}

    def matches(key, value, actual):
        if (key.endswith("_id") or key in {"employee_name", "department_name"}) and type(value) is int:
            if isinstance(actual, (list, tuple)) and actual:
                actual = actual[0]
        if type(value) is bool or type(actual) is bool:
            return actual is value
        if key in {"check_in", "check_out"} and isinstance(value, str) and isinstance(actual, str):
            if len(value) < 19 or len(actual) < 19:
                return False
            try:
                def utc_second(text):
                    stamp = datetime.fromisoformat(text)
                    return (stamp if stamp.tzinfo is None else
                            stamp.astimezone(UTC).replace(tzinfo=None)).replace(microsecond=0)

                return utc_second(value) == utc_second(actual)
            except ValueError:
                return False
        if key in {"work_email", "email_from"} and isinstance(value, str) and isinstance(actual, str):
            return actual.strip().casefold() == value.strip().casefold()
        if type(value) is float and type(actual) in (int, float):
            return isclose(actual, value, rel_tol=0, abs_tol=0.000001)
        return actual == value

    differs = [key for key, value in expected.items() if not matches(key, value, stored[key])]
    return {"readback_verified": not differs, "verification_status": "mismatch" if differs else "verified",
            "verification_fields": differs}


class InvalidOdooWriteAcknowledgement(ValueError):
    """Odoo returned an acknowledgement outside the operation's RPC contract."""


def require_created_record_id(value: Any) -> int:
    if type(value) is not int or value <= 0:
        raise InvalidOdooWriteAcknowledgement("Odoo create did not return a positive integer record ID.")
    return value


def require_update_acknowledgement(value: Any) -> bool:
    if type(value) is not bool:
        raise InvalidOdooWriteAcknowledgement("Odoo write did not return a boolean acknowledgement.")
    return value


def write_and_verify_odoo_effect(write, read, expected, *, target_id=None, extra_fields=()):
    """Dispatch once, then verify the approved effect using the same gateway."""
    from execution_control import ExecutionStopped, current_execution

    def unverified(status, *, error_type=None):
        evidence = {"readback_verified": None, "verification_status": "unavailable",
                    "execution_status": status}
        if error_type is not None:
            evidence["error_type"] = error_type
        return target_id, evidence, {}

    try:
        acknowledgement = write()
    except ExecutionStopped:
        raise
    except Exception as exc:
        cause = exc.__cause__ or exc
        if isinstance(cause, InvalidOdooWriteAcknowledgement):
            return unverified("inconclusive", error_type=type(cause).__name__)
        control = current_execution()
        rejected = isinstance(cause, xmlrpc.client.Fault)
        status = "inconclusive" if control and control.write_dispatched and not rejected else "failed"
        return unverified(status, error_type=type(cause).__name__)

    if acknowledgement is False:
        return unverified("failed")
    if target_id is not None and acknowledgement is not True:
        return unverified("inconclusive")
    record_id = target_id if target_id is not None else acknowledgement
    if type(record_id) is not int or record_id <= 0:
        return unverified("inconclusive")

    stored = {}

    def observe():
        nonlocal stored
        result = read(record_id, fields=["id", *expected, *extra_fields])
        if isinstance(result, dict):
            stored = result
        return result

    evidence = verify_odoo_readback(observe, {"id": record_id, **expected})
    verified = evidence["readback_verified"]
    evidence["execution_status"] = "success" if verified is True else "failed" if verified is False else "inconclusive"
    return record_id, evidence, stored


def odoo_effect_message(evidence, success_message):
    verified = evidence["readback_verified"]
    if verified is True:
        return success_message
    if verified is False:
        return "الأثر المقروء من أودو لا يطابق القيم المطلوبة."
    if evidence["execution_status"] == "inconclusive":
        return "تعذر إثبات نتيجة العملية في أودو. تحقق من حالتها قبل طلب تنفيذ جديد."
    return "لم تؤكد أودو تنفيذ العملية."


class EnvironmentGuardError(RuntimeError):
    pass


class WriteGatewayError(RuntimeError):
    pass


class OdooWriteGateway:
    def __init__(self, url: str, db: str, login: str, password: str, common=None, models=None):
        self._check_environment(db)
        self.url = url.rstrip("/")
        self.db = db
        self.login = login
        self._password = password
        from execution_control import controlled_rpc_proxy, external_call

        self._common = common or controlled_rpc_proxy(f"{self.url}/xmlrpc/2/common")
        self._models = models or controlled_rpc_proxy(f"{self.url}/xmlrpc/2/object")
        self.uid = external_call(self._common.authenticate, self.db, login, password, {})
        if not self.uid:
            raise WriteGatewayError("Authentication failed for write gateway.")
        self._version = external_call(self._common.version)

    @staticmethod
    def _check_environment(db: str) -> None:
        # P5-S10: Consistent environment guard - allow TEST and DEV
        if db not in ALLOWED_WRITE_DBS:
            raise EnvironmentGuardError(
                f"Database '{db}' is not in ALLOWED_WRITE_DBS (TEST or DEV). "
                f"Allowed: {sorted(ALLOWED_WRITE_DBS)}"
            )

    def _call(
        self,
        method: str,
        args: List[Any],
        kwargs: Optional[Dict[str, Any]] = None,
        model: str = EMPLOYEE_MODEL,
        *,
        before_dispatch=None,
    ):
        if method not in _ALLOWED_METHODS:
            raise WriteGatewayError(f"Method not permitted by gateway: {method}")
        if model not in ALLOWED_WRITE_MODELS:
            raise WriteGatewayError(f"Model not permitted by write gateway: {model}")
        self._check_environment(self.db)
        from odoo_config_manager import current_odoo_scope

        scope = current_odoo_scope()
        if scope is not None and scope.company_id is not None:
            kwargs = dict(kwargs or {})
            kwargs["context"] = {**kwargs.get("context", {}), "allowed_company_ids": [scope.company_id]}
        from execution_control import external_call

        marker = (lambda: before_dispatch(model,method,args,kwargs or {})) if before_dispatch else None
        return external_call(
            self._models.execute_kw, self.db, self.uid, self._password, model, method, args, kwargs or {},
            write=method != "read", before_dispatch=marker,
        )

    def get_session_info(self) -> Dict[str, Any]:
        return {
            "odoo_url": self.url,
            "odoo_db": self.db,
            "uid": self.uid,
            "login": self.login,
            "server_version": (self._version or {}).get("server_version"),
        }

    def create_employee(self, values: Dict[str, Any], context: Optional[Dict[str, Any]] = None) -> int:
        if not isinstance(values, dict) or not values:
            raise WriteGatewayError("create_employee requires a single non-empty dict.")
        return self.create_record(EMPLOYEE_MODEL, values, context=context, allow_list=False)

    def create_record(
        self,
        model: str,
        values: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
        allow_list: bool = True,
    ) -> int:
        if model not in ALLOWED_WRITE_MODELS:
            raise WriteGatewayError(f"Model not permitted by write gateway: {model}")
        if not isinstance(values, dict) or not values:
            raise WriteGatewayError("create_record requires a non-empty values dict.")
        
        # P5-S11: Validate fields against whitelist
        unsafe_fields = set(values.keys()) - SAFE_WRITE_FIELDS
        if unsafe_fields:
            sensitive_found = unsafe_fields & SENSITIVE_FIELDS
            if sensitive_found:
                raise WriteGatewayError(
                    f"P5-S11: Cannot write sensitive fields without approval: {sorted(sensitive_found)}"
                )
            raise WriteGatewayError(
                f"P5-S11: Fields not in safe whitelist: {sorted(unsafe_fields)}. "
                f"Add to SAFE_WRITE_FIELDS if safe."
            )

        kwargs: Dict[str, Any] = {}
        if context is not None:
            if not isinstance(context, dict):
                raise WriteGatewayError("context must be a dict when provided.")
            kwargs["context"] = context
        created = self._call("create", [values], kwargs, model=model)
        if isinstance(created, list):
            if not allow_list:
                raise WriteGatewayError("Gateway received a list result; single-record create expected.")
            return created[0]
        return created

    def read_record(
        self, model: str, record_id: int, fields: List[str], context: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        if type(record_id) is not int or record_id < 1 or set(fields) - (SAFE_WRITE_FIELDS | {"id"}):
            raise WriteGatewayError("Readback requires a valid record and fields within the write contract.")
        if context is not None and not isinstance(context, dict):
            raise WriteGatewayError("context must be a dict when provided.")
        options: Dict[str, Any] = {"fields": fields}
        if context is not None:
            options["context"] = context
        rows = self._call("read", [[record_id]], options, model=model)
        return rows[0] if isinstance(rows, list) and len(rows) == 1 else None

    def read_employee(
        self, employee_id: int, fields: List[str], context: Optional[Dict[str, Any]] = None
    ) -> Optional[Dict[str, Any]]:
        return self.read_record(EMPLOYEE_MODEL, employee_id, fields, context)

    def write_record(
        self,
        model: str,
        record_id: int,
        values: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
        *,
        before_dispatch=None,
    ) -> bool:
        if model not in ALLOWED_WRITE_MODELS:
            raise WriteGatewayError(f"Model not permitted by write gateway: {model}")
        if not isinstance(record_id, int) or record_id <= 0:
            raise WriteGatewayError("write_record requires a positive integer record_id.")
        if not isinstance(values, dict) or not values:
            raise WriteGatewayError("write_record requires a non-empty values dict.")
        
        # P5-S11: Validate fields against whitelist
        unsafe_fields = set(values.keys()) - SAFE_WRITE_FIELDS
        if unsafe_fields:
            # Check if any are sensitive (requires special handling)
            sensitive_found = unsafe_fields & SENSITIVE_FIELDS
            if sensitive_found:
                raise WriteGatewayError(
                    f"P5-S11: Cannot write sensitive fields without approval: {sorted(sensitive_found)}"
                )
            # Unknown fields (not in safe or sensitive lists)
            raise WriteGatewayError(
                f"P5-S11: Fields not in safe whitelist: {sorted(unsafe_fields)}. "
                f"Add to SAFE_WRITE_FIELDS if safe."
            )
        
        kwargs: Dict[str, Any] = {}
        if context is not None:
            if not isinstance(context, dict):
                raise WriteGatewayError("context must be a dict when provided.")
            kwargs["context"] = context
        if before_dispatch is not None:
            return require_update_acknowledgement(self._call(
                "write", [[record_id], values], kwargs, model=model, before_dispatch=before_dispatch))
        return bool(self._call("write", [[record_id], values], kwargs, model=model))

    def write_employee(
        self, employee_id: int, values: Dict[str, Any], context: Optional[Dict[str, Any]] = None
    ) -> bool:
        return self.write_record(EMPLOYEE_MODEL, employee_id, values, context=context)

