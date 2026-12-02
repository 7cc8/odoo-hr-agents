from concurrent.futures import ThreadPoolExecutor
from threading import Event
from xmlrpc.client import Fault, ProtocolError

import pytest

import odoo_capability_service as capabilities
import odoo_readonly_repository as repository_module
from agents.tool_registry import TOOL_ERROR_MESSAGES, tool_result_status
from execution_control import ExecutionStopped
from odoo_config_manager import OdooExecutionScope, use_odoo_scope

REQUIREMENT = capabilities.CapabilityRequirement(
    "hr.leave", (capabilities.RequiredField("employee_id", "many2one", "hr.employee"),),
    module="hr_holidays",
)


class Rpc:
    def __init__(self):
        self.calls = []
        self.company_ids = [1, 2]
        self.metadata = {"employee_id": {"type": "many2one", "relation": "hr.employee"}}
        self.overrides = {}

    def authenticate(self, db, username, key, context):
        return self.call("authenticate", 21)

    def call(self, method, value):
        self.calls.append(method)
        value = self.overrides.get(method, value)
        if isinstance(value, Exception):
            raise value
        return value() if callable(value) else value

    def execute_kw(self, db, uid, key, model, method, args, kwargs):
        if model == "res.users":
            assert method == "read" and args == [[21]]
            assert kwargs == {"fields": ["company_id", "company_ids"]}
            return self.call("companies", [{"company_ids": self.company_ids, "company_id": [1, "Synthetic"]}])
        assert kwargs["context"]["allowed_company_ids"] in ([1], [2])
        if method == "fields_get":
            assert model == "hr.leave" and args == [["employee_id"]]
            return self.call(method, self.metadata)
        if method == "check_access_rights":
            assert args == ["read"] and kwargs["raise_exception"] is False
            return self.call(method, True)
        if method == "has_access":
            assert args == [[], "read"]
            return self.call(method, True)
        assert model == "ir.module.module" and method == "search_read"
        assert args == [[["name", "=", "hr_holidays"]]]
        return self.call(method, [])


@pytest.fixture
def rpc(monkeypatch):
    server = Rpc()
    monkeypatch.setattr(repository_module, "controlled_rpc_proxy", lambda *args, **kwargs: server)
    return server


def target(*, db="synthetic-db", key="synthetic", company=1, connection="test", username="tester", url="http://synthetic.invalid"):
    scope = OdooExecutionScope(connection, {
        "url": url, "db": db, "username": username, "api_key": key,
    }, company)
    with use_odoo_scope(scope):
        repo = repository_module.OdooReadonlyRepository()
    return {"scope": scope, "repository": repo}


def test_cold_warm_invalidation_and_ttl(rpc, monkeypatch):
    now = [0]
    monkeypatch.setattr(capabilities, "monotonic", lambda: now[0])
    resolver = capabilities.CapabilityResolver()
    kwargs = target()
    first = resolver.discover(REQUIREMENT, **kwargs)
    assert first.status == "available" and first.model_permission is True
    assert len(rpc.calls) == 4
    assert resolver.discover(REQUIREMENT, **kwargs) is first
    assert len(rpc.calls) == 5
    resolver.invalidate()
    assert resolver.discover(REQUIREMENT, **kwargs) == first
    assert len(rpc.calls) == 8
    now[0] = 300
    assert resolver.discover(REQUIREMENT, **kwargs) == first
    assert len(rpc.calls) == 11


def test_scope_cache_identity_and_live_companies(rpc):
    resolver = capabilities.CapabilityResolver(max_entries=2)
    for kwargs in ({}, {"db": "other"}, {"key": "rotated"}, {"company": 2}, {"connection": "another"},
                   {"username": "another"}, {"url": "http://another.invalid"}, {}):
        assert resolver.discover(REQUIREMENT, **target(**kwargs)).status == "available"
        assert len(resolver._cache) <= 2
        assert len(resolver._accounts) <= 2
    kwargs = target(company=2)
    assert resolver.discover(REQUIREMENT, **kwargs).status == "available"
    rpc.company_ids = [1]
    assert resolver.discover(REQUIREMENT, **kwargs).status == "permission_denied"
    assert rpc.calls.count("fields_get") == 9
    rpc.company_ids = [1, 2]
    first = target()
    assert resolver.discover(REQUIREMENT, **first).status == "available"
    fields_calls = rpc.calls.count("fields_get")
    rpc.company_ids = [1]
    assert resolver.discover(REQUIREMENT, **first).status == "available"
    assert rpc.calls.count("fields_get") == fields_calls + 1
    with use_odoo_scope(target(company=2)["scope"]):
        before = len(rpc.calls)
        assert resolver.discover(REQUIREMENT, **first).status == "permission_denied"
        assert len(rpc.calls) == before


@pytest.mark.parametrize(("overrides", "status"), [
    ({"authenticate": False}, "authentication_failed"),
    ({"companies": Fault(4, "Access Error")}, "permission_denied"),
    ({"companies": []}, "unknown"),
    ({"fields_get": Fault(3, "Access Denied")}, "authentication_failed"),
    ({"fields_get": Fault(4, "Object hr.leave doesn't exist")}, "introspection_restricted"),
    ({"fields_get": ProtocolError("http://synthetic.invalid", 503, "down", {})}, "service_unavailable"),
    ({"fields_get": TimeoutError("timeout")}, "service_unavailable"),
    ({"fields_get": Fault(1, "Object hr.leave doesn't exist")}, "missing_model"),
    ({"fields_get": Fault(2, "Object hr.leave doesn't exist"),
      "search_read": Fault(4, "Access Error")}, "missing_model"),
    ({"fields_get": Fault(2, "Object hr.leave doesn't exist"),
      "search_read": [{"name": "hr_holidays", "state": "uninstalled"}]}, "missing_module"),
    ({"fields_get": {}}, "introspection_restricted"),
    ({"fields_get": []}, "unknown"),
    ({"fields_get": {"employee_id": {"type": "char"}}}, "schema_incompatible"),
    ({"check_access_rights": False}, "permission_denied"),
    ({"check_access_rights": Fault(4, "The method 'hr.leave.check_access_rights' does not exist")}, "permission_denied"),
    ({"check_access_rights": []}, "unknown"),
    ({"check_access_rights": Fault(1, "AttributeError: The method 'hr.leave.check_access_rights' does not exist"),
      "has_access": Fault(1, "AttributeError: The method 'hr.leave.has_access' does not exist")}, "access_probe_unsupported"),
])
def test_failure_classes(rpc, overrides, status):
    rpc.overrides.update(overrides)
    profile = capabilities.CapabilityResolver().discover(REQUIREMENT, **target())
    assert profile.status == status
    if status != "access_probe_unsupported":
        assert "has_access" not in rpc.calls


@pytest.mark.parametrize("message", [
    "AttributeError: The method 'hr.leave.check_access_rights' does not exist",
    "AttributeError: The method 'check_access_rights' does not exist on the model 'hr.leave'",
])
def test_supported_fallback_and_installed_module_with_missing_model(rpc, message):
    rpc.overrides["check_access_rights"] = Fault(1, message)
    resolver = capabilities.CapabilityResolver()
    kwargs = target()
    assert resolver.discover(REQUIREMENT, **kwargs).access_probe == "has_access"
    resolver.invalidate()
    rpc.overrides["fields_get"] = Fault(2, "Object hr.leave doesn't exist")
    rpc.overrides["search_read"] = [{"name": "hr_holidays", "state": "installed"}]
    profile = resolver.discover(REQUIREMENT, **kwargs)
    assert profile.status == "missing_model" and profile.module_installed is True


def test_fingerprint_and_confirmed_negative_ttl(rpc, monkeypatch):
    now = [0]
    monkeypatch.setattr(capabilities, "monotonic", lambda: now[0])
    resolver = capabilities.CapabilityResolver()
    kwargs = target()
    first = resolver.discover(REQUIREMENT, **kwargs)
    resolver.invalidate()
    rpc.metadata["employee_id"] = {"relation": "hr.employee", "string": "ترجمة", "type": "many2one"}
    rpc.metadata["unrelated"] = {"type": "integer"}
    assert resolver.discover(REQUIREMENT, **kwargs).schema_fingerprint == first.schema_fingerprint
    resolver.invalidate()
    rpc.metadata["employee_id"]["relation"] = "res.partner"
    mismatch = resolver.discover(REQUIREMENT, **kwargs)
    assert mismatch.status == "schema_incompatible" and mismatch.schema_fingerprint != first.schema_fingerprint
    now[0] = 59
    assert resolver.discover(REQUIREMENT, **kwargs) is mismatch
    now[0] = 60
    rpc.metadata["employee_id"]["relation"] = "hr.employee"
    assert resolver.discover(REQUIREMENT, **kwargs).status == "available"


def test_invalidation_and_execution_stop(rpc):
    resolver = capabilities.CapabilityResolver()
    kwargs = target()
    arrived = Event()
    resume = Event()

    def fields():
        arrived.set()
        assert resume.wait(5)
        return rpc.metadata

    rpc.overrides["fields_get"] = fields
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(resolver.discover, REQUIREMENT, **kwargs)
        try:
            assert arrived.wait(5)
            resolver.invalidate()
        finally:
            resume.set()
        assert pending.result(5).status == "unknown"
    assert not resolver._cache
    rpc.overrides["fields_get"] = ExecutionStopped("failed", "timeout", False)
    with pytest.raises(ExecutionStopped):
        resolver.discover(REQUIREMENT, **kwargs)


@pytest.mark.parametrize("status", list(capabilities.CapabilityStatus.__args__) + ["capability_unavailable", "schema_drift"])
def test_capability_failure_never_appears_successful(status):
    if status == "available":
        assert tool_result_status("synthetic", {"status": status}) == "success"
    else:
        assert tool_result_status("synthetic", {"status": status, "records": []}) == status
        assert TOOL_ERROR_MESSAGES[status]

@pytest.mark.parametrize("error", [Fault(3, "Access Denied"), TimeoutError("timeout")])
def test_transient_failures_do_not_suppress_next_probe(rpc, error):
    rpc.overrides["fields_get"] = error
    resolver = capabilities.CapabilityResolver()
    kwargs = target()
    assert resolver.discover(REQUIREMENT, **kwargs).status in {"authentication_failed", "service_unavailable"}
    del rpc.overrides["fields_get"]
    assert resolver.discover(REQUIREMENT, **kwargs).status == "available"
    assert rpc.calls.count("fields_get") == 2


def test_closure_membership_recovery_requires_fresh_acl(rpc):
    resolver = capabilities.CapabilityResolver()
    kwargs = target(company=2)
    assert resolver.discover(REQUIREMENT, **kwargs).status == "available"
    rpc.company_ids = [1]
    assert resolver.discover(REQUIREMENT, **kwargs).status == "permission_denied"
    rpc.company_ids = [1, 2]
    rpc.overrides["check_access_rights"] = False
    before = len(rpc.calls)
    assert resolver.discover(REQUIREMENT, **kwargs).status == "permission_denied"
    assert rpc.calls[before:] == ["companies", "fields_get", "check_access_rights"]


@pytest.mark.parametrize("evidence", [Fault(3, "Access Denied"), []])
def test_closure_loss_of_account_evidence_clears_cache(rpc, evidence):
    resolver = capabilities.CapabilityResolver()
    kwargs = target()
    assert resolver.discover(REQUIREMENT, **kwargs).status == "available"
    rpc.overrides["companies"] = evidence
    expected = "authentication_failed" if isinstance(evidence, Fault) else "unknown"
    assert resolver.discover(REQUIREMENT, **kwargs).status == expected
    del rpc.overrides["companies"]
    rpc.overrides["check_access_rights"] = False
    assert resolver.discover(REQUIREMENT, **kwargs).status == "permission_denied"


def test_closure_credential_restore_does_not_revive_profile(rpc):
    resolver = capabilities.CapabilityResolver()
    original = target()
    independent = target(connection="independent", key="independent")
    first_independent = resolver.discover(REQUIREMENT, **independent)
    assert resolver.discover(REQUIREMENT, **original).status == "available"
    rpc.overrides["check_access_rights"] = False
    assert resolver.discover(REQUIREMENT, **target(key="rotated")).status == "permission_denied"
    assert resolver.discover(REQUIREMENT, **original).status == "permission_denied"
    before = len(rpc.calls)
    assert resolver.discover(REQUIREMENT, **independent) is first_independent
    assert rpc.calls[before:] == ["companies"]


def test_closure_inflight_older_acl_cannot_publish_after_membership_change(rpc):
    resolver = capabilities.CapabilityResolver()
    started, finish = Event(), Event()
    older = target(company=2)
    watcher = target(company=2)
    independent = target(connection="parallel", key="parallel")
    first_independent = resolver.discover(REQUIREMENT, **independent)

    def paused_acl():
        started.set()
        assert finish.wait(5)
        return True

    rpc.overrides["check_access_rights"] = paused_acl
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(resolver.discover, REQUIREMENT, **older)
        try:
            assert started.wait(5)
            rpc.company_ids = [1]
            assert resolver.discover(REQUIREMENT, **watcher).status == "permission_denied"
            rpc.company_ids = [1, 2]
            rpc.overrides["check_access_rights"] = False
            assert resolver.discover(REQUIREMENT, **watcher).status == "permission_denied"
            before = len(rpc.calls)
            assert resolver.discover(REQUIREMENT, **independent) is first_independent
            assert rpc.calls[before:] == ["companies"]
        finally:
            finish.set()
        assert pending.result(5).status == "unknown"
    assert resolver.discover(REQUIREMENT, **watcher).status == "permission_denied"


@pytest.mark.parametrize("status", list(capabilities.CapabilityStatus.__args__))
def test_closure_classifies_the_actual_profile_type(status):
    profile = capabilities.CapabilityProfile(REQUIREMENT, status)
    assert tool_result_status("search_records", profile) == ("success" if status == "available" else status)
