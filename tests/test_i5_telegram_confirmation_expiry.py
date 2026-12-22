"""Offline approval expiry observations through polling, ASGI and the real writer."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import io
import json
from types import SimpleNamespace
from urllib import error, request
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import approval_schema
from api.routers import excel
from bot import media_handlers, polling
from odoo_config_manager import OdooExecutionScope
from tests.conftest import TEST_WRITE_TOKEN
from tests.test_writer import DESTINATION, IDS, RUN_ID, SOURCE_HASH, FakeGateway, FakeRepository, FakeValidator, h, parsed_row
import web_service
import writer


@pytest.mark.parametrize("case", [
    "before_writer_boundary", "at_writer_boundary", "after_writer_boundary", "duplicate_after_writer_expiry",
    "pending_age_at_writer_ttl", "pending_age_beyond_writer_ttl",
    "unrelated_stale_cancel", "replaced_report", "reapproval_after_writer_expiry", "pending_age_one_second_late", "pending_age_just_before", "duplicate_before_expiry",
    "override_ttl", "invalid_ttl", "config_change", "callback_retry", "expired_unrelated_callback",
    "missing_timestamp", "missing_deadline", "malformed_timestamp", "malformed_deadline", "future_timestamp",
    "inconsistent_deadline", "reapprove_expired_pending",
])
def test_expiry_review(case, tmp_path, monkeypatch, record_property):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WRITE_API_TOKEN", TEST_WRITE_TOKEN)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    monkeypatch.delenv("APPROVAL_TTL_MINUTES", raising=False)
    monkeypatch.setattr("seraj_llm_service.SerajLLMService.is_configured", lambda self: False)
    if case == "override_ttl":
        monkeypatch.setenv("APPROVAL_TTL_MINUTES", "7")
    if case == "invalid_ttl":
        monkeypatch.setenv("APPROVAL_TTL_MINUTES", "-3")
    pending = {}
    monkeypatch.setattr(media_handlers, "_last_confirmation_prompt", {})
    monkeypatch.setattr(media_handlers, "PENDING_CONFIRMATIONS", pending)
    monkeypatch.setattr(polling, "PENDING_CONFIRMATIONS", pending)
    monkeypatch.setattr(media_handlers, "WRITE_API_TOKEN", TEST_WRITE_TOKEN)
    monkeypatch.setattr(media_handlers, "API_BASE_URL", "https://fixture.invalid")
    monkeypatch.setattr(polling, "log_telegram_audit", Mock())
    monkeypatch.setattr(media_handlers, "log_telegram_audit", Mock())
    monkeypatch.setattr("telegram_notifier.is_telegram_configured", lambda: False)
    scope = OdooExecutionScope("default", {**DESTINATION, "api_key": "synthetic"}, 15)
    monkeypatch.setattr("odoo_config_manager.resolve_odoo_connection", lambda *_: scope)
    monkeypatch.setattr(excel, "verified_odoo_scope", lambda *_: scope)
    gateway = FakeGateway()
    repository = FakeRepository()
    monkeypatch.setattr(excel, "_get_write_gateway_cls", lambda: lambda *a, **k: gateway)
    monkeypatch.setattr(excel, "CompanyScopedReadonlyRepository", lambda *a, **k: repository)
    start = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
    ttl = timedelta(minutes=approval_schema.approval_ttl_minutes())
    assert ttl == timedelta(minutes=7 if case == "override_ttl" else 5)
    moment = [start]
    writer_clock = [None]
    bound = []
    attempts = []

    class FixtureClock(datetime):
        @classmethod
        def now(cls, tz=None):
            value = writer_clock[0] or moment[0]
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)
    monkeypatch.setattr(approval_schema, "datetime", FixtureClock)
    monkeypatch.setattr(media_handlers, "time", SimpleNamespace(time=lambda: moment[0].timestamp()))
    directory = tmp_path / "output" / RUN_ID
    directory.mkdir(parents=True)
    source = tmp_path / "fixture.xlsx"
    source.write_bytes(b"placeholder")
    session_file = directory / "telegram_session.json"
    report_file = directory / "dry_run_report.json"
    approval_file = directory / "approval.json"
    report = dict(header=dict(run_id=RUN_ID, source_hash=SOURCE_HASH, target_company_id=15,
        odoo_connection_identity=scope.identity, uid=1, odoo_url=DESTINATION["url"], odoo_db=DESTINATION["db"]),
        rows=[dict(excel_row_number=2, row_hash=h("a"), final_status="accepted", resolved_ids=IDS)])
    approval_schema.bind_excel_preview(report)
    shown = report["preview_hash"]
    report_file.write_text(json.dumps(report), encoding="utf-8")
    session_file.write_text(json.dumps(dict(run_id=RUN_ID, chat_id="42", user_id="42",
        input_path=str(source), preview_hash=shown, company_id=15)), encoding="utf-8")
    approval_visits = []
    original = writer.run_writer

    def actual_writer(*args, **kw):
        artifact = json.loads(approval_file.read_text(encoding="utf-8"))
        expiry = datetime.fromisoformat(artifact["expires_at"].replace("Z", "+00:00"))
        offset = {"before_writer_boundary": -1, "at_writer_boundary": 0, "after_writer_boundary": 1}.get(case)
        writer_clock[0] = expiry + timedelta(seconds=offset) if offset is not None else moment[0]
        approval_visits.append(dict(approved_at=artifact["approved_at"], expires_at=artifact["expires_at"],
            checked_at=writer_clock[0].isoformat(), consumed_on_entry=artifact["is_consumed"]))
        approved = datetime.fromisoformat(artifact["approved_at"].replace("Z", "+00:00"))
        assert expiry - approved == ttl
        try:
            return original(*args, **kw, parse_fn=lambda _: dict(run_id=RUN_ID, source_hash=SOURCE_HASH,
                rows=[parsed_row(2, h("a"), name="Synthetic Employee")]),
                validator_factory=lambda _: FakeValidator(), sleep_fn=lambda _: None)
        finally:
            writer_clock[0] = None
    monkeypatch.setattr(writer, "run_writer", actual_writer)

    handoffs = []
    with closing(TestClient(web_service.app)) as client:
        def bridge(req, timeout):
            assert req.full_url == "https://fixture.invalid/api/approve-and-execute"
            payload = json.loads(req.data)
            assert payload["run_id"] == RUN_ID and payload["preview_hash"] == shown and payload["company_id"] == 15
            response = client.post("/api/approve-and-execute", json=payload, headers={"X-API-Key": TEST_WRITE_TOKEN})
            body = response.json()
            handoffs.append(dict(http_status=response.status_code, result=body.get("status"),
                detail=body.get("detail"), posted_at=moment[0].isoformat()))
            if response.is_error:
                raise error.HTTPError(req.full_url, response.status_code, "fixture response", {}, io.BytesIO(response.content))
            return io.BytesIO(response.content)
        monkeypatch.setattr(media_handlers, "urllib", SimpleNamespace(request=SimpleNamespace(Request=request.Request,
            urlopen=bridge), error=error))
        bot = Mock()
        bot.send_message.return_value = {"ok": True, "result": {"message_id": 40}}
        monkeypatch.setattr(polling, "TelegramBotClient", lambda: bot)

        def callback(number, payload, callback_id=None):
            return {"update_id": number, "callback_query": {"id": callback_id or str(number), "from": {"id": 42, "first_name": "Fixture"},
                "data": payload, "message": {"message_id": number, "chat": {"id": 42, "type": "private"}}}}

        def confirm(number, reply=None):
            attempts.append(dict(number=number, at=moment[0].isoformat(), reply=reply))
            message = {"message_id": number, "text": "تأكيد",
                "from": {"id": 42, "first_name": "Fixture"}, "chat": {"id": 42, "type": "private"}}
            if reply is not None:
                message["reply_to_message"] = {"message_id": reply}
            return {"update_id": number, "message": message}

        def later():
            assert pending["42"]["run_id"] == RUN_ID
            first = pending["42"]
            assert first["ttl_seconds"] == ttl.total_seconds()
            assert first["expires_at"] == start.timestamp() + ttl.total_seconds()
            bound.append(dict(timestamp=first["timestamp"], deadline=first["expires_at"],
                              ttl=first["ttl_seconds"], preview=first["run_id"], digest=first["preview_hash"]))
            if case == "expired_unrelated_callback":
                old = directory.parent / "stale_fixture"
                old.mkdir()
                (old / "telegram_session.json").write_bytes(session_file.read_bytes())
                return [callback(2, "approve:stale_fixture")]
            invalid = {
                "missing_timestamp": ("timestamp", None), "missing_deadline": ("expires_at", None),
                "malformed_timestamp": ("timestamp", "invalid"), "malformed_deadline": ("expires_at", float("inf")),
                "future_timestamp": ("timestamp", start.timestamp()+1),
                "inconsistent_deadline": ("expires_at", first["expires_at"]+1),
            }
            if case in invalid:
                key, value = invalid[case]
                if value is None:
                    first.pop(key)
                else:
                    first[key] = value
            if case == "callback_retry":
                moment[0] = start + ttl - timedelta(seconds=1)
                return [callback(2, "approve:" + RUN_ID), callback(2, "approve:" + RUN_ID)]
            if case == "config_change":
                monkeypatch.setenv("APPROVAL_TTL_MINUTES", "15")
                moment[0] = start + ttl + timedelta(seconds=1)
            if case == "unrelated_stale_cancel":
                moment[0] = start + 2*ttl
                return [callback(2, "cancel:old_fixture")]
            if case in {"pending_age_at_writer_ttl", "override_ttl", "invalid_ttl"}:
                moment[0] = start + ttl
            elif case == "pending_age_beyond_writer_ttl":
                moment[0] = start + 2*ttl
            elif case == "pending_age_just_before":
                moment[0] = start + ttl - timedelta(seconds=1)
            elif case in {"pending_age_one_second_late", "reapprove_expired_pending"}:
                moment[0] = start + ttl + timedelta(seconds=1)
            elif case == "replaced_report":
                report.pop("preview_hash")
                report.pop("preview_id")
                approval_schema.bind_excel_preview(report)
                report_file.write_text(json.dumps(report), encoding="utf-8")
            return [confirm(2)]

        def duplicate():
            if case == "callback_retry":
                assert pending["42"]["expires_at"] == bound[0]["deadline"]
                moment[0] = start + ttl + timedelta(seconds=1)
                return [callback(3, "approve:" + RUN_ID, "1"), confirm(4)]
            if case == "duplicate_before_expiry":
                return [confirm(3)]
            if case == "reapprove_expired_pending":
                return [callback(3, "approve:" + RUN_ID), confirm(4, 2), confirm(5, 40)]
            if case == "duplicate_after_writer_expiry":
                moment[0] = start + 2*ttl
                return [confirm(3)]
            if case == "reapproval_after_writer_expiry":
                moment[0] = start + 2*ttl
                return [callback(3, "approve:" + RUN_ID), confirm(4, 40)]
            return []
        batches = iter((lambda: [callback(1, "approve:" + RUN_ID)], later, duplicate))
        def get_updates(**kwargs):
            action = next(batches, None)
            if action is None:
                raise KeyboardInterrupt
            return action()
        bot.get_updates.side_effect = get_updates
        polling.run_telegram_bot_polling(poll_interval=0)

    remaining = pending.get("42", {}).get("run_id")
    report_claimed = (directory/".approval-execution").exists()
    consumed = approval_file.exists() and json.loads(approval_file.read_text(encoding="utf-8"))["is_consumed"]
    effects = len(gateway.create_calls)
    notices = [c.args[1] for c in bot.send_message.call_args_list]
    if case in {"unrelated_stale_cancel", "expired_unrelated_callback"}:
        assert remaining == RUN_ID and not handoffs and not effects
        assert any(text in bot.answer_callback_query.call_args.args[1] for text in ("المعاينة غير متاحة","المعاينة الحالية"))
    elif case in {"pending_age_beyond_writer_ttl", "pending_age_one_second_late", "callback_retry", "config_change",
                  "missing_timestamp", "missing_deadline", "malformed_timestamp", "malformed_deadline",
                  "future_timestamp", "inconsistent_deadline"}:
        assert not handoffs and not approval_visits and not report_claimed and not approval_file.exists() and effects == 0
        assert any("انتهت صلاحية التأكيد" in notice for notice in notices)
    elif case == "replaced_report":
        assert [h["http_status"] for h in handoffs] == [409] and not approval_visits and not consumed and not effects and remaining is None
    elif case == "after_writer_boundary":
        assert [h["http_status"] for h in handoffs] == [400] and len(approval_visits) == 1
        assert not consumed and not effects and remaining is None
        assert "انتهت المهلة" in handoffs[0]["detail"]
    elif case == "reapproval_after_writer_expiry":
        assert [h["http_status"] for h in handoffs] == [200, 409]
        assert effects == 1 and report_claimed and not consumed and remaining is None and len(approval_visits)==1
    else:
        assert len(handoffs) == 1 and handoffs[0]["http_status"] == 200 and effects == 1 and report_claimed and not consumed and remaining is None
        assert handoffs[0]["result"] == "success"
        if case == "reapprove_expired_pending":
            assert any("انتهت صلاحية التأكيد" in notice for notice in notices)
            assert any("المعاينة الحالية" in notice for notice in notices)

    record_property("expiry_trace", json.dumps(dict(case=case, confirmation_accepted=bool(handoffs), pending_selected=RUN_ID,
        backend_handoffs=handoffs, writer_validation=approval_visits, approval_consumed=consumed,
        writer_issuance_count=int(approval_file.exists()), bound=bound, attempts=attempts,
        report_claimed=report_claimed, synthetic_effects=effects,
        pending_remaining=remaining, notices=notices, callback_notices=[list(c.args[1:]) for c in bot.answer_callback_query.call_args_list],
        elapsed_from_callback_seconds=(moment[0]-start).total_seconds(), downstream_default_ttl_seconds=ttl.total_seconds())))


def test_simultaneous_writes_claim_one_pending_snapshot(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    pending = {"42": dict(run_id="fixture", user_id="42", timestamp=100.0,
        expires_at=400.0, ttl_seconds=300, prompt_id=12)}
    monkeypatch.setattr(media_handlers, "PENDING_CONFIRMATIONS", pending)
    monkeypatch.setattr(media_handlers, "_last_confirmation_prompt", {})
    monkeypatch.setattr(media_handlers, "time", SimpleNamespace(time=lambda:400.0))
    barrier = Barrier(2)
    def claim():
        barrier.wait(timeout=5)
        return media_handlers.claim_pending_confirmation(42, 42, 12)
    with ThreadPoolExecutor(2) as pool:
        jobs = [pool.submit(claim) for _ in range(2)]
        results = [j.result(timeout=5) for j in jobs]
    assert [entry["run_id"] for entry, _ in results if entry] == ["fixture"]
    assert not pending


def test_prior_prompt_cannot_confirm_different_preview(monkeypatch):
    pending = {"42": dict(run_id="new_fixture", user_id="42", timestamp=100.0,
        expires_at=400.0, ttl_seconds=300, prompt_id=20, reply_required=True)}
    monkeypatch.setattr(media_handlers, "PENDING_CONFIRMATIONS", pending)
    monkeypatch.setattr(media_handlers, "time", SimpleNamespace(time=lambda:101.0))
    for reply in (None, 12):
        entry, notice = media_handlers.claim_pending_confirmation(42, 42, reply)
        assert entry is None and notice and pending["42"]["run_id"] == "new_fixture"
    entry, notice = media_handlers.claim_pending_confirmation(42, 42, 20)
    assert entry["run_id"] == "new_fixture" and not notice and not pending
