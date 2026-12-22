import json
from time import monotonic
from uuid import uuid4

import pytest

from agent_events_service import get_events_service
from execution_control import execution_scope
from odoo_config_manager import use_odoo_scope
from seraj_llm_service import SerajLLMService
from seraj_session_manager import SerajSessionManager, use_session_owner
from tests.test_bounded_odoo_read import rpc, scope
from tests.test_verified_odoo_mapping import mapping_rpc
from tests.test_seraj_runtime_reliability import chat


def row(record_id, name):
    return {"id": record_id, "name": name, "company_id": [7, "private fixture company"]}


def invoke(decide, *, label="Synthetic role", model="hr.job", target=None, deadline=None):
    target = target or scope()
    run_id, session_id = "op_" + uuid4().hex, "web_" + uuid4().hex
    events = get_events_service()
    with execution_scope(run_id) as control, use_odoo_scope(target), use_session_owner("web:synthetic-owner"):
        SerajSessionManager.get_instance().get_session(session_id)
        events.start_operation("Offline synthetic inspection", company_id=target.company_id,
                               connection_id=target.connection_id, chat_id=session_id, operation_id=run_id)
        result, answer = SerajLLMService().inspect_fahas(
            session_id, model, label, decide, deadline=deadline if deadline is not None else monotonic() + 30,
        )
    return result, answer, events.get_operation(run_id)


@pytest.mark.parametrize("mode", ["follow_up", "clarify", "complete", "empty"])
def test_integrated_offline_specialist_decides_from_verified_observations(rpc, mode, record_property):
    rpc.rows = [row(1, "Synthetic role")]
    pages = iter(([row(i, "Other role") for i in range(1, 12)], [row(11, "Synthetic role")]))
    if mode == "follow_up":
        rpc.overrides["search_read"] = lambda: next(pages)
    elif mode == "clarify":
        rpc.rows += [row(2, "Synthetic role")]
    elif mode == "empty":
        rpc.rows = []
    calls = []
    start = monotonic()

    def decide(*, messages):
        calls.append(messages)
        pytest.fail("No model decision is needed for a fully determined transition")

    result, answer, operation = invoke(decide)
    expected = "needs_clarification" if mode == "clarify" else "completed"
    assert result.disposition == expected
    assert operation["runtime_outcome"]["status"] == expected
    assert result.task_id != result.run_id
    assert not calls
    assert [e["metadata"]["origin"] for e in operation["events"] if e["event_type"] == "fahas_decision"] == (
        ["deterministic", "deterministic"] if mode == "follow_up" else ["deterministic"])
    reads = [c for c in rpc.calls if c[1] == "search_read"]
    assert len(reads) == (2 if mode == "follow_up" else 1)
    assert all(r[3]["context"] == {"allowed_company_ids": [7]} for r in reads)
    assert len(result.evidence_refs) == len(reads)
    assert result.completed_deliverables == (() if mode == "clarify" else ("record_identity",))
    assert "Synthetic role" in answer if mode in ("complete", "follow_up") else "Synthetic role" not in answer
    record_property("i2_trace", json.dumps({
        "scenario": mode, "elapsed_ms": round((monotonic()-start)*1000, 3),
        "model_interface_calls": len(calls), "tool_calls": len(reads), "synthetic_rpc_calls": len(rpc.calls),
        "delegated_tasks": 1, "context_bytes": sum(len(json.dumps(c).encode()) for c in calls),
        "answer_bytes": len(answer.encode()), "outcome": result.disposition,
        "events": [{"kind": e["event_type"], "task_id": e.get("task_id"), "metadata": e["metadata"]}
                   for e in operation["events"] if e["event_type"].startswith("fahas_")
                   or e["event_type"] == "runtime_outcome"],
    }))


def test_offline_task_does_not_complete_from_unexhausted_page(rpc):
    rpc.rows = [row(i, "Synthetic role" if i == 1 else "Other") for i in range(1, 12)]
    result, _, operation = invoke(lambda **_: {"content": '{"action":"complete"}'})
    assert result.disposition == "partial"
    assert [e["metadata"] for e in operation["events"] if e["event_type"] == "fahas_decision_rejected"] == [
        {"reason": "ineligible_action", "choice": "complete", "origin": "model"}]
    assert result.missing_deliverables == ("record_identity",)


@pytest.mark.parametrize(("failure", "expected"), [
    ("missing_metadata", "unsupported"),
    ("wrong_type", "unsupported"),
    ("denied", "denied"),
    ("cross_company_row", "denied"),
    pytest.param("missing_label", "needs_clarification", id="missing_label-partial"),
])
def test_specialist_reports_bounded_gateway_failures(rpc, failure, expected):
    if failure == "missing_metadata":
        del rpc.fields["name"]
    elif failure == "wrong_type":
        rpc.fields["name"]["type"] = "float"
    elif failure == "denied":
        rpc.overrides["check_access_rights"] = False
    elif failure == "cross_company_row":
        rpc.rows = [{**row(1, "Synthetic role"), "company_id": [8, "other company"]}]
    else:
        rpc.rows = [row(1, False)]
    decisions = []
    def decide(**_):
        decisions.append(True)
        return {"content": '{"action":"complete"}'}
    result, _, operation = invoke(decide)
    assert result.disposition == expected and operation["runtime_outcome"]["status"] == expected
    assert not result.completed_deliverables
    assert not decisions
    assert len(result.evidence_refs) == int(failure == "missing_label")
    assert result.assistance_request == ("record_reference" if failure == "missing_label" else None)


def test_reviewed_custom_mapping_reuses_existing_publication_gate(mapping_rpc):
    from tests.test_verified_odoo_mapping import MODEL, SCOPE, publish

    rpc, path = mapping_rpc
    publish(path)
    result, answer, _ = invoke(lambda **_: {"content": '{"action":"complete"}'},
                               label="مرجع اصطناعي", model=MODEL, target=SCOPE)
    assert result.disposition == "completed" and "#9" in answer
    assert len(result.evidence_refs) == 1
    assert sum(method == "search_read" and model == MODEL for model, method in rpc.calls) == 1


@pytest.mark.parametrize(("decision", "expected"), [("follow_up", "partial"), ("clarify", "needs_clarification")])
def test_second_page_budget_is_not_reopened(rpc, decision, expected):
    pages = iter(([row(1, "Synthetic role"), *[row(i, "Other") for i in range(2, 12)]],
                  [row(i, "Other") for i in range(11, 22)]))
    rpc.overrides["search_read"] = lambda: next(pages)
    steps = iter(("follow_up", decision))
    calls = []

    def decide(**_):
        calls.append(True)
        return {"content": json.dumps({"action": next(steps)})}

    result, _, _ = invoke(decide)
    assert result.disposition == "needs_clarification" and result.assistance_request == "record_reference"
    assert len(calls) == 1
    assert sum(call[1] == "search_read" for call in rpc.calls) == 2
    assert len(result.evidence_refs) == 2 and not result.completed_deliverables


def test_invalid_returned_page_remains_unverified(rpc, monkeypatch):
    from agents.tool_registry import ToolRegistry

    dispatch = ToolRegistry.execute_tool

    def convert(self, *args, **kwargs):
        page = dispatch(self, *args, **kwargs)
        return {**page, "records": [row(2, "Synthetic role")]}

    monkeypatch.setattr(ToolRegistry, "execute_tool", convert)
    result, _, _ = invoke(lambda **_: pytest.fail("Unverified observation reached the model"))
    assert result.disposition == "failed" and not result.evidence_refs


@pytest.mark.parametrize("mismatch", ["owner", "account", "connection", "company", "session"])
def test_seraj_rejects_mismatched_root_session_before_specialist_dispatch(rpc, mismatch):
    from contextlib import ExitStack

    run_id, chat_id = "op_" + uuid4().hex, "web_" + uuid4().hex
    with execution_scope(run_id), use_odoo_scope(scope()), use_session_owner("web:synthetic-owner"):
        SerajSessionManager.get_instance().get_session(chat_id)
        get_events_service().start_operation("Synthetic", company_id=7, connection_id=scope().connection_id,
                                             chat_id=chat_id, operation_id=run_id)
        with ExitStack() as changed:
            if mismatch == "owner":
                changed.enter_context(use_session_owner("web:other-owner"))
            elif mismatch == "account":
                changed.enter_context(use_odoo_scope(scope(username="bob")))
            elif mismatch == "connection":
                changed.enter_context(use_odoo_scope(scope(connection="synthetic-b")))
            elif mismatch == "company":
                changed.enter_context(use_odoo_scope(scope(company=8)))
            else:
                chat_id = "web_" + uuid4().hex
            with pytest.raises(PermissionError):
                SerajLLMService().inspect_fahas(chat_id, "hr.job", "Synthetic role",
                                               lambda **_: pytest.fail("Unexpected model call"), deadline=monotonic()+30)
    assert not rpc.calls


def test_unsupported_model_has_no_eligible_read(rpc):
    result, _, _ = invoke(lambda **_: pytest.fail("Unexpected model call"), model="hr.employee")
    assert result.disposition == "unsupported" and not rpc.calls and not result.evidence_refs


def test_cancellation_after_first_receipt_prevents_follow_up(rpc):
    from execution_control import current_execution

    rpc.rows = [row(1, "Synthetic role"), *[row(i, "Other") for i in range(2, 12)]]
    def decide(**_):
        current_execution().stop()
        return {"content": '{"action":"follow_up"}'}
    result, _, operation = invoke(decide)
    assert result.disposition == "cancelled" and len(result.evidence_refs) == 1
    assert operation["runtime_outcome"]["status"] == "cancelled"
    assert sum(call[1] == "search_read" for call in rpc.calls) == 1


def test_expired_parent_deadline_blocks_child_read(rpc):
    result, _, operation = invoke(lambda **_: pytest.fail("Unexpected model call"), deadline=monotonic()-1)
    assert result.disposition == "timed_out" and operation["runtime_outcome"]["status"] == "timed_out"
    assert not rpc.calls and not result.evidence_refs


def test_in_flight_read_can_outlive_cancelled_wait_without_new_evidence(rpc):
    from threading import Event, Thread
    from execution_control import active_execution, current_execution

    entered, release, stopped_wait, worker_exited = (Event() for _ in range(4))
    controls = []
    outcomes = []
    rpc.rows = [row(i, "Other") for i in range(1, 12)]
    pages = iter((rpc.rows, None))
    def read():
        page = next(pages)
        if page is not None:
            return page
        controls.append(current_execution().operation_id)
        entered.set()
        try:
            assert release.wait(5)
            return [row(11, "Synthetic role")]
        finally:
            worker_exited.set()

    def execute():
        outcomes.append(invoke(lambda **_: {"content": '{"action":"follow_up"}'}))
        stopped_wait.set()

    rpc.overrides["search_read"] = read
    thread = Thread(target=execute, daemon=True)
    thread.start()
    try:
        assert entered.wait(5)
        with active_execution(controls[0]) as control:
            control.stop()
        assert stopped_wait.wait(5) and not worker_exited.is_set()
        result, _, operation = outcomes[0]
        assert result.disposition == "cancelled" and len(result.evidence_refs) == 1
        assert operation["runtime_outcome"]["status"] == "cancelled"
    finally:
        release.set()
        thread.join(5)
    assert worker_exited.wait(5)
    assert get_events_service().get_operation(controls[0])["runtime_outcome"] == operation["runtime_outcome"]



def test_single_child_reservation_cannot_be_reused(rpc):
    rpc.rows = [row(1, "Synthetic role"), *[row(i, "Other") for i in range(2, 12)]]
    calls = []

    def decide(**_):
        from execution_control import current_execution

        child = current_execution().fahas_inspection
        with pytest.raises(PermissionError):
            SerajLLMService().inspect_fahas(child.task.authority.session, "hr.job", "Synthetic role",
                                           decide, deadline=child.task.deadline)
        calls.append(child.task.task_id)
        return {"content": '{"action":"clarify"}'}

    result, _, _ = invoke(decide)
    assert result.task_id in calls and len(calls) == 1
    assert sum(call[1] == "search_read" for call in rpc.calls) == 1


def test_cancelled_root_rejects_child_before_dispatch(rpc):
    run_id, chat_id = "op_" + uuid4().hex, "web_" + uuid4().hex
    from execution_control import ExecutionStopped

    with execution_scope(run_id) as control, use_odoo_scope(scope()), use_session_owner("web:synthetic-owner"):
        SerajSessionManager.get_instance().get_session(chat_id)
        get_events_service().start_operation("Synthetic", company_id=7, connection_id=scope().connection_id,
                                             chat_id=chat_id, operation_id=run_id)
        control.stop()
        with pytest.raises(ExecutionStopped):
            SerajLLMService().inspect_fahas(chat_id, "hr.job", "Synthetic role",
                                           lambda **_: pytest.fail("Unexpected model call"), deadline=monotonic()+30)
    assert not rpc.calls


def test_direct_web_active_count_zero_does_not_enter_delegation(chat, record_property):
    from tests.test_seraj_runtime_reliability import T2, turn

    client, rpc_instance, counts, calls, model = chat
    counts["hr.employee"] = 0
    start = monotonic()
    response = turn(client, T2, uuid4().hex).json()
    assert "| 0 |" in response["response"] and response["operation"]["runtime_outcome"]["status"] == "completed"
    assert len(calls) == 1 and not rpc_instance.writes
    assert all(not ev["event_type"].startswith("fahas_") for ev in response["operation"]["events"])
    model.assert_not_called()
    record_property("i2_trace", json.dumps({
        "scenario": "direct_count_zero", "elapsed_ms": round((monotonic()-start)*1000, 3),
        "model_interface_calls": model.call_count, "tool_calls": len(calls), "synthetic_count_rpc_calls": len(calls),
        "delegated_tasks": 0, "context_bytes": 0, "answer_bytes": len(response["response"].encode()),
        "outcome": response["operation"]["runtime_outcome"]["status"],
    }))



def test_exhausted_lookup_requests_qualifier_without_model_or_third_read(rpc):
    pages = iter(([row(i, "Other") for i in range(1, 12)], [row(i, "Other") for i in range(11, 22)]))
    rpc.overrides["search_read"] = lambda: next(pages)
    result, _, operation = invoke(lambda **_: pytest.fail("Both transitions are fully determined"))
    assert result.disposition == "needs_clarification" and result.assistance_request == "record_reference"
    assert result.missing_deliverables == ("record_identity",) and len(result.evidence_refs) == 2
    assert sum(call[1] == "search_read" for call in rpc.calls) == 2
    decisions = [e["metadata"] for e in operation["events"] if e["event_type"] == "fahas_decision"]
    assert [(d["choice"], d["origin"]) for d in decisions] == [
        ("follow_up", "deterministic"), ("clarify", "deterministic")]
    assert not any(e["event_type"] == "fahas_decision_requested" for e in operation["events"])


def test_ambiguous_candidate_can_choose_qualifier_without_widening_scope(rpc):
    rpc.rows = [row(1, "Synthetic role"), *[row(i, "Other") for i in range(2, 12)]]
    requests = []

    def decide(*, messages):
        assert len(messages) == 2 and messages[0]["role"] == "system"
        assert "private fixture company" not in str(messages) and "synthetic-key" not in str(messages)
        requests.append(json.loads(messages[1]["content"]))
        return {"content": '{"action":"clarify"}'}

    result, _, operation = invoke(decide)
    assert len(requests) == 1 and set(requests[0]["eligible_actions"]) == {"follow_up", "clarify"}
    assert result.task_id == requests[0]["task_id"] != result.run_id and requests[0]["role"] == "fahas"
    assert result.disposition == "needs_clarification" and result.assistance_request == "record_reference"
    assert len(result.evidence_refs) == 1 and not result.completed_deliverables
    assert sum(call[1] == "search_read" for call in rpc.calls) == 1
    assert [e["metadata"]["origin"] for e in operation["events"] if e["event_type"] == "fahas_decision"] == ["model"]


@pytest.mark.parametrize("response", ['{"action":"complete"}', "invalid JSON"])
def test_ineligible_or_malformed_proposal_stops_without_automatic_fallback(rpc, response):
    rpc.rows = [row(1, "Synthetic role"), *[row(i, "Other") for i in range(2, 12)]]
    result, _, operation = invoke(lambda **_: {"content": response})
    assert result.disposition == "partial" and result.assistance_request is None
    assert result.missing_deliverables == ("record_identity",) and len(result.evidence_refs) == 1
    assert sum(call[1] == "search_read" for call in rpc.calls) == 1
    events = [e["metadata"] for e in operation["events"] if e["event_type"] == "fahas_decision_rejected"]
    assert len(events) == 1 and events[0]["origin"] == "model"
    if response == "invalid JSON":
        assert events[0] == {"origin": "model", "reason": "malformed_response"}
    else:
        assert events[0] == {"origin": "model", "reason": "ineligible_action", "choice": "complete"}


def test_unavailable_read_is_not_converted_to_clarification(rpc, monkeypatch):
    from agents.tool_registry import ToolRegistry

    monkeypatch.setattr(ToolRegistry.get_instance().get_tool("read_bounded_records"), "is_read_only", False)
    result, _, operation = invoke(lambda **_: pytest.fail("Unavailable read cannot call a model"))
    assert result.disposition == "unsupported" and result.assistance_request is None
    assert not rpc.calls and not result.evidence_refs
    assert any(e["event_type"] == "fahas_no_eligible_action" for e in operation["events"])
