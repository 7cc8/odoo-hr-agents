import json
import runpy
from dataclasses import replace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import odoo_readonly_repository as transport
from agents.tool_registry import InvalidToolArguments, ToolRegistry, tool_result_status
from api.routers.hr_services import router
from bot.callbacks import _dispatch_callback
from execution_control import ExecutionStopped, current_execution, execution_scope
from fahas_service import get_fahas_service
from odoo_capability_service import CapabilityResolver
from odoo_config_manager import OdooExecutionScope, use_odoo_scope
from odoo_verified_mapping import (
    VerifiedCustomMapping,
    inferred_reference,
    verified_mappings,
)

MODEL = "x_reference"
LABEL = "x_name"
ARGS = {"model": MODEL, "fields": ["id", LABEL]}
TOOL = "read_bounded_records"
SCOPE = OdooExecutionScope("default", {
    "url": "http://synthetic.test", "db": "synthetic", "username": "demo", "api_key": "synthetic",
}, 7)


class MappingRpc:
    def __init__(self):
        self.uid = 21
        self.calls = []
        self.on_read = None
        self.on_probe = None
        self.label_type = "char"
        self.required = False
        self.owner = 7
        self.allowed = True

    def authenticate(self, *_):
        return self.uid

    def execute_kw(self, db, uid, key, model, method, args, kwargs):
        self.calls.append((model, method))
        if model == "res.company":
            return [{"id": 7}, {"id": 8}]
        if model == "res.users":
            return [{"company_ids": [7, 8], "company_id": [7, "Synthetic"]}]
        if method == "fields_get":
            return {field: {
                "type": "integer" if field == "id" else "many2one" if field == "company_id"
                else "date" if field == "date" else self.label_type if field == LABEL else "char",
                "relation": "res.company" if field == "company_id" else False,
                "required": self.required if field == LABEL else False, "store": True,
            } for field in args[0]}
        if method == "check_access_rights":
            assert args == ["read"]
            if self.on_probe:
                self.on_probe()
            return self.allowed
        assert method == "search_read" and model == MODEL
        assert kwargs == {
            "fields": ["company_id", "id", LABEL], "context": {"allowed_company_ids": [7]},
            "limit": 11, "order": "id asc",
        }
        assert args == [[["company_id", "=", 7], ["id", ">", 0]]]
        if self.on_read:
            self.on_read()
        return [{"id": 9, LABEL: "مرجع اصطناعي", "company_id": [self.owner, "hidden"], "wage": 8000}]


@pytest.fixture
def mapping_rpc(monkeypatch, tmp_path):
    rpc = MappingRpc()
    monkeypatch.setattr(transport, "controlled_rpc_proxy", lambda *a, **kw: rpc)
    monkeypatch.setattr("odoo_config_manager.get_active_odoo_config", lambda: SCOPE.config.copy())
    monkeypatch.setattr("api.routers.hr_services.audit_log_access", lambda *a, **kw: None)
    path = tmp_path / "mapping.json"
    monkeypatch.setenv("ODOO_VERIFIED_MAPPING_FILE", str(path))
    monkeypatch.setenv("ODOO_VERIFIED_MAPPING_STATE_FILE", str(journal(path)))
    return rpc, path


def propose():
    with use_odoo_scope(SCOPE):
        repository = get_fahas_service().get_repository(SCOPE.connection_id)
        return inferred_reference(SCOPE, repository, CapabilityResolver(), MODEL, LABEL)


def publish(path):
    draft = propose()
    assert draft.pop("kind") == "inferred"
    assert draft.pop("status") == "pending_review"
    assert draft.pop("fields") == ARGS["fields"]
    draft.update(label_field=LABEL, version=1, status="verified", reviewer="reviewer-1", audit_reference="ticket-1")
    record_publication(path, draft)
    replace_json(path, [draft])
    return draft, VerifiedCustomMapping.from_entry(draft).revision


def journal(path):
    return path.with_name("publication-history.json")


def replace_json(path, entries):
    pending = path.with_suffix(".next")
    pending.write_text(json.dumps(entries), encoding="utf-8")
    pending.replace(path)


def record_publication(path, entry, *, revoked=False):
    history = journal(path)
    records = json.loads(history.read_text(encoding="utf-8")) if history.is_file() else []
    event = {
        key: entry[key] for key in ("target_identity", "company_id", "uid", "model", "operation", "version")
    }
    event["revision"] = None if revoked else VerifiedCustomMapping.from_entry(entry).revision
    replace_json(history, [*records, event])


def call(revision, scope=SCOPE, fields=None, **kwargs):
    with use_odoo_scope(scope):
        return ToolRegistry.get_instance().execute_tool(TOOL, "seraj", {
            **ARGS, "fields": ARGS["fields"] if fields is None else fields, "mapping_revision": revision, **kwargs,
        }, read_only=True)


def status(result):
    return tool_result_status(TOOL, result)


def test_proposal_and_shared_operator_token_cannot_grant_access(mapping_rpc):
    rpc, path = mapping_rpc
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app, headers={"X-API-Key": "unit-test-write-token"})
    url = f"/api/capabilities/proposal?company_id=7&model={MODEL}&label_field={LABEL}"
    draft = client.post(url)
    assert draft.status_code == 200 and draft.json()["status"] == "pending_review"
    assert client.post("/api/capabilities/mappings", json=draft.json()).status_code == 404
    assert not path.exists()
    assert status(call("0"*64)) == "capability_unavailable"
    assert all(method != "search_read" for model, method in rpc.calls if model == MODEL)


def test_verified_revision_reaches_fahas_and_projects_only_allowed_fields(mapping_rpc):
    _, path = mapping_rpc
    _, revision = publish(path)
    result = call(revision)
    assert result["records"] == [{"id": 9, LABEL: "مرجع اصطناعي"}]
    with pytest.raises(InvalidToolArguments):
        call(revision, fields=["id", "wage"])
    with pytest.raises(InvalidToolArguments):
        call(revision, domain=[["company_id", "=", 8]])
    with pytest.raises(PermissionError):
        call(revision, approved=True)


@pytest.mark.parametrize("change", ["company", "connection", "account", "row_owner", "acl"])
def test_verified_mapping_is_bound_to_scope_and_current_odoo_acl(mapping_rpc, change):
    rpc, path = mapping_rpc
    _, revision = publish(path)
    scope = SCOPE
    if change == "company":
        scope = replace(scope, company_id=8)
    if change == "connection":
        scope = replace(scope, connection_id="other")
    if change == "account":
        rpc.uid = 25
    if change == "row_owner":
        rpc.owner = 8
    if change == "acl":
        rpc.allowed = False
    assert status(call(revision, scope)) in {"permission_denied", "capability_unavailable"}


def test_schema_drift_revision_change_and_revocation_fail_closed(mapping_rpc):
    rpc, path = mapping_rpc
    entry, revision = publish(path)
    rpc.required = True
    assert status(call(revision)) == "schema_drift"
    rpc.required = False
    entry["version"] = 2
    record_publication(path, entry)
    replace_json(path, [entry])
    assert status(call(revision)) == "schema_drift"
    revision = VerifiedCustomMapping.from_entry(entry).revision
    rpc.on_read = path.unlink
    assert status(call(revision)) == "schema_drift"
    assert status(call(revision)) == "capability_unavailable"


def test_malformed_or_unsafe_attestation_and_wrong_field_type_are_restricted(mapping_rpc):
    rpc, path = mapping_rpc
    entry, revision = publish(path)
    path.write_text(json.dumps([{**entry, "label_field": "x_wage"}]), encoding="utf-8")
    assert verified_mappings(SCOPE) == ()
    path.write_text(json.dumps([entry]), encoding="utf-8")
    rpc.label_type = "many2one"
    assert status(call(revision)) == "schema_incompatible"


def test_stop_during_mapped_read_propagates(mapping_rpc):
    rpc, path = mapping_rpc
    _, revision = publish(path)
    rpc.on_read = lambda: current_execution().stop()
    with execution_scope(), pytest.raises(ExecutionStopped):
        call(revision)


def test_web_and_private_telegram_show_actual_capabilities(mapping_rpc):
    _, path = mapping_rpc
    _, revision = publish(path)
    app = FastAPI()
    app.include_router(router)
    assert TestClient(app).get("/api/capabilities?company_id=7").status_code == 401
    client = TestClient(app, headers={"X-API-Key": "unit-test-write-token"})
    data = client.get("/api/capabilities?company_id=7").json()
    custom = next(item for item in data["items"] if item["model"] == MODEL)
    assert custom["status"] == "available" and custom["revision"] == revision
    assert data["review_available"] is False and "reviewer" not in custom
    bot = Mock()
    with use_odoo_scope(SCOPE):
        _dispatch_callback(bot, 100, 101, "Synthetic", 1, "request", "menu:odoo_capabilities")
        assert MODEL not in bot.send_message.call_args.args[1]
        _dispatch_callback(bot, 100, 100, "Synthetic", 1, "request", "menu:odoo_capabilities")
        assert MODEL in bot.send_message.call_args.args[1]
        assert revision not in bot.send_message.call_args.args[1]



def test_publication_rejects_rollback_and_changed_same_version(mapping_rpc):
    rpc, path = mapping_rpc
    first, revision = publish(path)
    assert status(call(revision)) == "success"
    second = {**first, "version": 2}
    record_publication(path, second)
    replace_json(path, [second])
    second_revision = VerifiedCustomMapping.from_entry(second).revision
    assert status(call(revision)) == "schema_drift"
    assert status(call(second_revision)) == "success"

    checked = rpc.calls.count((MODEL, "search_read"))
    replace_json(path, [first])
    assert status(call(revision)) == "capability_unavailable"
    changed = {**second, "audit_reference": "different-review"}
    replace_json(path, [changed])
    assert status(call(VerifiedCustomMapping.from_entry(changed).revision)) == "capability_unavailable"
    assert rpc.calls.count((MODEL, "search_read")) == checked


def test_revocation_survives_restart_and_allows_higher_republication(mapping_rpc):
    _, path = mapping_rpc
    first, revision = publish(path)
    record_publication(path, {**first, "version": 2}, revoked=True)
    replace_json(path, [])
    assert status(call(revision)) == "capability_unavailable"
    replace_json(path, [first])

    from odoo_verified_mapping import __file__ as mapping_source

    fresh_loader = runpy.run_path(mapping_source)["verified_mappings"]
    assert fresh_loader(SCOPE) == ()
    assert status(call(revision)) == "capability_unavailable"

    third = {**first, "version": 3, "audit_reference": "new-review"}
    replace_json(path, [third])
    current = VerifiedCustomMapping.from_entry(third).revision
    assert status(call(current)) == "capability_unavailable"
    record_publication(path, third)
    assert status(call(current)) == "success"


def test_publication_history_isolated_by_scope_account_and_model(mapping_rpc):
    _, path = mapping_rpc
    first, revision = publish(path)
    other_scope = replace(SCOPE, company_id=8)
    second = {**first, "target_identity": other_scope.target_identity, "company_id": 8}
    other_model = {**first, "model": "x_second_reference"}
    other_uid = {**first, "uid": 22}
    record_publication(path, second)
    record_publication(path, other_model)
    record_publication(path, {**other_uid, "version": 2}, revoked=True)
    replace_json(path, [first, second, other_model])
    assert {item.model for item in verified_mappings(SCOPE)} == {MODEL, "x_second_reference"}
    assert {item.company_id for item in verified_mappings(other_scope)} == {8}
    assert status(call(revision)) == "success"

    record_publication(path, {**first, "version": 2}, revoked=True)
    assert {item.model for item in verified_mappings(SCOPE)} == {"x_second_reference"}
    assert {item.company_id for item in verified_mappings(other_scope)} == {8}


@pytest.mark.parametrize("bad_evidence", ["missing", "invalid_json", "missing_event", "duplicate_version", "wrong_operation"])
def test_untrusted_publication_state_fails_closed(mapping_rpc, bad_evidence):
    rpc, path = mapping_rpc
    first, revision = publish(path)
    history = journal(path)
    if bad_evidence == "missing":
        history.unlink()
    elif bad_evidence == "invalid_json":
        history.write_text("{", encoding="utf-8")
    elif bad_evidence == "missing_event":
        replace_json(history, [])
    elif bad_evidence == "duplicate_version":
        changed = {**first, "audit_reference": "unauthorized-change"}
        record_publication(path, changed)
        replace_json(path, [changed])
        revision = VerifiedCustomMapping.from_entry(changed).revision
    else:
        events = json.loads(history.read_text(encoding="utf-8"))
        events[0]["operation"] = "write"
        replace_json(history, events)
    assert status(call(revision)) == "capability_unavailable"
    assert (MODEL, "search_read") not in rpc.calls


@pytest.mark.parametrize("during", ["discovery", "read"])
def test_atomic_publication_change_during_rpc_discards_old_revision(mapping_rpc, during):
    rpc, path = mapping_rpc
    first, revision = publish(path)
    second = {**first, "version": 2}

    def update():
        record_publication(path, second)
        replace_json(path, [second])

    if during == "discovery":
        rpc.on_probe = update
    else:
        rpc.on_read = update
    result = call(revision)
    assert status(result) == "schema_drift"
    assert "records" not in result
    assert ((MODEL, "search_read") in rpc.calls) == (during == "read")
