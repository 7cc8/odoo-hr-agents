from unittest.mock import Mock

import pytest

from agents.katib_agent import KatibAgent, KatibSecurityError
from odoo_config_manager import OdooExecutionScope


@pytest.mark.parametrize(
    ("operation", "eligible"),
    [("warning", False), ("disciplinary", False), ("contract_amendment", False),
     ("letter", False), ("letter", True)],
)
def test_katib_drafts_only_for_eligible_plans(monkeypatch, operation, eligible):
    gateway = Mock()
    provider = Mock()
    provider.call.return_value = {"content": "مسودة اصطناعية"}
    agent = KatibAgent(gateway=gateway)
    agent.llm_provider = provider
    scope = OdooExecutionScope("fixture", {"db": "fixture"}, 7)
    monkeypatch.setattr(agent, "_planning_scope", lambda: scope)
    denied_gateway = Mock(side_effect=KatibSecurityError("fixture denied"))
    monkeypatch.setattr(agent, "_get_gateway", denied_gateway)
    perception = agent.perceive({"action_type": operation, "values": {"name": "fixture"}})
    if operation == "letter" and not eligible:
        # Inject the decision of an upstream policy. The drafting-only request
        # otherwise qualifies without needing an Odoo write gateway.
        perception["eligibility"] = {"status": "rejected", "rejection_reason": "fixture denied"}
    plan = agent.plan(perception)
    assert plan["is_eligible"] is eligible
    result = agent.execute(plan)
    reflection = agent.reflect(perception, plan, result)
    print(f"operation={operation} eligible={eligible} provider_calls={provider.call.call_count} "
          f"success={result['success']} reflected={reflection['success']} writes={len(gateway.mock_calls)}")
    assert provider.call.call_count == int(eligible)
    assert result["success"] is reflection["success"] is eligible
    if eligible:
        assert result["drafted_letter_text"] == "مسودة اصطناعية"
        denied_gateway.assert_not_called()
    else:
        assert result["errors"] == ["fixture denied"]
        assert "drafted_letter_text" not in result
    assert not gateway.mock_calls


def test_hares_explanation_does_not_override_deterministic_deny():
    from agents.base_agent import AgentGoal
    from agents.hares_agent import Environment, HaresAgent, OperationType, SecurityDecision

    guard = HaresAgent(environment=Environment.PRODUCTION.value)
    provider = Mock()
    provider.call.return_value = {"content": "توصية اصطناعية بالسماح"}
    guard.llm_provider = provider
    goal = AgentGoal(objective="fixture write decision")
    perception = guard.perceive(goal, {
        "operation": {"type": OperationType.WRITE, "model": "hr.employee"},
        "database": "fixture-production",
    })
    plan = guard.plan(goal, perception)
    result = guard.execute(plan)
    reflection = guard.reflect(goal, plan, result)
    assert result["decision"] == SecurityDecision.DENY
    assert result["violations"]
    assert result["security_summary"] == "توصية اصطناعية بالسماح"
    assert reflection.success and not reflection.should_retry
    provider.call.assert_called_once()
