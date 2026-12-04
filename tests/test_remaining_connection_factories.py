import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import odoo_config_manager as config
from odoo_readonly_repository import OdooReadonlyRepository, take_connection_approval


WEB = ("leave", "attendance", "eos", "gr", "appraisal", "loan", "recruitment", "contract", "payroll", "analytics")
TELEGRAM = (*WEB, "letter", "warning", "expense", "expiry")
GATEWAY = {
    "leave": "Leave", "attendance": "Attendance", "eos": "EOS", "gr": "GR",
    "appraisal": "Appraisal", "loan": "Loan", "recruitment": "Recruitment",
    "contract": "Contract", "payroll": "Payroll", "letter": "Letter", "warning": "Warning", "expense": "Expense",
}


@pytest.fixture
def connection_file(tmp_path, monkeypatch):
    first = {"url": "https://a.example.invalid", "db": "db-a", "username": "reader-a", "api_key": "fixture-a"}
    second = {"url": "https://b.example.invalid", "db": "db-b", "username": "reader-b", "api_key": "fixture-b"}
    path = tmp_path / "odoo.json"
    monkeypatch.setattr(config, "CONFIG_FILE", path)
    def switch(target):
        path.write_text(json.dumps({**target, "connections": {"second": second}}), encoding="utf-8")
    switch(first)
    return first, second, switch


@pytest.mark.parametrize(("surface", "domain"), [
    *(("web", domain) for domain in WEB),
    *(("telegram", domain) for domain in TELEGRAM),
])
def test_affected_factories_refresh_and_reject_incompatible_contexts(surface, domain, connection_file, monkeypatch):
    from api.routers import hr_services
    from bot import domain_wizards

    first, second, switch = connection_file
    if surface == "web":
        module = hr_services
        factory = getattr(module, f"get_{domain}_service_instance")
        monkeypatch.setattr(module, f"_global_{domain}_service", None)
        # Factory aliases are a compatibility surface. Keep this test on the concrete factory.
        monkeypatch.setattr(module, "_resolve_global", lambda _name, local: local)
        monkeypatch.setattr(module, "_sync_global", lambda *_args: None)
        monkeypatch.setattr(module, "_resolve_service_from_mock", lambda *_args: None)
    else:
        module = domain_wizards
        factory = getattr(module, f"get_{domain}_service_for_bot")
        monkeypatch.setattr(module, f"_BOT_{domain.upper()}_SERVICE", None)
        monkeypatch.setattr(module, "get_tb_symbol", lambda *_args: None)

    if domain in GATEWAY:
        monkeypatch.setattr(module, "Odoo" + GATEWAY[domain] + "WriteGateway", SimpleNamespace)

    service = factory()
    assert factory() is service
    repo = getattr(service, "readonly_repo", None) or service.repo
    assert (repo.db, repo.username) == (first["db"], first["username"])
    switch(second)
    later = factory()
    assert later is not service
    new_repo = getattr(later, "readonly_repo", None) or later.repo
    assert (new_repo.db, new_repo.username, new_repo.api_key) == (
        second["db"], second["username"], second["api_key"],
    )
    replacement = {**second, "api_key": "rotated-fixture"}
    switch(replacement)
    assert factory() is not later
    with config.use_odoo_scope(config.resolve_odoo_connection("second")):
        with pytest.raises(config.OdooConnectionScopeError):
            factory()


def test_pending_preview_belongs_to_original_connection_and_account(connection_file):
    first, second, _ = connection_file
    repo = OdooReadonlyRepository(**first)
    other_db = OdooReadonlyRepository(**second)
    other_user = OdooReadonlyRepository(**{**first, "username": "another-reader"})
    from odoo_readonly_repository import approval_binding

    dictionary = {"synthetic-token": {**approval_binding(repo), "employee_id": 15},
                  "unbound-token": {"employee_id": 15}}
    assert take_connection_approval(dictionary, "synthetic-token", other_db) is None
    assert take_connection_approval(dictionary, "synthetic-token", other_user) is None
    assert take_connection_approval(dictionary, "unbound-token", repo) is None
    assert take_connection_approval(dictionary, "synthetic-token", repo)["employee_id"] == 15
    assert "synthetic-token" not in dictionary


def test_attendance_apply_rejects_an_old_preview_before_calling_gateway(connection_file):
    from attendance_service import AttendanceService

    first, second, _ = connection_file
    old = OdooReadonlyRepository(**first)
    gateway = Mock()
    new = AttendanceService(readonly_repo=OdooReadonlyRepository(**second), write_gateway=gateway)
    new._pending_approvals = {"synthetic-token": {"_connection_identity": old.approval_connection_identity,
                                                  "employee_id": 15}}
    assert not new.apply_attendance_entry("synthetic-token", "تأكيد").success
    assert "synthetic-token" in new._pending_approvals
    assert gateway.mock_calls == []


def test_katib_both_implementations_rebind_gateways(connection_file, monkeypatch):
    from agents import katib_agent
    import katib_service

    first, second, switch = connection_file
    for module, service_class in ((katib_agent, katib_agent.KatibAgent), (katib_service, katib_service.KatibService)):
        monkeypatch.setattr(module, "OdooWriteGateway", SimpleNamespace)
        monkeypatch.setattr(module, "OdooDeleteGateway", SimpleNamespace)
        monkeypatch.setattr(module, "ALLOWED_TEST_DBS", {"db-a", "db-b"})
        switch(first)
        service = service_class()
        assert service._get_gateway().db == "db-a"
        assert service._get_delete_gateway().db == "db-a"
        switch(second)
        assert service._get_gateway().db == "db-b"
        with config.use_odoo_scope(config.resolve_odoo_connection("second")):
            assert service._get_delete_gateway().db == "db-b"
            with pytest.raises(config.OdooConnectionScopeError):
                service_class(url=first["url"], db=first["db"])._get_gateway()
def test_legacy_http_route_does_not_ignore_requested_named_connection(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers import hr_services

    factory = Mock(side_effect=AssertionError("default factory must not be reached"))
    monkeypatch.setattr(hr_services, "get_leave_service_instance", factory)
    app = FastAPI()
    app.include_router(hr_services.router)
    response = TestClient(app).get("/api/leaves/types?connection_id=second")
    assert response.status_code == 403
    factory.assert_not_called()

@pytest.mark.parametrize("path", ["/api/leaves/types", "/api/disciplinary/categories"])
def test_legacy_route_rejects_unsupported_company_and_preserves_supported_selector(path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers import hr_services

    legacy = Mock(side_effect=AssertionError("legacy service must not be reached"))
    disciplinary = Mock(return_value=Mock(get_categories=Mock(return_value=[])))
    monkeypatch.setattr(hr_services, "get_leave_service_instance", legacy)
    monkeypatch.setattr(hr_services, "get_disciplinary_service_instance", disciplinary)
    monkeypatch.setattr(hr_services, "verify_api_auth", lambda _request: None)
    app = FastAPI()
    app.include_router(hr_services.router)
    response = TestClient(app).get(path, params={"company_id": 22})
    if path == "/api/leaves/types":
        assert response.status_code == 403
        assert "المنشأة" in response.json()["detail"]
        legacy.assert_not_called()
    else:
        assert response.status_code == 200
        disciplinary.assert_called_once_with(None, 22)


def test_legacy_route_preserves_company_in_operation_payload(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers import hr_services
    import musleh_service

    recovery = Mock(return_value={})
    monkeypatch.setattr(hr_services, "OdooReadonlyRepository", Mock())
    monkeypatch.setattr(musleh_service, "MuslehService", Mock(return_value=SimpleNamespace(verify_and_recover_submission=recovery)))
    app = FastAPI()
    app.include_router(hr_services.router)
    response = TestClient(app).post(
        "/api/musleh/recover-submission", json={"employee_name": "Fixture employee", "company_id": 22},
    )
    assert response.status_code == 200
    recovery.assert_called_once_with(employee_name="Fixture employee", company_id=22)
