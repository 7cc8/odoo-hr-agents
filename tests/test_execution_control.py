from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from threading import Event
from unittest.mock import Mock

import pytest

from agent_runtime import AgentSpec, ToolOutcome, run_agent
from execution_control import ExecutionStopped, check_execution, execution_scope, external_call


SPEC = AgentSpec("fixture", [])


def tool_call():
    return {"tool_calls": [{"id": "step", "function": {"name": "fixture", "arguments": "{}"}}]}


@pytest.mark.parametrize("reply", ["direct", {"content": "structured"}])
@pytest.mark.parametrize("replacement", [None, "safe response", ""])
def test_guard_covers_direct_and_structured_results(reply, replacement):
    model = Mock(return_value=reply)
    guard = Mock(return_value=replacement)
    result = run_agent(SPEC, [], call_llm=model, execute_tool=Mock(), final_guard=guard)
    original = reply if isinstance(reply, str) else reply["content"]
    guard.assert_called_once_with(original, None)
    model.assert_called_once()
    assert result.answer == (original if replacement is None else replacement)


def test_guard_after_tool_failure_receives_the_partial_answer():
    model = Mock(side_effect=[tool_call(), "partial"])
    guard = Mock(return_value="checked")
    result = run_agent(SPEC, [], call_llm=model, execute_tool=lambda *_: ToolOutcome("error", "fixture"),
                       final_guard=guard)
    guard.assert_called_once_with("partial", "fixture")
    assert result.answer == "checked"


def test_cancel_before_work_and_operation_isolation():
    model = Mock(return_value="allowed")
    with execution_scope("cancelled-fixture") as control:
        control.stop()
        with pytest.raises(ExecutionStopped, match="توقف التنفيذ") as stopped:
            run_agent(SPEC, [], call_llm=model, execute_tool=Mock())
    assert stopped.value.status == "cancelled"
    model.assert_not_called()
    with execution_scope("independent-fixture"):
        assert run_agent(SPEC, [], call_llm=model, execute_tool=Mock()).answer == "allowed"


def test_queued_timeout_refuses_execution(monkeypatch):
    queued = Future()
    monkeypatch.setattr("agent_runtime._TOOL_POOL.submit", Mock(return_value=queued))
    tool = Mock()
    model = Mock(return_value=tool_call())
    spec = AgentSpec("fixture", [], tool_timeout_s=0)
    with pytest.raises(ExecutionStopped) as stop:
        run_agent(spec, [], call_llm=model, execute_tool=tool)
    assert stop.value.status == "failed"
    assert stop.value.reason == "timeout"
    assert queued.cancelled()
    tool.assert_not_called()
    model.assert_called_once()


@pytest.mark.parametrize(("remote", "reason", "expected"), [
    (False, "cancelled", "cancelled"),
    (True, "cancelled", "inconclusive"),
    (True, "timeout", "inconclusive"),
])
def test_stopped_worker_cannot_admit_another_call(remote, reason, expected):
    entered, release, exited = Event(), Event(), Event()
    sent = []

    def first():
        sent.append("first")
        entered.set()
        assert release.wait(5)

    def tool(*_):
        try:
            if remote:
                external_call(first, write=True)
            else:
                entered.set()
                assert release.wait(5)
                check_execution()
            external_call(sent.append, "second", write=True)
            return ToolOutcome("unreachable")
        finally:
            exited.set()

    model = Mock(return_value=tool_call())
    guard = Mock()
    with execution_scope("worker-fixture") as control, ThreadPoolExecutor(1) as pool:
        work = pool.submit(copy_context().run, lambda: run_agent(
            SPEC, [], call_llm=model, execute_tool=tool, final_guard=guard,
        ))
        try:
            assert entered.wait(5)
            assert control.stop(reason).status == expected
            with pytest.raises(ExecutionStopped) as stopped:
                work.result(4)
            assert stopped.value.write_dispatched is remote
            assert not exited.is_set()
        finally:
            release.set()
        assert exited.wait(5)
    assert sent == (["first"] if remote else [])
    model.assert_called_once()
    guard.assert_not_called()


def test_real_gateway_stops_between_calls_and_does_not_replay_write(monkeypatch):
    from odoo_write_gateway import OdooWriteGateway

    monkeypatch.setattr("odoo_write_gateway.ALLOWED_WRITE_DBS", {"fixture"})
    rpc = Mock()
    rpc.authenticate.return_value = 10
    models = Mock()
    with execution_scope("write-fixture") as control:
        gateway = OdooWriteGateway("https://fixture.invalid", "fixture", "user", "synthetic", common=rpc, models=models)

        def send_once(*args):
            control.stop()
            return True

        models.execute_kw.side_effect = send_once
        with pytest.raises(ExecutionStopped) as caught:
            gateway._call("write", [[1], {"active": True}])
        assert caught.value.status == "inconclusive"
        with pytest.raises(ExecutionStopped):
            gateway._call("read", [[1]])
    models.execute_kw.assert_called_once()


def test_scoped_xmlrpc_transport_never_retries_lost_response(monkeypatch):
    from http.client import RemoteDisconnected
    from execution_control import controlled_rpc_proxy

    constructor = Mock()
    monkeypatch.setattr("xmlrpc.client.ServerProxy", constructor)
    controlled_rpc_proxy("http://fixture.invalid")
    transport = constructor.call_args.kwargs["transport"]
    transport.single_request = Mock(side_effect=RemoteDisconnected())
    with execution_scope():
        with pytest.raises(RemoteDisconnected):
            transport.request("fixture.invalid", "/xmlrpc/2/object", b"synthetic")
    transport.single_request.assert_called_once()


def test_legacy_http_final_guard_before_session_persistence(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from api.routers.chat import router
    from odoo_config_manager import OdooExecutionScope

    monkeypatch.setattr("api.routers.chat.verified_odoo_scope", lambda *_: OdooExecutionScope(
        "default", {"db": "fixture"}, 7,
    ))
    provider = Mock(provider="fixture")
    provider.call.return_value = "This English response must not be returned."
    monkeypatch.setattr("agents.llm_provider.get_llm_provider", lambda: provider)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app, headers={"X-API-Key": "unit-test-write-token"}) as client:
        result = client.post("/api/chat", json={"message": "كيف حالك؟"})
        assert result.status_code == 200
        reply = result.json()["response"]["content"]
        assert "تعذّرت صياغة إجابة" in reply
        assert "English response" not in result.text
    provider.call.assert_called_once()


def test_base_agent_cannot_retry_after_cancellation_during_reflection():
    from agents.base_agent import AgentReflection, create_agent_goal
    from agents.fahas_agent import FahasAgent

    agent = FahasAgent()
    agent._call_perceive = Mock(return_value={})
    agent._call_plan = Mock(return_value={})
    agent._call_execute = Mock(return_value={"status": "failed"})

    with execution_scope() as control:
        def reflect(*_):
            control.stop()
            return AgentReflection(False, 0.0, should_retry=True)

        agent._call_reflect = reflect
        with pytest.raises(ExecutionStopped):
            agent.run(create_agent_goal("fixture"))
    agent._call_execute.assert_called_once()
    assert all(entry["event"] != "RETRY" for entry in agent.trace_log)


def test_owned_http_cancellation_stops_waiting_and_rejects_late_events(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from agent_events_service import AgentEventsService
    from api.routers.chat import router
    from odoo_config_manager import OdooExecutionScope
    from seraj_llm_service import SerajLLMService

    monkeypatch.setattr("agent_events_service.AGENT_OPS_LOG_FILE", tmp_path / "ops.jsonl")
    monkeypatch.setattr("api.routers.chat.verified_odoo_scope", lambda *_: OdooExecutionScope(
        "default", {"db": "fixture"}, None,
    ))
    monkeypatch.setattr("api.common.verified_odoo_scope", lambda *_: OdooExecutionScope(
        "default", {"db": "fixture"}, None,
    ))
    monkeypatch.setattr("llm_config_manager.load_llm_config", lambda: {"active_provider": "local"})
    events = AgentEventsService()
    monkeypatch.setattr("agent_events_service.get_events_service", lambda: events)
    entered, release, exited = Event(), Event(), Event()
    sent = []

    def worker(self, operation_id, **kwargs):
        if kwargs["user_query"] != "block":
            return "allowed"

        def rpc():
            sent.append("first")
            entered.set()
            assert release.wait(5)

        try:
            external_call(rpc, write=True)
            external_call(sent.append, "second", write=True)
        finally:
            events.update_operation_status(operation_id, "completed")
            events.emit_event(operation_id=operation_id, status="completed", description_ar="late")
            exited.set()

    monkeypatch.setattr(SerajLLMService, "chat_turn", worker)
    app = FastAPI()
    app.include_router(router)
    headers = {"X-API-Key": "unit-test-write-token"}
    with TestClient(app, headers=headers) as owner, TestClient(app, headers=headers) as stranger:
        assert owner.post("/api/seraj/chat", json={"message":"begin"}).status_code == 200
        op_id = "op_fixture_cancel_10_4"
        with ThreadPoolExecutor(1) as pool:
            turn = pool.submit(owner.post, "/api/seraj/chat", json={"message":"block","operation_id":op_id})
            try:
                assert entered.wait(5)
                assert stranger.post(f"/api/seraj/cancel/{op_id}").status_code == 404
                response = owner.post(f"/api/seraj/cancel/{op_id}")
                assert response.status_code == 200
                assert response.json()["execution_status"] == "inconclusive"
                assert turn.result(4).json()["status"] == "inconclusive"
                assert not exited.is_set()
            finally:
                release.set()
        assert exited.wait(5)
        final = events.get_operation(op_id)
        assert final["status"] == "inconclusive"
        assert final["events"][-1]["event_type"] == "execution_stopped"
        assert sent == ["first"]


def test_cancelled_origin_cannot_be_confirmed(monkeypatch, tmp_path):
    from agent_events_service import AgentEventsService
    from odoo_config_manager import OdooExecutionScope, use_odoo_scope
    from seraj_llm_service import SerajLLMService
    from seraj_session_manager import SerajSessionManager

    monkeypatch.setattr("agent_events_service.AGENT_OPS_LOG_FILE", tmp_path / "ops.jsonl")
    events = AgentEventsService()
    monkeypatch.setattr("seraj_llm_service.get_events_service", lambda: events)
    service = SerajLLMService()
    service.session_manager = SerajSessionManager()
    service.katib = Mock()
    scope = OdooExecutionScope("default", {"db": "fixture"}, 7)
    with use_odoo_scope(scope):
        origin = events.start_operation("preview", operation_type="conversation", chat_id="fixture-plan")
        events.stop_execution(origin, ExecutionStopped("cancelled", "cancelled", False))
        session = service.session_manager.get_session("fixture-plan")
        session.company_id = scope.company_id
        session.connection_identity = scope.identity
        session.pending_action = {"plan_id": "plan_fixture", "source_operation_id": origin}
        result = service.chat_turn("تأكيد", chat_id="fixture-plan")
    assert "أعد المعاينة" in result
    assert session.pending_action is None
    service.katib.execute_approved_action.assert_not_called()


def test_deadline_closes_dispatch_even_before_waiter_observes_it(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("execution_control.monotonic", lambda: clock[0])
    wire = Mock()
    with execution_scope() as control, control.tool_budget(5):
        clock[0] = 5.0
        with pytest.raises(ExecutionStopped) as caught:
            external_call(wire)
    assert caught.value.status == "failed"
    assert caught.value.reason == "timeout"
    wire.assert_not_called()


def test_guard_cannot_replace_verified_handoff_with_unchecked_advice(monkeypatch):
    from seraj_llm_service import SerajLLMService
    from seraj_session_manager import ConversationSession

    seraj = SerajLLMService()
    original = "أُنجز حساب الطلب."
    call = Mock(return_value={"content":"This advice is in the wrong language."})
    monkeypatch.setattr(seraj, "_call_llm", call)
    result = seraj._add_grounded_advice("راجع الحساب", original, ConversationSession(chat_id="fixture"), "synthetic")
    assert result == original
    call.assert_called_once()

def test_cancel_cannot_replace_completion_after_worker_exits():
    from fastapi import HTTPException
    from agent_events_service import AgentEventsService
    from api.routers.chat import stop_conversation_execution

    events = AgentEventsService()
    op_id = events.start_operation("fixture", operation_type="conversation")
    events.update_operation_status(op_id, "waiting_approval")
    entered, release = Event(), Event()

    def worker():
        with execution_scope(op_id) as control:
            entered.set()
            assert release.wait(5)
            events.update_operation_status(op_id, "completed")
            control.finish()

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(worker)
        try:
            assert entered.wait(5)
            observed = events.get_operation(op_id)
            assert observed["status"] == "waiting_approval"
        finally:
            release.set()
        future.result(5)

    with pytest.raises(HTTPException) as caught:
        stop_conversation_execution(events, observed)
    assert caught.value.status_code == 409
    assert events.get_operation(op_id)["status"] == "completed"


def test_disk_only_waiting_preview_is_not_acknowledged_as_locally_cancelled(monkeypatch, tmp_path):
    import json

    from agent_events_service import AgentEventsService
    from api.routers.chat import stop_conversation_execution
    from fastapi import HTTPException

    monkeypatch.setattr("agent_events_service.AGENT_OPS_LOG_FILE", tmp_path / "ops.jsonl")
    writer = AgentEventsService()
    op_id = writer.start_operation("fixture", operation_type="conversation")
    journal = tmp_path / "ops.jsonl"
    journal.write_text(json.dumps({
        "operation_id": op_id, "status": "waiting_approval", "event_type": "preview",
    }) + "\n", encoding="utf-8")
    # This service sees the other worker's journal and has no live execution registry entry.
    reader = AgentEventsService()
    observed = reader.get_operation(op_id)
    assert observed["status"] == "waiting_approval"
    with pytest.raises(HTTPException) as caught:
        stop_conversation_execution(reader, observed)
    assert caught.value.status_code == 409
    assert reader.get_operation(op_id)["status"] == "waiting_approval"


def test_expired_deadline_wins_over_cancel_and_completion(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr("execution_control.monotonic", lambda: clock[0])
    with execution_scope() as control, control.tool_budget(5):
        clock[0] = 5.0
        stopped = control.stop()
        with pytest.raises(ExecutionStopped) as caught:
            control.finish()
    assert stopped is caught.value
    assert (stopped.status, stopped.reason) == ("failed", "timeout")


@pytest.mark.parametrize("cancel_first", [True, False])
@pytest.mark.parametrize("same_operation", [True, False])
def test_conversation_preview_approval_and_cancel_have_one_winner(
    monkeypatch, tmp_path, cancel_first, same_operation,
):
    from fastapi import HTTPException
    from agent_events_service import AgentEventsService
    from api.routers.chat import stop_conversation_execution
    from odoo_config_manager import OdooExecutionScope, use_odoo_scope
    from seraj_llm_service import SerajLLMService
    from seraj_session_manager import SerajSessionManager, use_session_owner

    monkeypatch.setattr("agent_events_service.AGENT_OPS_LOG_FILE", tmp_path / "ops.jsonl")
    events = AgentEventsService()
    monkeypatch.setattr("seraj_llm_service.get_events_service", lambda: events)
    manager = SerajSessionManager()
    monkeypatch.setattr(SerajSessionManager, "_instance", manager)
    service = SerajLLMService()
    service.session_manager = manager
    service.katib = Mock()
    service.katib.execute_approved_action.side_effect = lambda *_: external_call(Mock(), write=True) or {
        "status": "success", "record_id": 1,
    }
    scope = OdooExecutionScope("default", {"db": "fixture"}, 7)
    with use_odoo_scope(scope), use_session_owner("fixture-approval"):
        origin = events.start_operation("preview", operation_type="conversation", chat_id="fixture-plan")
        events.update_operation_status(origin, "waiting_approval")
        observed = events.get_operation(origin)
        operation = origin if same_operation else events.start_operation(
            "confirm", operation_type="conversation", chat_id="fixture-plan",
        )
        import approval_plan_schema

        monkeypatch.setattr(approval_plan_schema, "PLANS_DIR", tmp_path / "plans")
        approved = approval_plan_schema.ApprovalPlan.create(
            "update", "hr.employee", [1], {"values": {"job_title": "Fixture"}}, "fixture-plan",
            source_operation_id=origin,
        )
        approved.save()
        session = manager.get_session("fixture-plan")
        session.pending_action = {
            "plan_id": approved.plan_id, "action_type": "update", "source_operation_id": origin,
            "connection_identity": scope.target_identity,
        }
        entered, release = Event(), Event()
        if cancel_first:
            # Pause just before the transition, after the previous origin-status check.
            validate = approval_plan_schema.require_odoo_target

            def gate(*args, **kwargs):
                result = validate(*args, **kwargs)
                entered.set()
                assert release.wait(5)
                return result

            monkeypatch.setattr(approval_plan_schema, "require_odoo_target", gate)
        else:
            # Pause after approval admits its first external call.
            def execute(_action):
                def rpc():
                    entered.set()
                    assert release.wait(5)
                    return {"status": "odoo_rejected", "error": "fixture rejection"}

                return external_call(rpc, write=True)

            service.katib.execute_approved_action.side_effect = execute

        with ThreadPoolExecutor(1) as pool:
            task = pool.submit(copy_context().run, lambda: service.chat_turn(
                "تأكيد", chat_id="fixture-plan", operation_id=operation,
            ))
            try:
                if not entered.wait(5) and task.done():
                    pytest.fail(f"Worker exited before reaching barrier: {task.result()!r}")
                assert entered.is_set()
                if cancel_first:
                    assert stop_conversation_execution(events, observed)["execution_status"] == "cancelled"
                elif same_operation:
                    assert stop_conversation_execution(events, observed)["execution_status"] == "inconclusive"
                else:
                    with pytest.raises(HTTPException) as caught:
                        stop_conversation_execution(events, observed)
                    assert caught.value.status_code == 409
            finally:
                release.set()
            if same_operation:
                with pytest.raises(ExecutionStopped):
                    task.result(5)
            else:
                reply = task.result(5)
                assert ("أعد المعاينة" if cancel_first else "fixture rejection") in reply
        if cancel_first:
            service.katib.execute_approved_action.assert_not_called()
        else:
            service.katib.execute_approved_action.assert_called_once()

def test_rejected_model_text_is_absent_from_chat_storage_checkpoint_and_event_stream(monkeypatch, tmp_path):
    import asyncio
    import json

    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from agent_events_service import AgentEventsService
    from agents.checkpoint_manager import CheckpointManager
    from api.routers.audit import router as audit_router, stream_agent_operation_events
    from api.routers.chat import router
    from memory.manager import MemoryManager
    from odoo_config_manager import OdooExecutionScope, use_odoo_scope
    from seraj_hr_context import guard_user_answer
    from seraj_llm_service import SerajLLMService
    from seraj_session_manager import SerajSessionManager, use_session_owner

    scope = OdooExecutionScope("default", {"db": "guard-fixture"}, None)
    monkeypatch.setattr("api.routers.chat.verified_odoo_scope", lambda *_: scope)
    monkeypatch.setattr("api.common.verified_odoo_scope", lambda *_: scope)
    monkeypatch.setattr("api.common.API_LOG_FILE", tmp_path / "access.jsonl")
    monkeypatch.setattr("agent_events_service.AGENT_OPS_LOG_FILE", tmp_path / "events.jsonl")

    events = AgentEventsService()
    monkeypatch.setattr("agent_events_service.get_events_service", lambda: events)
    monkeypatch.setattr("seraj_llm_service.get_events_service", lambda: events)
    manager = SerajSessionManager()
    monkeypatch.setattr(SerajSessionManager, "_instance", manager)
    memory = MemoryManager(tmp_path / "memory")
    checkpoints = CheckpointManager(str(memory.db_path))
    monkeypatch.setattr(MemoryManager, "_instance", memory)
    monkeypatch.setattr(CheckpointManager, "_instance", checkpoints)
    monkeypatch.setattr("llm_config_manager.load_llm_config", lambda: {
        "active_provider": "local", "local": {"model": "fixture"},
    })
    monkeypatch.setattr(SerajLLMService, "is_configured", lambda _: True)
    denied = "This rejected model answer must stay private."
    replacement = "تعذّرت صياغة إجابة موثوقة بالعربية لهذا الطلب."
    entered, release = Event(), Event()

    def model(_service, *, messages, **_):
        return {"content": denied if messages[-1]["content"] == "اشرح بإيجاز" else "مرحبًا بك."}

    def gated_guard(content, *args, **kwargs):
        if content == denied:
            entered.set()
            assert release.wait(5)
        return guard_user_answer(content, *args, **kwargs)

    monkeypatch.setattr(SerajLLMService, "_call_llm", model)
    monkeypatch.setattr("seraj_hr_context.guard_user_answer", gated_guard)
    app = FastAPI()
    app.include_router(router)
    app.include_router(audit_router)
    op_id = "op_guard_storage_fixture"

    async def first_event(client):
        prepared = client.build_request("GET", f"/api/agents/operations/{op_id}/stream")
        async def receive():
            await asyncio.Event().wait()

        request = Request({
            "type": "http", "method": "GET", "scheme": "http", "path": prepared.url.path,
            "server": ("testserver", 80), "query_string": b"",
            "headers": [(key.lower(), value) for key, value in prepared.headers.raw],
        }, receive)
        response = await stream_agent_operation_events(op_id, request)
        try:
            return await anext(response.body_iterator)
        finally:
            await response.body_iterator.aclose()

    with TestClient(app, headers={"X-API-Key": "unit-test-write-token"}) as client:
        initial = client.post("/api/seraj/chat", json={"message": "اشرح هذا بإيجاز"})
        assert initial.status_code == 200
        chat_id = initial.json()["chat_id"]
        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(client.post, "/api/seraj/chat", json={
                "message": "اشرح بإيجاز", "chat_id": chat_id, "operation_id": op_id,
            })
            try:
                if not entered.wait(5) and pending.done():
                    pytest.fail(f"Guard was not reached: {pending.result().status_code}")
                assert entered.is_set()
                first = asyncio.run(first_event(client))
                assert "operation_started" in first
                assert denied not in first
                assert not pending.done()
            finally:
                release.set()
            result = pending.result(5)
        assert result.status_code == 200
        assert replacement in result.json()["response"]
        assert denied not in result.text
        stream = client.get(f"/api/agents/operations/{op_id}/stream")
        assert stream.status_code == 200
        assert "operation_started" in stream.text and "operation_ended" in stream.text
        assert denied not in stream.text

    owner = events.get_operation(op_id)["session_owner"]
    with use_session_owner(owner), use_odoo_scope(scope):
        session = manager.get_session(chat_id)
        assert session.history[-1]["content"] == replacement
        assert denied not in json.dumps(session.history)
        episodes = MemoryManager.get_instance().get_recent_episodes(agent="seraj")
        matching = [episode for episode in episodes if episode.context.get("operation_id") == op_id]
        assert len(matching) == 1
        assert matching[0].result == {"response": replacement}
        records = checkpoints.get_checkpoints(op_id)
        assert records and records[-1]["state"]["status"] == "completed"
        assert denied not in json.dumps(records)

def test_http_approval_waits_for_same_preview_to_leave_registry(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agent_events_service import AgentEventsService
    from api.routers.audit import router as audit_router
    from api.routers.chat import router
    from odoo_config_manager import OdooExecutionScope, use_odoo_scope
    from seraj_llm_service import SerajLLMService
    from seraj_session_manager import SerajSessionManager, use_session_owner

    scope = OdooExecutionScope("default", {"db": "approval-fixture"}, None)
    monkeypatch.setattr("api.routers.chat.verified_odoo_scope", lambda *_: scope)
    monkeypatch.setattr("api.common.verified_odoo_scope", lambda *_: scope)
    monkeypatch.setattr("agent_events_service.AGENT_OPS_LOG_FILE", tmp_path / "events.jsonl")
    monkeypatch.setattr("llm_config_manager.load_llm_config", lambda: {"active_provider": "local"})
    manager = SerajSessionManager()
    monkeypatch.setattr(SerajSessionManager, "_instance", manager)
    events = AgentEventsService()
    monkeypatch.setattr("agent_events_service.get_events_service", lambda: events)
    call = Mock(return_value="fixture")
    monkeypatch.setattr(SerajLLMService, "chat_turn", call)
    app = FastAPI()
    app.include_router(router)
    app.include_router(audit_router)
    with TestClient(app, headers={"X-API-Key": "unit-test-write-token"}, raise_server_exceptions=False) as client:
        chat = client.post("/api/seraj/chat", json={"message": "begin"}).json()
        op_id, chat_id = chat["operation_id"], chat["chat_id"]
        owner = events.get_operation(op_id)["session_owner"]
        with use_session_owner(owner), use_odoo_scope(scope):
            session = manager.get_session(chat_id)
            session.pending_action = {"action_type": "update", "field": "name", "values": {"name": "Original"}}
        events.update_operation_status(op_id, "waiting_approval")
        payload = {"operation_id": op_id, "chat_id": chat_id, "modified_payload": {"name": "Updated"}}
        with execution_scope(op_id):
            premature = client.post("/api/agents/approve", json=payload)
        assert premature.status_code == 409
        assert session.pending_action["values"] == {"name": "Original"}
        call.assert_called_once()
        assert client.post("/api/agents/approve", json=payload).status_code == 409
        assert session.pending_action["values"] == {"name": "Original"}
        call.assert_called_once()
        del payload["modified_payload"]
        assert client.post("/api/agents/approve", json=payload).status_code == 200
        assert session.pending_action["values"] == {"name": "Original"}
        assert call.call_count == 2
