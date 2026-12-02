"""Exercise real connection dispatch against synthetic Odoo transports."""
import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import odoo_config_manager as config
import odoo_readonly_repository as repositories
from agent_runtime import AgentSpec, ToolOutcome, _run_one_tool
from api.routers import audit, chat, hr_services
from fahas_service import FahasSecurityError
from odoo_agent_tools import list_connections, read_records, search_records
from seraj_llm_service import SerajLLMService
from seraj_session_manager import SerajSessionManager


@pytest.fixture
def connections(tmp_path, monkeypatch):
    profiles = {
        "default": {"url": "https://a.example.invalid", "db": "db-a", "username": "reader-a", "api_key": "test-a"},
        "second": {"url": "https://b.example.invalid", "db": "db-b", "username": "reader-b", "api_key": "test-b"},
    }
    for key in ("ODOO_URL", "ODOO_DB", "ODOO_USER", "ODOO_USERNAME", "ODOO_API_KEY"):
        monkeypatch.setenv(key, "")
    path = tmp_path / "odoo.json"
    path.write_text(json.dumps({**profiles["default"], "connections": {"second": profiles["second"]}}))
    monkeypatch.setattr(config, "CONFIG_FILE", path)
    repositories.reset_shared_readonly_repository()
    calls = []

    class Server:
        def __init__(self, url, **kwargs):
            self.url = url.split("/xmlrpc/")[0]

        def authenticate(self, db, login, key, _):
            calls.append(("auth", self.url, db, login))
            return 12 if any((p["url"], p["db"], p["username"], p["api_key"]) == (self.url, db, login, key)
                             for p in profiles.values()) else False

        def execute_kw(self, db, uid, key, model, method, args, options):
            calls.append((db, model, method, args, options))
            if model == "res.users" and method == "read":
                assert args == [[uid]] and options == {"fields": ["company_id", "company_ids"]}
                return [{"company_id": [7, "Company 7"], "company_ids": [7, 8]}]
            if model == "res.company":
                return [{"id": 7, "name": "Company 7"}, {"id": 8, "name": "Company 8"}]
            if model == "hr.employee" and method == "search_read":
                domain = args[0]
                # Synthetic record 15 belongs to company 7 in both databases.
                conditions = [part for part in domain if isinstance(part, (list, tuple))
                              and part and part[0] == "company_id"]
                for _, operator, value in conditions:
                    if (operator == "=" and value != 7) or (operator == "in" and 7 not in value):
                        return []
                return [{"id": 15, "name": f"Employee from {db}", "company_id": [7, "Company 7"],
                         "department_id": [2, "Operations"]}]
            if model == "disciplinary.action":
                assert options["context"]["allowed_company_ids"] == [7]
                assert ["employee_name.company_id", "=", 7] in args[0]
                return []
            if model == "discipline.category":
                return [{"id": 1, "name": "Test category"}]
            raise AssertionError((model, method))

    monkeypatch.setattr(repositories.xmlrpc.client, "ServerProxy", Server)
    monkeypatch.setattr(hr_services, "audit_log_access", lambda *args, **kwargs: None)
    yield profiles, path, calls
    repositories.reset_shared_readonly_repository()


def test_explicit_connection_and_company_are_used_with_colliding_ids(connections):
    _, _, calls = connections
    first = read_records("hr.employee", [15], ["id", "name"], "default", 7)
    second = read_records("hr.employee", [15], ["id", "name"], "second", 7)
    assert [first["records"][0]["name"], second["records"][0]["name"]] == [
        "Employee from db-a", "Employee from db-b",
    ]
    assert read_records("hr.employee", [15], ["id", "name"], "second", 8)["records"] == []
    assert all(c[4]["context"]["allowed_company_ids"] in ([7], [8])
               for c in calls if c[1] == "hr.employee")


def test_company_filter_is_mandatory_even_with_model_supplied_or(connections):
    _, _, calls = connections
    search_records("hr.employee", domain=["|", ("company_id", "=", 8), ("id", "=", 15)],
                   connection_id="second", company_id=7)
    request = calls[-1]
    assert request[0] == "db-b"
    assert request[3][0][:3] == ["&", ("company_id", "=", 7), "|"]
    assert request[4]["context"]["allowed_company_ids"] == [7]


def test_rejected_connection_or_company_never_falls_back(connections):
    _, _, calls = connections
    with pytest.raises(FahasSecurityError):
        read_records("hr.employee", [15], connection_id="missing")
    assert calls == []
    with pytest.raises(FahasSecurityError):
        read_records("hr.employee", [15], connection_id="second", company_id=999)
    assert all(c[1] != "hr.employee" for c in calls)
    assert not any(c[0] == "auth" and c[2] == "db-a" for c in calls)


def test_context_survives_tool_worker_and_cannot_be_overridden(connections):
    from dataclasses import replace

    def actor(connection, company):
        scope = replace(config.resolve_odoo_connection(connection), company_id=company)
        with config.use_odoo_scope(scope):
            allowed = _run_one_tool(
                AgentSpec(name="scope-test", tools_schema=[], tool_timeout_s=2),
                lambda _name, _args: ToolOutcome(json.dumps(read_records("hr.employee", [15]))),
                "read_records", {},
            )
            assert not allowed.error
            with pytest.raises(FahasSecurityError):
                read_records("hr.employee", [15], connection_id="default" if connection == "second" else "second")
            return json.loads(allowed.content)["records"]

    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(actor, "default", 7)
        two = pool.submit(actor, "second", 8)
        assert one.result()[0]["name"] == "Employee from db-a"
        assert two.result() == []
    assert config.current_odoo_scope() is None


def test_switching_default_does_not_reuse_repo_or_disciplinary_service(connections):
    profiles, _, _ = connections
    old_repository = repositories.get_shared_readonly_repository()
    before = hr_services.get_disciplinary_service_instance()
    config.save_active_odoo_config(**profiles["second"])
    after = hr_services.get_disciplinary_service_instance()
    new_repository = repositories.get_shared_readonly_repository()
    assert before.readonly_repo.db == old_repository.db == "db-a"
    assert after.readonly_repo.db == new_repository.db == "db-b"
    assert new_repository is not old_repository
    assert config.resolve_odoo_connection("second").config["db"] == "db-b"


def test_disciplinary_permissions_and_employee_scope(connections):
    _, _, calls = connections
    app = FastAPI()
    app.include_router(hr_services.router)
    http = TestClient(app)
    headers = {"X-API-Key": "unit-test-write-token"}
    assert http.get("/api/disciplinary/categories").status_code == 401
    assert http.get("/api/disciplinary/summary/15").status_code == 401
    assert http.post("/api/disciplinary/dry-run", json={
        "employee_id": 15, "discipline_date": "2026-10-16", "discipline_reason": "Test",
    }).status_code == 401
    assert calls == []
    assert http.get("/api/disciplinary/summary/15?connection_id=missing", headers=headers).status_code == 403
    assert calls == []
    result = http.get("/api/disciplinary/summary/15?connection_id=second&company_id=7", headers=headers)
    assert result.status_code == 200
    assert result.json()["summary"]["employee_name"] == "Employee from db-b"
    assert http.get("/api/disciplinary/summary/15?connection_id=second&company_id=8", headers=headers).status_code == 404
    assert http.get("/api/disciplinary/categories?connection_id=second&company_id=999", headers=headers).status_code == 403


def test_disciplinary_preview_cannot_be_applied_to_another_connection(connections):
    _, _, calls = connections
    first = hr_services.get_disciplinary_service_instance("default", 7)
    second = hr_services.get_disciplinary_service_instance("second", 7)
    preview = first.dry_run_disciplinary_action(15, "2026-10-16", "Synthetic event")
    assert preview.is_valid
    assert not second.apply_disciplinary_action(preview.approval_token).success
    assert preview.approval_token in first._pending_approvals
    assert not any(c[2] == "create" for c in calls)
    first._pending_approvals.pop(preview.approval_token)


def test_named_chat_requires_auth_and_unknown_connection_is_terminal(connections):
    _, _, calls = connections
    app = FastAPI()
    app.include_router(chat.router)
    http = TestClient(app)
    payload = {"message": "Synthetic request", "connection_id": "missing", "company_id": 7}
    assert http.post("/api/seraj/chat", json=payload).status_code == 401
    assert http.post("/api/seraj/chat", json=payload, headers={"X-API-Key": "unit-test-write-token"}).status_code == 403
    assert calls == []


def test_seraj_switch_discards_cross_scope_followup_state(connections, monkeypatch):
    service = SerajLLMService.__new__(SerajLLMService)
    service.session_manager = SerajSessionManager()
    session = service.session_manager.get_session("synthetic")
    session.connection_identity = config.resolve_odoo_connection().identity
    session.company_id = 7
    session.pending_action = {"plan_id": "old"}
    session.add_message("assistant", "old scoped employee")
    session.active_entities["employee_id"] = 15
    # Empty turns skip state changes. A synthetic failure after the state transition
    # avoids running any provider logic and still exercises the real switch.
    def after_switch(_text):
        raise LookupError("after scope switch")
    monkeypatch.setattr("seraj_llm_service.contract_reference", after_switch)
    with pytest.raises(LookupError, match="after scope switch"):
        service.chat_turn("Synthetic", chat_id="synthetic", connection_id="second")
    assert session.connection_id == "second" and session.company_id is None
    assert not session.pending_action and not session.active_entities and not session.history


def test_excel_bound_report_from_prior_connection_is_refused_before_rpc(connections, tmp_path):
    _, _, calls = connections
    report = tmp_path / "dry_run_report.json"
    report.write_text(json.dumps({"header": {
        "upload_operation_id": "op_123_test", "odoo_connection_identity": config.resolve_odoo_connection("second").identity,
    }}))
    from tests.conftest import signed_audit_fixture

    request, binding, _ = signed_audit_fixture()

    class Events:
        def get_operation(self, _):
            return {**binding, "operation_type": "file_upload"}

    with pytest.raises(audit.HTTPException) as exc:
        audit._execute_excel_approval(audit.AgentApprovalApiRequest(operation_id="op_123_test"), report, Events(), request)
    assert exc.value.status_code == 409
    assert calls == []

def test_named_chat_uses_authorized_company_across_http_worker(connections, monkeypatch):
    from unittest.mock import Mock

    events = Mock()
    events.get_operation.return_value = None
    events.start_operation.side_effect = lambda **values: values["operation_id"]
    monkeypatch.setattr("agent_events_service.get_events_service", lambda: events)
    monkeypatch.setattr(chat, "audit_log_access", lambda *args, **kwargs: None)
    monkeypatch.setattr(SerajLLMService, "_build_system_prompt", lambda *_args: "Synthetic scope test")

    class ScopedChat:
        def chat_turn(self, **_):
            return read_records("hr.employee", [15])["records"][0]["name"]

    monkeypatch.setattr("seraj_llm_service.SerajLLMService", ScopedChat)
    app = FastAPI()
    app.include_router(chat.router)
    client = TestClient(app)
    headers = {"X-API-Key": "unit-test-write-token"}
    response = client.post("/api/seraj/chat", headers=headers, json={
        "chat_id": "test-named-connection-worker", "message": "Synthetic request",
        "connection_id": "second", "company_id": 7,
    })
    assert response.status_code == 200, response.text
    assert response.json()["response"] == "Employee from db-b"
    assert events.start_operation.call_args.kwargs["connection_id"] == "second"


def test_telegram_stale_employee_selection_cannot_access_new_database(connections, monkeypatch):
    from unittest.mock import Mock

    from bot import domain_wizards, navigation

    profiles, _, calls = connections
    bot = Mock()
    wizard = {"mode": "action", "step": "emp", "user_id": "54",
              "connection_identity": config.resolve_odoo_connection().identity}
    monkeypatch.setitem(domain_wizards.ACTIVE_DISCIPLINARY_WIZARDS, "95", wizard)
    config.save_active_odoo_config(**profiles["second"])
    navigation.handle_wizard_employee_selection(bot, 95, 54, "Unit user", 91, "disc_act", 15)
    bot.send_message.assert_called_once()
    assert wizard["step"] == "emp"
    assert calls == []


def test_shared_repo_is_refreshed_when_same_account_rotates_key(connections):
    profiles, _, _ = connections
    before = repositories.get_shared_readonly_repository()
    profiles["default"]["api_key"] = "synthetic-rotated"
    config.save_active_odoo_config(**profiles["default"])
    after = repositories.get_shared_readonly_repository()
    assert before.db == after.db
    assert before.api_key != after.api_key
    assert after is not before

def test_authorized_disciplinary_write_uses_same_connection_and_company(connections, monkeypatch, tmp_path):
    from unittest.mock import Mock

    monkeypatch.setattr("disciplinary_service.DISCIPLINARY_AUDIT_LOG_FILE", str(tmp_path / "audit.jsonl"))
    profiles, _, _ = connections
    connection = profiles["second"]
    gateway = Mock(url=connection["url"], db=connection["db"], login=connection["username"],
                   _password=connection["api_key"], uid=12)
    gateway.create_disciplinary_action.return_value = 97
    def read_record(record_id, **_kwargs):
        values = gateway.create_disciplinary_action.call_args.kwargs
        return {"id": record_id, "employee_name": [values["employee_id"], "Employee"],
                **{key: values[key] for key in ("name", "discipline_date", "category_type", "occurrence",
                                              "state", "number_of_days", "amount")}}

    gateway.read_disciplinary_action.side_effect = read_record
    factory = Mock(return_value=gateway)
    monkeypatch.setattr("disciplinary_service.OdooDisciplinaryWriteGateway", factory)
    preview_service = hr_services.get_disciplinary_service_instance("second", 7)
    preview = preview_service.dry_run_disciplinary_action(15, "2026-10-16", "Synthetic event")
    assert preview.is_valid
    factory.assert_not_called()
    wrong_company = hr_services.get_disciplinary_service_instance("second", 8)
    assert not wrong_company.apply_disciplinary_action(preview.approval_token).success
    factory.assert_not_called()
    apply_service = hr_services.get_disciplinary_service_instance("second", 7)
    assert apply_service.apply_disciplinary_action(preview.approval_token).success
    assert factory.call_args.kwargs["db"] == "db-b"
    assert factory.call_args.kwargs["username"] == "reader-b"
    assert gateway.create_disciplinary_action.call_args.kwargs["company_id"] == 7
    gateway.read_disciplinary_action.assert_called_once_with(97, company_id=7)


def test_named_incomplete_profile_is_not_filled_from_default(connections):
    _, path, calls = connections
    saved = json.loads(path.read_text())
    del saved["connections"]["second"]["api_key"]
    path.write_text(json.dumps(saved))
    with pytest.raises(FahasSecurityError):
        read_records("hr.employee", [15], connection_id="second")
    assert calls == []


def test_legacy_chat_does_not_redirect_rejected_tool_to_default(connections, monkeypatch):
    from unittest.mock import Mock

    provider = Mock()
    provider.call.side_effect = [
        {"tool_calls": [{"function": {"name": "read_records", "arguments":
                                     {"ids": [15], "model": "hr.employee", "connection_id": "second"}}}]},
        {"content": "Rejected safely", "provider": "test"},
    ]
    monkeypatch.setattr("agents.llm_provider.get_llm_provider", lambda: provider)
    monkeypatch.setattr(chat, "audit_log_access", lambda *args, **kwargs: None)
    app = FastAPI()
    app.include_router(chat.router)
    r = TestClient(app).post("/api/chat", headers={"X-API-Key": "unit-test-write-token"},
                             json={"message": "Synthetic", "thread_id": "scope-legacy"})
    assert r.status_code == 200
    assert connections[2] == []


def test_list_connections_labels_the_pinned_connection(connections):
    with config.use_odoo_scope(config.resolve_odoo_connection("second")):
        listed = list_connections()
    assert listed[0]["connection_id"] == "second"
    assert listed[0]["database"] == "db-b"
