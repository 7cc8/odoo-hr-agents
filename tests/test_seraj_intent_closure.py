"""Targeted intent contracts exercised through the authenticated chat route."""

from uuid import uuid4

import pytest

from seraj_turn_policy import count_request, destructive_request, has_read_only_constraint, write_preparation
from tests.test_seraj_runtime_reliability import chat, event, turn


DESCRIPTIONS = [
    "أرشفة الموظف أحمد إجراء إداري يخضع للمراجعة",
    "تعديل راتب الموظف أحمد إجراء إداري يخضع للمراجعة",
    "إنشاء موظف جديد عملية إدارية",
    "أرشفة الموظف أحمد مسموحة بعد موافقة المدير",
    "أرشفة الموظف رقم 147 إجراء إداري",
    "هل يجوز أرشفة الموظف رقم 147؟",
    "إذا أردنا تعديل بيانات الموظف أحمد، ما الإجراء؟",
    "Archiving employee 147 requires approval.",
    "What if we archive employee 147?",
]
CONFLICTS = [
    "أرشف الموظف رقم 147 ولا تقم بتعديل البيانات",
    "أرشف الموظف رقم 147، ولا تقم بأي تعديل",
    "أريد أرشفة الموظف أحمد فأنا لا أريد أن يتم تعديل البيانات",
    "أرشف الموظف رقم 147؛ ولا تغير سجله",
    "Archive employee 147, but keep the records unchanged.",
    "Archive employee 147 and do not modify records.",
]
ARCHIVE_COMMANDS = [
    "أرشف الموظف رقم 147",
    "أرشف الموظف أحمد",
    "أريد أرشفة الموظف أحمد",
    "Archive employee 147",
    "أرشفة رقم 147",
    "أريد أن أرشف الموظف أحمد",
]


def employee(rpc):
    rpc.overrides["hr.employee", "search_read"] = [
        {"id": 147, "name": "أحمد", "company_id": [15, "Synthetic"], "active": True},
    ]


def data_for(client, prompt, cid, **options):
    response = turn(client, prompt, cid, **options)
    assert response.status_code == 200
    return response.json()


def assert_no_write_route(data):
    assert not any(e["event_type"] in {"record_inspection", "plan_prepared", "plan_consumed"}
                   for e in data["operation"]["events"])
    assert all(e.get("route") != "destructive_preview" for e in event(data, "turn_routing"))


@pytest.mark.parametrize("prompt", DESCRIPTIONS)
def test_descriptions_do_not_prepare_changes_fresh_or_pending(chat, prompt):
    client, rpc, _, _, _ = chat
    employee(rpc)
    assert destructive_request(prompt) is None and write_preparation(prompt) is None
    fresh = data_for(client, prompt, uuid4().hex)
    assert fresh["pending_action"] is None and fresh["pending_clarification"] is None
    assert_no_write_route(fresh)

    cid = uuid4().hex
    preview = data_for(client, "أرشف الموظف رقم 147", cid)
    approval = preview["pending_action"]["plan_id"]
    after = data_for(client, prompt, cid)
    assert after["pending_action"]["plan_id"] == approval
    assert after["pending_clarification"] is None
    assert_no_write_route(after)
    assert not rpc.writes


@pytest.mark.parametrize("prompt", CONFLICTS)
def test_conflicts_stop_before_lookup_or_plan_even_with_bound_choice(chat, prompt):
    client, rpc, _, _, model = chat
    cid = uuid4().hex
    seed = data_for(client, "احذف الموظف رقم 147", cid)
    pending = seed["pending_clarification"]
    before = len([call for call in rpc.calls if call[2] == "hr.employee"])
    assert has_read_only_constraint(prompt)
    for session, options in [(uuid4().hex, {}), (cid, {"choice": {"id": pending["clarification_id"], "action": "archive"}})]:
        data = data_for(client, prompt, session, **options)
        assert data["operation"]["status"] == "waiting_clarification"
        assert event(data, "turn_routing")[-1]["route"] == "conflicting_constraints"
        assert data["pending_action"] is None
        assert_no_write_route(data)
    assert len([call for call in rpc.calls if call[2] == "hr.employee"]) == before
    model.assert_not_called()
    employee(rpc)
    accepted = data_for(client, "أرشفة", cid, choice={"id": pending["clarification_id"], "action": "archive"})
    assert accepted["operation"]["status"] == "waiting_approval"
    assert accepted["pending_action"]["record_id"] == 147
    assert not rpc.writes


def test_description_abandons_previous_destructive_clarification_without_selecting_it(chat):
    client, rpc, _, _, _ = chat
    cid = uuid4().hex
    seed = data_for(client, "احذف الموظف أحمد", cid)
    assert seed["pending_clarification"]
    data = data_for(client, DESCRIPTIONS[0], cid)
    assert data["pending_clarification"] is None and data["pending_action"] is None
    assert event(data, "clarification_lifecycle")[-1]["outcome"] == "abandoned"
    assert_no_write_route(data)
    assert not rpc.writes


def test_read_only_confirmation_does_not_consume_approval(chat):
    client, rpc, _, _, _ = chat
    employee(rpc)
    cid = uuid4().hex
    initial = data_for(client, "أرشف الموظف رقم 147", cid)
    approval = initial["pending_action"]["plan_id"]
    for prompt in [f"تأكيد {approval}، ولا تقم بتعديل البيانات", f"اعتمد {approval}، لا أريد أن يتم حذف أي سجل"]:
        assert has_read_only_constraint(prompt)
        result = data_for(client, prompt, cid)
        assert result["pending_action"]["plan_id"] == approval
        assert_no_write_route(result)
    assert not rpc.writes


@pytest.mark.parametrize("prompt", [
    "أرشف الموظف أحمد واحذف الموظف أحمد",
    "Archive employee 147, then restore employee 147.",
])
def test_compound_mutation_does_not_prepare_either_action(chat, prompt):
    client, rpc, _, _, model = chat
    data = data_for(client, prompt, uuid4().hex)
    assert data["operation"]["status"] == "waiting_clarification"
    assert data["pending_action"] is None and data["pending_clarification"] is None
    assert_no_write_route(data)
    assert not rpc.writes
    model.assert_not_called()


@pytest.mark.parametrize("prompt", ARCHIVE_COMMANDS)
def test_archive_imperative_and_delimited_shorthand_reach_preview_only(chat, prompt):
    client, rpc, _, _, _ = chat
    employee(rpc)
    result = data_for(client, prompt, uuid4().hex)
    assert result["pending_action"]["record_id"] == 147
    assert result["pending_action"]["action_type"] == "archive"
    assert result["operation"]["status"] == "waiting_approval"
    assert not rpc.writes


def test_positive_create_and_update_still_reach_preparation(chat):
    client, rpc, _, _, _ = chat
    for prompt in ("أنشئ موظفًا جديدًا", "أريد إنشاء موظف جديد"):
        create = data_for(client, prompt, uuid4().hex)
        assert create["operation"]["status"] == "waiting_clarification"
        assert create["pending_action"] is None
        assert "اسم الموظف" in create["response"]
        assert_no_write_route(create)
    update = data_for(client, "أريد تعديل بيانات الموظف أحمد", uuid4().hex)
    assert "التعديل المطلوب" in update["response"]
    assert update["operation"]["status"] == "waiting_clarification"
    assert update["pending_action"] is None and not rpc.writes


@pytest.mark.parametrize("prompt", [
    "اعرض عدد الموظفين النشطين وعدد الأقسام ثم قدم النتائج في جدول واضح",
    "اعرض عدد الموظفين النشطين، وعدد الأقسام؛ ثم رتّب النتائج في جدول",
    "Count active employees and departments, then present the results in a clear table.",
    "Count active employees without editing records, and count departments.",
    "Count active employees, keep the records unchanged, and count departments in a table.",
])
def test_table_presentation_and_read_only_constraints_preserve_metrics(chat, prompt):
    client, _, _, calls, model = chat
    parsed = count_request(prompt)
    assert not parsed.unresolved
    if "table" in prompt or "جدول" in prompt:
        assert parsed.presentation == "table"
    data = data_for(client, prompt, uuid4().hex)
    assert data["operation"]["status"] == "completed"
    assert "| 47 |" in data["response"] and "| 0 |" in data["response"]
    assert [entry[0] for entry in calls] == ["hr.employee", "hr.department"]
    assert event(data, "evidence_validation")[-1]["missing"] == []
    model.assert_not_called()


def test_table_cannot_hide_unsupported_output_or_business_deliverable(chat):
    client, _, _, calls, _ = chat
    data = data_for(client, "Count active employees and departments in a table, and export the payroll report.", uuid4().hex)
    assert data["operation"]["status"] == "inconclusive"
    assert event(data, "evidence_validation")[-1]["missing"] == ["unresolved_deliverable"]
    assert "| 47 |" in data["response"] and "| 0 |" in data["response"]
    assert len(calls) == 2



@pytest.mark.parametrize("prompt", [
    "الرجاء عرض عدد الموظفين فقط ولا تعدّل أي سجلات.",
    "يرجى حساب عدد الموظفين النشطين فقط، ومن دون تعديل السجلات.",
    "Count only active employees without editing records.",
])
def test_exclusive_read_request_returns_verified_count(chat, prompt):
    client, rpc, _, calls, model = chat
    data = data_for(client, prompt, uuid4().hex)
    assert data["operation"]["status"] == "completed"
    assert "| 47 |" in data["response"]
    assert [entry[0] for entry in calls] == ["hr.employee"]
    assert event(data, "evidence_validation")[-1]["missing"] == []
    assert_no_write_route(data)
    assert not rpc.writes
    model.assert_not_called()


def test_unqualified_nominal_count_statement_does_not_route_to_counts():
    assert count_request("عرض عدد الموظفين إجراء إداري") is None
