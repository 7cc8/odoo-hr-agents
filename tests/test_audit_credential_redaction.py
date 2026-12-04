import json

from fastapi import Request

import agent_events_service as events
from agents import agent_events_service as agent_files
from api import common
from bot import client
from disciplinary_service import DisciplinaryService


def test_api_and_telegram_audit_hide_nested_credentials(tmp_path, monkeypatch):
    api_log = tmp_path / "api.jsonl"
    telegram_log = tmp_path / "telegram.jsonl"
    monkeypatch.setattr(common, "API_LOG_FILE", api_log)
    monkeypatch.setattr(client, "TG_AUDIT_LOG_FILE", telegram_log)
    details = {
        "approval_token": "synthetic-approval-value", "employee_id": 42, "plan_id": "plan-test",
        "nested": [{"X-API-Key": "synthetic-api-value"}, {"password": "synthetic-password-value"}],
        "total_tokens": 18,
    }
    request = Request({"type": "http", "headers": [], "method": "POST", "client": ("127.0.0.1", 1)})
    common.audit_log_access("/apply", request, details)
    client.log_telegram_audit(2, 3, "confirm_requested", details)
    for path in (api_log, telegram_log):
        raw = path.read_text(encoding="utf-8")
        assert "synthetic-" not in raw
        recorded = json.loads(raw)["details"]
        assert [recorded[k] for k in ("employee_id", "plan_id", "total_tokens")] == [42, "plan-test", 18]
    assert details["approval_token"] == "synthetic-approval-value"


def test_both_event_writers_redact_before_serialization(tmp_path, monkeypatch):
    event_file = tmp_path / "ops.jsonl"
    monkeypatch.setattr(events, "AGENT_OPS_LOG_FILE", event_file)
    monkeypatch.setattr(agent_files, "EVENTS_DIR", tmp_path)
    service = events.AgentEventsService()
    op = service.start_operation("authorization: Bearer synthetic-auth-value", operation_id="synthetic-audit")
    service.emit_event(op, event_type="apply", plan_id="safe-plan",
                       metadata={"approval_token": "synthetic-approval-value", "output_tokens": 5},
                       result_ref={"Authorization": "Bearer synthetic-header-value", "record_id": 42},
                       error="Invalid DISC-1ABCDE99")
    agent_files.emit_agent_event(op, "katib", "apply", reasoning="password=synthetic-password-value")
    for path in (event_file, tmp_path / (op + ".jsonl")):
        raw = path.read_text(encoding="utf-8")
        assert "synthetic-password-value" not in raw
        assert "synthetic-auth-value" not in raw
        assert "synthetic-approval-value" not in raw
        assert "synthetic-header-value" not in raw
        assert "DISC-1ABCDE99" not in raw
    stored = service.get_operation(op)["events"][-1]
    assert stored["plan_id"] == "safe-plan"
    assert stored["result_ref"]["record_id"] == 42
    assert stored["metadata"]["output_tokens"] == 5
    assert "synthetic-auth-value" not in service.get_operation(op)["user_query"]


def test_service_audit_writer_masks_approval_token(tmp_path):
    path = tmp_path / "disciplinary.jsonl"
    service = DisciplinaryService.__new__(DisciplinaryService)
    service.audit_log_path = str(path)
    service._write_audit_log({"approval_token": "synthetic-approval-value", "action_id": 74, "reference": "case-test"})
    raw = path.read_text(encoding="utf-8")
    assert "synthetic-approval-value" not in raw
    assert json.loads(raw)["action_id"] == 74
    assert json.loads(raw)["reference"] == "case-test"

def test_telegram_polling_startup_prints_status_without_token(capsys, monkeypatch):
    from unittest.mock import Mock

    from bot import polling

    bot = Mock(token="synthetic-telegram-token-value")
    bot.is_configured.return_value = True
    bot.get_updates.side_effect = KeyboardInterrupt
    monkeypatch.setattr(polling, "TelegramBotClient", lambda: bot)
    monkeypatch.setattr(polling, "get_allowed_users", lambda: [])
    polling.run_telegram_bot_polling()
    output = capsys.readouterr()
    assert "Token: configured" in output.out
    assert bot.token[:8] not in output.out + output.err
    bot.get_updates.assert_called_once()
