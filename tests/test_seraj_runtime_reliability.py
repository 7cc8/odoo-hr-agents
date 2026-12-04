"""Runtime reliability checks at the authenticated chat and RPC boundaries."""

from collections import Counter
from uuid import uuid4
from xmlrpc.client import Fault
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from agent_runtime import AgentSpec, run_agent
from seraj_llm_service import SerajLLMService
from seraj_session_manager import SerajSessionManager, use_session_owner
from seraj_turn_policy import destructive_request, has_read_only_constraint
from tests.conftest import TEST_WRITE_TOKEN
from web_service import app


T1 = (
    "اعرض لي عدد الموظفين النشطين في المنشأة المحددة وعدد الأقسام والمناصب الوظيفية الموجودة "
    "في نظام Odoo ثم قدم ملخصاً للنتائج في جدول واضح دون إنشاء أو تعديل أو حذف أي سجلات"
)
T2 = "كم عدد الموظفين النشطين في المنشأة الحالية؟"
T3 = "كم عدد الموظفين النشطين والأقسام والمناصب الوظيفية في المنشأة الحالية؟"
EN = (
    "Show counts for active employees, departments and job positions in the selected company "
    "in a clear table without creating, editing or deleting any records."
)
MODELS = ("hr.employee", "hr.department", "hr.job")


@pytest.fixture
def chat(offline_cockpit_odoo, monkeypatch):
    rpc = offline_cockpit_odoo
    rpc.membership[21] = [15, 16]
    counts = dict(zip(MODELS, (47, 0, 23)))
    requests = []
    original = rpc.execute_kw

    def execute(db, uid, key, model, method, args, options):
        if method != "search_count":
            return original(db, uid, key, model, method, args, options)
        requests.append((model, args[0], options.get("context", {})))
        result = counts[model]
        if isinstance(result, list):
            result = result.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(rpc, "execute_kw", execute)
    # Generic conversation may use a fluent response. It must never supply aggregate values.
    model = Mock(return_value={"content": "مرحباً! العدد هو 999.", "_provider_used": "local"})
    monkeypatch.setattr(SerajLLMService, "_call_llm", model)
    monkeypatch.setattr("llm_config_manager.check_local_health", lambda *_: {"available": True})
    with TestClient(app, headers={"X-API-Key": TEST_WRITE_TOKEN}) as client:
        yield client, rpc, counts, requests, model
    assert rpc.writes == []


def turn(client, message, chat_id, *, company=15, choice=None):
    payload = {
        "message": message, "chat_id": chat_id, "company_id": company,
        "operation_id": "op_" + uuid4().hex,
    }
    if choice is not None:
        payload["clarification_choice"] = choice
    return client.post("/api/seraj/chat", json=payload)


def event(data, event_type):
    return [e["metadata"] for e in data["operation"]["events"] if e["event_type"] == event_type]


@pytest.mark.parametrize("query,metrics", [(T1, MODELS), (T2, MODELS[:1]), (T3, MODELS), (EN, MODELS)])
def test_reports_only_verified_scoped_counts(chat, query, metrics):
    client, _, _, requests, model = chat
    data = turn(client, query, uuid4().hex).json()
    assert data["operation"]["status"] == "completed"
    assert data["pending_action"] is None and data["pending_clarification"] is None
    assert [row[0] for row in requests] == list(metrics)
    assert all(context["allowed_company_ids"] == [15] and ("company_id", "=", 15) in domain
               for _, domain, context in requests)
    assert ["active", "=", True] in requests[0][1]
    assert "| 47 |" in data["response"] and "999" not in data["response"]
    if len(metrics) > 1:
        assert "| 0 |" in data["response"] and "| 23 |" in data["response"]
    assert event(data, "evidence_validation")[-1]["outcome"] == "complete"
    model.assert_not_called()


@pytest.mark.parametrize("query", [
    "لا تحذف الموظف رقم 15", "اعرض الموظفين دون حذف أي سجل",
    "Show the records. Do not archive anyone.", "What does permanent deletion mean?",
    "سياسة حذف السجلات", "كم عدد الموظفين بعد عملية حذف السجلات؟",
])
def test_non_commands_do_not_open_destructive_preview(query):
    assert destructive_request(query) is None


@pytest.mark.parametrize("query", [
    "Please delete employee Synthetic", "أريد حذف الموظف رقم 147", "أرشفة القسم رقم 4", "Unarchive employee Synthetic",
])
def test_positive_command_is_recognized(query):
    assert destructive_request(query) is not None
    assert not has_read_only_constraint(query)


@pytest.mark.parametrize("message", [T2, "كم عدد الموظفين النشطين في المنشأة الحالية؟ لدي 1 سؤال", "سياسة حذف السجلات 2"])
def test_unrelated_or_numeric_turn_abandons_clarification(chat, message):
    client, _, _, _, _ = chat
    cid = uuid4().hex
    first = turn(client, "احذف الموظف رقم 147", cid).json()
    assert first["operation"]["status"] == "waiting_clarification"
    assert first["pending_clarification"]["clarification_id"]
    resumed = turn(client, message, cid).json()
    assert resumed["pending_clarification"] is None and resumed["pending_action"] is None
    assert event(resumed, "clarification_lifecycle")[-1]["outcome"] == "abandoned"
    if message == T2:
        assert "| 47 |" in resumed["response"] and resumed["operation"]["status"] == "completed"


def test_structured_choice_can_prepare_preview_but_cannot_write(chat):
    client, rpc, _, _, _ = chat
    rpc.overrides["hr.employee", "search_read"] = [
        {"id": 147, "name": "Synthetic subject", "company_id": [15, "Synthetic company"], "active": True},
    ]
    cid = uuid4().hex
    initial = turn(client, "احذف الموظف رقم 147", cid).json()
    choice = {"id": initial["pending_clarification"]["clarification_id"], "action": "archive"}
    invalid = turn(client, "حذف نهائي", cid, choice=choice).json()
    assert invalid["pending_action"] is None and invalid["pending_clarification"] is not None
    assert event(invalid, "clarification_lifecycle")[-1]["outcome"] == "rejected"
    valid = turn(client, "أرشفة", cid, choice=choice).json()
    assert valid["pending_clarification"] is None
    assert valid["pending_action"]["action_type"] == "archive"
    assert valid["operation"]["status"] == "waiting_approval"
    assert event(valid, "clarification_lifecycle")[-1]["outcome"] == "resolved"
    replay = turn(client, "أرشفة", cid, choice=choice).json()
    assert replay["operation"]["status"] == "failed"
    assert rpc.writes == []


@pytest.mark.parametrize("field,value,outcome", [
    ("expires_at", 0, "expired"), ("company_id", 16, "invalidated"),
    ("owner", "web:another-owner", "invalidated"),
    ("connection_identity", "other-connection", "invalidated"),
])
def test_expired_or_mismatched_binding_never_prepares_preview(chat, field, value, outcome):
    client, _, _, _, _ = chat
    cid = uuid4().hex
    initial = turn(client, "احذف الموظف رقم 147", cid).json()
    session = SerajSessionManager.get_instance().sessions[cid]
    session.clarification_binding[field] = value
    choice = {"id": initial["pending_clarification"]["clarification_id"], "action": "delete"}
    data = turn(client, "حذف نهائي", cid, choice=choice).json()
    assert data["operation"]["status"] == "failed"
    assert data["pending_clarification"] is None and data["pending_action"] is None
    assert event(data, "clarification_lifecycle")[-1]["outcome"] == outcome


def test_pending_clarification_is_isolated_by_chat_owner_and_company(chat):
    client, _, _, _, _ = chat
    cid = uuid4().hex
    turn(client, "احذف الموظف رقم 147", cid)
    assert turn(client, T2, cid, company=16).status_code == 404
    with TestClient(app, headers={"X-API-Key": TEST_WRITE_TOKEN}) as other:
        assert turn(other, T2, cid).status_code == 404
    assert turn(client, T2, uuid4().hex).json()["pending_clarification"] is None
    session = SerajSessionManager.get_instance().sessions[cid]
    with use_session_owner(session.owner):
        assert session.pending_clarification["type"] == "clarify_delete_or_archive"


def test_partial_denied_and_transient_read_recovery(chat):
    client, _, counts, requests, model = chat
    counts["hr.employee"] = [ConnectionError("secret transient detail"), 47]
    counts["hr.department"] = Fault(4, "secret permission detail")
    counts["hr.job"] = [TimeoutError("secret timeout"), TimeoutError("secret timeout")]
    data = turn(client, T3, uuid4().hex).json()
    assert data["operation"]["status"] == "inconclusive"
    assert "| 47 |" in data["response"] and "غير مكتملة" in data["response"]
    assert "صلاحية القراءة" in data["response"] and "secret" not in data["response"]
    assert Counter(model_name for model_name, _, _ in requests) == dict(zip(MODELS, (2, 1, 2)))
    status = event(data, "evidence_validation")[-1]
    assert status["outcome"] == "partially_complete" and status["missing"] == list(MODELS[1:])
    assert status["tool_call_count"] == 5
    assert all("secret" not in str(e) for e in data["operation"]["events"])
    model.assert_not_called()


@pytest.mark.parametrize("result,outcome", [(Fault(4, "private"), "denied"), (True, "failed")])
def test_entirely_unverified_or_denied_counts_are_failed(chat, result, outcome):
    client, _, counts, _, _ = chat
    counts["hr.employee"] = result
    data = turn(client, T2, uuid4().hex).json()
    assert data["operation"]["status"] == "failed"
    assert event(data, "evidence_validation")[-1]["outcome"] == outcome
    assert "| 0 |" not in data["response"] and "private" not in data["response"]


def test_company_needed_and_unknown_filter_cannot_widen_scope(chat):
    client, _, _, requests, model = chat
    for question, company in [(T2, None), ("How many active employees are in the named Zurich company?", 15)]:
        data = turn(client, question, uuid4().hex, company=company).json()
        assert data["operation"]["status"] == "waiting_clarification"
    assert not requests
    model.assert_not_called()


@pytest.mark.parametrize("calls", [{"function": {"name": "count_records"}}, [None],
                                  [{"function": "invalid"}], [{"function": {"name": 123}}]])
def test_malformed_tool_envelope_fails_without_running_tools(calls):
    execute = Mock()
    result = run_agent(AgentSpec("seraj", []), [], call_llm=lambda *_: {"tool_calls": calls},
                       execute_tool=execute)
    assert not result.answered and result.last_tool_error
    execute.assert_not_called()


def test_plain_conversation_can_answer_without_tools(chat):
    client, _, _, requests, model = chat
    data = turn(client, "مرحباً، كيف يمكنني استخدام التطبيق؟", uuid4().hex).json()
    assert data["operation"]["status"] == "completed" and not requests
    assert len(event(data, "model_dispatch")) == 1
    assert event(data, "model_response")[-1]["tool_call_count"] == 0
    assert not event(data, "read_evidence_attempt")
    model.assert_called_once()


def test_read_only_constraint_prevents_legacy_write_preparation(chat):
    client, rpc, _, requests, _ = chat
    data = turn(client, "لا أريد أن تعدّل سجل الموظف رقم 15 أو تنشئ سجلًا جديدًا", uuid4().hex).json()
    assert data["pending_action"] is None and data["pending_clarification"] is None
    assert rpc.writes == [] and not requests


def test_record_choice_is_limited_to_listed_records(chat):
    client, rpc, _, _, _ = chat
    cid = uuid4().hex
    records = [
        {"id": rid, "name": f"Synthetic {rid}", "company_id": [15, "Synthetic"], "active": True}
        for rid in (147, 148)
    ]
    rpc.overrides["hr.employee", "search_read"] = records
    first = turn(client, "أرشفة الموظف التجريبي", cid).json()
    assert first["pending_clarification"]["record_ids"] == [147, 148]
    rejected = turn(client, "أرشفة رقم 149", cid).json()
    assert rejected["pending_action"] is None
    assert event(rejected, "clarification_lifecycle")[-1]["outcome"] == "rejected"
    rpc.overrides["hr.employee", "search_read"] = records[:1]
    accepted = turn(client, "أرشفة رقم 147", cid).json()
    assert accepted["pending_action"]["record_id"] == 147
    assert accepted["operation"]["status"] == "waiting_approval"
    assert rpc.writes == []


def test_invalid_model_envelope_marks_conversation_failed(chat):
    client, _, _, requests, model = chat
    model.return_value = {"content": "I fabricated a result.", "tool_calls": {"function": {"name": "count_records"}}}
    data = turn(client, "هل يمكنك مساعدتي؟", uuid4().hex).json()
    assert data["operation"]["status"] == "failed" and not requests
    assert event(data, "model_tool_validation")[-1]["outcome"] == "malformed_tool_calls"
    assert "fabricated" not in data["response"]


def test_cancelled_aggregate_does_not_continue_or_report_completion(chat):
    from execution_control import ExecutionStopped

    client, _, counts, requests, _ = chat
    counts["hr.employee"] = ExecutionStopped("cancelled", "cancelled", False)
    data = turn(client, T3, uuid4().hex).json()
    assert data["status"] == "cancelled"
    assert [row[0] for row in requests] == ["hr.employee"]
    assert not event(data, "evidence_validation")


@pytest.mark.parametrize("query", ["كم عدد الموظفين المؤرشفين؟", "How many inactive employees are in the selected company?"])
def test_inactive_count_preserves_existing_archive_query_support(chat, query):
    client, _, _, requests, model = chat
    data = turn(client, query, uuid4().hex).json()
    assert data["operation"]["status"] == "completed" and "| 47 |" in data["response"]
    [[_, domain, context]] = requests
    assert ["active", "=", False] in domain and context["active_test"] is False
    assert context["allowed_company_ids"] == [15]
    model.assert_not_called()


def test_active_and_inactive_counts_are_distinct_evidence(chat):
    client, _, counts, requests, model = chat
    counts["hr.employee"] = [47, 9]
    query = "How many active employees and inactive employees are in the current company?"
    data = turn(client, query, uuid4().hex).json()
    assert "| Active employees | 47 |" in data["response"]
    assert "| Inactive employees | 9 |" in data["response"]
    assert data["operation"]["status"] == "completed"
    assert [next(condition[2] for condition in domain if condition[0] == "active")
            for _, domain, _ in requests] == [True, False]
    model.assert_not_called()
