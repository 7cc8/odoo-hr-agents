"""
خدمة وكيل الكتابة المعتمد: «كاتب» (Katib Authorized Write Gateway & Execution)
=============================================================================
كاتب هو المنفذ الحصري والوحيد لأي عمليات كتابة (إنشاء create، تعديل write) في Odoo:
1. لا ينفذ كاتب أي أمر إلا بعد استيفاء الاعتماد الصريح وفحص البيئة عبر «حارس».
2. التحقق من أن قاعدة البيانات مصرح بالكتابة فيها (ALLOWED_TEST_DBS أو ALLOWED_DEV_DBS).
3. حظر أي عمليات حذف كلي (unlink) حظراً باتاً.
4. تنفيذ العملية عبر OdooWriteGateway وإرجاع النتيجة الفنية الدقيقة.
5. توثيق العملية فوراً عبر سجل التدقيق JSONL.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from xmlrpc.client import Fault, ProtocolError, ResponseError

from approval_plan_schema import ApprovalPlan, ApprovalPlanError
from execution_control import ExecutionStopped, check_execution, current_execution, execution_scope
from odoo_config_manager import use_odoo_scope
from environment_policy import ALLOWED_TEST_DBS, ALLOWED_DEV_DBS
from odoo_write_gateway import OdooWriteGateway, SAFE_WRITE_FIELDS, verify_odoo_readback
from odoo_delete_gateway import (
    OdooDeleteGateway,
    DeleteGatewayError,
    DeleteGatewayOdooRejectionError,
    DeleteGatewayEnvironmentGuardError,
)

logger = logging.getLogger("katib_service")

AUDIT_LOG_DIR = Path(__file__).resolve().parent / "logs"
AUDIT_LOG_FILE = AUDIT_LOG_DIR / "writer_audit_log.jsonl"
DELETION_AUDIT_LOG_FILE = AUDIT_LOG_DIR / "deletion_audit_log.jsonl"


class KatibSecurityError(Exception):
    """خطأ أمني عند محاولة تنفيذ عملية غير مصرح بها أو على بيئة غير مسموحة."""


class KatibExecutionError(Exception):
    """خطأ تنفيذي أثناء الكتابة في قاعدة بيانات Odoo."""


class KatibService:
    """خدمة الكتابة المعتمدة والمنفذ الإجرائي لعمليات الإنشاء والتعديل في Odoo."""

    def __init__(
        self,
        url: Optional[str] = None,
        db: Optional[str] = None,
        login: Optional[str] = None,
        password: Optional[str] = None,
        gateway: Optional[OdooWriteGateway] = None,
        delete_gateway: Optional[OdooDeleteGateway] = None,
    ) -> None:
        self._gateway = gateway
        self._delete_gateway = delete_gateway
        self._url = url
        self._db = db
        self._login = login
        self._password = password

    def _get_gateway(self) -> OdooWriteGateway:
        from odoo_config_manager import current_odoo_scope, resolve_odoo_write_credentials

        scope = current_odoo_scope()
        gateway = self._gateway
        if gateway is not None:
            if scope is not None:
                resolve_odoo_write_credentials(gateway.url, gateway.db, gateway.login, gateway._password)
            return gateway
        config = resolve_odoo_write_credentials(self._url, self._db, self._login, self._password)
        if config["db"] not in (ALLOWED_TEST_DBS | ALLOWED_DEV_DBS):
            raise KatibSecurityError("حارس البيئة: اتصال Odoo المحدد غير مصرح به للكتابة.")
        return OdooWriteGateway(url=config["url"], db=config["db"], login=config["username"], password=config["api_key"])

    def _get_delete_gateway(self) -> OdooDeleteGateway:
        from odoo_config_manager import current_odoo_scope, resolve_odoo_write_credentials

        scope = current_odoo_scope()
        gateway = self._delete_gateway
        if gateway is not None:
            if scope is not None:
                resolve_odoo_write_credentials(gateway.url, gateway.db, gateway.login, gateway._password)
            return gateway
        config = resolve_odoo_write_credentials(self._url, self._db, self._login, self._password)
        if config["db"] not in (ALLOWED_TEST_DBS | ALLOWED_DEV_DBS):
            raise KatibSecurityError("حارس البيئة: اتصال Odoo المحدد غير مصرح به للكتابة.")
        return OdooDeleteGateway(url=config["url"], db=config["db"], login=config["username"], password=config["api_key"])

    def log_audit_record(self, record: Dict[str, Any]) -> None:
        """توثيق العملية في سجل التدقيق (Append-Only JSONL)."""
        try:
            AUDIT_LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(AUDIT_LOG_FILE, "a", encoding="utf-8") as f:
                from agent_events_service import mask_audit_secrets
                f.write(json.dumps(mask_audit_secrets(record), ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except Exception as exc:
            logger.error("فشل توثيق العملية في سجل التدقيق: %s", type(exc).__name__)

    def log_deletion_record(self, record: Dict[str, Any]) -> None:
        """توثيق عمليات الأرشفة والحذف في سجل مخصص دون تخزين أسرار أو نسخ بيانات شخصية غير لازمة."""
        try:
            AUDIT_LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(DELETION_AUDIT_LOG_FILE, "a", encoding="utf-8") as f:
                from agent_events_service import mask_audit_secrets
                f.write(json.dumps(mask_audit_secrets(record), ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except Exception as exc:
            logger.error("فشل توثيق العملية في سجل تدقيق الحذف: %s", type(exc).__name__)

    def create_employee(self, values: Dict[str, Any], context=None, *, plan_id=None) -> int:
        if context:
            raise KatibSecurityError("لا يمكن تغيير سياق المعاينة المعتمدة.")
        result = self.execute_approved_action({
            "plan_id": plan_id, "action_type": "create", "model": "hr.employee", "values": values,
        })
        if not result.get("ok"):
            raise KatibExecutionError("تعذر تأكيد إنشاء الموظف.")
        return result["record_id"]

    def update_employee(self, employee_id: int, values: Dict[str, Any], context=None, *, plan_id=None) -> bool:
        if context:
            raise KatibSecurityError("لا يمكن تغيير سياق المعاينة المعتمدة.")
        result = self.execute_approved_action({
            "plan_id": plan_id, "action_type": "update", "model": "hr.employee",
            "record_id": employee_id, "values": values,
        })
        return result.get("ok") is True

    @execution_scope()
    def execute_approved_action(self, action: Dict[str, Any]) -> Dict[str, Any]:
        """Execute the single immutable operation from the persisted human approval."""
        check_execution()
        plan_id = action.get("plan_id")
        if not plan_id:
            raise KatibSecurityError("لا تنفيذ دون خطة اعتماد محفوظة.")
        try:
            plan, scope, approved = ApprovalPlan.claim(plan_id, action)
        except ApprovalPlanError as exc:
            raise KatibSecurityError(str(exc)) from exc
        control = current_execution()
        status = "failed"
        result = None
        capability_status = None
        try:
            pin = approved.get("_verified_schema")
            if pin is not None:
                from dataclasses import replace

                from approval_plan_schema import _approval_capability

                current, relational_defaults = _approval_capability(scope, approved)
                if current != pin:
                    raise ApprovalPlanError("schema_drift: أعد المعاينة والاعتماد.")
                scope = replace(scope, company_id=current["company_id"])
                approved["_verified_relational_defaults"] = relational_defaults
            with use_odoo_scope(scope):
                check_execution()
                result = self._execute_bound_action(approved, approved["action_type"])
                check_execution()
            status = result.get("execution_status") or ("completed" if result.get("ok") is True else "failed")
            result["execution_status"] = status
            return result
        except ExecutionStopped as exc:
            status = exc.status
            raise
        except ApprovalPlanError as exc:
            capability_status = getattr(exc, "status", "schema_drift")
            return {"ok": False, "execution_status": "failed", "status": capability_status,
                    "error": str(exc), "errors": [str(exc)]}
        except Fault:
            return {"ok": False, "execution_status": "failed", "status": "odoo_rejected",
                    "error": "رفض Odoo طلب الكتابة."}
        except Exception:
            if control is not None and control.write_dispatched:
                status = "inconclusive"
                return {"ok": False, "execution_status": status, "errors": [
                    "أُرسل أمر الكتابة والنتيجة غير محسومة. راجع السجل دون إعادة التنفيذ.",
                ]}
            raise
        finally:
            plan.record_execution_status(status)
            if result is None:
                self.log_audit_record({
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "stage": "katib_execution",
                    "plan_id": plan_id,
                    "action": approved["action_type"],
                    "model": approved["model"],
                    "record_id": approved["record_id"],
                    "status": status,
                    "capability_status": capability_status,
                    "schema_fingerprint": approved.get("_verified_schema", {}).get("schema_fingerprint"),
                })

    def execute_scoped_job_rename(self, action, schema_pin, revalidate, before_dispatch):
        """Run the one I4 effect through the established scope and write gateway."""
        from odoo_config_manager import current_odoo_scope

        scope = current_odoo_scope()
        control = current_execution()
        if (control is None or control.scoped_effect_writer is not before_dispatch
                or scope is None or scope.config.get("url") != "https://synthetic.invalid"
                or scope.config.get("db") not in ALLOWED_TEST_DBS
                or action["model"] != "hr.job" or action["action_type"] != "update"
                or set(action["values"]) != {"name"} or not callable(before_dispatch)):
            raise KatibSecurityError("Unsupported scoped job effect.")
        gateway = self._get_gateway()
        _require_approved_gateway(gateway, {"_verified_schema":schema_pin})
        revalidate()
        return gateway.write_record("hr.job",action["record_id"],action["values"],before_dispatch=before_dispatch)

    def _execute_bound_action(self, action: Dict[str, Any], action_type: str) -> Dict[str, Any]:
        model = action["model"]
        record_id = action.get("record_id") or action.get("employee_id")
        values = action.get("values") or {}
        result: Dict[str, Any] = {
            "action": action_type, "model": model, "record_id": record_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "write_acknowledged": False, "readback_verified": None, "verification_status": "not_performed",
        }
        deletion = action_type in ("delete", "archive", "unarchive")

        if action_type == "delete":
            from fahas_service import get_fahas_service

            try:
                gateway = self._get_delete_gateway()
                _require_approved_gateway(gateway, action)
                result["write_acknowledged"] = gateway.delete_single_record(model, record_id)
            except DeleteGatewayOdooRejectionError:
                result.update(status="odoo_rejected", error="رفض Odoo طلب الحذف.")
            if result["write_acknowledged"] is True:
                evidence = get_fahas_service().verify_record_status(model, record_id, "deleted")
                verified = evidence.get("verified") is True
                unavailable = evidence.get("state") == "inconclusive"
                result.update(readback_verified=None if unavailable else verified,
                              verification_status="unavailable" if unavailable else ("verified" if verified else "mismatch"))
        else:
            gateway = self._get_gateway()
            _require_approved_gateway(gateway, action)
            if action_type == "create":
                if set(values) - SAFE_WRITE_FIELDS:
                    raise KatibExecutionError("تحتوي المعاينة على حقول كتابة غير مدعومة.")
                record_id = (gateway.create_employee(values, context=None) if model == "hr.employee"
                             else gateway.create_record(model, values))
                if type(record_id) is not int or record_id < 1:
                    raise KatibExecutionError("لم يعُد Odoo بمعرّف صالح للسجل.")
                result.update(write_acknowledged=True, record_id=record_id)
            elif action_type in ("update", "archive", "unarchive"):
                if deletion:
                    values = {"active": action_type == "unarchive"}
                try:
                    result["write_acknowledged"] = (gateway.write_employee(record_id, values, context=None)
                                                    if model == "hr.employee" and not deletion
                                                    else gateway.write_record(model, record_id, values))
                except (OSError, ProtocolError, ResponseError):
                    control = current_execution()
                    if control is None or not control.write_dispatched:
                        raise
                    # The approved ID is an exact reference, unlike a name search after creation.
                    result["write_acknowledged"] = None
            else:
                raise KatibExecutionError(f"نوع العملية «{action_type}» غير مدعوم لدى كاتب.")

            if result["write_acknowledged"] is not False:
                from approval_plan_schema import (
                    _APPROVAL_COMPANY_MODELS,
                    _APPROVAL_RELATIONS,
                )

                pinned_relations = dict(action.get("_verified_relational_defaults", {}))
                pin = action.get("_verified_schema")
                if pin is not None:
                    pinned_relations.update({name: values[name] for name in _APPROVAL_RELATIONS if name in values})
                    if model in _APPROVAL_COMPANY_MODELS:
                        pinned_relations["company_id"] = pin["company_id"]
                expected = {"id": record_id, **values, **pinned_relations}

                def read_effect():
                    stored = gateway.read_record(model, record_id, list(expected))
                    if not isinstance(stored, dict):
                        return stored
                    for field in pinned_relations:
                        actual = stored.get(field)
                        if isinstance(actual, (tuple, list)) and len(actual) == 2:
                            actual = actual[0]
                        if type(actual) is not int or actual <= 0:
                            return None
                    return stored

                result.update(verify_odoo_readback(read_effect, expected))

        from agent_events_service import scoped_specialist_audit_metadata

        verified = result["readback_verified"] is True
        if verified:
            status = "completed"
        elif result["write_acknowledged"] is None or result["verification_status"] == "unavailable":
            status = "inconclusive"
        else:
            status = "failed"
        result.update(ok=verified, execution_status=status, employee_id=record_id)
        if status == "failed" and result["verification_status"] == "mismatch":
            result["errors"] = ["أظهر التحقق الراجع اختلاف الأثر عن المعاينة المعتمدة."]
        audit = {
            **result, "status": "success" if verified else result.get("status", status),
            "stage": f"katib_{action_type}", "plan_id": action.get("plan_id"),
            "changed_fields": sorted(values), **scoped_specialist_audit_metadata(None),
            "schema_fingerprint": action.get("_verified_schema", {}).get("schema_fingerprint"),
        }
        if deletion:
            self.log_deletion_record(audit)
        else:
            self.log_audit_record(audit)
        return result


def _require_approved_gateway(gateway, action):
    pin = action.get("_verified_schema")
    if pin is None:
        return
    from approval_plan_schema import CapabilityApprovalError
    from odoo_config_manager import (
        OdooConnectionScopeError,
        current_odoo_scope,
        resolve_odoo_write_credentials,
    )

    scope = current_odoo_scope()
    if scope is None or scope.company_id != pin["company_id"]:
        raise CapabilityApprovalError("permission_denied")
    try:
        resolve_odoo_write_credentials(gateway.url, gateway.db, gateway.login, gateway._password)
    except OdooConnectionScopeError:
        raise CapabilityApprovalError("permission_denied") from None
    if type(gateway.uid) is not int or gateway.uid != pin["uid"]:
        raise CapabilityApprovalError("permission_denied")


# التوافقية العكسية: خدمة كاتب الإجرائية مقابل وكيل كاتب الذكي (agents.katib_agent.KatibAgent)
KatibAgent = KatibService

_GLOBAL_KATIB: Optional[KatibService] = None


def get_katib_service() -> KatibService:
    """الحصول على كائن خدمة كاتب المفرد (Singleton)."""
    global _GLOBAL_KATIB
    if _GLOBAL_KATIB is None:
        _GLOBAL_KATIB = KatibService()
    return _GLOBAL_KATIB


get_katib_agent = get_katib_service
