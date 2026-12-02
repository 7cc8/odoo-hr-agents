from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from threading import Barrier
from xmlrpc.client import Fault

import pytest

import approval_plan_schema
import katib_service
from approval_plan_schema import ApprovalPlan, CapabilityApprovalError
from disciplinary_service import DisciplinaryService
from environment_policy import ALLOWED_TEST_DBS
from execution_control import ExecutionStopped, current_execution, execution_scope
from katib_service import KatibSecurityError, KatibService
from odoo_config_manager import (
    OdooConnectionScopeError,
    OdooExecutionScope,
    use_odoo_scope,
)
from seraj_session_manager import use_session_owner
from sijil_audit_service import SijilAuditService

DB = min(ALLOWED_TEST_DBS)


class ApprovalRpc:
    def __init__(self):
        self.calls = []
        self.models = {
            "hr.employee": {
                "id": {"type": "integer", "readonly": True, "required": False, "store": True},
                "name": {"type": "char", "readonly": False, "required": True, "store": True},
                "job_title": {"type": "char", "readonly": False, "required": False, "store": True},
                "company_id": {"type": "many2one", "relation": "res.company", "readonly": False,
                               "required": False, "store": True},
                "active": {"type": "boolean", "readonly": False, "required": False, "store": True},
            },
        }
        self.membership = {21: [7, 11, 22], 22: [22]}
        self.companies = {21: 7, 22: 22}
        self.overrides = {}
        self.written = {}
        self.defaults = {}
        self.record_companies = {}

    def authenticate(self, db, login, password, options):
        self.calls.append((db, "authenticate", login, None, options))
        return 22 if login == "writer-b" or password == "new-account" else 21

    def version(self):
        self.calls.append(("", "version", "", None, {}))
        return {}

    def execute_kw(self, db, uid, password, model, method, args, options):
        self.calls.append((db, method, model, uid, options))
        override = (model, method) if (model, method) in self.overrides else method
        if override in self.overrides:
            replace_result = self.overrides[override]
            if isinstance(replace_result, Exception):
                raise replace_result
            return replace_result() if callable(replace_result) else replace_result
        if model == "res.users":
            assert method == "read" and args == [[uid]]
            return [{"company_id": [self.companies[uid], "synthetic"], "company_ids": self.membership[uid]}]
        if model == "res.company" and method == "search_read":
            return [{"id": company} for company in self.membership[uid]]
        if model == "disciplinary.action" and method == "search_read":
            return []
        if model not in self.models:
            raise Fault(1, f"Object {model} doesn't exist")
        company = options["context"]["allowed_company_ids"][0]
        if method == "fields_get":
            fields = args[0] if args else self.models[model]
            return {name: self.models[model][name].copy() for name in fields if name in self.models[model]}
        if method == "default_get":
            return {"company_id": company, **self.defaults}
        if method == "check_access_rights":
            return True
        if method == "search_read":
            assert (tuple(args[0][-1]) in (("company_id", "=", company), ("company_id", "in", [company])))
            record_id = args[0][0][2]
            owner = self.record_companies.get((model, record_id), company)
            return [{"id": record_id, "company_id": [owner, "synthetic"]}] if owner == company else []
        if method in ("create", "write"):
            record_id = 41 if method == "create" else args[0][0]
            defaults = self.defaults if method == "create" else {}
            self.written[db, record_id] = {"id": record_id, "company_id": [company, "synthetic"], **defaults, **args[-1]}
            return record_id if method == "create" else True
        if method == "read":
            return [self.written[db, args[0][0]]]
        if method == "unlink":
            return True
        if method == "search_count":
            return 0
        raise AssertionError(f"unexpected RPC: {model}.{method}")

    @property
    def writes(self):
        return [call for call in self.calls if call[1] in ("create", "write", "unlink")]


@pytest.fixture
def approvals_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(approval_plan_schema, "PLANS_DIR", tmp_path / "plans")
    monkeypatch.setattr(katib_service, "AUDIT_LOG_DIR", tmp_path)
    monkeypatch.setattr(katib_service, "AUDIT_LOG_FILE", tmp_path / "writer_audit_log.jsonl")
    monkeypatch.setattr(katib_service, "DELETION_AUDIT_LOG_FILE", tmp_path / "deletion_audit_log.jsonl")


def scope(company=7, username="writer-a", key="synthetic", connection="a", db=DB):
    return OdooExecutionScope(connection, {
        "url": "https://synthetic.invalid", "db": db, "username": username, "api_key": key,
    }, company)


def approved_plan(target, action="update"):
    with use_odoo_scope(target), use_session_owner("fixture-owner"):
        plan = ApprovalPlan.create(
            action, "hr.employee", [] if action == "create" else [41],
            {"values": {"name": "Approved"}}, "chat",
        )
        plan.save()
        plan.approve("chat")
        plan.save()
    return plan


def execute(plan, target, **kwargs):
    with use_odoo_scope(target), use_session_owner("fixture-owner"):
        return KatibService().execute_approved_action({"plan_id": plan.plan_id, **kwargs})


@pytest.mark.parametrize(("action", "expected_calls"), [("update", 5), ("create", 5)])
def test_fresh_schema_pins_account_and_only_relevant_fields(schema_rpc, approvals_dir, action, expected_calls):
    target = scope()
    plan = approved_plan(target, action)
    assert len(schema_rpc.calls) == expected_calls
    pin = ApprovalPlan.load(plan.plan_id).operation_details["_verified_schema"]
    assert pin["uid"] == 21 and pin["company_id"] == 7 and len(pin["schema_fingerprint"]) == 64
    schema_rpc.models["hr.employee"]["optional_custom"] = {
        "type": "char", "required": False, "readonly": False, "store": True,
    }
    schema_rpc.calls.clear()
    result = execute(plan, target)
    assert result["ok"] is True and result["readback_verified"] is True
    methods = [call[1] for call in schema_rpc.calls]
    assert methods[:expected_calls] == (
        ["authenticate", "read", "fields_get", "default_get", "check_access_rights"] if action == "create" else
        ["authenticate", "read", "fields_get", "check_access_rights", "search_read"]
    )
    assert methods[expected_calls:] == ["authenticate", "version", "create" if action == "create" else "write", "read"]
    assert schema_rpc.writes[0][-1]["context"] == {"allowed_company_ids": [7]}
    assert ApprovalPlan.load(plan.plan_id).is_consumed
    with pytest.raises(KatibSecurityError):
        execute(plan, target)
    assert len(schema_rpc.writes) == 1


@pytest.mark.parametrize(("problem", "expected"), [
    ("missing-model", "missing_model"), ("changed-field", "schema_incompatible"),
    ("new-required", "schema_incompatible"), ("dropped-company", "permission_denied"),
    ("access-denied", "permission_denied"), ("unavailable", "service_unavailable"),
    ("new-account", "schema_drift"), ("default-company", "permission_denied"),
    ("record-changed", "permission_denied"), ("changed-size", "schema_drift"),
])
def test_changed_live_evidence_consumes_without_dispatch(schema_rpc, approvals_dir, problem, expected):
    target = scope()
    plan = approved_plan(target, "create" if problem in ("new-required", "default-company") else "update")
    if problem == "missing-model":
        schema_rpc.models.clear()
    elif problem == "changed-field":
        schema_rpc.models["hr.employee"]["name"]["type"] = "integer"
    elif problem == "new-required":
        schema_rpc.models["hr.employee"]["new_required"] = {
            "type": "char", "store": True, "required": True, "readonly": False,
        }
    elif problem == "dropped-company":
        schema_rpc.membership[21] = [11]
    elif problem == "access-denied":
        schema_rpc.overrides["check_access_rights"] = False
    elif problem == "unavailable":
        schema_rpc.overrides["fields_get"] = TimeoutError()
    elif problem == "new-account":
        target = replace(target, config=target.config | {"api_key": "new-account"})
        schema_rpc.membership[22] = [7]
    elif problem == "default-company":
        schema_rpc.overrides["default_get"] = {"company_id": 11}
    elif problem == "record-changed":
        schema_rpc.overrides["search_read"] = [{"id": 41, "company_id": [11, "other"]}]
    else:
        schema_rpc.models["hr.employee"]["name"]["size"] = 64
    assert execute(plan, target)["status"] == expected
    assert not schema_rpc.writes
    claimed = ApprovalPlan.load(plan.plan_id)
    assert claimed.is_consumed and claimed.execution_status == "failed"
    with pytest.raises(KatibSecurityError):
        execute(plan, target)


def test_legacy_plan_and_tampered_request_rejected_before_claim(schema_rpc, approvals_dir):
    target = scope()
    plan = approved_plan(target)
    schema_rpc.calls.clear()
    with pytest.raises(KatibSecurityError):
        execute(plan, target, values={"name": "Other"})
    assert not schema_rpc.calls and not ApprovalPlan.load(plan.plan_id).is_consumed
    path = approval_plan_schema.PLANS_DIR / (plan.plan_id + ".json")
    saved = ApprovalPlan.load(plan.plan_id)
    saved.operation_details.pop("_verified_schema")
    saved._write(path)
    with pytest.raises(KatibSecurityError, match="schema_drift"):
        execute(plan, target)
    assert not schema_rpc.calls and not ApprovalPlan.load(plan.plan_id).is_consumed


def test_stop_during_fresh_discovery_prevents_write(schema_rpc, approvals_dir):
    target = scope()
    plan = approved_plan(target)

    def cancel():
        current_execution().stop()
        return {}

    schema_rpc.overrides["fields_get"] = cancel
    with execution_scope(), pytest.raises(ExecutionStopped):
        execute(plan, target)
    assert not schema_rpc.writes and ApprovalPlan.load(plan.plan_id).is_consumed


def test_fresh_scope_and_gateway_are_isolated_between_accounts(schema_rpc, approvals_dir, monkeypatch):
    second_db = "synthetic-12-4-other"
    monkeypatch.setattr(katib_service, "ALLOWED_TEST_DBS", {DB, second_db})
    monkeypatch.setattr("odoo_write_gateway.ALLOWED_WRITE_DBS", {DB, second_db})
    a, b = scope(), scope(22, "writer-b", "synthetic-b", "b", second_db)
    targets = [a, b]
    plans = [approved_plan(target) for target in targets]
    gate = Barrier(2)

    def apply(pair):
        plan, target = pair
        gate.wait(timeout=5)
        return execute(plan, target)["ok"]

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(apply, zip(plans, targets))) == [True, True]
    assert {(db, uid, options["context"]["allowed_company_ids"][0])
            for db, _, _, uid, options in schema_rpc.writes} == {(DB, 21, 7), (second_db, 22, 22)}


def test_named_disciplinary_service_cannot_be_reused_with_different_scope(schema_rpc, monkeypatch):
    target = scope()
    monkeypatch.setattr("odoo_config_manager.resolve_odoo_connection", lambda _: target)
    service = DisciplinaryService.for_connection(target.connection_id, target.company_id)
    assert service.readonly_repo._connection_id == target.connection_id
    for other in (replace(target, company_id=11), replace(target, config=target.config | {"api_key": "different"})):
        calls = len(schema_rpc.calls)
        with use_odoo_scope(other), pytest.raises(OdooConnectionScopeError):
            service.get_categories()
        assert len(schema_rpc.calls) == calls


@pytest.mark.parametrize(("received", "status"), [(True, "completed"), (False, "inconclusive")])
def test_lost_real_gateway_response_is_not_retried(schema_rpc, approvals_dir, received, status):
    target = scope()
    plan = approved_plan(target)

    def lose_response():
        if received:
            schema_rpc.written[DB, 41] = {"id": 41, "name": "Approved", "company_id": [7, "synthetic"]}
        else:
            schema_rpc.overrides["read"] = []
        raise TimeoutError("synthetic transport response loss")

    schema_rpc.overrides["write"] = lose_response
    result = execute(plan, target)
    assert result["write_acknowledged"] is None
    assert result["execution_status"] == status
    assert len(schema_rpc.writes) == 1
    with pytest.raises(KatibSecurityError):
        execute(plan, target)
    assert len(schema_rpc.writes) == 1


def test_gateway_uid_must_match_the_freshly_verified_uid(schema_rpc, approvals_dir, monkeypatch):
    target = scope()
    plan = approved_plan(target)
    base_authenticate = schema_rpc.authenticate

    def changing_uid(*args):
        uid = base_authenticate(*args)
        return 22 if sum(call[1] == "authenticate" for call in schema_rpc.calls) == 3 else uid

    monkeypatch.setattr(schema_rpc, "authenticate", changing_uid)
    assert execute(plan, target)["status"] == "permission_denied"
    assert not schema_rpc.writes and ApprovalPlan.load(plan.plan_id).is_consumed


@pytest.mark.parametrize("changed", ["credential", "membership"])
def test_scoped_disciplinary_preview_stops_on_changed_scope(schema_rpc, changed):
    target = scope()
    with use_odoo_scope(target), use_session_owner("discipline-owner"):
        service = DisciplinaryService.for_connection()
        preview = service.dry_run_disciplinary_action(41, date.today().isoformat(), "synthetic")
        assert preview.is_valid
    if changed == "credential":
        target = replace(target, config=target.config | {"api_key": "rotated"})
        with use_odoo_scope(target):
            service = DisciplinaryService.for_connection()
    else:
        schema_rpc.membership[21] = [11]
    with use_odoo_scope(target), use_session_owner("discipline-owner"):
        result = service.apply_disciplinary_action(preview.approval_token, "تأكيد")
    assert not result.success and not schema_rpc.writes


@pytest.mark.parametrize(("action", "owner", "status"), [
    ("create", 7, "verified"), ("create", 11, "mismatch"), ("create", None, "unavailable"),
    ("update", 11, "mismatch"), ("archive", 11, "mismatch"), ("unarchive", 11, "mismatch"),
])
def test_scoped_readback_includes_pinned_company(schema_rpc, approvals_dir, action, owner, status):
    target = scope()
    plan = approved_plan(target, action)

    def read_effect():
        stored = schema_rpc.written[DB, 41].copy()
        stored.pop("company_id")
        if owner is not None:
            stored["company_id"] = [owner, "synthetic"]
        return [stored]

    schema_rpc.overrides["hr.employee", "read"] = read_effect
    result = execute(plan, target)
    assert result["verification_status"] == status
    assert result["ok"] is (status == "verified")
    assert result["execution_status"] == {
        "verified": "completed", "mismatch": "failed", "unavailable": "inconclusive",
    }[status]
    assert len(schema_rpc.writes) == 1
    readbacks = [call for call in schema_rpc.calls if call[1:3] == ("read", "hr.employee")]
    assert len(readbacks) == 1 and "company_id" in readbacks[0][-1]["fields"]
    saved = ApprovalPlan.load(plan.plan_id)
    assert "company_id" not in saved.operation_details["values"]
    assert saved.is_consumed
    audit, = SijilAuditService(katib_service.AUDIT_LOG_DIR).collect_audit_logs()
    assert audit["plan_id"] == plan.plan_id and audit["verification_status"] == status
    if status == "mismatch":
        assert audit["verification_fields"] == ["company_id"]
    with pytest.raises(KatibSecurityError):
        execute(plan, target)
    assert len(schema_rpc.writes) == 1


@pytest.mark.parametrize(("field", "model", "observed", "status"), [
    ("department_id", "hr.department", 31, "verified"),
    ("job_id", "hr.job", 34, "mismatch"),
    ("department_id", "hr.department", None, "unavailable"),
])
def test_verified_relational_defaults_are_read_back(schema_rpc, approvals_dir, field, model, observed, status):
    schema_rpc.models["hr.employee"][field] = {
        "type": "many2one", "relation": model, "store": True, "required": True, "readonly": False,
    }
    schema_rpc.models[model] = {}
    schema_rpc.defaults[field] = 31
    target = scope()
    plan = approved_plan(target, "create")

    def read_effect():
        return [{**schema_rpc.written[DB, 41], field: [observed, "synthetic"] if observed else False}]

    schema_rpc.overrides["hr.employee", "read"] = read_effect
    result = execute(plan, target)
    assert result["verification_status"] == status
    assert field not in ApprovalPlan.load(plan.plan_id).operation_details["values"]
    assert sum(call[1:3] == ("search_read", model) for call in schema_rpc.calls) == 2
    assert len(schema_rpc.writes) == 1


@pytest.mark.parametrize(("field", "relation", "owner", "status"), [
    ("department_id", "hr.department", 11, "permission_denied"),
    ("department_id", "hr.job", 7, "schema_incompatible"),
    ("custom_id", "hr.department", 7, "schema_incompatible"),
])
def test_required_relational_default_needs_verified_scope_and_semantics(
    schema_rpc, approvals_dir, field, relation, owner, status,
):
    schema_rpc.models["hr.employee"][field] = {
        "type": "many2one", "relation": relation, "store": True, "required": True, "readonly": False,
    }
    schema_rpc.models[relation] = {}
    schema_rpc.defaults[field] = 31
    schema_rpc.record_companies[relation, 31] = owner
    with pytest.raises(CapabilityApprovalError, match=status):
        approved_plan(scope(), "create")
    assert not schema_rpc.writes


@pytest.mark.parametrize(("change", "status"), [("company", "permission_denied"), ("id", "schema_drift")])
def test_relational_default_changes_after_approval_prevent_write(schema_rpc, approvals_dir, change, status):
    schema_rpc.models["hr.employee"]["department_id"] = {
        "type": "many2one", "relation": "hr.department", "store": True, "required": True, "readonly": False,
    }
    schema_rpc.models["hr.department"] = {}
    schema_rpc.defaults["department_id"] = 31
    target = scope()
    plan = approved_plan(target, "create")
    if change == "company":
        schema_rpc.record_companies["hr.department", 31] = 11
    else:
        schema_rpc.defaults["department_id"] = 32
    assert execute(plan, target)["status"] == status
    assert not schema_rpc.writes and ApprovalPlan.load(plan.plan_id).is_consumed
