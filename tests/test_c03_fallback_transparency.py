"""C03 integration checks with synthetic provider and Odoo transport boundaries."""
import io
import json
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.error import URLError

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from execution_control import ExecutionStopped, current_execution, execution_scope
from fahas_service import FahasAgent
from memory.manager import MemoryManager
from odoo_config_manager import OdooExecutionScope, use_odoo_scope
from seraj_llm_service import SerajLLMService
from seraj_session_manager import SerajSessionManager

NOTICE = "تم إعداد الرد باستخدام المسار الاحتياطي."
QUERY = "هل عندكم قسم Compass؟"
PROVIDER_DETAIL = "synthetic private provider exception marker"
DEPARTMENT = {"id": 71, "name": "Compass", "company_id": [7, "Synthetic company"]}


@pytest.fixture
def flow(tmp_path, monkeypatch):
    from agents.checkpoint_manager import CheckpointManager

    scope = OdooExecutionScope("default", {"db": "c03-fixture", "url": "https://odoo.invalid", "username": "synthetic"}, 7)
    config = {
        "mode": "manual",
        "active_provider": "cloud",
        "cloud": {
            "provider": "custom", "base_url": "https://provider.invalid/v1",
            "model": "fixture", "api_key": "fixture-only", "timeout": 5,
        },
        "local": {"base_url": "http://localhost:11434/v1", "model": "fixture-local"},
    }
    monkeypatch.setattr("llm_config_manager.load_llm_config", lambda: config)
    provider = Mock(side_effect=URLError(PROVIDER_DETAIL))
    monkeypatch.setattr("llm_config_manager._provider_opener.open", provider)
    rpc = Mock(return_value=[DEPARTMENT])
    repo = SimpleNamespace(
        get_company_ids=lambda: [7], _models=SimpleNamespace(execute_kw=rpc),
        db="c03-fixture", uid=12, api_key="fixture-only",
    )
    memory = MemoryManager(tmp_path / "memory")
    monkeypatch.setattr(MemoryManager, "_instance", memory)
    monkeypatch.setattr(CheckpointManager, "_instance", CheckpointManager(str(memory.db_path)))
    monkeypatch.setattr(SerajSessionManager, "_instance", SerajSessionManager())
    service = SerajLLMService(fahas_agent=FahasAgent(repo))

    def turn(query=QUERY):
        with use_odoo_scope(scope):
            return service.chat_turn(query, chat_id="c03")

    return SimpleNamespace(scope=scope, service=service, provider=provider, rpc=rpc, turn=turn)


def test_primary_response_does_not_add_fallback_notice(flow):
    flow.provider.side_effect = None
    flow.provider.return_value = io.BytesIO(json.dumps(
        {"choices": [{"message": {"content": "هذه إجابة أساسية مؤكدة."}}]},
    ).encode())
    assert flow.turn() == "هذه إجابة أساسية مؤكدة."
    assert (flow.provider.call_count, flow.rpc.call_count) == (1, 0)


def test_confirmed_department_fallback_is_marked_once_without_additional_calls(flow):
    reply = flow.turn()
    assert "Compass" in reply
    assert reply.count(NOTICE) == 1
    assert (flow.provider.call_count, flow.rpc.call_count) == (1, 1)
    assert flow.rpc.call_args.args[3:5] == ("hr.department", "search_read")
    assert flow.rpc.call_args.args[6]["context"]["allowed_company_ids"] == [7]
    stored = flow.service.session_manager.get_session("c03").history[-1]["content"]
    assert stored == reply
    assert PROVIDER_DETAIL not in reply
    assert "fixture-only" not in reply


def test_semantic_match_already_identifies_fallback_source(flow):
    flow.rpc.side_effect = [[], [DEPARTMENT]]
    reply = flow.turn()
    assert "مطابقة «موفق» الدلالية" in reply
    assert NOTICE not in reply
    assert (flow.provider.call_count, flow.rpc.call_count) == (1, 2)


@pytest.mark.parametrize("error", [ConnectionError(PROVIDER_DETAIL), PermissionError(PROVIDER_DETAIL)])
def test_failed_or_denied_read_has_no_notice(flow, error):
    flow.rpc.side_effect = error
    reply = flow.turn()
    assert NOTICE not in reply
    assert "تعذّر" in reply
    assert PROVIDER_DETAIL not in reply
    assert (flow.provider.call_count, flow.rpc.call_count) == (1, 1)


@pytest.mark.parametrize("metadata", [{"status": "inconclusive"}, {"partial": True}, {"next_after_id": 71}])
def test_unconfirmed_service_result_has_no_notice(flow, monkeypatch, metadata):
    # Supply an unverifiable contract at the read-service boundary.
    monkeypatch.setattr(flow.service.fahas, "search_records", lambda **_: {
        "model": "hr.department", "records_count": 1, "records": [DEPARTMENT], **metadata,
    })
    assert NOTICE not in flow.turn()
    assert flow.provider.call_count == 1


@pytest.mark.parametrize("before_dispatch", [True, False])
def test_cancellation_leaves_no_published_fallback_notice(flow, before_dispatch):
    def stop_during_rpc(*args):
        assert current_execution().stop().status == "inconclusive"
        return [DEPARTMENT]

    flow.rpc.side_effect = stop_during_rpc
    with execution_scope() as control:
        if before_dispatch:
            control.stop()
        with pytest.raises(ExecutionStopped):
            flow.turn()
    expected_calls = 0 if before_dispatch else 1
    assert (flow.provider.call_count, flow.rpc.call_count) == (expected_calls, expected_calls)
    assert flow.service.session_manager.get_session("c03").history == []


def test_existing_browser_response_and_telegram_adapter_show_the_same_notice(flow, tmp_path, monkeypatch):
    from api.routers import chat
    from bot.polling import _telegram_seraj_access

    monkeypatch.setattr("api.common.API_LOG_FILE", tmp_path / "access.jsonl")
    monkeypatch.setattr(chat, "verified_odoo_scope", lambda *_: flow.scope)
    monkeypatch.setattr("seraj_llm_service.SerajLLMService", lambda: flow.service)
    app = FastAPI()
    app.include_router(chat.router)
    with TestClient(app, headers={"X-API-Key": "unit-test-write-token"}) as client:
        response = client.post("/api/seraj/chat", json={"message": QUERY})
    assert response.status_code == 200
    assert response.json()["response"].count(NOTICE) == 1
    with use_odoo_scope(flow.scope):
        telegram = _telegram_seraj_access(100, 42, flow.service, user_query=QUERY)
    assert telegram.count(NOTICE) == 1
    assert (flow.provider.call_count, flow.rpc.call_count) == (2, 2)
