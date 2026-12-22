"""I1 contracts through the qualified Web count and tool boundaries."""
from contextlib import contextmanager
from dataclasses import replace
from threading import Event
from uuid import uuid4
from xmlrpc.client import Fault

import pytest

from count_evidence import count_task, record_count
from execution_control import ExecutionStopped, execution_scope
from odoo_config_manager import OdooExecutionScope, use_odoo_scope
from seraj_session_manager import use_session_owner
from tests.test_seraj_runtime_reliability import T2, T3, chat, event, turn


def test_web_count_reports_verified_zero_without_model_or_extra_rpc(chat):
    client, _, _, calls, model = chat
    result = turn(client, "Count departments in the current company.", uuid4().hex).json()
    proof = result["operation"]["runtime_outcome"]
    assert proof["run_id"] == result["operation_id"]
    assert proof["status"] == "completed"
    assert proof["verified_deliverables"] == 1 and proof["missing_deliverables"] == 0
    assert "| 0 |" in result["response"]
    assert len(calls) == 1
    model.assert_not_called()
    assert event(result, "runtime_outcome") == [proof]


@pytest.mark.parametrize(("query", "status", "value"), [
    (T2, "denied", Fault(4, "synthetic access denied")),
    (T2, "failed", "not an integer"),
    ("Count active employees and summarize payroll.", "partial", 0),
])
def test_web_count_retains_compatible_status_and_classifies_evidence(chat, query, status, value):
    client, _, counts, _, model = chat
    counts["hr.employee"] = value
    result = turn(client, query, uuid4().hex).json()
    assert result["operation"]["runtime_outcome"]["status"] == status
    assert result["operation"]["status"] == ("inconclusive" if status == "partial" else "failed")
    model.assert_not_called()


def test_web_terminal_projection_rejects_late_status_writes(chat):
    from agent_events_service import get_events_service

    client, _, _, _, _ = chat
    result = turn(client, T2, uuid4().hex).json()
    operation = result["operation_id"]
    events = get_events_service()
    events.update_operation_status(operation, "failed")
    events.emit_event(operation, event_type="late_result", status="completed", description_ar="synthetic late result")
    assert events.get_operation(operation)["runtime_outcome"] == result["operation"]["runtime_outcome"]
    assert events.get_operation(operation)["status"] == "completed"
    assert not event({"operation": events.get_operation(operation)}, "late_result")


def test_web_admission_and_events_do_not_disclose_authority_or_raw_input(chat):
    client, _, _, calls, model = chat
    result = turn(client, T2, uuid4().hex).json()
    assert result["operation"]["runtime_outcome"]["version"] == 1
    assert set(event(result, "runtime_outcome")[0]) == {
        "version", "run_id", "status", "verified_deliverables", "missing_deliverables", "evidence_refs",
    }
    assert len(result["operation"]["runtime_outcome"]["evidence_refs"]) == 1
    model.assert_not_called()
    prior_calls = len(calls)
    denied = client.post("/api/seraj/chat", headers={"X-API-Key": "synthetic-invalid"}, json={"message": T2})
    assert denied.status_code == 401 and len(calls) == prior_calls


@contextmanager
def scoped_run(objective=T2):
    from count_run import admit_web_run
    from seraj_turn_policy import count_request

    scope = OdooExecutionScope("default", {"url": "https://fixture.invalid", "db": "fixture",
                                         "username": "fixture", "api_key": "synthetic-unused"}, 15)
    with execution_scope("op_test_i1") as control, use_odoo_scope(scope), use_session_owner("web:fixture"):
        run = admit_web_run(control, "op_test_i1", "chat_fixture", objective)
        run.begin(count_request(objective), objective)
        yield run, scope


def task_for(run, scope, invocation="attempt_one"):
    from fahas_service import FahasAgent

    domain, context = FahasAgent.count_query("hr.employee", [["active", "=", True]], scope.company_id)
    return count_task(run.run_id, invocation, run.authority.session, "hr.employee", scope.company_id, domain, context)


def test_trusted_registry_correlates_one_invocation_and_preserves_zero(monkeypatch):
    from agents.tool_registry import ToolDefinition, ToolRegistry

    called = []

    def count_handler(model, domain):
        called.append(model)
        from fahas_service import FahasAgent

        domain, context = FahasAgent.count_query(model, domain, 15)
        record_count(model, "search_count", 15, domain, context, 0)
        return {"model": model, "company_id": 15, "domain": domain, "context": context, "count": 0}

    registry = ToolRegistry()
    registry.register_tool(ToolDefinition(
        name="count_records", description="synthetic", function=count_handler,
        parameters={"type": "object", "properties": {"model": {"type": "string"}, "domain": {"type": "array"}},
                    "required": ["model", "domain"]},
    ))
    with scoped_run() as (run, scope):
        task = task_for(run, scope)

        def invoke():
            return registry.execute_tool("count_records", "seraj", {"model": "hr.employee", "domain": [["active", "=", True]]},
                                         read_only=True)

        with pytest.raises(PermissionError):
            invoke()
        raw, count = run.count("hr.employee", task, invoke)
        assert count == 0 and called == ["hr.employee"]
        assert run.receipts["hr.employee"].invocation_id == task.task_id
        with pytest.raises(PermissionError):
            run.count("hr.employee", task, invoke)
        assert run.finish().status == "completed"
        assert called == ["hr.employee"]


@pytest.mark.parametrize("mutation", ["session", "company", "connection", "account", "expiry", "revision", "owner", "operations"])
def test_authority_validation_fails_closed(mutation):
    with scoped_run() as (run, scope):
        grant = run.authority
        from count_run import scope_key

        replacements = {
            "session": {"session": "other"},
            "company": {"scope": scope_key(replace(scope, company_id=16))},
            "connection": {"scope": scope_key(replace(scope, connection_id="other"))},
            "account": {"scope": scope_key(replace(scope, config={**scope.config, "username": "other"}))},
            "expiry": {"expires_at": 0},
            "revision": {"policy_revision": 0},
            "owner": {"principal": "web:other"},
            "operations": {"operations": frozenset({"write_records"})},
        }
        changed = replace(grant, **replacements[mutation])
        with pytest.raises(PermissionError):
            run.validate(changed)


def test_terminal_uncertainty_has_priority_and_snapshot_is_immutable():
    with scoped_run() as (run, _):
        with pytest.raises(ExecutionStopped) as caught:
            with run.control.admission(write=True):
                run.control.stop()
        first = run.finish(stopped=caught.value)
        assert first.status == "inconclusive"
        assert run.finish() is first


def test_deadline_blocks_dispatch_without_marking_completed(monkeypatch):
    import count_run

    with scoped_run() as (run, scope):
        monkeypatch.setattr(count_run, "monotonic", lambda: run.authority.expires_at)
        called = Event()
        with pytest.raises(ExecutionStopped) as stopped:
            run.count("hr.employee", task_for(run, scope), called.set)
        assert not called.is_set()
        assert run.finish(stopped=stopped.value).status == "timed_out"


def test_stopped_read_retains_verified_partial_using_web_path(chat, monkeypatch):
    from agents.tool_registry import ToolRegistry
    from execution_control import current_execution

    client, _, _, calls, llm = chat
    execute = ToolRegistry.execute_tool

    def stop_on_second(self, name, role, arguments, **kwargs):
        if arguments.get("model") == "hr.department":
            current_execution().stop()
        return execute(self, name, role, arguments, **kwargs)

    monkeypatch.setattr(ToolRegistry, "execute_tool", stop_on_second)
    result = turn(client, T3, uuid4().hex).json()
    assert result["status"] == "cancelled"
    proof = result["operation"]["runtime_outcome"]
    assert proof["status"] == "cancelled" and proof["verified_deliverables"] == 1
    assert len(calls) == 1
    llm.assert_not_called()


@pytest.mark.parametrize("invalid", ["input", "effect", "authority_field"])
def test_invalid_proposal_never_reaches_registry_handler(invalid):
    from agents.tool_registry import ToolDefinition, ToolRegistry

    calls = []

    def handler(model, domain=None, **extras):
        calls.append(model)
        return {}

    registry = ToolRegistry()
    registry.register_tool(ToolDefinition(
        name="count_records", description="synthetic", function=handler,
        parameters={"type": "object", "additionalProperties": True, "properties": {
            "model": {"type": "string"}, "domain": {"type": "array"},
        }},
        is_read_only=invalid != "effect",
    ))
    with scoped_run() as (run, scope):
        args = {"model": "hr.employee", "domain": [["active", "=", True]]}
        if invalid == "input":
            args["domain"] = [["active", "=", False]]
        if invalid == "authority_field":
            args["authority_ref"] = "synthetic-forgery"
        with pytest.raises(PermissionError):
            run.count("hr.employee", task_for(run, scope),
                      lambda: registry.execute_tool("count_records", "seraj", args))
        assert calls == []
        assert run.finish().verified_deliverables == 0


def test_other_web_owner_cannot_read_count_summary(chat):
    from fastapi.testclient import TestClient

    from tests.conftest import TEST_WRITE_TOKEN
    from web_service import app

    client, _, _, _, _ = chat
    operation = turn(client, T2, uuid4().hex).json()["operation_id"]
    with TestClient(app, headers={"X-API-Key": TEST_WRITE_TOKEN}) as other:
        # Establish a signed owner unrelated to the operation.
        assert turn(other, T2, uuid4().hex).status_code == 200
        assert other.get(f"/api/agents/operations/{operation}").status_code == 404


def test_cancellation_while_waiting_preserves_no_unverified_count(chat, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    client, rpc, _, calls, _ = chat
    oid = "op_" + uuid4().hex
    # Set the browser session first. The new operation will block in the same scoped fixture.
    assert turn(client, T2, uuid4().hex).status_code == 200
    calls.clear()
    started = Event()
    release = Event()
    before = rpc.execute_kw

    def blocked(db, uid, key, model, method, args, options):
        if method == "search_count":
            started.set()
            assert release.wait(4)
        return before(db, uid, key, model, method, args, options)

    monkeypatch.setattr(rpc, "execute_kw", blocked)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(client.post, "/api/seraj/chat",
                              json={"message": T3, "company_id": 15, "operation_id": oid})
        try:
            assert started.wait(4)
            result = client.post(f"/api/seraj/cancel/{oid}")
            assert result.status_code == 200 and result.json()["execution_status"] == "cancelled"
            data = pending.result(timeout=4).json()
            assert data["operation"]["runtime_outcome"]["verified_deliverables"] == 0
        finally:
            release.set()
    final = client.get(f"/api/agents/operations/{oid}").json()
    assert final["operation"]["runtime_outcome"]["status"] == "cancelled"
    assert not any(model != "hr.employee" for model, _, _ in calls)



@pytest.mark.parametrize(("model", "filters", "archived"), [
    ("hr.department", [], False),
    ("hr.employee", [["active", "=", False]], False),
    ("hr.employee", [["active", "=", True], ["id", "=", 12]], False),
    ("hr.employee", [], True),
])
def test_valid_rpc_evidence_cannot_satisfy_a_different_count_requirement(model, filters, archived):
    from fahas_service import FahasAgent

    with scoped_run() as (run, scope):
        domain, context = FahasAgent.count_query(model, filters, scope.company_id, archived)
        task = count_task(run.run_id, "wrong_query", run.authority.session, model, scope.company_id, domain, context)
        calls = []

        def invoke():
            run.authorize_tool("count_records", "seraj", True, False,
                               {"model": model, "domain": filters, "include_archived": archived})
            calls.append(model)
            record_count(model, task.operation, scope.company_id, domain, context, 18)
            return {"model": model, "company_id": scope.company_id, "domain": domain, "context": context, "count": 18}

        with pytest.raises(PermissionError):
            run.count("hr.employee", task, invoke)
        assert calls == [] and not run.receipts
        assert run.finish().status == "failed"


def test_near_run_deadline_caps_a_fresh_tool_wait_and_rpc_admission(monkeypatch):
    import execution_control

    with scoped_run() as (run, _):
        expires = run.authority.expires_at
        monkeypatch.setattr(execution_control, "monotonic", lambda: expires - 1)
        with run.control.tool_budget(60) as wait_until:
            assert wait_until == expires
        monkeypatch.setattr(execution_control, "monotonic", lambda: expires)
        with pytest.raises(ExecutionStopped) as caught:
            with run.control.admission():
                pytest.fail("expired run admitted an RPC")
        assert caught.value.reason == "timeout"


@pytest.mark.parametrize("company", [15, None])
def test_web_count_activation_requires_trusted_positive_company(chat, company):
    client, _, _, calls, model = chat
    chat_id = uuid4().hex
    first = turn(client, T2, chat_id, company=company).json()
    if company is None:
        assert first["company_id"] is None
        assert "runtime_outcome" not in first["operation"]
        assert first["operation"]["status"] == "waiting_clarification"
        assert not calls
    else:
        second = turn(client, T2, chat_id, company=None).json()
        assert first["company_id"] == second["company_id"] == 15
        assert first["operation"]["runtime_outcome"]["status"] == "completed"
        assert second["operation"]["runtime_outcome"]["status"] == "completed"
        assert len(calls) == 2
    model.assert_not_called()


@pytest.mark.parametrize("kind", ["other_receipt", "unsupported", "operation", "aggregation"])
def test_required_count_cannot_be_completed_with_incompatible_proof(kind):
    with scoped_run("Count active employees and summarize payroll.") as (run, scope):
        task = task_for(run, scope)
        if kind in ("operation", "aggregation"):
            task = replace(task, **{kind: "unsupported"})
        calls = []

        def invoke():
            run.authorize_tool("count_records", "seraj", True, False,
                               {"model": "hr.employee", "domain": [["active", "=", True]]})
            calls.append("read")
            import json

            domain, context = json.loads(task.domain), json.loads(task.context)
            record_count("hr.department", "search_count", scope.company_id, domain, context, 0)
            return {"model": task.model, "company_id": scope.company_id, "domain": domain, "context": context, "count": 0}

        if kind == "other_receipt":
            _, value = run.count("hr.employee", task, invoke)
            assert value is None and calls == ["read"]
        else:
            key = "unresolved_deliverable" if kind == "unsupported" else "hr.employee"
            with pytest.raises(PermissionError):
                run.count(key, task, invoke)
            assert not calls
        assert not run.receipts and run.finish().verified_deliverables == 0


def test_web_complete_compound_uses_independent_receipts_including_zero(chat):
    client, _, _, calls, model = chat
    result = turn(client, T3, uuid4().hex).json()
    assert result["operation"]["runtime_outcome"]["status"] == "completed"
    assert result["operation"]["runtime_outcome"]["verified_deliverables"] == 3
    assert all(f"| {value} |" in result["response"] for value in (47, 0, 23))
    assert [entry[0] for entry in calls] == ["hr.employee", "hr.department", "hr.job"]
    model.assert_not_called()


def test_web_model_driven_reads_and_approval_preview_stay_on_existing_paths(chat):
    from tests.test_seraj_acceptance_remediation import count_call

    client, rpc, _, calls, model = chat
    rpc.overrides["hr.employee", "search_read"] = [
        {"id": 147, "name": "Synthetic subject", "company_id": [15, "Synthetic company"], "active": True},
    ]
    model.side_effect = [
        {"tool_calls": [count_call("hr.employee", [["active", "=", True]])]},
        {"content": "Synthetic answer."},
    ]
    model_driven = turn(client, "Please report the previously discussed staffing metric.", uuid4().hex).json()
    assert model.call_count == 2 and len(calls) == 1
    assert model_driven["response"] == "Synthetic answer."
    assert "runtime_outcome" not in model_driven["operation"]

    chat_id = uuid4().hex
    initial = turn(client, "احذف الموظف رقم 147", chat_id).json()
    choice = {"id": initial["pending_clarification"]["clarification_id"], "action": "archive"}
    preview = turn(client, "أرشفة", chat_id, choice=choice).json()
    assert preview["operation"]["status"] == "waiting_approval"
    assert all("runtime_outcome" not in data["operation"] for data in (initial, preview))
    assert rpc.writes == []


def test_await_returns_at_run_deadline_without_claiming_worker_termination(monkeypatch):
    import asyncio
    import json
    import execution_control

    async def scenario():
        with scoped_run(T3) as (run, scope):
            deadline = run.authority.expires_at
            now = [deadline - 1]
            monkeypatch.setattr(execution_control, "monotonic", lambda: now[0])
            loop = asyncio.get_running_loop()
            in_flight = asyncio.Event()
            continue_rpc = Event()
            thread_exited = asyncio.Event()
            real_wait = asyncio.wait

            def count_value(model, filters, value, *, block=False):
                from fahas_service import FahasAgent

                domain, context = FahasAgent.count_query(model, filters, scope.company_id)
                task = count_task(run.run_id, model, run.authority.session, model, scope.company_id, domain, context)

                def invoke():
                    run.authorize_tool("count_records", "seraj", True, False, {"model": model, "domain": filters})
                    if block:
                        with run.control.admission():
                            loop.call_soon_threadsafe(in_flight.set)
                            assert continue_rpc.wait(5)
                    record_count(model, "search_count", scope.company_id, domain, context, value)
                    return {"model": model, "company_id": scope.company_id, "domain": json.loads(task.domain),
                            "context": context, "count": value}

                return run.count(model, task, invoke)

            def work():
                try:
                    assert count_value("hr.employee", [["active", "=", True]], 0)[1] == 0
                    count_value("hr.department", [], 88, block=True)
                finally:
                    loop.call_soon_threadsafe(thread_exited.set)

            async def reach_deadline(pending, *, timeout=None, return_when):
                if timeout is None:
                    return await real_wait(pending, return_when=return_when)
                assert timeout == 1
                await asyncio.wait_for(in_flight.wait(), timeout=5)
                now[0] = deadline
                return set(), set(pending)

            monkeypatch.setattr(asyncio, "wait", reach_deadline)
            try:
                with pytest.raises(ExecutionStopped) as caught:
                    await execution_control.await_execution(run.control, work, candidate_deadline=deadline)
                assert caught.value.reason == "timeout"
                assert not thread_exited.is_set()
                snapshot = run.finish(stopped=caught.value)
                assert snapshot.status == "timed_out" and snapshot.verified_deliverables == 1
                assert set(run.receipts) == {"hr.employee"} and run.receipts["hr.employee"].value == 0
            finally:
                continue_rpc.set()
                await asyncio.wait_for(thread_exited.wait(), timeout=5)
            assert run.finish() is snapshot and "hr.department" not in run.receipts

    asyncio.run(scenario())
