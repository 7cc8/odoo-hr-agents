import json
from unittest.mock import Mock
from xmlrpc.client import Fault

import pytest

import approval_plan_schema
import fahas_service
import katib_service
from agent_events_service import mask_audit_secrets
from execution_control import external_call
from odoo_config_manager import OdooExecutionScope, current_odoo_scope, use_odoo_scope
from seraj_session_manager import use_session_owner
from sijil_audit_service import SijilAuditService


SCOPE = OdooExecutionScope("default", {"url": "https://fixture.invalid", "db": "fixture",
                                      "username": "owner", "api_key": "synthetic"}, 7)


@pytest.fixture
def approved_writer(tmp_path, monkeypatch, schema_rpc):
    monkeypatch.setattr(approval_plan_schema, "PLANS_DIR", tmp_path / "plans")
    monkeypatch.setattr(katib_service, "AUDIT_LOG_DIR", tmp_path)
    monkeypatch.setattr(katib_service, "AUDIT_LOG_FILE", tmp_path / "writer_audit_log.jsonl")
    monkeypatch.setattr(katib_service, "DELETION_AUDIT_LOG_FILE", tmp_path / "deletion_audit_log.jsonl")
    credentials = {"url": SCOPE.config["url"], "db": SCOPE.config["db"], "login": SCOPE.config["username"],
                   "_password": SCOPE.config["api_key"], "uid": 21}
    gateway = Mock(**credentials)
    delete = Mock(**credentials)

    class Writer(katib_service.KatibService):
        def _get_gateway(self):
            return gateway

        def _get_delete_gateway(self):
            return delete

    def execute(action, values):
        with use_odoo_scope(SCOPE), use_session_owner("fixture-owner"):
            ids = [] if action == "create" else [41]
            plan = approval_plan_schema.ApprovalPlan.create("create" if not ids else action, "hr.employee",
                                                            ids, {"values": values} if values else {}, "fixture")
            plan.approve("fixture")
            plan.save()
            result = Writer().execute_approved_action({"plan_id": plan.plan_id})
            assert approval_plan_schema.ApprovalPlan.load(plan.plan_id).execution_status == result["execution_status"]
        return result

    return gateway, delete, execute


@pytest.mark.parametrize("action", ["create", "update", "archive"])
@pytest.mark.parametrize("observed,status", [
    ("match", "completed"), ("different", "failed"), ("denied", "inconclusive"), ("missing", "inconclusive"),
])
def test_katib_validates_effect_before_reporting_success(approved_writer, observed, status, action):
    gateway, _, execute = approved_writer
    values = {} if action == "archive" else {"job_title": "Approved"}
    if action == "create":
        values["name"] = "Fixture employee"
    gateway.create_employee.return_value = 41
    gateway.write_employee.return_value = True
    gateway.write_record.return_value = True

    def read(model, record_id, fields):
        assert current_odoo_scope().target_identity == SCOPE.target_identity
        assert model == "hr.employee" and record_id == 41
        if observed == "denied":
            raise Fault(3, "access denied")
        if observed == "missing":
            return None
        value = (observed != "match") if action == "archive" else ("Approved" if observed == "match" else "Other")
        stored = {"id": record_id, "company_id": [7, "Fixture"], ("active" if action == "archive" else "job_title"): value}
        if action == "create":
            stored["name"] = "Fixture employee"
        return stored

    gateway.read_record.side_effect = read
    result = execute(action, values)
    assert result["execution_status"] == status
    assert result["write_acknowledged"] is True
    assert result["record_id"] == 41
    assert result["ok"] == (status == "completed")


@pytest.mark.parametrize("stored,expected", [
    ({"id": 41, "job_title": "Approved"}, "completed"), (None, "inconclusive"),
    ({"id": 88, "job_title": "Approved"}, "inconclusive"),
])
def test_lost_update_response_uses_exact_existing_record_without_resend(approved_writer, stored, expected):
    gateway, _, execute = approved_writer

    def lost():
        raise TimeoutError("synthetic lost response")

    gateway.write_employee.side_effect = lambda *a, **kw: external_call(lost, write=True)
    gateway.read_record.return_value = None if stored is None else {**stored, "company_id": [7, "Fixture"]}
    result = execute("update", {"job_title": "Approved"})
    assert result["write_acknowledged"] is None
    assert result["execution_status"] == expected
    gateway.write_employee.assert_called_once()
    gateway.read_record.assert_called_once_with("hr.employee", 41, ["id", "job_title", "company_id"])


@pytest.mark.parametrize("count,status", [(0, "completed"), (1, "failed"), (None, "inconclusive"), (False, "inconclusive")])
def test_deletion_requires_authorized_count_with_archives_included(approved_writer, monkeypatch, count, status):
    _, delete, execute = approved_writer
    delete.delete_single_record.return_value = True
    reader = fahas_service.FahasService()
    repo = Mock(db="fixture", uid=1, api_key="synthetic")
    repo.get_company_ids.return_value = [7]
    repo._models.execute_kw.return_value = count
    if count is None:
        repo._models.execute_kw.side_effect = Fault(3, "private record")
    monkeypatch.setattr(reader, "get_repository", lambda *_: repo)
    monkeypatch.setattr("fahas_service.get_fahas_service", lambda: reader)
    result = execute("delete", {})
    assert result["execution_status"] == status
    assert repo._models.execute_kw.call_args.args[-1]["context"] == {"allowed_company_ids": [7], "active_test": False}
    delete.delete_single_record.assert_called_once_with("hr.employee", 41)


def test_readback_evidence_and_private_audit_content_are_projected_consistently(tmp_path):
    record = {"plan_id": "fixture", "record_id": 41, "status": "success", "model": "hr.employee",
              "action": "delete", "session_owner": "owner-a", "conversation_snippet": "private dialogue",
              "meta": {"iban": "sensitive-bank", "work_email": "person@example.invalid",
                       "exception": "password=synthetic-password", "verification_fields": ["job_title"]}}
    (tmp_path / "deletion_audit_log.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    visible = SijilAuditService(tmp_path, operation_visible=lambda item: item["session_owner"] == "owner-a")
    hidden = SijilAuditService(tmp_path, operation_visible=lambda _: False)
    detail = visible.get_operation_detail("del_fixture")
    assert detail["verification_result"]["verified"] is None
    assert detail["execution_result"]["success"] is False
    assert visible.compile_audit_summary()["readback_verified_count"] == 0
    export = json.dumps(visible.collect_audit_logs())
    assert all(value not in export for value in ("sensitive-bank", "synthetic-password", "private dialogue",
                                                 "person@example.invalid"))
    assert "job_title" in export and "fixture" in export
    assert hidden.collect_audit_logs() == []
    with pytest.raises(ValueError):
        hidden.get_operation_detail("del_fixture")


@pytest.mark.parametrize("records,status", [
    ([{"status": "created", "verified": True}], "completed"),
    ([{"status": "created"}], "inconclusive"),
    ([{"status": "created", "verified": False}], "failed"),
    ([{"status": "created", "verified": True}, {"status": "failed"}], "partial"),
    ([{"status": "created", "verified": True}, {"status": "outcome_uncertain"}], "inconclusive"),
])
def test_writer_execution_status_requires_evidence(records, status):
    from writer import writer_execution_status

    assert writer_execution_status(records) == status


def test_redaction_retains_authorized_trace_keys_and_prior_credential_guards():
    result = mask_audit_secrets({"record_id": 41, "company_id": 7, "details": {
        "identification_id": "fixture-id", "approval_token": "DISC-abcd0123",
        "note": "Authorization: Bearer fixture-auth-secret",
    }})
    assert result["record_id"] == 41 and result["company_id"] == 7
    assert all(secret not in json.dumps(result) for secret in ("fixture-id", "DISC-abcd0123", "fixture-auth-secret"))
