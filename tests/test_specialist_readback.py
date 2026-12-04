import json
from datetime import timedelta, timezone
from secrets import token_urlsafe
from unittest.mock import Mock
from xmlrpc.client import Fault

import pytest

from attendance_service import AttendanceService
from contract_service import ContractService
from execution_control import external_call
from leave_service import LeaveService
from odoo_config_manager import OdooExecutionScope, use_odoo_scope
from odoo_readonly_repository import approval_binding
from payroll_service import PayrollService
from recruitment_service import RecruitmentService
from seraj_session_manager import use_session_owner
from sijil_audit_service import SijilAuditService

EMPLOYEE = {"employee_id": 71, "employee_name": "Synthetic employee"}
CONTRACT = {
    **EMPLOYEE, "basic_wage": 7500.0, "is_saudi": True, "date_start": "2026-01-02",
    "date_end": "2027-01-01", "contract_type_id": 3, "housing_allowance": 500.0,
    "total_package": 8000.0, "net_estimated_salary": 7450.0,
}
PAYSLIP = {
    **EMPLOYEE, "date_from": "2026-02-01", "date_to": "2026-02-28", "basic_wage": 7500.0,
    "gross_wage": 8000.0, "net_wage": 7150.0, "struct_id": 9, "_state": "draft",
}
CANDIDATE = {
    "candidate_name": "Synthetic candidate", "job_id": 31, "is_saudi": False,
    "email": "case@example.invalid", "salary_proposed": 7700.0, "job_title": "Synthetic job",
}
LEAVE = {
    **EMPLOYEE, "holiday_status_id": 6, "leave_type_name": "Synthetic leave",
    "request_date_from": "2026-05-01", "request_date_to": "2026-05-02", "number_of_days": 2.0,
}
ATTENDANCE = {
    **EMPLOYEE, "date": "2026-05-01", "check_in": "2026-05-01 05:00:00",
    "check_out": "2026-05-01 14:00:00", "worked_hours": 9.0, "overtime_hours": 1.0,
}

CASES = [
    ("leave", LeaveService, "apply_leave_request", "create_leave", "read_leave", "leave_id",
     LEAVE, "number_of_days"),
    ("check_in", AttendanceService, "record_check_in", "check_in", "read_attendance",
     "attendance_id", None, "check_in"),
    ("check_out", AttendanceService, "record_check_out", "check_out", "read_attendance",
     "attendance_id", None, "check_out"),
    ("attendance", AttendanceService, "apply_attendance_entry", "create_attendance_record",
     "read_attendance", "attendance_id", ATTENDANCE, "check_out"),
    ("contract", ContractService, "apply_contract", "update_or_create_contract", "read_contract",
     "contract_id", CONTRACT, "wage"),
    ("payroll", PayrollService, "apply_payslip", "create_payslip", "read_payslip",
     "payslip_id", PAYSLIP, "net_wage"),
    ("recruitment", RecruitmentService, "apply_applicant", "create_applicant", "read_applicant",
     "applicant_id", CANDIDATE, "job_id"),
]


@pytest.fixture(params=CASES, ids=[case[0] for case in CASES])
def operation(request, tmp_path):
    kind, service_class, apply, writer, reader, id_field, pending, critical = request.param
    repo = Mock(approval_connection_identity="synthetic-target")
    repo.get_employee.return_value = {"id": 71, "name": EMPLOYEE["employee_name"]}
    repo.get_employee_current_attendance.return_value = (
        {"id": 42, "employee_id": [71, "Fixture"], "check_in": ATTENDANCE["check_in"]}
        if kind == "check_out" else None
    )
    gateway = Mock()
    audit = tmp_path / f"{'attendance' if kind.startswith('check_') else kind}_audit_log.jsonl"
    options = {"pending_approvals_path": str(tmp_path / "pending.json")} if kind == "leave" else {}
    service = service_class(readonly_repo=repo, write_gateway=gateway, audit_log_path=str(audit), **options)
    write, read = getattr(gateway, writer), getattr(gateway, reader)

    def invoke():
        execute = getattr(service, apply)
        if pending is None:
            return execute(71)
        payload = {**pending, **approval_binding(repo)}
        if kind == "leave":
            service._save_persisted_approvals({"synthetic": payload}, service.pending_approvals_path)
        else:
            service._pending_approvals["synthetic"] = payload
        return execute("synthetic")

    def observe(record_id, fields=None, **kwargs):
        assert record_id == 42
        if kind in ("leave", "attendance"):
            values = {**write.call_args.args[0]}
        elif kind in ("check_in", "check_out"):
            action = kind
            moment = write.call_args.kwargs[f"{action}_dt"]
            timestamp = moment.astimezone(timezone(timedelta(hours=3))).isoformat(timespec="seconds")
            values = {"employee_id": 71, action: timestamp, "worked_hours": 9}
        elif kind == "contract":
            values = {**write.call_args.kwargs}
            values.update({"l10n_sa_housing_allowance": 500,
                           "l10n_sa_transportation_allowance": 0, "l10n_sa_other_allowances": 0})
        else:
            values = {**write.call_args.kwargs}
        values.update(id=42)
        if "employee_id" in values:
            values["employee_id"] = [71, "Synthetic employee"]
        if kind == "leave":
            values["state"] = "confirm"
        elif kind == "contract":
            values["total"] = 8001  # Calculated field outside the required comparison.
        elif kind == "recruitment":
            values.update(email_from="CASE@EXAMPLE.INVALID", approval_status="draft", job_id=[31, "Job"])
        return values

    write.return_value = True if kind == "check_out" else 42
    # Both gateway signatures accept the identifier positionally or by keyword.
    def read_response(record_id=None, fields=None, **kwargs):
        return observe(record_id if record_id is not None else next(iter(kwargs.values())), fields)
    read.side_effect = read_response
    return invoke, write, read, read_response, audit, id_field, critical


@pytest.mark.parametrize("scenario, verified, status", [
    ("match", True, "success"), ("mismatch", False, "failed"), ("missing", None, "inconclusive"),
    ("denied", None, "inconclusive"), ("read_offline", None, "inconclusive"),
    ("lost_write", None, "inconclusive"), ("refused_write", None, "failed"),
])
def test_specialist_verifies_effect(operation, scenario, verified, status):
    invoke, write, read, observe, audit, id_field, critical = operation
    secret = "synthetic external detail api_key=example-only IBAN=synthetic-only personal=fixture"
    if scenario in {"mismatch", "missing"}:
        def alter(*args, **kwargs):
            values = observe(*args, **kwargs)
            if scenario == "missing":
                values.pop(critical)
            else:
                values[critical] = False
            return values
        read.side_effect = alter
    elif scenario == "denied":
        read.side_effect = PermissionError(secret)
    elif scenario == "read_offline":
        read.side_effect = ConnectionError(secret)
    elif scenario in {"lost_write", "refused_write"}:
        def lose_response(*args, **kwargs):
            def transport():
                if scenario == "refused_write":
                    raise Fault(4, secret)
                raise TimeoutError(secret)
            return external_call(transport, write=True)
        write.side_effect = lose_response

    scope = OdooExecutionScope("synthetic", {"db": "synthetic"}, 17)
    with use_odoo_scope(scope), use_session_owner("synthetic-owner"):
        result = invoke()
    assert result.success is (verified is True)
    assert result.readback_verified is verified
    assert result.execution_status == status
    assert getattr(result, id_field) == (
        (42 if id_field == "attendance_id" and write.call_args.kwargs.get("attendance_id") else None)
        if scenario in {"lost_write", "refused_write"} else 42
    )
    assert write.call_count == 1
    assert read.call_count == int(scenario not in {"lost_write", "refused_write"})
    entry = json.loads(audit.read_text(encoding="utf8"))
    assert (entry["readback_verified"], entry["execution_status"]) == (verified, status)
    assert entry["session_target"] == scope.target_identity
    assert secret not in result.message_ar and "example-only" not in audit.read_text(encoding="utf8")
    assert "synthetic-only" not in audit.read_text(encoding="utf8")


def test_secondary_audit_distinguishes_failure_from_missing_and_preserves_scope(tmp_path):
    audit = tmp_path / "leave_audit_log.jsonl"
    rows = [
        {"leave_id": 41, "employee_id": 71, "readback_verified": False, "execution_status": "failed"},
        {"leave_id": 42, "employee_id": 71, "readback_verified": None, "execution_status": "inconclusive"},
        {"leave_id": 43, "employee_id": 71, "readback_verified": True, "execution_status": "success",
         "session_owner": "other-owner"},
    ]
    audit.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
    service = SijilAuditService(logs_dir=tmp_path, operation_visible=lambda row: row.get("session_owner") == "fixture-owner")
    for row in rows[:2]:
        row["session_owner"] = "fixture-owner"
    audit.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
    found = {row["operation_id"]: row for row in service.search_operations("71")["candidates"]}
    assert found["41"]["status_raw"] == "failed"
    assert found["42"]["status_raw"] == "inconclusive"
    assert found["41"]["readback_verified"] is False
    assert found["42"]["readback_verified"] is None
    assert "43" not in found
    for record_id, code in (("41", "failed"), ("42", "inconclusive")):
        assert service.get_operation_detail(found[record_id]["identifier"])["final_status_code"] == code

@pytest.mark.parametrize("readback, status", [
    (PermissionError("synthetic read denial"), "inconclusive"),
    ({"id": 42, "employee_id": [72, "Fixture"], "check_in": False}, "failed"),
])
def test_attendance_http_preserves_result_id_and_readback_state(tmp_path, monkeypatch, readback, status):
    from fastapi.testclient import TestClient

    import web_service

    repo = Mock()
    repo.get_employee.return_value = {"name": EMPLOYEE["employee_name"]}
    repo.get_employee_current_attendance.return_value = None
    gateway = Mock()
    gateway.check_in.return_value = 42
    if isinstance(readback, Exception):
        gateway.read_attendance.side_effect = readback
    else:
        gateway.read_attendance.return_value = readback
    service = AttendanceService(readonly_repo=repo, write_gateway=gateway,
                                audit_log_path=str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(web_service, "_global_attendance_service", service, raising=False)

    # Use the real authorization dependency with a generated operator credential.
    operator = token_urlsafe(32)
    monkeypatch.setenv("WRITE_API_TOKEN", operator)
    response = TestClient(web_service.app).post(
        "/api/attendance/check-in", json={"employee_id": 71, "confirmation_text": "تأكيد"},
        headers={"X-API-Key": operator},
    )
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == result["execution_status"] == status
    assert result["attendance_id"] == 42
    assert result["readback_verified"] is (False if status == "failed" else None)
    assert gateway.check_in.call_count == 1

def test_telegram_checkout_preserves_unconfirmed_result_and_record(tmp_path, monkeypatch):
    from bot import domain_wizards

    scope = OdooExecutionScope("synthetic", {"db": "synthetic"}, 17)
    repo = Mock()
    repo.get_employee.return_value = {"name": EMPLOYEE["employee_name"]}
    repo.get_employee_current_attendance.return_value = {"id": 42}
    gateway = Mock()
    gateway.check_out.return_value = True
    gateway.read_attendance.side_effect = PermissionError("synthetic read denial")
    service = AttendanceService(readonly_repo=repo, write_gateway=gateway,
                                audit_log_path=str(tmp_path / "audit.jsonl"))
    monkeypatch.setattr(domain_wizards, "get_attendance_service_for_bot", lambda: service)
    monkeypatch.setattr(domain_wizards, "resolve_odoo_connection", lambda: scope)
    bot = Mock()

    domain_wizards.execute_attendance_action_via_service(
        bot, 123, {"action": "check_out", "employee_id": 71, "odoo_target": scope.target_identity},
    )
    message = bot.send_message.call_args.args[1]
    assert "تعذر إثبات" in message and "#42" in message
    assert "فشل تنفيذ الحركة" not in message
    assert "synthetic read denial" not in message
    assert gateway.check_out.call_count == 1

def test_audit_append_failure_does_not_change_confirmed_effect(operation):
    invoke, write, read, _, audit, id_field, _ = operation
    audit.mkdir()
    result = invoke()
    assert result.audit_logged is False
    assert result.success is True and result.readback_verified is True
    assert getattr(result, id_field) == 42
    assert write.call_count == read.call_count == 1


@pytest.mark.parametrize("domain, filename, id_field, model", [
    ("contract", "contract_audit_log.jsonl", "contract_id", "hr.version"),
    ("payroll", "payroll_audit_log.jsonl", "payslip_id", "hr.payslip"),
    ("recruitment", "recruitment_audit_log.jsonl", "applicant_id", "hr.applicant"),
])
def test_specialist_audit_search_and_details_enforce_owner_and_company(tmp_path, monkeypatch, domain, filename, id_field, model):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from api import common

    scopes = {
        cid: OdooExecutionScope("test", {"db": "synthetic"}, cid)
        for cid in (17, 18)
    }
    monkeypatch.setattr(common, "browser_session_owner", lambda request: "owner")
    monkeypatch.setattr(common, "verified_odoo_scope", lambda con, cid: scopes[17])
    request = SimpleNamespace(state=SimpleNamespace())

    def visible(row):
        try:
            common.require_operation_owner(request, row)
        except HTTPException:
            return False
        return True

    cases = [
        ("owner",17,"failed",None,"unavailable"),
        ("owner",17,"failed",False,"mismatch"),
        ("owner",17,"inconclusive",None,"unavailable"),
        ("owner",17,"success",True,"verified"),
        ("other-owner",17,"success",True,"verified"),
        ("owner",18,"success",True,"verified"),
    ]
    rows = [
        {id_field: 42 + line, "reference_code": "synthetic-reference", "connection_id": "test",
         "company_id": company, "session_owner": owner, "session_target": scopes[company].target_identity,
         "timestamp": "2026-01-01T12:00:00+00:00",
         "execution_status": status, "readback_verified": verified, "verification_status": verification}
        for line, (owner, company, status, verified, verification) in enumerate(cases)
    ]
    (tmp_path / filename).write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf8")
    monkeypatch.setattr("sijil_audit_service.ROOT_DIR", tmp_path)
    service = SijilAuditService(logs_dir=tmp_path, operation_visible=visible)
    result = service.search_operations("synthetic-reference")
    assert result["match_type"] == "multiple"
    assert len(result["candidates"]) == 4
    for line, candidate in enumerate(result["candidates"]):
        expected_id = 42 + line
        single = service.search_operations(str(expected_id))["operation"]
        detail = service.get_operation_detail(candidate["identifier"])
        assert single == detail
        assert candidate["status_raw"] == detail["final_status_code"] == rows[line]["execution_status"]
        assert candidate["readback_verified"] is detail["verification_result"]["verified"] is rows[line]["readback_verified"]
        assert candidate["verification_status"] == rows[line]["verification_status"]
        assert detail["scope"]["target_record_id"] == expected_id
        assert detail["scope"]["model"] == model
    for line in range(4, 6):
        assert service.search_operations(str(42 + line))["match_type"] == "none"
        with pytest.raises(ValueError):
            service.get_operation_detail(f"{domain}_{line + 1}_{42 + line}")


@pytest.mark.parametrize("operation_name", ["leave", "attendance", "check_in", "contract", "payroll", "recruitment"])
@pytest.mark.parametrize("acknowledgement", [True, False, "1", 0, -1, [1], 42])
def test_specialist_create_rpc_acknowledgement_is_not_coerced(operation_name, acknowledgement):
    from datetime import UTC, datetime

    from environment_policy import ALLOWED_TEST_DBS
    from odoo_attendance_write_gateway import OdooAttendanceWriteGateway
    from odoo_contract_write_gateway import OdooContractWriteGateway
    from odoo_leave_write_gateway import OdooLeaveWriteGateway
    from odoo_payroll_write_gateway import OdooPayrollWriteGateway
    from odoo_recruitment_write_gateway import OdooRecruitmentWriteGateway
    from odoo_write_gateway import write_and_verify_odoo_effect

    common = Mock()
    common.authenticate.return_value = 2
    models = Mock()
    def rpc(db, uid, password, model, method, args, kwargs):
        return {"search_read": [], "create": acknowledgement, "read": [{"id": 42}]}[method]
    models.execute_kw.side_effect = rpc
    endpoint = ("https://rpc.invalid", sorted(ALLOWED_TEST_DBS)[0], "fixture", "fixture")
    constructors = {
        "leave": (OdooLeaveWriteGateway, "create_leave", "read_leave", (LEAVE,)),
        "attendance": (OdooAttendanceWriteGateway, "create_attendance_record", "read_attendance", (ATTENDANCE,)),
        "check_in": (OdooAttendanceWriteGateway, "check_in", "read_attendance", (71, datetime(2026, 1, 1, tzinfo=UTC))),
        "contract": (OdooContractWriteGateway, "update_or_create_contract", "read_contract", (71, 1000, True)),
        "payroll": (OdooPayrollWriteGateway, "create_payslip", "read_payslip", (71, "2026-02-01", "2026-02-28")),
        "recruitment": (OdooRecruitmentWriteGateway, "create_applicant", "read_applicant", ("Fixture", 31, False)),
    }
    cls, create_name, read_name, payload = constructors[operation_name]
    gw = cls(*endpoint, common=common, models=models)
    record_id, evidence, _ = write_and_verify_odoo_effect(
        lambda: getattr(gw, create_name)(*payload), getattr(gw, read_name), {},
    )
    methods = [call.args[4] for call in models.execute_kw.call_args_list]
    assert methods.count("create") == 1
    if type(acknowledgement) is int and acknowledgement == 42:
        assert record_id == 42 and evidence["readback_verified"] is True
        assert methods.count("read") == 1
    else:
        assert record_id is None and evidence["execution_status"] == "inconclusive"
        assert "read" not in methods


@pytest.mark.parametrize("operation_name", ["contract", "check_out"])
@pytest.mark.parametrize("acknowledgement,status", [(True,"success"),(False,"failed"),(1,"inconclusive"),("true","inconclusive")])
def test_specialist_update_rpc_acknowledgement_is_boolean(operation_name, acknowledgement, status):
    from datetime import UTC, datetime

    from environment_policy import ALLOWED_TEST_DBS
    from odoo_attendance_write_gateway import OdooAttendanceWriteGateway
    from odoo_contract_write_gateway import OdooContractWriteGateway
    from odoo_write_gateway import write_and_verify_odoo_effect

    common, models = Mock(), Mock()
    common.authenticate.return_value = 2
    endpoint = ("https://rpc.invalid", sorted(ALLOWED_TEST_DBS)[0], "fixture", "fixture")
    def rpc(db, uid, password, model, method, args, kwargs):
        if method == "write":
            assert args[0] == [42]
        return {"search_read": [{"id": 42}], "write": acknowledgement, "read": [{"id": 42}]}[method]
    models.execute_kw.side_effect = rpc
    if operation_name == "contract":
        gw = OdooContractWriteGateway(*endpoint, common=common, models=models)
        result = write_and_verify_odoo_effect(lambda: gw.update_or_create_contract(71, 1000, True), gw.read_contract, {})
    else:
        gw = OdooAttendanceWriteGateway(*endpoint, common=common, models=models)
        result = write_and_verify_odoo_effect(
            lambda: gw.check_out(42, datetime(2026, 1, 1, tzinfo=UTC)), gw.read_attendance, {}, target_id=42,
        )
    assert result[1]["execution_status"] == status
    methods = [call.args[4] for call in models.execute_kw.call_args_list]
    assert methods.count("write") == 1
    assert methods.count("read") == (1 if status == "success" else 0)


def test_legacy_specialist_ledger_is_private_without_ambient_scope(tmp_path):
    repo = Mock(url="https://rpc.invalid", db="synthetic", username="fixture", _connection_id="default")
    service = ContractService(readonly_repo=repo, audit_log_path=str(tmp_path / "contract_audit_log.jsonl"))
    with use_session_owner("owner"):
        assert service._write_audit_log({"contract_id": 42})
    row = json.loads((tmp_path / "contract_audit_log.jsonl").read_text(encoding="utf8"))
    scope = OdooExecutionScope("default", {"url": repo.url, "db": repo.db, "username": repo.username})
    assert row["session_owner"] == "owner" and row["session_target"] == scope.target_identity
    assert "fixture" not in row.values()
