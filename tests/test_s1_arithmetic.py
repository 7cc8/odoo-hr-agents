"""S1 contracts for fixed HR formulas and the withdrawn code capability."""

import importlib.util
import json
from dataclasses import asdict, is_dataclass
from time import monotonic
from unittest.mock import Mock

import pytest

from agents.mudaqqiq_agent import MudaqqiqAgent
from agents.tool_registry import (
    HR_CALCULATION_TOOLS, InvalidToolArguments, ToolNotFound, ToolRegistry,
    register_hr_service_tools,
)
from execution_control import ExecutionStopped, execution_scope
from seraj_hr_context import calculate_chat_request
from seraj_llm_service import SerajLLMService
from seraj_session_manager import ConversationSession


@pytest.fixture
def registry(monkeypatch):
    result = ToolRegistry()
    monkeypatch.setattr(ToolRegistry, "_instance", result)
    register_hr_service_tools()
    return result


@pytest.mark.parametrize("tool,args,field,value", [
    ("calculate_end_of_service", {"basic_wage": 12000.5, "service_years": 1,
       "termination_reason": "employer_termination"}, "net_eosb_amount", 6000.25),
    ("calculate_gosi", {"basic_wage": 5000.0}, "total_employee", 487.5),
    ("calculate_overtime", {"basic_wage": 4800, "overtime_hours": 2.5}, "total_overtime_pay", 75.0),
    ("calculate_overtime", {"basic_wage": 4800, "overtime_hours": 0}, "total_overtime_pay", 0.0),
    ("calculate_overtime", {"basic_wage": 4800, "overtime_hours": -1}, "total_overtime_pay", 0.0),
    ("get_annual_leave_entitlement", {"service_years": 10**18}, "days", 30),
    ("validate_probation_period", {"days": 90}, "is_valid", True),
    ("validate_loan_deduction", {"monthly_wage": 10000, "installment": 250}, "is_valid", True),
    ("validate_loan_deduction", {"monthly_wage": 0, "installment": 1}, "is_valid", False),
])
def test_named_calculation_retains_existing_result(registry, tool, args, field, value):
    with execution_scope():
        first = registry.execute_tool(tool, "seraj", args, read_only=True)
        second = registry.execute_tool(tool, "seraj", args, read_only=True)
    assert first == second
    result = asdict(first) if is_dataclass(first) else first
    assert result[field] == value
    assert len(json.dumps(result, allow_nan=False, ensure_ascii=False).encode()) < 2048


@pytest.mark.parametrize("value", [True, "10", "result = 10", [10], {"value": 10},
                                  float("nan"), float("inf"), -float("inf"), 10**18 + 1, -(10**18 + 1)])
def test_named_calculation_rejects_invalid_scalar(registry, value):
    tool = registry.get_tool("calculate_overtime")
    original = Mock(wraps=tool.function)
    tool.function = original
    with pytest.raises(InvalidToolArguments):
        registry.execute_tool(tool.name, "seraj", {"basic_wage": value, "overtime_hours": 2})
    original.assert_not_called()
    assert tool.call_count == 0


@pytest.mark.parametrize("args", [
    {"basic_wage": 100}, {"basic_wage": 100, "overtime_hours": 2, "extra": [1]},
    '{"basic_wage":1e400,"overtime_hours":1}',
    '{"basic_wage":1e-10000,"overtime_hours":1}',
    '{"basic_wage":' + '0.' + '1' * 63 + ',"overtime_hours":1}',
    {"basic_wage": 100, "overtime_hours": 1, **dict.fromkeys("abcd")},
    '{"basic_wage":' + '9' * 4100 + ',"overtime_hours":1}',
    '{"basic_wage":100,"overtime_hours":1,"code":"result = 2"}',
])
def test_named_calculation_requires_bounded_closed_arguments(registry, args):
    with pytest.raises(InvalidToolArguments):
        registry.execute_tool("calculate_overtime", "seraj", args)


@pytest.mark.parametrize("tool,field,required", [
    ("calculate_end_of_service", "service_years", {"basic_wage": 1}),
    ("calculate_gosi", "basic_wage", {}),
    ("calculate_overtime", "overtime_hours", {"basic_wage": 1}),
    ("get_annual_leave_entitlement", "service_years", {}),
    ("validate_probation_period", "days", {}),
    ("validate_loan_deduction", "monthly_wage", {"installment": 1}),
])
def test_each_calculator_checks_required_fields_and_magnitude(registry, tool, field, required):
    for args in (required, {**required, field: 10**18 + 1}):
        with pytest.raises(InvalidToolArguments):
            registry.execute_tool(tool, "seraj", args)


def test_tiny_positive_loan_divisor_rejected(registry):
    with pytest.raises(InvalidToolArguments):
        registry.execute_tool("validate_loan_deduction", "seraj", {"monthly_wage": 1e-30, "installment": 10**18})


def test_large_accepted_loan_ratio_and_products_are_finite(registry):
    args = {"monthly_wage": 1e-18, "installment": 10**18}
    loan = registry.execute_tool("validate_loan_deduction", "seraj", args)
    assert not loan.is_valid
    assert 0 < loan.details["requested_percentage"] < 1e39
    args = {"basic_wage": 10**18, "gross_wage": 10**18, "overtime_hours": 10**18}
    overtime = registry.execute_tool("calculate_overtime", "seraj", args)
    assert 0 < overtime.total_overtime_pay < 1e36


@pytest.mark.parametrize("tool", ["run_hr_calculation_sandbox", "unknown_calculation"])
def test_unavailable_computation_never_dispatches_legacy(registry, tool):
    legacy = Mock()
    with pytest.raises(ToolNotFound):
        registry.execute_tool(tool, "seraj", {"code": "result = 2"}, read_only=True, legacy_reader=legacy, prefer_legacy=True)
    legacy.assert_not_called()
    assert importlib.util.find_spec("agents.code_sandbox") is None


@pytest.mark.parametrize("stop", ["cancelled", "deadline"])
def test_bound_calculator_obeys_root_stop_before_dispatch(registry, stop):
    with execution_scope() as control:
        if stop == "cancelled":
            control.stop()
        else:
            control.set_run_deadline(monotonic())
        with pytest.raises(ExecutionStopped):
            registry.execute_tool("calculate_overtime", "seraj", {"basic_wage": 100, "overtime_hours": 1})
    assert registry.get_tool("calculate_overtime").call_count == 0


def test_stopped_calculation_result_is_not_published(registry):
    tool = registry.get_tool("calculate_overtime")
    original = tool.function
    with execution_scope() as control:
        def stopped(**args):
            result = original(**args)
            control.stop()
            return result

        tool.function = stopped
        with pytest.raises(ExecutionStopped):
            registry.execute_tool(tool.name, "seraj", {"basic_wage": 100, "overtime_hours": 2})
    assert tool.call_count == 0


@pytest.mark.parametrize("amount", ["1000000000000000001", "1e5", "0." + "1" * 28, "9" * 38])
def test_chat_calculation_rejects_excessive_numeric_text(amount):
    with pytest.raises(ValueError, match="القيمة العددية"):
        calculate_chat_request(f"Calculate overtime for salary {amount} and 2 hours",
                               recall_policies=Mock(), mudaqqiq=MudaqqiqAgent())


def test_equivalent_overtime_tool_and_direct_chat(registry):
    query = "Calculate overtime for salary 4800 and 2.5 hours"
    gateway = Mock()
    label, answer, _ = calculate_chat_request(query, recall_policies=gateway, mudaqqiq=MudaqqiqAgent())
    result = registry.execute_tool("calculate_overtime", "seraj", {"basic_wage": 4800, "overtime_hours": 2.5})
    assert label == "calculate_overtime"
    assert f"{result.total_overtime_pay:,.2f}" in answer
    assert result.total_overtime_pay == 75
    gateway.assert_not_called()


def test_agent_boundary_omits_retired_source_and_private_calculation_args(registry, monkeypatch):
    import seraj_llm_service as service_module

    sink = Mock()
    monkeypatch.setattr(service_module, "get_events_service", lambda: sink)
    service = SerajLLMService()
    legacy = Mock()
    monkeypatch.setattr(service.fahas, "execute_query_task", legacy)
    ask = Mock(side_effect=[
        {"tool_calls": [
            {"id": "old", "function": {"name": "run_hr_calculation_sandbox",
                                       "arguments": '{"code":"synthetic-source-marker"}'}},
            {"id": "new", "function": {"name": "calculate_overtime",
                                       "arguments": '{"basic_wage":4801,"overtime_hours":2.5}'}},
        ]},
        {"content": "Calculated."},
    ])
    monkeypatch.setattr(service, "_call_llm", ask)
    service._run_tool_calling_loop("fixture", [], ConversationSession(chat_id="synthetic"), "أكمل", operation_id="synthetic")
    assert ask.call_count == 2
    assert registry.get_tool("calculate_overtime").call_count == 1
    legacy.assert_not_called()
    events = repr(sink.emit_event.call_args_list)
    assert "synthetic-source-marker" not in events and "4801" not in events
    assert "calculate_overtime" in events
    assert HR_CALCULATION_TOOLS <= registry.tools.keys()

