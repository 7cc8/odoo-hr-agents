from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import Mock

import pytest

import approval_plan_schema as plans
from approval_plan_schema import ApprovalPlan, ApprovalPlanError
from execution_control import ExecutionStopped, execution_scope, external_call
from katib_service import KatibSecurityError, KatibService
from odoo_config_manager import OdooExecutionScope, use_odoo_scope
from seraj_session_manager import use_session_owner


SCOPE = OdooExecutionScope("default", {"url": "https://fixture.invalid", "db": "fixture", "username": "fixture"}, 7)


@pytest.fixture
def draft(tmp_path, monkeypatch):
    monkeypatch.setattr(plans, "PLANS_DIR", tmp_path / "plans")
    with use_odoo_scope(SCOPE), use_session_owner("owner-a"):
        plan = ApprovalPlan.create("update", "hr.employee", [17], {"values": {"job_title": "Approved"}}, "chat-a")
        plan.save()
    return plan


def approved(plan):
    with use_odoo_scope(SCOPE), use_session_owner("owner-a"):
        plan.approve("chat-a")
        plan.save()
    return plan


def writer_with_gateway(gateway):
    service = KatibService()
    service._get_gateway = Mock(return_value=gateway)
    service.log_audit_record = Mock()
    return service


@pytest.mark.parametrize("changes", [
    {"values": {"job_title": "Changed"}},
    {"model": "hr.job"}, {"record_id": 18}, {"employee_id": 18},
    {"action_type": "archive"}, {"company_id": 8}, {"chat_id": "other"},
])
def test_mutated_approval_never_reaches_gateway(draft, changes):
    approved(draft)
    gateway = Mock()
    writer = writer_with_gateway(gateway)
    with use_odoo_scope(SCOPE), use_session_owner("owner-a"), pytest.raises(KatibSecurityError):
        writer.execute_approved_action({"plan_id": draft.plan_id, **changes})
    writer._get_gateway.assert_not_called()
    assert not ApprovalPlan.load(draft.plan_id).is_consumed


def test_other_actor_or_scope_leaves_immutable_approval_unconsumed(draft):
    gateway = Mock()
    writer = writer_with_gateway(gateway)
    with use_odoo_scope(SCOPE), use_session_owner("owner-b"), pytest.raises(ApprovalPlanError):
        draft.approve("chat-a")
    approved(draft)
    for scope, owner in ((replace(SCOPE, company_id=8), "owner-a"),
                         (replace(SCOPE, config={**SCOPE.config, "db": "other"}), "owner-a"),
                         (SCOPE, "owner-b")):
        with use_odoo_scope(scope), use_session_owner(owner), pytest.raises(KatibSecurityError):
            writer.execute_approved_action({"plan_id": draft.plan_id})
    writer._get_gateway.assert_not_called()


def test_stale_save_cannot_overwrite_preview(draft):
    changed = ApprovalPlan.load(draft.plan_id)
    changed.operation_details["values"]["job_title"] = "Changed"
    with pytest.raises(ApprovalPlanError, match="preview changed"):
        changed.save()
    assert ApprovalPlan.load(draft.plan_id).operation_details["values"]["job_title"] == "Approved"


@pytest.mark.parametrize("status", ["expired", "rejected", "pending", "cancelled"])
def test_non_approved_or_terminal_plan_is_never_executed(tmp_path, monkeypatch, status):
    monkeypatch.setattr(plans, "PLANS_DIR", tmp_path / "plans")
    writer = writer_with_gateway(Mock())
    with use_odoo_scope(SCOPE), use_session_owner("owner-a"):
        plan = ApprovalPlan.create("archive", "hr.employee", [17], {}, "chat-a")
        if status == "expired":
            plan.approve("chat-a")
            plan.expires_at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        elif status == "rejected":
            plan.reject()
        elif status == "cancelled":
            with execution_scope() as control:
                control.stop()
                plan.save()
                with pytest.raises(ExecutionStopped):
                    writer.execute_approved_action({"plan_id": plan.plan_id})
            writer._get_gateway.assert_not_called()
            return
        plan.save()
        with pytest.raises(KatibSecurityError):
            writer.execute_approved_action({"plan_id": plan.plan_id})
    writer._get_gateway.assert_not_called()


def test_two_concurrent_requests_send_exactly_one_approved_mutation(draft):
    approved(draft)
    gateway = Mock()
    gateway.write_employee.return_value = True
    gateway.read_record.return_value = {"id": 17, "job_title": "Approved"}
    writer = writer_with_gateway(gateway)
    barrier = Barrier(2)

    def call():
        with use_odoo_scope(SCOPE), use_session_owner("owner-a"):
            barrier.wait(timeout=10)
            try:
                return writer.execute_approved_action({"plan_id": draft.plan_id})["execution_status"]
            except KatibSecurityError:
                return "rejected"

    with ThreadPoolExecutor(2) as pool:
        pending = [pool.submit(call) for _ in range(2)]
        assert sorted(task.result(10) for task in pending) == ["completed", "rejected"]
    gateway.write_employee.assert_called_once_with(17, {"job_title": "Approved"}, context=None)
    saved = ApprovalPlan.load(draft.plan_id)
    assert saved.status == "consumed" and saved.execution_status == "completed"


@pytest.mark.parametrize("dispatched", [False, True])
def test_failure_after_claim_cannot_replay_and_distinguishes_unknown_write(draft, dispatched):
    approved(draft)
    gateway = Mock()
    writer = writer_with_gateway(gateway)
    failure = Mock(side_effect=TimeoutError("fixture"))
    if dispatched:
        gateway.write_employee.side_effect = lambda *a, **kw: external_call(failure, write=True)
    else:
        writer._get_gateway.side_effect = failure
    with use_odoo_scope(SCOPE), use_session_owner("owner-a"):
        if dispatched:
            result = writer.execute_approved_action({"plan_id": draft.plan_id})
            assert result["execution_status"] == "inconclusive"
        else:
            with pytest.raises(TimeoutError):
                writer.execute_approved_action({"plan_id": draft.plan_id})
        with pytest.raises(KatibSecurityError):
            writer.execute_approved_action({"plan_id": draft.plan_id})
    failure.assert_called_once()
    assert ApprovalPlan.load(draft.plan_id).execution_status == ("inconclusive" if dispatched else "failed")


def test_specialized_preview_binds_owner_destination_expiry_and_state():
    from odoo_readonly_repository import approval_binding, take_connection_approval

    repo = Mock(approval_connection_identity="fixture:scope")
    with use_session_owner("owner-a"):
        approvals = {"fixture": {**approval_binding(repo), "_state": "draft"}}
    with use_session_owner("owner-b"):
        assert take_connection_approval(approvals, "fixture", repo, expected_state="draft") is None
    with use_session_owner("owner-a"):
        assert take_connection_approval(approvals, "fixture", repo, expected_state="confirmed") is None
        assert take_connection_approval(approvals, "fixture", repo, expected_state="draft")
        assert take_connection_approval(approvals, "fixture", repo, expected_state="draft") is None


def test_import_report_only_admits_execution_once(tmp_path):
    from approval_schema import ApprovalAlreadyConsumedError, claim_report_execution

    report = tmp_path / "dry_run_report.json"
    report.write_text("{}", encoding="utf8")
    claim_report_execution(report)
    with pytest.raises(ApprovalAlreadyConsumedError):
        claim_report_execution(report)

def test_direct_employee_writes_require_approval_before_loading_gateway():
    writer = writer_with_gateway(Mock())
    with pytest.raises(KatibSecurityError):
        writer.create_employee({"name": "Fixture"})
    with pytest.raises(KatibSecurityError):
        writer.update_employee(17, {"name": "Fixture"})
    writer._get_gateway.assert_not_called()


def test_missing_disciplinary_model_yields_no_approval_token(monkeypatch):
    from xmlrpc.client import Fault
    from disciplinary_service import DisciplinaryService

    gateway = Mock()
    service = DisciplinaryService(readonly_repo=Mock(), write_gateway=gateway)
    monkeypatch.setattr(service, "_read_employee", lambda _: {"name": "Fixture", "department_id": [2, "Dept"]})
    monkeypatch.setattr(service, "_preview_actions", Mock(side_effect=Fault(1, "Model disciplinary.action doesn't exist")))
    preview = service.dry_run_disciplinary_action(17, "2026-01-01", "Fixture")
    assert not preview.is_valid and not preview.approval_token
    gateway.create_disciplinary_action.assert_not_called()


def test_loan_partial_keeps_created_record_and_disallows_replay(monkeypatch, tmp_path):
    from loan_service import LoanService
    from odoo_readonly_repository import approval_binding

    repo = Mock()
    gateway = Mock()
    gateway.create_employee_loan.return_value = 81
    gateway.approve_employee_loan.return_value = False
    service = LoanService(readonly_repo=repo, write_gateway=gateway, audit_log_path=str(tmp_path / "audit.jsonl"))
    payload = {
        **approval_binding(repo), "_state": "dep_approval", "employee_id": 17, "employee_name": "Fixture",
        "loan_amount": 100, "installment_amount": 10, "term": 10, "start_date": "2026-01-01",
        "manager_id": None, "notes": "", "department_id": None, "job_id": None,
    }
    monkeypatch.setattr(service, "_pending_approvals", {"loan-fixture": payload})
    assert not service.apply_loan("loan-fixture", state="paid").success
    gateway.create_employee_loan.assert_not_called()
    result = service.apply_loan("loan-fixture")
    assert result.state == "partial" and not result.success and result.loan_id == 81
    assert not service.apply_loan("loan-fixture").success
    assert gateway.create_employee_loan.call_count == gateway.approve_employee_loan.call_count == 1


def test_warning_type_preview_never_creates_or_substitutes_a_type(tmp_path, monkeypatch):
    import warning_service

    monkeypatch.setattr(warning_service, "WARNINGS_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(warning_service, "WARNING_AUDIT_LOG_FILE", str(tmp_path / "audit.jsonl"))
    gateway = Mock()
    repo = Mock()
    service = warning_service.WarningService(repo=repo, gateway=gateway)
    repo.get_warning_types.return_value = [{"id": 19, "name": "Another warning"}]
    assert service._resolve_warning_type_id("Requested warning") == 0
    repo.get_warning_types.return_value = []
    assert service._resolve_warning_type_id("Requested warning") == 0
    gateway.create_warning_type.assert_not_called()

@pytest.mark.parametrize("fault", [False, True])
def test_delete_gateway_distinguishes_transport_loss_from_server_rejection(draft, monkeypatch, fault):
    from xmlrpc.client import Fault
    import odoo_delete_gateway as delete_module

    monkeypatch.setattr(delete_module, "ALLOWED_TEST_DBS", {"fixture"})
    models = Mock()
    models.execute_kw.side_effect = Fault(1, "fixture rejection") if fault else TimeoutError("lost response")
    common = Mock()
    common.authenticate.return_value = 4
    gateway = delete_module.OdooDeleteGateway(
        url="https://fixture.invalid", db="fixture", login="fixture", password="fixture",
        common=common, models=models,
    )
    with use_odoo_scope(SCOPE), use_session_owner("owner-a"):
        plan = ApprovalPlan.create("delete", "hr.employee", [17], {}, "chat-a")
        plan.approve("chat-a")
        plan.save()
        writer = writer_with_gateway(Mock())
        writer._get_delete_gateway = Mock(return_value=gateway)
        response = writer.execute_approved_action({"plan_id": plan.plan_id})
    assert response["ok"] is False
    assert response["execution_status"] == ("failed" if fault else "inconclusive")
    models.execute_kw.assert_called_once()

def test_legacy_excel_must_prove_company_connection_and_source_before_authorization(tmp_path, monkeypatch):
    from hashlib import sha256

    from fastapi import HTTPException
    from api.routers import excel

    source = tmp_path / "fixture.xlsx"
    content = b"synthetic preview bytes"
    source.write_bytes(content)
    authorize = Mock(return_value=SCOPE)
    monkeypatch.setattr("odoo_config_manager.resolve_odoo_connection", lambda _: SCOPE)
    monkeypatch.setattr(excel, "verified_odoo_scope", authorize)
    header = {"odoo_connection_identity": SCOPE.identity, "target_company_id": 7,
              "source_hash": sha256(content).hexdigest()}
    for changed, selection in (({"target_company_id": None}, None), ({"odoo_connection_identity": "different"}, 7),
                               ({}, 8), ({"source_hash": "changed"}, 7)):
        with pytest.raises(HTTPException) as rejected:
            excel._approved_excel_target({"header": {**header, **changed}}, source, selection)
        assert rejected.value.status_code == 409
    authorize.assert_not_called()
    assert excel._approved_excel_target({"header": header}, source, 7) == SCOPE
    authorize.assert_called_once_with("default", 7)
