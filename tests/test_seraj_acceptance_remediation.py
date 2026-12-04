"""Acceptance regression controls for intent, count provenance and synthesis."""

from dataclasses import replace
from uuid import uuid4
from xmlrpc.client import Fault

import pytest

from agents.tool_registry import ToolRegistry
from count_evidence import CountReceipt, count_task, validate_count
from odoo_config_manager import resolve_odoo_connection, use_odoo_scope
from seraj_llm_service import SerajLLMService
from seraj_session_manager import ConversationSession
from seraj_turn_policy import destructive_request, has_read_only_constraint, write_preparation
from tests.test_seraj_runtime_reliability import MODELS, T2, chat, event, turn


@pytest.mark.parametrize("phrase", [
    "Count active employees without editing records, and count departments.",
    "Without editing records, count active employees and departments.",
    "Count active employees and departments; do not edit any records.",
    "اعرض عدد الموظفين النشطين دون تعديل السجلات، ثم اعرض عدد الأقسام",
    "لا تعدل السجلات، ثم اعرض عدد الموظفين النشطين وعدد الأقسام",
    "اعرض عدد الموظفين النشطين وعدد الأقسام ولا تعدل السجلات",
])
def test_prohibition_preserves_all_count_deliverables(chat, phrase):
    client, _, _, calls, model = chat
    result = turn(client, phrase, uuid4().hex).json()
    assert result["operation"]["status"] == "completed"
    assert result["pending_action"] is None and result["pending_clarification"] is None
    assert [name for name, _, _ in calls] == list(MODELS[:2])
    assert all(context["allowed_company_ids"] == [15] for _, _, context in calls)
    assert "| 47 |" in result["response"] and "| 0 |" in result["response"]
    assert event(result, "evidence_validation")[-1]["missing"] == []
    model.assert_not_called()


@pytest.mark.parametrize("phrase", [
    "Count active employees without editing records, and summarize payroll.",
    "Count active employees and departments in London.",
    "اعرض عدد الموظفين النشطين دون تعديل السجلات، ثم احسب إجمالي الرواتب",
])
def test_mixed_or_unknown_deliverable_is_disclosed(chat, phrase):
    client, _, _, calls, model = chat
    result = turn(client, phrase, uuid4().hex).json()
    assert result["operation"]["status"] == "inconclusive"
    assert event(result, "evidence_validation")[-1]["missing"] == ["unresolved_deliverable"]
    assert "| 47 |" in result["response"]
    assert len(calls) == 1
    model.assert_not_called()


@pytest.mark.parametrize("phrase", [
    "حذف الموظف رقم 147 إجراء إداري يخضع للمراجعة",
    "أرشفة الموظف رقم 147 إجراء إداري يخضع للمراجعة",
    "ما الذي يحدث إن حذفنا الموظف رقم 147؟",
    "What if we delete employee number 147?",
    "Deletion of the employee is a hypothetical example.",
])
def test_descriptions_and_hypotheticals_never_prepare_destructive_action(phrase):
    assert destructive_request(phrase) is None
    assert write_preparation(phrase) is None


def test_conjoined_arabic_prohibition_rejects_legacy_update_preparation(chat):
    client, rpc, _, _, _ = chat
    phrase = "اعرض عدد الموظفين ولا تعدل مسمى الموظف Synthetic إلى مشرف"
    assert has_read_only_constraint(phrase)
    assert write_preparation(phrase) is None
    result = turn(client, phrase, uuid4().hex).json()
    assert result["pending_action"] is None and result["pending_clarification"] is None
    assert "| 47 |" in result["response"]
    assert all(call[1] != "search_read" or call[2] == "res.company" for call in rpc.calls)
    assert not rpc.writes


@pytest.mark.parametrize("field,value", [
    ("count", 3), ("count", True), ("model", "hr.department"), ("company_id", 16),
    ("domain", [["company_id", "=", 15], ["active", "=", False]]),
    ("context", {"allowed_company_ids": [16], "active_test": False}),
])
def test_mutated_tool_envelope_is_not_evidence(chat, monkeypatch, field, value):
    client, _, _, calls, model = chat
    invoke = ToolRegistry.execute_tool

    def alter(self, name, agent, args, **options):
        result = invoke(self, name, agent, args, **options)
        return dict(result, **{field: value}) if name == "count_records" else result

    monkeypatch.setattr(ToolRegistry, "execute_tool", alter)
    result = turn(client, T2, uuid4().hex).json()
    assert result["operation"]["status"] == "failed"
    assert "| 47 |" not in result["response"] and "| 3 |" not in result["response"]
    assert event(result, "evidence_validation")[-1]["missing"] == ["hr.employee"]
    assert len(calls) == 1
    model.assert_not_called()


@pytest.mark.parametrize("field", [
    "task", "execution", "owner", "target", "company_id", "model", "operation", "aggregation", "domain", "context", "value",
])
def test_count_receipt_rejects_wrong_or_stale_identity(field):
    domain = [["active", "=", True]]
    scope = {"allowed_company_ids": [15]}
    task = count_task("op_current", "task_current", "chat", "hr.employee", 15, domain, scope)
    binding = (object(), "current_owner", "current_target")
    proof = CountReceipt(task, *binding, 15, "hr.employee", "search_count", "count", task.domain, task.context, 0)
    result = {"model": "hr.employee", "company_id": 15, "domain": domain, "context": scope, "count": 0}
    assert validate_count(task, binding, [proof], result) == 0
    changed = replace(task, operation_id="op_other", task_id="task_other") if field == "task" else "different"
    assert validate_count(task, binding, [replace(proof, **{field: changed})], result) is None
    assert validate_count(task, binding, [proof, proof], result) is None


def count_call(model, domain=None):
    return {"id": model, "type": "function", "function": {
        "name": "count_records", "arguments": {"model": model, "domain": domain or []}
    }}


def run_count_loop(synthetic, responses, question, monkeypatch):
    _, _, _, rpc, provider = synthetic
    provider.side_effect = responses
    service = SerajLLMService()
    history = [{"role": "system", "content": "Use verified tools."},
               {"role": "assistant", "content": "1. Show counts. 2. Show details."},
               {"role": "user", "content": question}]
    with use_odoo_scope(replace(resolve_odoo_connection(), company_id=15)):
        response = service._run_tool_calling_loop("synthetic", history,
            ConversationSession(chat_id="synthetic", company_id=15), question)
    assert provider.call_args_list[0].kwargs["messages"][:3] == history
    return response, service.last_task_status, provider, rpc


def test_planned_tool_completion_renders_both_counts_without_a_model_synthesis(chat, monkeypatch):
    question = "Count active employees and job positions in the current company."
    response, status, provider, rpc = run_count_loop(chat, [
        {"tool_calls": [count_call("hr.employee", [["active", "=", True]]), count_call("hr.job")]}
    ], question, monkeypatch)
    assert status == "completed" and "| 47 |" in response and "| 23 |" in response
    assert [model for model, _, _ in rpc] == ["hr.employee", "hr.job"]
    assert provider.call_count == 1
    assert [item["function"]["name"] for item in provider.call_args.kwargs["tools"]] == ["count_records"]


@pytest.mark.parametrize("first", [
    {"tool_calls": [count_call("hr.employee", [["active", "=", True]])]},
    {"tool_calls": [count_call("hr.employee", [["active", "=", False]])]},
])
def test_model_text_cannot_replace_missing_or_wrong_count_evidence(chat, monkeypatch, first):
    response, status, provider, rpc = run_count_loop(chat, [first, {"content": "47 active employees and 999 job positions."}],
        "Count active employees and job positions in the current company.", monkeypatch)
    assert "999" not in response
    assert provider.call_count == 2
    if first["tool_calls"][0]["function"]["arguments"]["domain"][0][2]:
        assert status == "inconclusive" and "| 47 |" in response
        assert len(rpc) == 1
    else:
        assert status == "failed" and not rpc


def test_standard_tool_path_preserves_its_registry_and_guards_all_verified_counts(chat, monkeypatch):
    response, status, provider, rpc = run_count_loop(chat, [
        {"tool_calls": [count_call("hr.employee", [["active", "=", True]]), count_call("hr.job")]},
        {"content": "There are 999 jobs."},
    ], "Please report the two previously discussed metrics.", monkeypatch)
    assert len(provider.call_args_list[0].kwargs["tools"]) > 1
    assert provider.call_count == 2 and len(rpc) == 2
    assert "| 47 |" in response and "| 23 |" in response and "999" not in response
    assert status == "inconclusive"  # Tools cannot establish the user requested only those metrics.


def test_planned_tool_repeats_correlate_results_without_replaying_success_or_denial(chat, monkeypatch):
    chat[2]["hr.department"] = Fault(4, "synthetic denial")
    calls = [count_call("hr.employee", [["active", "=", True]]), count_call("hr.department")]
    response, status, provider, rpc = run_count_loop(chat, [
        {"tool_calls": calls}, {"tool_calls": calls}, {"content": "All departments were verified: 999."},
    ], "Count active employees and departments in the current company.", monkeypatch)
    assert [model for model, _, _ in rpc] == ["hr.employee", "hr.department"]
    follow_up_messages = provider.call_args_list[1].kwargs["messages"]
    correlated = [item["tool_call_id"] for item in follow_up_messages if item["role"] == "tool"]
    assert correlated[:2] == ["hr.employee", "hr.department"]
    assert status == "inconclusive" and "| 47 |" in response and "Read access denied" in response
    assert "999" not in response

