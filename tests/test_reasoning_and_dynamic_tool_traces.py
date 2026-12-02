"""
اختبارات التحقق الصارمة للاستدلال الحقيقي وتتبع الأدوات الحية (Dynamic Tool Traces & True Reasoning Steps)
"""
import pytest
from seraj_llm_service import SerajLLMService, format_tool_trace
from fastapi.testclient import TestClient
from web_service import app


def test_format_tool_trace_fahas_search():
    trace = format_tool_trace(
        "search_employees",
        {"name": "أحمد"},
        {"records": [{"id": 1, "name": "أحمد الغامدي"}]},
        duration_ms=45,
    )
    assert trace["agent"] == "fahas"
    assert trace["agent_name_ar"] == "فاحص"
    assert trace["call_repr"] == "search_employees(name='أحمد')"
    assert trace["duration_ms"] == 45
    assert "أحمد الغامدي" in trace["summary"]


def test_format_tool_trace_mudaqqiq_eosb():
    trace = format_tool_trace(
        "calculate_eosb",
        {"service_years": 6, "last_salary": 10000},
        {"total_eosb": 35000.0},
        duration_ms=28,
    )
    assert trace["agent"] == "mudaqqiq"
    assert trace["agent_name_ar"] == "مدقق"
    assert "calculate_eosb" in trace["call_repr"]
    assert "service_years=6" in trace["call_repr"]
    assert "35,000.00" in trace["summary"]


def test_format_tool_trace_mudaqqiq_gosi():
    trace = format_tool_trace(
        "calculate_gosi",
        {"basic_salary": 8000},
        {"total_contribution": 1720.0},
        duration_ms=22,
    )
    assert trace["agent"] == "mudaqqiq"
    assert trace["agent_name_ar"] == "مدقق"
    assert "1,720.00" in trace["summary"]


def test_format_tool_trace_katib_write():
    trace = format_tool_trace(
        "write_record",
        {"record_id": 42, "values": {"mobile_phone": "0501234567"}},
        {"status": "success"},
        duration_ms=65,
    )
    assert trace["agent"] == "katib"
    assert trace["agent_name_ar"] == "كاتب"
    assert trace["call_repr"] == "write_record(id=42)"
    assert "تحديث بيانات السجل" in trace["summary"]


@pytest.fixture
def recorded_provider(monkeypatch):
    from unittest.mock import Mock

    provider = Mock(return_value={
        "role": "assistant", "content": "أهلاً بك", "reasoning_content": "private-provider-text",
    })
    monkeypatch.setattr("llm_config_manager.check_local_health", lambda *a, **kw: {"available": True})
    monkeypatch.setattr(SerajLLMService, "_call_llm", provider)
    return provider


def test_conversational_true_reasoning_no_odoo(recorded_provider):
    seraj = SerajLLMService()
    reply = seraj.chat_turn("مرحباً بك سراج، كيف حالك اليوم؟", chat_id="test_conv_1")
    assert reply == "أهلاً بك"
    assert recorded_provider.called
    assert seraj.last_turn_reasoning_steps == []


def test_pronoun_resolution_reasoning_step(recorded_provider, caplog):
    import logging

    seraj = SerajLLMService()
    session = seraj.session_manager.get_session("test_pronoun_1")
    session.connection_id = "default"
    session.update_active_entities(employee_name="أحمد الغامدي", employee_id=101)

    with caplog.at_level(logging.INFO, logger="seraj_llm_service"):
        seraj.chat_turn("ما وظيفته؟", chat_id=session.chat_id)

    assert any("Resolved pronoun" in msg and "أحمد الغامدي" in msg for msg in caplog.messages)
    assert all(step["type"] == "tool" for step in seraj.last_turn_reasoning_steps)


def test_api_chat_returns_reasoning_steps(recorded_provider):
    from tests.conftest import TEST_WRITE_TOKEN

    recorded_provider.side_effect = [
        {"role": "assistant", "content": "", "reasoning_content": "private-provider-text",
         "tool_calls": [{"id": "fixture-call", "type": "function", "function": {
             "name": "calculate_eosb", "arguments": '{"service_years":6,"last_salary":10000}',
         }}]},
        {"role": "assistant", "content": "تم الحساب", "reasoning_content": "private-provider-text"},
    ]
    client = TestClient(app, headers={"X-API-Key": TEST_WRITE_TOKEN})
    res = client.post(
        "/api/seraj/chat",
        json={"message": "أهلاً وسهلاً", "chat_id": "test_api_reasoning"},
    )
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["status"] == "success"
    assert "private-provider-text" not in res.text
    assert "reasoning_steps" in data
    assert isinstance(data["reasoning_steps"], list)
    assert len(data["reasoning_steps"]) >= 1
    step0 = data["reasoning_steps"][0]
    assert step0["type"] == "tool"
    assert step0["agent"] == "mudaqqiq"
    assert "calculate_eosb" in step0["call_repr"]
    assert "duration_ms" in step0
