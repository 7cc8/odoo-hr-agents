
"""The opt-in uses the application's owned entry and its real contract parser."""
import json
from dataclasses import replace
from time import monotonic

import pytest

from agents.llm_provider import LLMProvider, LOCAL_COLLABORATION_MODEL, LOCAL_COLLABORATION_URL
from collaboration_model import DecisionModel, ModelProfile
from collaboration_run import CollaborationRun, Limits, Need
from seraj_llm_service import SerajLLMService
from tests.test_bounded_odoo_read import rpc, scope
from tests.test_i2_fahas_inspection import row
from tests.test_i3_collaboration import install_transport, plan, provisional, run, selection


def offered(rpc):
    rpc.rows = [row(1, "Synthetic Clerk"), row(2, "Synthetic Reviewer")]
    return (Need("clerk", "identity", "Synthetic Clerk"),
            Need("reviewer", "identity", "Synthetic Reviewer"))


def planner_reply(content):
    return {"choices": [{"message": {"content": content}}]}


def test_owned_entry_is_deterministic_by_default(rpc, monkeypatch):
    monkeypatch.delenv("SERAJ_LOCAL_COLLABORATION_ENABLED", raising=False)
    sent = install_transport(monkeypatch, [])
    result, _, _, _ = run(offered(rpc), limits=Limits(tasks=1))
    assert result.state == "partial" and result.children[0].deliverable == "clerk"
    assert sent == []


@pytest.mark.parametrize("content, selected", [
    ('{"choice":1}', "reviewer"),
    ('{"choice":0,"extra":true}', None),
    ('{"choice":2}', None),
    ('{"choice":true}', None),
    ('{"choice":"1"}', None),
])
def test_trusted_owned_entry_uses_authoritative_index_parser(rpc, monkeypatch, content, selected):
    monkeypatch.setenv("SERAJ_LOCAL_COLLABORATION_ENABLED", "1")
    sent = install_transport(monkeypatch, [planner_reply(content)])
    result, _, operation, _ = run(offered(rpc), limits=Limits(tasks=1))
    url, auth, payload = sent[0]
    assert (url, auth) == (LOCAL_COLLABORATION_URL + "/chat/completions", None)
    assert payload["model"] == LOCAL_COLLABORATION_MODEL and payload["reasoning_effort"] == "none"
    assert set(payload) == {"model", "messages", "temperature", "stream", "max_tokens", "reasoning_effort"}
    assert [c["choice"] for c in json.loads(payload["messages"][1]["content"])["choices"]] == [0, 1]
    assert "exactly one field named choice" in payload["messages"][0]["content"]
    if selected is None:
        assert not result.children and "planner_unavailable" in result.limitations
        assert not [call for call in rpc.calls if call[1] == "search_read"]
    else:
        assert result.state == "partial" and [c.deliverable for c in result.children] == [selected]
        assert operation["runtime_outcome"]["verified_deliverables"] == 1


def test_unowned_and_unscoped_callers_are_denied_before_dispatch(rpc, monkeypatch):
    monkeypatch.setenv("SERAJ_LOCAL_COLLABORATION_ENABLED", "1")
    sent = install_transport(monkeypatch, [])
    with pytest.raises(PermissionError, match="owned Seraj operation"):
        SerajLLMService().inspect_collaboratively("unowned", offered(rpc), deadline=monotonic()+30)
    with pytest.raises(PermissionError, match="scoped operation owner"):
        run(offered(rpc), target=replace(scope(), company_id=None), limits=Limits(tasks=1))
    assert sent == [] and rpc.calls == []


def test_lookalike_profile_and_prohibited_disclosure_are_denied(rpc, monkeypatch):
    sent = install_transport(monkeypatch, [])
    profile = ModelProfile("ollama", LOCAL_COLLABORATION_MODEL, LOCAL_COLLABORATION_URL,
                           "untrusted", (("text", "qualified"), ("structured", "qualified")),
                           provenance_class="local_scoped_collaboration", reasoning_effort="none")
    origin = profile.origin
    forged = DecisionModel((profile,), (origin,), allow_fallback=False,
                           disclosure_by_origin={origin: ("projected",)})
    result, _, _, _ = run(offered(rpc), model=forged, limits=Limits(tasks=1))
    assert not result.children
    monkeypatch.setenv("SERAJ_LOCAL_COLLABORATION_ENABLED", "1")
    monkeypatch.setattr(CollaborationRun, "model_disclosure", lambda self, task_id: "restricted")
    result, _, _, _ = run(offered(rpc), limits=Limits(tasks=1))
    assert not result.children and sent == []


@pytest.mark.parametrize("url, model, key, local", [
    ("https://gemini.fixture.invalid/v1", LOCAL_COLLABORATION_MODEL, None, False),
    (LOCAL_COLLABORATION_URL, "another-model", None, True),
    (LOCAL_COLLABORATION_URL, LOCAL_COLLABORATION_MODEL, "fixture-key", True),
])
def test_reasoning_control_is_rejected_outside_the_exact_profile(monkeypatch, url, model, key, local):
    sent = install_transport(monkeypatch, [])
    with pytest.raises(ValueError, match="Reasoning control is unsupported"):
        LLMProvider.scoped_chat(url, model, key, [], local=local, timeout=1, reasoning_effort="none")
    assert sent == []


@pytest.mark.parametrize("action,state,reads", [("follow_up", "completed", 2),
                                               ("clarify", "needs_clarification", 1)])
def test_owned_fahas_decision_controls_verified_dependency(rpc, monkeypatch, action, state, reads):
    monkeypatch.setenv("SERAJ_LOCAL_COLLABORATION_ENABLED", "1")
    provisional(rpc)
    sent = install_transport(monkeypatch, [selection(action)])
    result, _, operation, _ = run(plan())
    assert result.state == state and len(sent) == 1
    assert len([c for c in rpc.calls if c[1] == "search_read"]) == reads
    events = [e["metadata"] for e in operation["events"] if e["event_type"] == "fahas_decision"]
    assert any(e["origin"] == "model" and e["choice"] == action for e in events)
    if action == "follow_up":
        first, dependent = result.children
        assert dependent.role == "muwaffaq" and dependent.dependencies == (first.task_id,)
        assert dependent.evidence[0].sources == (first.evidence[0].reference,)
    else:
        assert [child.role for child in result.children] == ["fahas"]
