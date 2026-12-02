import json
from unittest.mock import Mock

from agents.musleh_agent import DECISION_ESCALATE, MuslehAgent, create_musleh_diagnostic_goal
from agents.muwaffaq_agent import MatchDecision, MuwaffaqAgent
from agents.sijil_agent import SijilAgent


def test_muwaffaq_exact_match_completes_with_deterministic_evidence():
    agent = MuwaffaqAgent()
    provider = Mock()
    agent.llm_provider = provider
    candidates = [{"id": 7, "name": "Fixture Alpha"}, {"id": 9, "name": "Fixture Beta"}]
    result = agent.find_match({"query": "Fixture Alpha", "candidates": candidates})
    assert result["status"] == "matched"
    assert result["best_match"]["id"] == "7"
    assert result["best_match"]["confidence"] == 1.0
    assert result["decision"] == MatchDecision.ACCEPT_MATCH
    provider.call.assert_not_called()


def test_sijil_public_audit_counts_only_synthetic_fixture(tmp_path):
    agent = SijilAgent(logs_dir=tmp_path)
    provider = Mock()
    provider.call.return_value = {"content": "خلاصة اصطناعية"}
    agent.llm_provider = provider
    ledger = tmp_path / agent.audit_log_files[0]
    ledger.write_text(json.dumps({
        "timestamp": "2026-01-02T12:00:00+00:00", "agent": "katib",
        "operation_type": "create", "success": True, "record_id": 71,
    }) + "\n", encoding="utf8")
    result = agent.audit({})
    assert result["summary"]["total_operations"] == 1
    assert result["decision"] is not None
    provider.call.assert_called_once()


def test_musleh_diagnoses_missing_identity_without_auto_repair():
    agent = MuslehAgent(auto_repair=False)
    provider = Mock()
    provider.call.return_value = {"content": "تشخيص اصطناعي"}
    agent.llm_provider = provider
    goal = create_musleh_diagnostic_goal(
        description="fixture missing identity",
        row={"excel_row_number": 2, "fields": {"name": {"value": "Fixture"}}},
        validation_result={"final_status": "rejected", "failure_code": "missing_identity",
                           "reasons": ["Missing verification identifier"]},
        context={"live_snapshot": {"companies": [], "departments": [], "jobs": []}},
    )
    outcome = agent.run(goal)
    assert outcome["status"] == "success"
    assert outcome["result"]["decision"] == DECISION_ESCALATE
    assert not outcome["result"]["patches"]
