"""
مخطط خطط الاعتماد الموحد (Unified Approval Plan Schema)
========================================================
P5: توحيد الاعتمادات لجميع عمليات الكتابة (إنشاء، تعديل، حذف، أرشفة)

كل خطة لها:
- TTL (5 دقائق)
- استهلاك واحد
- ربط بالمستخدم
- تفاصيل العملية
"""

from __future__ import annotations

import json
from hashlib import sha256
import os
import re
from contextlib import contextmanager
from copy import deepcopy
from tempfile import NamedTemporaryFile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional


from odoo_config_manager import OdooConnectionScopeError, current_odoo_scope, require_odoo_target, resolve_odoo_connection


# ثوابت
PLAN_TTL_MINUTES = 5
PLANS_DIR = Path("approvals/plans")


class ApprovalPlanError(Exception):
    """خطأ في مخطط الخطة"""
    pass


@dataclass
class ApprovalPlan:
    """
    خطة اعتماد موحدة لجميع عمليات الكتابة.
    
    P5: استبدال WriteDecision بخطة منضبطة مع TTL واستهلاك واحد.
    """
    plan_id: str  # معرف فريد للخطة
    plan_type: Literal["create", "update", "archive", "unarchive", "delete"]  # نوع العملية
    target_model: str  # النموذج المستهدف (hr.employee, hr.contract, إلخ)
    target_records: List[int]  # معرفات السجلات المستهدفة
    operation_details: Dict[str, Any]  # تفاصيل العملية
    
    # ربط بالمستخدم
    created_by: str  # المستخدم الذي أنشأ الخطة
    approved_by: Optional[str]  # المستخدم الذي اعتمد الخطة (None = لم يُعتمد بعد)
    
    # TTL والاستهلاك
    created_at: str  # ISO 8601 timestamp
    expires_at: str  # ISO 8601 timestamp (TTL)
    is_consumed: bool  # هل تم استهلاك الخطة
    consumed_at: Optional[str]  # وقت الاستهلاك
    
    # الحالة
    status: Literal["pending", "approved", "rejected", "expired", "consumed"]
    
    connection_identity: Optional[str] = None
    owner: Optional[str] = None
    source_operation_id: Optional[str] = None
    execution_status: Optional[str] = None

    def require_scope(self):
        try:
            return require_odoo_target(self.connection_identity, current_odoo_scope())
        except OdooConnectionScopeError as exc:
            raise ApprovalPlanError(str(exc)) from exc

    @staticmethod
    def create(
        plan_type: Literal["create", "update", "archive", "unarchive", "delete"],
        target_model: str,
        target_records: List[int],
        operation_details: Dict[str, Any],
        created_by: str,
        *,
        source_operation_id: Optional[str] = None,
    ) -> "ApprovalPlan":
        """إنشاء خطة اعتماد جديدة"""
        import uuid
        import time
        from seraj_session_manager import current_session_owner
        
        plan_id = f"plan_{int(time.time())}_{uuid.uuid4().hex[:8]}"
        now = datetime.now(timezone.utc)
        expires = now + timedelta(minutes=PLAN_TTL_MINUTES)
        
        scope = resolve_odoo_connection()
        details = deepcopy(operation_details)
        details.pop("_verified_schema", None)
        plan = ApprovalPlan(
            plan_id=plan_id,
            plan_type=plan_type,
            target_model=target_model,
            target_records=list(target_records),
            operation_details=details,
            created_by=created_by,
            approved_by=None,
            created_at=now.isoformat(),
            expires_at=expires.isoformat(),
            is_consumed=False,
            consumed_at=None,
            status="pending",
            connection_identity=scope.target_identity,
            owner=current_session_owner(),
            source_operation_id=source_operation_id,
        )
        if _configured_write_scope(scope):
            details["_verified_schema"], _ = _approval_capability(scope, plan.execution_action())
        return plan
    
    def approve(self, approved_by: str) -> None:
        """اعتماد الخطة"""
        if self.is_expired():
            raise ApprovalPlanError(f"Plan {self.plan_id} has expired")
        
        if self.is_consumed:
            raise ApprovalPlanError(f"Plan {self.plan_id} has already been consumed")
        
        if self.status != "pending":
            raise ApprovalPlanError("Only a pending plan can be approved.")
        self.require_actor(approved_by)
        self.require_scope()
        self.approved_by = approved_by
        self.status = "approved"
    
    def reject(self) -> None:
        """رفض الخطة"""
        self.require_actor()
        if self.status not in {"pending", "approved"} or self.is_consumed:
            raise ApprovalPlanError("The plan can no longer be rejected.")
        self.status = "rejected"
    
    def consume(self) -> None:
        """استهلاك الخطة (تنفيذ لمرة واحدة)"""
        if self.is_expired():
            raise ApprovalPlanError(f"Plan {self.plan_id} has expired")
        
        if self.is_consumed:
            raise ApprovalPlanError(f"Plan {self.plan_id} has already been consumed")
        
        if self.status != "approved":
            raise ApprovalPlanError(f"Plan {self.plan_id} is not approved (status: {self.status})")
        
        self.is_consumed = True
        self.consumed_at = datetime.now(timezone.utc).isoformat()
        self.status = "consumed"
    
    def is_expired(self) -> bool:
        """فحص انتهاء صلاحية الخطة"""
        expires_dt = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
        if expires_dt.tzinfo is None:
            expires_dt = expires_dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) >= expires_dt
    
    def to_dict(self) -> Dict[str, Any]:
        """تحويل إلى قاموس"""
        return {
            "plan_id": self.plan_id,
            "connection_identity": self.connection_identity,
            "owner": self.owner,
            "source_operation_id": self.source_operation_id,
            "execution_status": self.execution_status,
            "plan_type": self.plan_type,
            "target_model": self.target_model,
            "target_records": self.target_records,
            "operation_details": self.operation_details,
            "created_by": self.created_by,
            "approved_by": self.approved_by,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "is_consumed": self.is_consumed,
            "consumed_at": self.consumed_at,
            "status": self.status,
        }
    
    @staticmethod
    def from_dict(data: Dict[str, Any]) -> "ApprovalPlan":
        """التحميل من قاموس"""
        return ApprovalPlan(
            plan_id=data["plan_id"],
            plan_type=data["plan_type"],
            target_model=data["target_model"],
            target_records=data["target_records"],
            operation_details=data["operation_details"],
            created_by=data["created_by"],
            approved_by=data.get("approved_by"),
            created_at=data["created_at"],
            expires_at=data["expires_at"],
            is_consumed=data.get("is_consumed", False),
            consumed_at=data.get("consumed_at"),
            status=data.get("status", "pending"),
            connection_identity=data.get("connection_identity"),
            owner=data.get("owner"),
            source_operation_id=data.get("source_operation_id"),
            execution_status=data.get("execution_status"),
        )
    
    def require_actor(self, actor: Optional[str] = None) -> None:
        from seraj_session_manager import current_session_owner

        if self.owner != current_session_owner() or (actor is not None and actor != self.created_by):
            raise ApprovalPlanError("The approval is unavailable to this requester.")

    def execution_action(self) -> Dict[str, Any]:
        from odoo_delete_gateway import ALLOWED_DELETE_MODELS
        from odoo_write_gateway import ALLOWED_WRITE_MODELS, SAFE_WRITE_FIELDS

        if self.plan_type not in {"create", "update", "archive", "unarchive", "delete"}:
            raise ApprovalPlanError("Unsupported approval action.")
        models = ALLOWED_DELETE_MODELS if self.plan_type == "delete" else ALLOWED_WRITE_MODELS
        if self.target_model not in models or self.target_model == "hr.disciplinary":
            raise ApprovalPlanError("The preview targets an unsupported write model.")
        if self.plan_type == "create":
            if self.target_records:
                raise ApprovalPlanError("A create preview cannot target existing records.")
            record_id = None
        else:
            if len(self.target_records) != 1 or type(self.target_records[0]) is not int or self.target_records[0] < 1:
                raise ApprovalPlanError("The preview must identify exactly one record.")
            record_id = self.target_records[0]
        values = self.operation_details.get("values", {})
        if not isinstance(values, dict) or (self.plan_type in {"create", "update"} and not values):
            raise ApprovalPlanError("The preview has no valid approved values.")
        if set(values) - SAFE_WRITE_FIELDS:
            raise ApprovalPlanError("The preview contains unsupported write fields.")
        if self.plan_type == "create":
            values = {key: value for key, value in values.items() if value is not None and value != ""}
            if not isinstance(values.get("name"), str) or not values["name"].strip():
                raise ApprovalPlanError("The preview has no approved name.")
        return {
            "plan_id": self.plan_id, "action_type": self.plan_type, "model": self.target_model,
            "record_id": record_id, "employee_id": record_id, "values": values,
            "chat_id": self.created_by, "reason": self.operation_details.get("reason"),
        }

    def save(self) -> Path:
        path = _plan_path(self.plan_id)
        with _plan_lock(path):
            if path.exists():
                original = self._read(path)
                immutable = ("plan_type", "target_model", "target_records", "operation_details",
                             "created_by", "owner", "created_at", "expires_at",
                             "source_operation_id", "connection_identity")
                if any(_canonical(getattr(self, key)) != _canonical(getattr(original, key)) for key in immutable):
                    raise ApprovalPlanError("The preview changed. Create a new preview.")
                if original.status not in {"pending", "approved"} or self.status not in {"pending", "approved", "rejected"}:
                    raise ApprovalPlanError("The approval already reached a terminal state.")
                if original.status == "approved" and self.status != "rejected":
                    raise ApprovalPlanError("The plan was already approved.")
            self._write(path)
        return path

    def _write(self, path: Path) -> None:
        write_approval_json(path, self.to_dict())

    @staticmethod
    def _read(path: Path) -> "ApprovalPlan":
        try:
            plan = ApprovalPlan.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ApprovalPlanError("The approval cannot be read.") from exc
        if plan.plan_id != path.stem:
            raise ApprovalPlanError("The plan identifier does not match its stored preview.")
        return plan

    @staticmethod
    def load(plan_id: str) -> "ApprovalPlan":
        plan = ApprovalPlan._read(_plan_path(plan_id))
        if plan.is_expired():
            raise ApprovalPlanError(f"Plan {plan_id} has expired")
        return plan

    @classmethod
    def claim(cls, plan_id: str, requested: Dict[str, Any]):
        from execution_control import check_execution

        path = _plan_path(plan_id)
        with _plan_lock(path):
            plan = cls.load(plan_id)
            validate_plan_for_execution(plan)
            plan.require_actor(plan.approved_by)
            if not plan.approved_by:
                raise ApprovalPlanError("The preview has no confirmed approver.")
            scope = plan.require_scope()
            action = plan.execution_action()
            if scope.company_id is not None and action["values"].get("company_id") not in (None, scope.company_id):
                raise ApprovalPlanError("The approved values conflict with the bound company.")
            for key in ("action_type", "model", "record_id", "employee_id", "values", "chat_id"):
                if key in requested and requested[key] is not None:
                    value = requested[key]
                    if key == "values" and plan.plan_type == "create" and isinstance(value, dict):
                        value = {k: v for k, v in value.items() if v is not None and v != ""}
                    if _canonical(value) != _canonical(action[key]):
                        raise ApprovalPlanError("The requested operation differs from the approved preview.")
            if requested.get("type") is not None and requested["type"] != action["action_type"]:
                raise ApprovalPlanError("The requested operation differs from the approved preview.")
            if requested.get("source_operation_id") not in (None, plan.source_operation_id):
                raise ApprovalPlanError("The requested source differs from the approved preview.")
            if requested.get("connection_identity") not in (None, plan.connection_identity):
                raise ApprovalPlanError("The requested destination differs from the approved preview.")
            if requested.get("company_id") not in (None, scope.company_id):
                # A preview can carry an informational company for a selected record; execution uses the pinned scope.
                if requested["company_id"] != plan.operation_details.get("company_id"):
                    raise ApprovalPlanError("The requested company differs from the approved preview.")
            pin = plan.operation_details.get("_verified_schema")
            if pin is None and _configured_write_scope(scope):
                raise ApprovalPlanError("schema_drift: Create a new preview and approval.")
            if pin is not None:
                if not isinstance(pin, dict) or set(pin) != {
                    "version", "uid", "company_id", "schema_fingerprint", "operation_sha256",
                } or pin["version"] != 1:
                    raise ApprovalPlanError("schema_drift: Create a new preview and approval.")
                action["_verified_schema"] = pin
            check_execution()
            plan.consume()
            plan.execution_status = "executing_write"
            plan._write(path)
        return plan, scope, action

    def record_execution_status(self, status: str) -> None:
        path = _plan_path(self.plan_id)
        with _plan_lock(path):
            stored = self._read(path)
            if stored.is_consumed and (
                stored.execution_status == "executing_write"
                or (stored.execution_status == "completed" and status in {"failed", "inconclusive", "cancelled"})
            ):
                stored.execution_status = status
                stored._write(path)


def write_approval_json(path: Path, value) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        try:
            json.dump(value, file, ensure_ascii=False, allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            os.replace(temporary, path)
        finally:
            file.close()
            temporary.unlink(missing_ok=True)


class CapabilityApprovalError(ApprovalPlanError):
    def __init__(self, status: str):
        self.status = status
        super().__init__(f"{status}: تعذر إثبات توافق عملية الكتابة. أعد المعاينة والاعتماد.")


def _configured_write_scope(scope):
    return all(scope.config.get(key) for key in ("url", "db", "username", "api_key"))


# These are established Katib fields, not mappings inferred from discovery.
_APPROVAL_CHAR_FIELDS = frozenset({
    "name", "job_title", "mobile_phone", "work_phone", "work_email", "identification_id",
    "phone", "email", "barcode", "partner_name", "email_from", "partner_phone", "partner_mobile",
})
_APPROVAL_RELATIONS = {"company_id": "res.company", "department_id": "hr.department", "job_id": "hr.job"}
_APPROVAL_COMPANY_MODELS = frozenset({
    "hr.employee", "hr.department", "hr.job", "hr.applicant", "hr.leave.type", "hr.contract",
    "hr.leave", "hr.payslip",
})


def _approval_capability(scope, action):
    from math import isfinite

    from execution_control import check_execution
    from odoo_capability_service import (
        _RPC_FAILURES,
        CapabilityRequirement,
        CapabilityResolver,
        RequiredField,
        classify_read_failure,
    )
    from odoo_config_manager import use_odoo_scope
    from odoo_readonly_repository import OdooReadonlyRepository

    check_execution()
    model = action["model"]
    action_type = action["action_type"]
    operation = {"create": "create", "delete": "unlink", "update": "write",
                 "archive": "write", "unarchive": "write"}[action_type]
    values = action["values"] if action_type in ("create", "update") else (
        {"active": action_type == "unarchive"} if operation == "write" else {}
    )
    fields = {"id": RequiredField("id", "integer")}
    if model in _APPROVAL_COMPANY_MODELS:
        fields["company_id"] = RequiredField("company_id", "many2one", "res.company", stored=True)
    elif model != "res.company" or operation == "create":
        raise CapabilityApprovalError("schema_incompatible")
    for name, value in values.items():
        relation = _APPROVAL_RELATIONS.get(name)
        if relation and type(value) is int and value > 0:
            kind = "many2one"
        elif name in _APPROVAL_CHAR_FIELDS and isinstance(value, str):
            kind = "char"
        elif name == "active" and type(value) is bool:
            kind = "boolean"
        elif name == "wage" and type(value) in (int, float) and isfinite(value) and value >= 0:
            kind = "monetary"
        else:
            raise CapabilityApprovalError("schema_incompatible")
        fields[name] = RequiredField(name, kind, relation, stored=True, writable=True)

    requirement = CapabilityRequirement(
        model, tuple(fields.values()), operation,
        relational_default_fields=tuple(
            RequiredField(name, "many2one", relation, stored=True)
            for name, relation in _APPROVAL_RELATIONS.items()
        ) if operation == "create" else (),
    )
    with use_odoo_scope(scope):
        repo = OdooReadonlyRepository(**scope.require_credentials())
        profile = CapabilityResolver().discover(requirement, scope=scope, repository=repo, use_cache=False)
        if profile.status != "available" or not profile.schema_fingerprint or profile.effective_company_id is None:
            raise CapabilityApprovalError(profile.status if profile.status != "available" else "unknown")
        company = profile.effective_company_id
        if values.get("company_id", company) != company:
            raise CapabilityApprovalError("permission_denied")
        company_context = {"allowed_company_ids": [company], "active_test": False}
        targets = [(model, action["record_id"])] if operation != "create" else []
        effective_values = dict(profile.relational_defaults) | values
        targets.extend(
            (_APPROVAL_RELATIONS[field], effective_values[field])
            for field in ("department_id", "job_id") if field in effective_values
        )
        for target_model, record_id in targets:
            if target_model == "res.company" and record_id != company:
                raise CapabilityApprovalError("permission_denied")
            domain = [["id", "=", record_id]]
            field_names = ["id"]
            if target_model != "res.company":
                domain.append(["company_id", "=", company])
                field_names.append("company_id")
            try:
                rows = repo._execute_kw(target_model, "search_read", [domain], {
                    "fields": field_names, "limit": 1, "context": company_context,
                })
            except _RPC_FAILURES as exc:
                raise CapabilityApprovalError(classify_read_failure(exc, target_model)) from None
            if (not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict)
                    or type(rows[0].get("id")) is not int or rows[0]["id"] != record_id):
                raise CapabilityApprovalError("permission_denied")
            if target_model != "res.company":
                owner = rows[0].get("company_id")
                if not isinstance(owner, (list, tuple)) or len(owner) != 2 or type(owner[0]) is not int or owner[0] != company:
                    raise CapabilityApprovalError("permission_denied")
        check_execution()
        return {
            "version": 1, "uid": repo.uid, "company_id": company,
            "schema_fingerprint": profile.schema_fingerprint,
            "operation_sha256": sha256(_canonical(
                [scope.target_identity, model, operation, action_type, action["record_id"], values]
            ).encode()).hexdigest(),
        }, dict(profile.relational_defaults)


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def _plan_path(plan_id: str) -> Path:
    if not isinstance(plan_id, str) or not re.fullmatch(r"plan_[A-Za-z0-9_-]{1,100}", plan_id):
        raise ApprovalPlanError("Invalid plan identifier.")
    return PLANS_DIR / f"{plan_id}.json"


@contextmanager
def _plan_lock(path: Path):
    """Serialize the approval JSON state transition across processes on a local filesystem."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)


def validate_plan_for_execution(plan: ApprovalPlan) -> None:
    """
    التحقق من صلاحية الخطة للتنفيذ.
    
    P5: فحوص قبل التنفيذ:
    - الخطة معتمدة
    - لم تنته صلاحيتها
    - لم يتم استهلاكها
    """
    if plan.status != "approved":
        raise ApprovalPlanError(f"Plan {plan.plan_id} is not approved (status: {plan.status})")
    
    if plan.is_expired():
        raise ApprovalPlanError(f"Plan {plan.plan_id} has expired at {plan.expires_at}")
    
    if plan.is_consumed:
        raise ApprovalPlanError(f"Plan {plan.plan_id} has already been consumed at {plan.consumed_at}")
