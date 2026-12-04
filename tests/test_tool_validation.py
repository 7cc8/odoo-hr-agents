from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agents.tool_registry import InvalidToolArguments, ToolDefinition, ToolNotFound, ToolRegistry, tool_result_status
from api.routers.chat import router
from odoo_config_manager import OdooExecutionScope, use_odoo_scope
from seraj_llm_service import SerajLLMService
from seraj_session_manager import ConversationSession


def register(registry, name, function, properties=None, required=(), **policy):
    registry.register_tool(ToolDefinition(name, name, function, {
        "type": "object", "properties": properties or {}, "required": list(required),
    }, **policy))


def tool_call(name, arguments):
    return {"tool_calls": [{"id": "fixture-call", "function": {"name": name, "arguments": arguments}}]}


@pytest.fixture
def registry(monkeypatch):
    registry = ToolRegistry()
    monkeypatch.setattr(ToolRegistry, "_instance", registry)
    return registry


@pytest.fixture
def sink(registry):
    handler = Mock()
    register(registry, "fixture_tool", handler, {
        "age": {"type": "integer", "minimum": 1, "maximum": 100},
        "mode": {"enum": ["read"], "default": "read"},
        "optional": {"type": ["string", "null"]},
        "fields": {"type": "object", "additionalProperties": False, "required": ["ids"], "properties": {
            "ids": {"type": "array", "items": {"type": "integer"}},
        }},
    }, ("age", "fields"))
    return handler


@pytest.mark.parametrize("args", [
    "{malformed", "", "[]", "null", '{"age":1,"age":2}', '{"age":NaN}',
    {}, {"age": True}, {"age": 1.0}, {"age": "3"}, {"age": 0}, {"age": 101},
    {"age": 1, "fields": {"ids": [1]}, "mode": "write"},
    {"age": 1, "fields": {"ids": [1]}, "hidden": "value"},
    {"age": 1, "fields": {"ids": [None]}},
    {"age": 1, "fields": {"ids": ["1"]}},
    {"age": 1, "fields": {"ids": [1], "hidden": True}},
    {"age": None, "fields": {"ids": [1]}},
])
def test_schema_rejection_is_before_execution(registry, sink, args):
    with pytest.raises(InvalidToolArguments):
        registry.execute_tool("fixture_tool", "seraj", args)
    sink.assert_not_called()


def test_valid_input_and_defaults_are_deterministic(registry, sink):
    registry.execute_tool("fixture_tool", "seraj", '{"age":25,"fields":{"ids":[1]},"optional":null}')
    sink.assert_called_once_with(age=25, fields={"ids": [1]}, optional=None, mode="read")
    probe = Mock(return_value=[])
    register(registry, "list_companies", probe)
    assert registry.execute_tool("list_companies", "seraj", {}) == []
    probe.assert_called_once_with()
    assert tool_result_status("list_companies", []) == "empty_result"
    assert tool_result_status("diagnose", {}) == "success"
    with pytest.raises(ToolNotFound):
        registry.execute_tool("missing", "seraj", {})


def test_direct_invocation_cannot_override_scope_or_approval(registry):
    handler = Mock()
    register(registry, "fixture_tool", handler, {
        "connection_id": {"type": "string"}, "company_id": {"type": "integer"},
        "session_owner": {"type": "string"},
    }, allowed_agents={"seraj"})
    scope = OdooExecutionScope("trusted", {"db": "synthetic"}, 7)
    with use_odoo_scope(scope):
        for arguments in ({"connection_id": "other"}, {"company_id": 9}, {"session_owner": "someone"}):
            with pytest.raises(PermissionError):
                registry.execute_tool("fixture_tool", "seraj", arguments)
        with pytest.raises(PermissionError):
            registry.execute_tool("fixture_tool", "mudaqqiq", {})
        handler.assert_not_called()
        registry.execute_tool("fixture_tool", "seraj", {})
    handler.assert_called_once_with(connection_id="trusted", company_id=7)


def run_seraj(monkeypatch, calls, legacy, expected_status):
    service = SerajLLMService()
    monkeypatch.setattr(service.fahas, "execute_query_task", legacy)
    response = iter([calls, {"content": "انتهت الجولة."}])
    model = Mock(side_effect=lambda **_: next(response))
    monkeypatch.setattr(service, "_call_llm", model)
    answer = service._run_tool_calling_loop("fixture", [], ConversationSession(chat_id="synthetic"), "أكمل")
    if expected_status in {"success", "empty_result"}:
        assert answer == "انتهت الجولة." and service.last_task_status is None
    else:
        assert answer and answer != "انتهت الجولة."
        assert service.last_task_status == "failed"
    tool_message = model.call_args.kwargs["messages"][-1]["content"]
    assert expected_status in tool_message
    return tool_message


@pytest.mark.parametrize(("returned", "exception", "status"), [
    ({"records": []}, None, "empty_result"),
    ({"records": [{"id": 1}]}, None, "success"),
    (None, ConnectionError("synthetic"), "service_unavailable"),
    (None, RuntimeError("synthetic"), "execution_failure"),
    (None, PermissionError("synthetic"), "permission_denied"),
    ({"status": "permission_denied", "records": []}, None, "permission_denied"),
    (None, None, "execution_failure"),
])
def test_seraj_result_status_never_replays_existing_invocation(registry, monkeypatch, returned, exception, status):
    tool = Mock(return_value=returned, side_effect=exception)
    legacy = Mock()
    register(registry, "search_records", tool, {"model": {"type": "string"}}, ("model",))
    run_seraj(monkeypatch, tool_call("search_records", {"model": "hr.employee"}), legacy, status)
    tool.assert_called_once_with(model="hr.employee")
    legacy.assert_not_called()


def test_seraj_legacy_only_for_missing_valid_known_reads(registry, monkeypatch):
    legacy = Mock(return_value={"count": 1})
    for name, args, status in [
        ("unknown", {}, "tool_not_found"),
        ("count_records", {}, "invalid_arguments"),
        ("count_records", {"model": "hr.employee", "connection_id": "other"}, "permission_denied"),
        ("count_records", {"model": "hr.employee"}, "success"),
    ]:
        run_seraj(monkeypatch, tool_call(name, args), legacy, status)
    legacy.assert_called_once_with("count_records", {"model": "hr.employee", "connection_id": "default"})


def test_no_fallback_when_denied_even_if_model_repeats_the_call(registry, monkeypatch):
    tool = Mock()
    legacy = Mock()
    register(registry, "count_records", tool, allowed_agents={"fahas"})
    denied = tool_call("count_records", {})["tool_calls"]
    run_seraj(monkeypatch, {"tool_calls": denied * 2}, legacy, "permission_denied")
    tool.assert_not_called()
    legacy.assert_not_called()


def test_approved_write_failure_cannot_dispatch_legacy_retry(registry):
    write = Mock(side_effect=TimeoutError("outcome unknown"))
    fallback = Mock()
    register(registry, "write_fixture", write, requires_approval=True, is_read_only=False, allowed_agents={"katib"})
    with pytest.raises(PermissionError):
        registry.execute_tool("write_fixture", "katib", {}, read_only=True, legacy_reader=fallback)
    with pytest.raises(TimeoutError):
        registry.execute_tool("write_fixture", "katib", {}, approved=True, legacy_reader=fallback)
    write.assert_called_once_with()
    fallback.assert_not_called()


def test_standalone_chat_passes_raw_arguments_to_same_guard(registry, monkeypatch):
    handler = Mock(return_value=[])
    register(registry, "list_companies", handler)
    scope = OdooExecutionScope("default", {"db": "synthetic"}, 7)
    monkeypatch.setattr("api.routers.chat.verified_odoo_scope", lambda *_: scope)
    calls = tool_call("list_companies", "{broken")["tool_calls"] + tool_call("list_companies", "{}")["tool_calls"]
    provider = Mock(provider="synthetic")
    provider.call.side_effect = [{"tool_calls": calls}, {"content": "تم"}]
    monkeypatch.setattr("agents.llm_provider.get_llm_provider", lambda: provider)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app, headers={"X-API-Key": "unit-test-write-token"})
    result = client.post("/api/chat", json={"message": "synthetic"})
    assert result.status_code == 200
    messages = provider.call.call_args.kwargs["messages"]
    assert "invalid_arguments" in messages[-2]["content"]
    assert "empty_result" in messages[-1]["content"]
    handler.assert_called_once_with()


def test_fahas_handoff_does_not_override_registry_policy(registry):
    from agents.base_agent import AgentPlan
    from agents.fahas_agent import FahasAgent

    tool = Mock()
    register(registry, "count_records", tool, allowed_agents={"seraj"})
    agent = FahasAgent()
    agent.fahas_service = Mock()
    plan = AgentPlan(plan_id="synthetic")
    plan.add_step({"action": "query", "task_type": "count_records", "params": {}})
    result = agent.execute(plan)
    assert result["status"] == "error"
    assert result["steps_executed"][0]["tool_status"] == "permission_denied"
    tool.assert_not_called()
    agent.fahas_service.execute_query_task.assert_not_called()

@pytest.mark.parametrize("provider_failure", [None, {"content": ""}, "  ", RuntimeError("synthetic")])
def test_provider_loss_after_denial_is_not_an_outer_fallback_signal(registry, monkeypatch, provider_failure):
    blocked = Mock()
    legacy = Mock()
    register(registry, "count_records", blocked, allowed_agents={"fahas"})
    service = SerajLLMService()
    monkeypatch.setattr(service.fahas, "execute_query_task", legacy)
    monkeypatch.setattr(service, "_call_llm", Mock(side_effect=[tool_call("count_records", {}), provider_failure]))
    result = service._run_tool_calling_loop("fixture", [], ConversationSession(chat_id="synthetic"), "أكمل")
    assert result and "رفض أمني" in result
    blocked.assert_not_called()
    legacy.assert_not_called()


def test_registered_signatures_accept_the_declared_contracts(registry):
    from inspect import signature

    from agents.code_sandbox import register_sandbox_tool
    from agents.tool_registry import register_all_tools

    register_all_tools()
    register_sandbox_tool()
    assert {"get_jobs", "get_departments", "inspect_employee", "inspect_references", "count_records"} <= registry.tools.keys()
    for name, tool in registry.tools.items():
        properties = tool.parameters.get("properties", {})
        required = tool.parameters.get("required", [])
        parameters = signature(tool.function)
        try:
            parameters.bind(**dict.fromkeys(properties))
            parameters.bind(**dict.fromkeys(required))
        except TypeError as exc:
            pytest.fail(f"{name} schema/signature mismatch: {exc}")


def test_get_jobs_uses_real_registered_signature_and_scoped_company(registry, monkeypatch):
    from agents.tool_registry import register_fahas_query_tools
    from fahas_service import FahasAgent

    fahas = FahasAgent()
    repo = Mock()
    repo.get_company_ids.return_value = [7, 9]
    repo.get_jobs.return_value = [{"id": 19}]
    monkeypatch.setattr("fahas_service.get_fahas_agent", lambda: fahas)
    monkeypatch.setattr(fahas, "get_repository", Mock(return_value=repo))
    register_fahas_query_tools()
    assert registry.execute_tool("get_jobs", "seraj", {}) == [{"id": 19}]
    repo.get_jobs.assert_called_once_with(company_ids=None)
    repo.get_jobs.reset_mock()
    with use_odoo_scope(OdooExecutionScope("trusted", {"db": "synthetic"}, 7)):
        assert registry.execute_tool("get_jobs", "seraj", {}) == [{"id": 19}]
        repo.get_jobs.assert_called_once_with(company_ids=[7])
        with pytest.raises(PermissionError):
            registry.execute_tool("get_jobs", "seraj", {"company_id": 9})
        repo.get_jobs.assert_called_once_with(company_ids=[7])
    fahas.get_jobs([9])
    assert repo.get_jobs.call_args.kwargs == {"company_ids": [9]}


@pytest.mark.parametrize(("primary", "secondary", "status", "verdict"), [
    (0, {"count": 0}, "success", True),
    (1, {"count": 0}, "success", False),
    (2, {"count": 5}, "success", True),
    (2, {"status": "permission_denied", "count": 0}, "permission_denied", None),
    (2, {"status": "service_unavailable"}, "service_unavailable", None),
    (2, None, "execution_failure", None),
    (2, RuntimeError("fixture"), "execution_failure", None),
    (2, {"count": False}, "execution_failure", None),
    (2, {}, "execution_failure", None),
])
def test_fahas_consistency_requires_two_confirmed_counts(registry, primary, secondary, status, verdict):
    from agents.base_agent import AgentPlan, create_agent_goal
    from agents.fahas_agent import FahasAgent

    count = Mock(side_effect=[{"count": primary, "company_id": 7}, secondary])
    register(registry, "count_records", count, {
        "model": {"type": "string"}, "company_id": {"type": "integer"},
    }, ("model",))
    plan = AgentPlan(plan_id="verify")
    plan.add_step({"action": "query", "task_type": "count_records",
                   "params": {"model": "hr.employee", "company_id": 7}})
    plan.add_step({"action": "verify_consistency", "model": "hr.employee"})
    agent = FahasAgent()
    result = agent.execute(plan)
    reflection = agent.reflect(create_agent_goal("synthetic count"), plan, result)
    check = result["consistency_check"]
    assert check["is_consistent"] is verdict
    if verdict is None:
        assert check["tool_status"] == status
        assert "total_count" not in check
    else:
        assert check["total_count"] == secondary["count"]
    assert result["data"] == {"count": primary, "company_id": 7}
    assert result["steps_executed"][0]["status"] == "success"
    assert result["status"] == ("success" if verdict is True else "failed")
    assert plan.steps[1]["status"] == ("completed" if verdict is True else "failed")
    assert result["steps_executed"][1]["status"] == ("success" if verdict is True else "failed")
    assert reflection.success is (verdict is True)
    assert not reflection.should_retry
    assert reflection.retry_strategy is None
    if verdict is not True:
        assert reflection.confidence == 0.0
        assert (check.get("error") or check["message"]) in reflection.issues
    assert count.call_count == 2


@pytest.mark.parametrize(("failure", "expected"), [
    ("false_authentication", "permission_denied"),
    ("forbidden", "permission_denied"),
    ("rpc_access_denied", "permission_denied"),
    ("rpc_access_error", "permission_denied"),
    ("offline", "service_unavailable"),
    ("protocol_failure", "execution_failure"),
    ("unexpected_failure", "execution_failure"),
])
def test_list_connections_preserves_gateway_failure_class(registry, monkeypatch, failure, expected):
    from xmlrpc.client import Fault, ProtocolError

    from fahas_service import FahasAgent
    from odoo_readonly_repository import OdooReadonlyRepository

    scope = OdooExecutionScope("trusted", {
        "url": "https://synthetic.invalid", "db": "synthetic", "username": "tester", "api_key": "fixture",
    }, 7)
    rpc = Mock()
    if failure == "false_authentication":
        rpc.authenticate.return_value = False
    else:
        rpc.authenticate.side_effect = {
            "forbidden": ProtocolError(scope.config["url"], 403, "fixture", {}),
            "rpc_access_denied": Fault(3, "fixture"),
            "rpc_access_error": Fault(4, "fixture"),
            "offline": ConnectionError("fixture"),
            "protocol_failure": ProtocolError(scope.config["url"], 400, "fixture", {}),
            "unexpected_failure": RuntimeError("fixture"),
        }[failure]
    monkeypatch.setattr("odoo_readonly_repository.xmlrpc.client.ServerProxy", Mock(return_value=rpc))
    fahas = FahasAgent()

    def open_repository(_=None):
        repo = OdooReadonlyRepository(**scope.config)
        repo.connect()
        return repo

    monkeypatch.setattr(fahas, "get_repository", open_repository)
    register(registry, "list_connections", fahas.list_connections)
    with use_odoo_scope(scope):
        result = registry.execute_tool("list_connections", "seraj", {})
    assert result[0]["state"] == "error"
    assert result[0]["status"] == expected
    assert "fixture" not in result[0]["error"]
    if expected == "permission_denied":
        assert ("بيانات المصادقة" in result[0]["error"]) == (
            failure in {"false_authentication", "rpc_access_denied"}
        )
    assert tool_result_status("list_connections", result) == expected
    rpc.authenticate.assert_called_once()


def test_preferred_reader_is_authorized_and_selected_before_execution(registry, monkeypatch):
    from fahas_service import FahasAgent

    scope = OdooExecutionScope("trusted", {"db": "synthetic"}, 7)
    registered = Mock()
    register(registry, "inspect_references", registered, {
        "company_val": {"type": "string"}, "department_val": {"type": "string"}, "job_val": {"type": "string"},
        "connection_id": {"type": "string"},
    }, allowed_agents={"seraj"})
    custom = FahasAgent()
    implementation = Mock(return_value={"company_exists": True})
    monkeypatch.setattr(custom, "inspect_references", implementation)
    reader = Mock(wraps=custom.execute_query_task)
    options = {"read_only": True, "prefer_legacy": True, "legacy_reader": reader}
    with use_odoo_scope(scope):
        for agent, args, error in [
            ("fahas", {}, PermissionError),
            ("seraj", {"connection_id": "outside"}, PermissionError),
            ("seraj", {"job_val": []}, InvalidToolArguments),
        ]:
            with pytest.raises(error):
                registry.execute_tool("inspect_references", agent, args, **options)
        reader.assert_not_called()
        assert registry.execute_tool("inspect_references", "seraj", {
            "company_val": "Fixture Co", "department_val": "Fixture Dept", "job_val": "Fixture Job",
        }, **options) == {"company_exists": True}
        implementation.assert_called_once_with(
            company_val="Fixture Co", department_val="Fixture Dept", job_val="Fixture Job", connection_id="trusted",
        )
        implementation.side_effect = ConnectionError("fixture")
        with pytest.raises(ConnectionError):
            registry.execute_tool("inspect_references", "seraj", {}, **options)
    assert reader.call_count == 2
    registered.assert_not_called()


def test_preferred_reader_cannot_skip_signature_check(registry):
    fallback = Mock()
    register(registry, "count_records", lambda model: {"count": 1}, {
        "model": {"type": "string"}, "company_id": {"type": "integer"},
    }, ("model",))
    with pytest.raises(InvalidToolArguments):
        registry.execute_tool(
            "count_records", "seraj", {"model": "hr.employee", "company_id": 7},
            read_only=True, legacy_reader=fallback, prefer_legacy=True,
        )
    fallback.assert_not_called()

def test_fahas_run_stops_when_required_consistency_is_denied(registry):
    from agents.base_agent import create_agent_goal
    from agents.fahas_agent import FahasAgent

    count = Mock(side_effect=[
        {"count": 2, "company_id": 7}, {"status": "permission_denied"},
    ])
    register(registry, "count_records", count, {
        "model": {"type": "string"}, "company_id": {"type": "integer"},
    }, ("model",))
    agent = FahasAgent()
    agent.fahas_service = Mock()
    goal = create_agent_goal({
        "task_type": "count_records", "params": {"model": "hr.employee", "company_id": 7},
    })

    run = agent.run(goal)

    assert run["status"] == "failed"
    assert run["result"]["data"]["count"] == 2
    assert run["result"]["consistency_check"]["tool_status"] == "permission_denied"
    assert run["iterations"] == 1
    assert all(entry["event"] != "RETRY" for entry in run["trace"])
    assert count.call_count == 2
    agent.fahas_service.execute_query_task.assert_not_called()
