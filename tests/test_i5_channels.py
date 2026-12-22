"""Owned I5 observers exercise the real HTTP and journal projections offline."""
import json
from uuid import uuid4

import pytest
from starlette.requests import Request

from tests.test_seraj_runtime_reliability import T2, chat, turn
from tests.test_i4_scoped_effect import approvals_dir, effects


@pytest.mark.parametrize("count", [0, 7])
def test_i5_count_observers_share_the_protected_outcome(chat, count):
    client, gateway, counts, calls, model = chat
    counts["hr.employee"] = count
    response = turn(client, T2, uuid4().hex).json()
    run = response["operation_id"]
    base = f"/api/agents/operations/{run}"
    snapshot = client.get(base).json()["operation"]
    poll = client.get(base + "/events").json()
    sse = client.get(base + "/stream", headers={"Last-Event-ID": str(poll["last_sequence"])})
    assert sse.status_code == 200
    assert "event: agent_event" not in sse.text
    data = json.loads(sse.text.split("data: ", 1)[1])
    assert data["operation_state"] == snapshot["operation_state"] == poll["operation_state"]
    assert data["operation_state"]["runtime_outcome"] == response["operation"]["runtime_outcome"]
    assert data["operation_state"]["status"] == "completed"
    assert data["operation_state"]["verified_completion"]
    assert f"| {count} |" in response["response"]
    assert len(calls) == 1 and not model.called and not gateway.writes


def test_i5_cursor_gap_reconciles_without_replaying_events(chat, monkeypatch):
    import agent_events_service as events
    client, gateway, counts, calls, model = chat
    monkeypatch.setattr(events, "OPERATION_REPLAY_LIMIT", 2)
    counts["hr.employee"] = 0
    response = turn(client, T2, uuid4().hex).json()
    base = f"/api/agents/operations/{response['operation_id']}"
    window = client.get(base + "/events?after=1").json()
    assert window["replay_gap"] and window["events"] == []
    assert window["first_sequence"] > 2
    stream = client.get(base + "/stream", headers={"Last-Event-ID":"1"})
    assert stream.text.startswith("event: snapshot_required")
    assert "event: agent_event" not in stream.text
    snapshot = client.get(base).json()["operation"]
    cursor = snapshot["events"][-1]["sequence"]
    assert client.get(base + f"/events?after={cursor}").json()["events"] == []
    assert client.get(base + "/events?after=999999").json()["replay_gap"]
    assert len(calls) == 1 and not model.called and not gateway.writes


def test_i5_reload_keeps_root_outcome_and_unfinished_state(tmp_path, monkeypatch):
    import agent_events_service as audit
    from count_run import Outcome

    monkeypatch.setattr(audit, "AGENT_OPS_LOG_FILE", tmp_path / "ops.jsonl")
    service = audit.AgentEventsService()
    root = service.start_operation("synthetic outcome")
    waiting = service.start_operation("synthetic unfinished work")
    service.emit_event(waiting, "fahas", "child_complete", "completed", update_status=False)
    service.record_runtime_outcome(Outcome(root, "partial", 1, 1))
    service.emit_event(root, "seraj", "late_status", "completed")
    restored = audit.AgentEventsService()
    assert restored.get_operation(root)["runtime_outcome"] == service.get_operation(root)["runtime_outcome"]
    assert restored.get_operation(waiting)["operation_state"]["status"] == "unknown"
    assert sum(e["event_type"] == "runtime_outcome" for e in restored.get_operation(root)["events"]) == 1



@pytest.mark.parametrize("mode,expected", [("positive", "completed"), ("zero", "completed"), ("denied", "denied")])
def test_i5_telegram_and_web_equivalent_direct_counts(chat, monkeypatch, mode, expected, record_property):
    from dataclasses import replace
    from time import perf_counter
    from unittest.mock import Mock
    from xmlrpc.client import Fault

    import odoo_config_manager as config
    from bot import polling
    from seraj_llm_service import SerajLLMService

    client, rpc, counts, calls, model = chat
    count = {"positive": 7, "zero": 0}.get(mode, Fault(4, "synthetic access denied"))
    counts["hr.employee"] = count
    t0 = perf_counter()
    web = turn(client, T2, uuid4().hex).json()
    run = web["operation_id"]
    web_state = web["operation"]["operation_state"]
    assert web_state["status"] == expected
    assert web_state["verified_completion"] == (mode != "denied")
    assert len(calls) == 1
    audit = client.get(f"/api/sijil/operation/{run}")
    assert audit.status_code == 200
    body = audit.json()
    detail = body.get("operation", body)
    assert detail["operation_state"] == web_state
    assert detail["final_status_code"] == expected

    real_resolve = config.resolve_odoo_connection
    monkeypatch.setattr(config, "resolve_odoo_connection", lambda cid=None: replace(real_resolve(cid), company_id=15))
    monkeypatch.setattr(SerajLLMService, "is_configured", lambda self: True)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    bot = Mock()
    def message(n, user, dest, kind):
        return {"update_id": n, "message": {"message_id": n, "from": {"id": user, "first_name": "Fixture"},
                "chat": {"id": dest, "type": kind}, "text": T2}}
    bot.get_updates.side_effect = [[message(1, 43, 43, "private"), message(2, 42, -17, "group"),
                                    message(3, 42, 42, "private")], KeyboardInterrupt()]
    monkeypatch.setattr(polling, "TelegramBotClient", lambda: bot)
    monkeypatch.setattr(polling, "log_telegram_audit", Mock())
    t1 = perf_counter()
    polling.run_telegram_bot_polling(poll_interval=0)
    after = perf_counter()
    bot.send_message.assert_called_once()
    rendered = bot.send_message.call_args.args[1]
    assert web_state["status_label"] in rendered
    if mode == "denied":
        assert "| 0 |" not in rendered
    else:
        assert f"| {count} |" in rendered
    assert len(calls) == 2 and not model.called and not rpc.writes
    record_property("i5_trace", json.dumps(dict(case="channel_" + mode, status=expected, verified=web_state["verified_completion"],
        web_runs=1, telegram_turns=1, count_rpcs=2, model_calls=0, synthetic_writes=0, telegram_messages=1,
        denied_ingress=2, web_and_audit_ms=(t1-t0)*1000, telegram_ms=(after-t1)*1000,
        snapshot_state_bytes=len(json.dumps(web_state).encode()), audit_response_bytes=len(audit.content),
        telegram_bytes=len(rendered.encode()))))


def test_i5_owned_cursors_and_private_event_payload(chat, record_property):
    from fastapi.testclient import TestClient
    from tests.conftest import TEST_WRITE_TOKEN, start_owned_audit_fixture
    from agent_events_service import get_events_service
    from count_run import Outcome
    from web_service import app

    client, rpc, _, calls, model = chat
    events = get_events_service()
    root = start_owned_audit_fixture(events, client, user_query="synthetic fixture")
    event = events.emit_event(root, "fahas", "child_done", "completed", update_status=False, task_id="task_fixture",
       metadata={"raw_records": [{"name": "synthetic-private-staff"}], "thought_signature": "synthetic-signature",
                 "api_key": "synthetic-api-fixture", "private_continuation_metadata": {"raw": "synthetic-private-continuation"}})
    base = f"/api/agents/operations/{root}"
    open_state = client.get(base).json()["operation"]["operation_state"]
    assert not open_state["terminal"]
    events.record_runtime_outcome(Outcome(root, "partial", 1, 1, evidence_refs=("synthetic-evidence-id",)))
    response = client.get(base + "/stream", headers={"Last-Event-ID": str(event["sequence"])})
    assert response.text.count("event: agent_event") == response.text.count("event: operation_ended") == 1
    assert f"id: {event['sequence'] + 1}\n" in response.text
    snapshot = client.get(base).json()["operation"]
    assert snapshot["operation_state"]["status"] == "partial"
    assert snapshot["runtime_outcome"]["evidence_refs"] == ["synthetic-evidence-id"]
    assert not snapshot["operation_state"]["verified_completion"]
    assert snapshot["events"][-2]["task_id"] == "task_fixture"
    serialized = json.dumps(snapshot)
    for secret in ("synthetic-private-staff", "synthetic-signature", "synthetic-api-fixture", "synthetic-private-continuation"):
        assert secret not in serialized
    assert client.get(base + "/stream", headers={"Last-Event-ID": "invalid"}).status_code == 422
    with TestClient(app, headers={"X-API-Key": TEST_WRITE_TOKEN}) as stranger:
        for route in (base, base + "/events", base + "/stream", f"/api/sijil/operation/{root}"):
            assert stranger.get(route).status_code == 404
    assert not calls and not model.called and not rpc.writes
    record_property("i5_trace", json.dumps(dict(case="protected_partial", replay_events=1, duplicate_events=0,
        event_count=len(snapshot["events"]), terminal_outcomes=1, snapshot_bytes=len(serialized.encode()),
        sse_bytes=len(response.content), blocked_off_owner_reads=4, count_rpcs=0, model_calls=0)))




def test_i5_waiting_and_uncertain_effect_reattach_to_original_plan(tmp_path, effects, monkeypatch, record_property):
    import asyncio
    from contextlib import closing
    from fastapi.testclient import TestClient
    from starlette.requests import Request
    from starlette.responses import Response
    from api.common import browser_session_owner
    from api.routers.audit import stream_agent_operation_events
    from agent_events_service import get_events_service
    from scoped_job_effect import ScopedJobEffect
    from tests.conftest import TEST_WRITE_TOKEN
    from tests.test_i4_scoped_effect import approve, invoke, owned, preview, scope
    from web_service import app

    _, store = effects
    target = scope()
    monkeypatch.setattr("odoo_config_manager.resolve_odoo_connection", lambda connection=None: target)
    lane = ScopedJobEffect(tmp_path / "effect.sqlite")
    headers = [(b"x-api-key", TEST_WRITE_TOKEN.encode())]
    request_scope = dict(type="http", method="GET", scheme="http", path="/", query_string=b"", headers=headers)
    response = Response()
    owner = browser_session_owner(Request(request_scope), response)
    cookie = response.headers["set-cookie"].split(";", 1)[0]
    request_scope["headers"] = [*headers, (b"cookie", cookie.encode())]

    async def disconnected():
        return {"type": "http.disconnect"}

    async def detach(run):
        stream = await stream_agent_operation_events(run, Request(request_scope, receive=disconnected))
        assert [frame async for frame in stream.body_iterator] == []

    with owned(principal=owner, target=target) as (run, chat_id, _), closing(TestClient(
        app, headers={"X-API-Key": TEST_WRITE_TOKEN, "Cookie": cookie}
    )) as client:
        proposal = preview(lane, chat_id)
        assert get_events_service().get_operation(run)["status"] == "waiting_approval"
        asyncio.run(detach(run))
        base = f"/api/agents/operations/{run}"
        pending = client.get(base + "/events").json()
        assert pending["operation_state"]["status"] == "waiting_approval"
        assert pending["events"][-1]["metadata"]["plan_ref"] == proposal["plan_ref"]
        assert lane._load(proposal["plan_ref"])["attempt"] is None and not store["writes"]
        approve(lane, proposal, chat_id)
        store["ack"] = None
        result = invoke(lane, proposal, chat_id)
        assert result.status == "inconclusive"
        trace = client.get(base + "/stream", headers={"Last-Event-ID": str(pending["last_sequence"])}).text
        assert '"status": "inconclusive"' in trace and "event: operation_ended" in trace
        original = client.get(base).json()["operation"]["operation_state"]
        assert original["runtime_outcome"]["plan_ref"] == proposal["plan_ref"]
        assert not original["verified_completion"] and store["writes"] == 1
    with owned(principal=owner, target=target, chat=chat_id) as (recovery_run, _, _), closing(TestClient(
        app, headers={"X-API-Key": TEST_WRITE_TOKEN, "Cookie": cookie}
    )) as client:
        recovery = lane.reconcile(proposal["plan_ref"], chat_id)
        assert recovery["disposition"] == "desired_state_observed_unattributed"
        audit = client.get(f"/api/sijil/operation/{recovery_run}").json()["operation"]
        assert audit["runtime_outcome"]["prior_run"] == run
        assert audit["runtime_outcome"]["plan_ref"] == proposal["plan_ref"]
        assert client.get(base).json()["operation"]["operation_state"] == original
        assert store["writes"] == 1
        record_property("i5_trace", json.dumps(dict(case="effect_reattach", disconnects=1,
            replay_events=trace.count("event: agent_event"), final="inconclusive", linked_reconciliation=True,
            synthetic_writes=1, approval_claims=1, roots=2, model_calls=0, sse_bytes=len(trace.encode()))))




def test_review_typed_count_requires_bound_evidence():
    from agent_events_service import operation_state
    from count_run import Outcome

    outcome = Outcome("op_fixture", "completed", 1, 0).event_fields()
    state = operation_state({"operation_id": "op_fixture", "runtime_outcome": outcome})
    assert not state["verified_completion"]
    outcome["evidence_refs"] = ["synthetic_receipt"]
    assert operation_state({"operation_id": "op_fixture", "runtime_outcome": outcome})["verified_completion"]
    assert not operation_state({"operation_id": "op_other", "runtime_outcome": outcome})["verified_completion"]


def test_review_sijil_typed_root_precedes_earlier_readback(chat):
    from agent_events_service import get_events_service
    from count_run import Outcome
    from tests.conftest import start_owned_audit_fixture

    client, _, _, _, _ = chat
    service = get_events_service()
    root = start_owned_audit_fixture(service, client, user_query="synthetic root")
    service.emit_event(root, "katib", "approval_execution_result", "completed",
                       update_status=False, metadata={"readback_verified": True})
    service.record_runtime_outcome(Outcome(root, "completed", 0, 1))
    detail = client.get(f"/api/sijil/operation/{root}").json()["operation"]
    assert not detail["execution_result"]["success"]
    assert detail["verification_result"]["verified"] is not True


def test_review_private_summary_and_outcome_use_event_projection(chat):
    from types import SimpleNamespace
    from agent_events_service import get_events_service
    from tests.conftest import start_owned_audit_fixture

    client, _, _, _, _ = chat
    service = get_events_service()
    root = start_owned_audit_fixture(service, client, user_query="synthetic root")
    secret = {"private_continuation_metadata": "fixture-private-continuation", "raw_records": ["fixture-raw-record"]}
    proof = dict(version=1, run_id=root, status="partial", verified_deliverables=1, missing_deliverables=1,
                 evidence_refs=["permitted_evidence_ref"], **secret)
    service.emit_event(root, "fahas", "synthetic_read", "in_progress",
                       final_result=dict(count=0, **secret))
    service.record_runtime_outcome(SimpleNamespace(run_id=root, legacy_status="inconclusive", event_fields=lambda: proof))
    for url in ["/api/agents/operations", f"/api/agents/operations/{root}",
                f"/api/agents/operations/{root}/events", f"/api/agent-traces/{root}",
                f"/api/agents/operations/{root}/stream", f"/api/sijil/operation/{root}"]:
        res = client.get(url)
        assert res.status_code == 200
        assert "permitted_evidence_ref" in res.text
        assert "fixture-private-continuation" not in res.text and "fixture-raw-record" not in res.text
    assert client.get(f"/api/agents/operations/{root}").json()["operation"]["result"]["count"] == 0


def test_review_stale_telegram_cancel_preserves_current_preview(monkeypatch):
    from unittest.mock import Mock
    from bot import media_handlers

    pending = dict(run_id="synthetic_current", user_id="42")
    monkeypatch.setitem(media_handlers.PENDING_CONFIRMATIONS, "42", pending)
    monkeypatch.setattr(media_handlers, "log_telegram_audit", Mock())
    bot = Mock()
    media_handlers.handle_approval_callback(bot, 42, 42, "Fixture", 7, "callback", "cancel:synthetic_old")
    assert media_handlers.PENDING_CONFIRMATIONS.get("42") == pending
    media_handlers.handle_approval_callback(bot, 42, 42, "Fixture", 7, "callback", "cancel:synthetic_current")
    assert "42" not in media_handlers.PENDING_CONFIRMATIONS




def test_review_existing_web_actions_authorize_exact_preview_and_clarification(chat, record_property):
    client, rpc, _, calls, model = chat
    rpc.overrides["hr.employee", "search_read"] = [
        {"id": 147, "name": "Synthetic subject", "company_id": [15, "Synthetic company"], "active": True},
    ]
    cid = uuid4().hex
    initial = turn(client, "احذف الموظف رقم 147", cid).json()
    choice = {"id": initial["pending_clarification"]["clarification_id"], "action": "archive"}
    unrelated = turn(client, "أرشفة", uuid4().hex, choice=choice).json()
    assert not unrelated["pending_action"]
    fresh = client.post("/api/seraj/chat", json={"message": "أرشفة", "chat_id": cid, "company_id": 15,
                        "operation_id": initial["operation_id"], "clarification_choice": choice}).json()
    assert fresh["operation"]["status"] == "waiting_approval"
    assert fresh["operation_id"] != initial["operation_id"] and fresh["chat_id"] == cid
    plan = fresh["pending_action"]
    assert plan["record_id"] == 147 and plan["action_type"] == "archive"
    payload = dict(chat_id=cid, operation_id=fresh["operation_id"], plan_id=plan["plan_id"])
    stale = client.post("/api/agents/approve", json=dict(payload, plan_id="stale"))
    wrong_root = client.post("/api/agents/approve", json=dict(payload, operation_id=initial["operation_id"]))
    assert stale.status_code == wrong_root.status_code == 409
    bound = client.get(f"/api/agents/operations/{fresh['operation_id']}").json()["operation"]
    assert bound["pending_action"]["plan_id"] == plan["plan_id"]
    cancelled = client.post("/api/seraj/cancel/" + fresh["operation_id"])
    assert cancelled.status_code == 200 and cancelled.json()["operation"]["operation_state"]["status"] == "cancelled"
    assert client.post("/api/agents/approve", json=payload).status_code == 409
    assert not rpc.writes and not calls and not model.called
    record_property("interactive_contract", json.dumps(dict(
        initial=initial, continuation=fresh, stale=dict(status=stale.status_code, body=stale.json()),
        stop=cancelled.json(), unrelated_status=unrelated["operation"]["operation_state"]["status"],
        dispatches=0)))


@pytest.mark.parametrize("typed,prior_readback,success,verification", [
    ("completed", False, True, True), ("partial", True, False, None),
    ("denied", True, False, None), ("inconclusive", True, False, None),
    (None, True, True, True), (None, False, False, False),
])
def test_review_sijil_legacy_and_typed_evidence_precedence(chat, typed, prior_readback, success, verification):
    from agent_events_service import get_events_service
    from count_run import Outcome
    from tests.conftest import start_owned_audit_fixture

    client, _, _, _, _ = chat
    service = get_events_service()
    root = start_owned_audit_fixture(service, client, user_query="synthetic root")
    service.emit_event(root, "katib", "approval_execution_result", "completed",
                       update_status=typed is None, metadata={"readback_verified": prior_readback})
    if typed:
        service.record_runtime_outcome(Outcome(root, typed, 1, int(typed != "completed"), evidence_refs=("fixture_ref",)))
    base = f"/api/agents/operations/{root}"
    snapshot = client.get(base).json()["operation"]
    listing = client.get("/api/agents/operations", params={"q": root}).json()["operations"]
    audit = client.get(f"/api/sijil/operation/{root}").json()["operation"]
    assert audit["operation_state"] == snapshot["operation_state"] == listing[0]["operation_state"]
    assert audit["execution_result"]["success"] is success
    assert audit["verification_result"]["verified"] is verification


def test_review_telegram_same_session_discards_previous_count_after_bad_receipt(chat, monkeypatch):
    from dataclasses import replace
    import count_evidence
    import odoo_config_manager as config
    from bot.polling import _telegram_seraj_access
    from seraj_llm_service import SerajLLMService

    _, rpc, counts, calls, model = chat
    resolve = config.resolve_odoo_connection
    monkeypatch.setattr(config, "resolve_odoo_connection", lambda cid=None: replace(resolve(cid), company_id=15))
    service = SerajLLMService()
    counts["hr.employee"] = 0
    assert "| 0 |" in _telegram_seraj_access(42, 42, service, present=True, user_query=T2)
    validate = count_evidence.validate_count
    def wrong_company(task, binding, receipts, result):
        return validate(task, binding, [replace(receipt, company_id=16) for receipt in receipts], result)
    monkeypatch.setattr(count_evidence, "validate_count", wrong_company)
    text = _telegram_seraj_access(42, 42, service, present=True, user_query=T2)
    assert "| 0 |" not in text and "تعذر التنفيذ" in text and service.last_count_status == "failed"
    assert len(calls) == 2 and not model.called and not rpc.writes



from tests.test_bounded_odoo_read import rpc


def test_i5_real_conflicting_collaboration_reuses_its_record(rpc, monkeypatch, record_property):
    from contextlib import closing
    from time import monotonic
    from fastapi.testclient import TestClient
    from starlette.requests import Request
    from starlette.responses import Response
    from api.common import browser_session_owner
    from collaboration_run import Need
    from seraj_llm_service import SerajLLMService
    from tests.conftest import TEST_WRITE_TOKEN
    from tests.test_bounded_odoo_read import scope
    from tests.test_i2_fahas_inspection import row
    from tests.test_i4_scoped_effect import owned
    from web_service import app

    rpc.rows = [row(10, "Synthetic Clerk"), row(11, "Synthetic Analyst")]
    target = scope()
    monkeypatch.setattr("odoo_config_manager.resolve_odoo_connection", lambda connection=None: target)
    response = Response()
    req = Request({"type": "http", "scheme": "http", "path": "/", "headers": [(b"x-api-key", TEST_WRITE_TOKEN.encode())]})
    owner = browser_session_owner(req, response)
    cookie = response.headers["set-cookie"].split(";", 1)[0]
    needs = (Need("first", "identity", "Synthetic Clerk"), Need("second", "identity", "Synthetic Analyst"),
             Need("relation", "comparison", "Synthetic Clerk", ("first", "second")))
    with owned(principal=owner, target=target) as (run, session, _):
        result, _ = SerajLLMService().inspect_collaboratively(session, needs, deadline=monotonic()+30)
    assert result.state == "partial" and result.limitations == ("conflicting_evidence",)
    assert [child.role for child in result.children] == ["fahas", "fahas"]
    base = f"/api/agents/operations/{run}"
    with closing(TestClient(app, headers={"X-API-Key": TEST_WRITE_TOKEN, "Cookie": cookie})) as client:
        snap = client.get(base).json()["operation"]
        replay = client.get(base + "/events").json()
        stream = client.get(base + "/stream", headers={"Last-Event-ID": str(replay["last_sequence"])}).text
        terminal = json.loads(stream.split("data: ", 1)[1])
        sijil = client.get(f"/api/sijil/operation/{run}").json()["operation"]
    assert snap["operation_state"] == replay["operation_state"] == terminal["operation_state"] == sijil["operation_state"]
    assert snap["runtime_outcome"] == result.event_fields() and len(snap["runtime_outcome"]["evidence_refs"]) == 2
    assert not snap["operation_state"]["verified_completion"]
    assert dict(result.usage)["reads"] == sum(c[:2] == ("hr.job", "search_read") for c in rpc.calls) == 2
    record_property("i5_trace", json.dumps(dict(case="conflicting_collaboration", status=result.state,
        limitations=list(result.limitations), verified=2, missing=1, root_count=1, child_count=2,
        business_read_rpcs=2, total_observed_read_rpcs=sum(c[1] == "search_read" for c in rpc.calls), budget=dict(result.usage), replay_duplicate=0)))
