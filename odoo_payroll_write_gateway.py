"""
بوابة الكتابة الآمنة لمسيرات الرواتب (Odoo Payroll Write Gateway - Phase 19)
=============================================================================
بوابة معزولة ومحمية ومخصصة حصرياً لكتابة وإدارة مسيرات الرواتب وقسائم الأجور
في نماذج Odoo:
- hr.payslip
- hr.payslip.line
- hr.payslip.run
- hr.payslip.input

تطبق القواعد الصارمة التالية:
1. فحص بيئة العمل (Environment Guard): الحظر القطعي لقواعد الإنتاج الحية ما لم تكن مصرحاً بها.
2. حظر النماذج غير المصرح بها (Model Isolation): رفض أي استدعاء خارج النماذج المحددة.
3. حظر الحذف (No Unlink): حظر عمليات unlink لحماية السجلات المالية والمحاسبية.
4. إرجاع معرّف السجل المنشأ للتحقق المستقل بعد الكتابة (Readback Verification).
"""

from __future__ import annotations

import os
from odoo_write_gateway import require_created_record_id, require_update_acknowledgement
from execution_control import ExecutionStopped, check_execution, controlled_rpc_proxy, external_call
from typing import Any, Dict, List, Optional

PAYSLIP_MODEL = "hr.payslip"
PAYSLIP_LINE_MODEL = "hr.payslip.line"
PAYSLIP_RUN_MODEL = "hr.payslip.run"
PAYSLIP_INPUT_MODEL = "hr.payslip.input"

ALLOWED_PAYROLL_MODELS = {
    PAYSLIP_MODEL,
    PAYSLIP_LINE_MODEL,
    PAYSLIP_RUN_MODEL,
    PAYSLIP_INPUT_MODEL,
}

ALLOWED_PAYROLL_METHODS = frozenset({
    "create",
    "write",
    "read",
})

from environment_policy import ALLOWED_DEV_DBS, ALLOWED_TEST_DBS, require_allowed_write_db


class PayrollEnvironmentGuardError(Exception):
    """خطأ يطلق عند محاولة الكتابة في قاعدة بيانات غير مصرح بها."""
    pass


class PayrollWriteGatewayError(Exception):
    """خطأ يطلق عند فشل تنفيذ عملية الكتابة في Odoo."""
    pass


class OdooPayrollWriteGateway:
    """
    بوابة كتابة معزولة ومخصصة لمسيرات الرواتب في Odoo (hr.payslip).
    """

    def __init__(
        self,
        url: Optional[str] = None,
        db: Optional[str] = None,
        username: Optional[str] = None,
        password: Optional[str] = None,
        common: Optional[Any] = None,
        models: Optional[Any] = None,
    ):
        self.url = (url or os.environ.get("ODOO_URL", "")).rstrip("/")
        raw_db = os.environ.get("ODOO_DB", "") if db is None else db
        self.db = raw_db.strip() if isinstance(raw_db, str) else ""
        self.username = username or os.environ.get("ODOO_USERNAME", "")
        self.password = password or os.environ.get("ODOO_PASSWORD", "") or os.environ.get("ODOO_API_KEY", "")

        self._check_environment_guard()

        self._uid: Optional[int] = None
        self._common = common
        self._models = models

    def _check_environment_guard(self) -> None:
        require_allowed_write_db(
            self.db,
            PayrollEnvironmentGuardError,
            allowed_dbs=ALLOWED_TEST_DBS | ALLOWED_DEV_DBS,
        )

    def _get_connection(self) -> tuple[int, Any]:
        self._check_environment_guard()
        check_execution()
        if self._uid is not None and self._models is not None:
            return self._uid, self._models

        try:
            if self._common is None:
                self._common = controlled_rpc_proxy(
                    f"{self.url}/xmlrpc/2/common",
                    allow_none=True
                )

            uid = external_call(
                self._common.authenticate,
                self.db,
                self.username,
                self.password,
                {},
                write=False,
            )
            if not uid:
                raise PayrollWriteGatewayError("فشل تسجيل الدخول والتوثيق مع Odoo لمسيرات الرواتب.")
            self._uid = uid

            if self._models is None:
                self._models = controlled_rpc_proxy(
                    f"{self.url}/xmlrpc/2/object",
                    allow_none=True
                )

            return self._uid, self._models
        except Exception as exc:
            if isinstance(exc, (ExecutionStopped, PayrollEnvironmentGuardError, PayrollWriteGatewayError)):
                raise
            raise PayrollWriteGatewayError(f"خطأ في الاتصال مع Odoo: {exc}") from exc

    def _call(self, model: str, method: str, args: List[Any], kwargs: Optional[Dict[str, Any]] = None) -> Any:
        if model not in ALLOWED_PAYROLL_MODELS:
            raise PayrollWriteGatewayError(
                f"النموذج '{model}' غير مصرح به في بوابة مسيرات الرواتب. "
                f"النماذج المسموح بها: {list(ALLOWED_PAYROLL_MODELS)}"
            )

        if method in ("unlink", "unlink_all"):
            raise PayrollWriteGatewayError(
                f"العملية '{method}' محظورة قطعياً في بوابة الرواتب لحماية السجلات المالية والمحاسبية."
            )

        if method not in ALLOWED_PAYROLL_METHODS:
            raise PayrollWriteGatewayError(
                f"الإجراء '{method}' غير مصرح به في بوابة مسيرات الرواتب."
            )

        check_execution()
        uid, models = self._get_connection()
        from odoo_config_manager import current_odoo_scope

        scope = current_odoo_scope()
        kwargs = dict(kwargs or {})
        if scope is not None and scope.company_id is not None:
            kwargs["context"] = {**kwargs.get("context", {}), "allowed_company_ids": [scope.company_id]}

        try:
            return external_call(
                models.execute_kw, self.db, uid, self.password, model, method, args, kwargs,
                write=method not in {"read", "search_read", "fields_get"},
            )
        except ExecutionStopped:
            raise
        except Exception as exc:
            raise PayrollWriteGatewayError(f"فشل استدعاء {model}.{method}: {exc}") from exc

    def create_payslip(
        self,
        employee_id: int,
        date_from: str,
        date_to: str,
        name: Optional[str] = None,
        struct_id: Optional[int] = None,
        basic_wage: float = 0.0,
        gross_wage: float = 0.0,
        net_wage: float = 0.0,
        discipline_amount: float = 0.0,
        installment_employee_loan: float = 0.0,
        state: str = "draft",
    ) -> int:
        """
        إنشاء قسيمة راتب (hr.payslip) جديدة لموظف في Odoo.
        """
        if type(employee_id) is not int or employee_id <= 0:
            raise PayrollWriteGatewayError("معرّف الموظف يجب أن يكون رقماً صحيحاً موجباً لإنشاء قسيمة الراتب.")
        if struct_id is not None and (type(struct_id) is not int or struct_id <= 0):
            raise PayrollWriteGatewayError("معرّف هيكل الراتب يجب أن يكون رقماً صحيحاً موجباً.")
        if not date_from or not date_to:
            raise PayrollWriteGatewayError("تاريخ بداية ونهاية مسير الراتب إلزاميان.")

        slip_name = name or f"مسير راتب - موظف #{employee_id} ({date_from} إلى {date_to})"

        vals: Dict[str, Any] = {
            "employee_id": employee_id,
            "name": slip_name,
            "date_from": date_from,
            "date_to": date_to,
            "basic_wage": float(basic_wage),
            "gross_wage": float(gross_wage),
            "net_wage": float(net_wage),
            "discipline_amount": float(discipline_amount),
            "installment_employee_loan": float(installment_employee_loan),
            "state": state,
        }

        if struct_id is not None:
            vals["struct_id"] = struct_id

        created_id = self._call(PAYSLIP_MODEL, "create", [vals])
        return require_created_record_id(created_id)

    def update_payslip_state(self, payslip_id: int, state: str) -> bool:
        """
        تحديث حالة قسيمة الراتب (draft, verify, done, cancel).
        """
        if type(payslip_id) is not int or payslip_id <= 0:
            raise PayrollWriteGatewayError("معرّف قسيمة الراتب يجب أن يكون رقماً صحيحاً موجباً.")
        res = self._call(PAYSLIP_MODEL, "write", [[payslip_id], {"state": state}])
        return require_update_acknowledgement(res)

    def read_payslip(
        self,
        payslip_id: int,
        fields: Optional[List[str]] = None
    ) -> Optional[Dict[str, Any]]:
        """
        قراءة سجل قسيمة الراتب من Odoo لأغراض التحقق المستقل (Readback Verification).
        """
        if type(payslip_id) is not int or payslip_id <= 0:
            raise PayrollWriteGatewayError("معرّف قسيمة الراتب يجب أن يكون رقماً صحيحاً موجباً.")
        read_fields = fields or [
            "id", "name", "employee_id", "date_from", "date_to",
            "basic_wage", "gross_wage", "net_wage", "discipline_amount",
            "installment_employee_loan", "state", "struct_id"
        ]
        res = self._call(PAYSLIP_MODEL, "read", [[payslip_id]], {"fields": read_fields})
        if res and isinstance(res, list) and len(res) > 0:
            return res[0]
        return None
