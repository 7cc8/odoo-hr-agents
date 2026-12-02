"""Targeted regression tests for Phase 11.2 event ownership, lifecycle, persistence, and Sijil search completeness."""
from __future__ import annotations

import builtins
import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import agent_events_service as events_mod
import web_service
from agent_events_service import AgentEventsService, AuditLogPersistenceError
from api import common
from execution_control import ExecutionStopped, execution_scope, external_call
from odoo_config_manager import OdooExecutionScope, use_odoo_scope
from seraj_session_manager import use_session_owner
from sijil_audit_service import SijilAuditService

AUTH_TOKEN = "synthetic-write-token-p112-closure"
AUTH_HEADERS = {"X-API-Key": AUTH_TOKEN}


def _setup_isolated_events_and_scopes(tmp_path, monkeypatch):
    import odoo_agent_tools
    import odoo_config_manager as cfg_mod

    cfg_file = tmp_path / "odoo.json"
    cfg_file.write_text(
        '{"url":"https://first.invalid","db":"first","username":"reader","api_key":"fake",'
        '"connections":{"other":{"url":"https://second.invalid","db":"second","username":"reader","api_key":"fake"}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", cfg_file)
    monkeypatch.setattr(
        odoo_agent_tools,
        "_get_repository",
        lambda *_a, **_kw: SimpleNamespace(
            get_company_ids=lambda: [17, 18],
            get_default_company=lambda: {"id": 17, "name": "Company 17"},
        ),
    )
    monkeypatch.setattr(events_mod, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(events_mod, "AGENT_OPS_LOG_FILE", tmp_path / "agent_operations_log.jsonl")
    monkeypatch.setattr(common, "API_LOG_FILE", tmp_path / "web_access.log")
    srv = AgentEventsService()
    monkeypatch.setattr(events_mod, "get_events_service", lambda: srv)
    monkeypatch.setenv("WRITE_API_TOKEN", AUTH_TOKEN)
    return common.verified_odoo_scope("default", 17), srv


def _issue_owner_client(scope: OdooExecutionScope, *, chat_id: str, op_id: str, status: str = "waiting_approval", srv: AgentEventsService):
    client = TestClient(web_service.app)
    assert client.get("/api/seraj/sessions", headers=AUTH_HEADERS).status_code == 200
    cookie_val = client.cookies["seraj_owner"]
    owner = "web:" + sha256(cookie_val.encode()).hexdigest()
    with use_session_owner(owner), use_odoo_scope(scope):
        srv.start_operation(
            user_query="فحص ملف إكسل",
            operation_type="conversation",
            company_id=scope.company_id,
            connection_id=scope.connection_id,
            chat_id=chat_id,
            operation_id=op_id,
        )
        if status != "analyzing_request":
            srv.update_operation_status(op_id, status)
    return client, owner


def test_p01_p02_owned_waiting_operation_records_decision_without_faking_completion(tmp_path, monkeypatch):
    scope, srv = _setup_isolated_events_and_scopes(tmp_path, monkeypatch)
    client_a, _ = _issue_owner_client(scope, chat_id="chat_owner_a", op_id="op_cond_owned_1", status="waiting_approval", srv=srv)

    res = client_a.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={
            "operation_id": "op_cond_owned_1",
            "chat_id": "chat_owner_a",
            "user_choice": "execute",
            "approved_by": "المشغّل",
        },
    )
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "success"
    assert body["operation_status"] == "waiting_approval"

    op = srv.get_operation("op_cond_owned_1")
    assert op["status"] == "waiting_approval"
    evts = srv.get_operation_events("op_cond_owned_1")
    assert any(e["event_type"] == "user_decision_execute" and e["metadata"]["user_choice"] == "execute" for e in evts)
    # Preview -> Approval transition MUST remain valid after recording conditional execute/fix choice
    assert srv.begin_conversation_approval("op_cond_owned_1", "op_cond_owned_1") is True


def test_p01_rejects_other_owner_unauthorized_scope_mismatched_chat_and_legacy_unowned(tmp_path, monkeypatch):
    scope_a, srv = _setup_isolated_events_and_scopes(tmp_path, monkeypatch)
    client_a, _ = _issue_owner_client(scope_a, chat_id="chat_a_1", op_id="op_owned_a1", status="waiting_approval", srv=srv)

    # Another user with valid API key and their own session cookie
    client_b = TestClient(web_service.app)
    assert client_b.get("/api/seraj/sessions", headers=AUTH_HEADERS).status_code == 200
    res_other = client_b.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_owned_a1", "chat_id": "chat_a_1", "user_choice": "execute", "approved_by": "owner_a"},
    )
    assert res_other.status_code == 404
    assert not any(e["event_type"].startswith("user_decision_") for e in srv.get_operation_events("op_owned_a1"))

    # Unauthorized company/connection scope (company 99 not in [17, 18] or mismatched scope)
    res_bad_comp = client_a.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_owned_a1", "chat_id": "chat_a_1", "company_id": 99, "user_choice": "execute"},
    )
    assert res_bad_comp.status_code in (403, 404)

    res_wrong_comp = client_a.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_owned_a1", "chat_id": "chat_a_1", "company_id": 18, "user_choice": "execute"},
    )
    assert res_wrong_comp.status_code == 404

    res_bad_conn = client_a.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_owned_a1", "chat_id": "chat_a_1", "connection_id": "other", "user_choice": "execute"},
    )
    assert res_bad_conn.status_code == 404

    # Mismatched chat_id
    res_bad_chat = client_a.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_owned_a1", "chat_id": "wrong_chat", "user_choice": "execute"},
    )
    assert res_bad_chat.status_code == 404

    # Legacy unowned operation without session_owner must NOT be claimable/mutable
    srv.start_operation(
        user_query="legacy unowned file upload",
        operation_type="file_upload",
        company_id=17,
        connection_id="default",
        chat_id="legacy_chat",
        operation_id="op_legacy_unowned",
    )
    srv.update_operation_status("op_legacy_unowned", "waiting_approval")
    res_legacy = client_a.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_legacy_unowned", "chat_id": "legacy_chat", "user_choice": "execute"},
    )
    assert res_legacy.status_code == 404


def test_p02_p03_rejects_missing_stopped_cancelled_and_terminal_operations(tmp_path, monkeypatch):
    scope, srv = _setup_isolated_events_and_scopes(tmp_path, monkeypatch)

    # Non-existent operation must fail with 404 and create no orphan events
    client_0 = TestClient(web_service.app)
    assert client_0.get("/api/seraj/sessions", headers=AUTH_HEADERS).status_code == 200
    res_missing = client_0.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_does_not_exist", "chat_id": "c1", "user_choice": "execute"},
    )
    assert res_missing.status_code == 404
    assert srv.get_operation("op_does_not_exist") is None

    # Stopped operation via ExecutionControl
    client_s, _ = _issue_owner_client(scope, chat_id="c_stop", op_id="op_stopped_1", status="waiting_approval", srv=srv)
    srv.stop_execution("op_stopped_1", ExecutionStopped("cancelled", "cancelled", False))
    res_stop = client_s.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_stopped_1", "chat_id": "c_stop", "user_choice": "execute"},
    )
    assert res_stop.status_code == 409
    assert not any(e["event_type"].startswith("user_decision_") for e in srv.get_operation_events("op_stopped_1"))

    # Terminal states (failed, inconclusive, completed, cancelled) must NOT be mutated or reopened
    for term_status in ("failed", "inconclusive", "completed", "cancelled"):
        op_id = f"op_term_{term_status}"
        chat_id = f"chat_term_{term_status}"
        client_t, _ = _issue_owner_client(scope, chat_id=chat_id, op_id=op_id, status=term_status, srv=srv)
        for choice in ("execute", "cancel"):
            res_t = client_t.post(
                "/api/approve-conditional",
                headers=AUTH_HEADERS,
                json={"operation_id": op_id, "chat_id": chat_id, "user_choice": choice},
            )
            assert res_t.status_code == 409
            assert srv.get_operation(op_id)["status"] == term_status

    # Cancel choice on waiting_approval transitions legitimately to cancelled (never completed)
    client_c, _ = _issue_owner_client(scope, chat_id="c_wait_cancel", op_id="op_wait_cancel", status="waiting_approval", srv=srv)
    res_cancel = client_c.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_wait_cancel", "chat_id": "c_wait_cancel", "user_choice": "cancel"},
    )
    assert res_cancel.status_code == 200
    assert srv.get_operation("op_wait_cancel")["status"] == "cancelled"
    assert srv.begin_conversation_approval("op_wait_cancel", "op_wait_cancel") is False


def test_p02_p03_concurrency_and_disk_persistence_failure(tmp_path, monkeypatch):
    scope, srv = _setup_isolated_events_and_scopes(tmp_path, monkeypatch)

    # 1. If approval already started, conditional cancel/execute must be rejected (409)
    client_a, _ = _issue_owner_client(scope, chat_id="c_race_1", op_id="op_race_1", status="waiting_approval", srv=srv)
    assert srv.begin_conversation_approval("op_race_1", "op_race_1") is True
    res_late = client_a.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_race_1", "chat_id": "c_race_1", "user_choice": "cancel"},
    )
    assert res_late.status_code == 409
    assert srv.get_operation("op_race_1")["status"] == "waiting_approval"

    # 2. Concurrent approval vs cancel never leaves completed or inconsistent state
    client_r, _ = _issue_owner_client(scope, chat_id="c_race_2", op_id="op_race_2", status="waiting_approval", srv=srv)
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_cancel = pool.submit(
            lambda: client_r.post(
                "/api/approve-conditional",
                headers=AUTH_HEADERS,
                json={"operation_id": "op_race_2", "chat_id": "c_race_2", "user_choice": "cancel"},
            )
        )
        f_approve = pool.submit(lambda: srv.begin_conversation_approval("op_race_2", "op_race_2"))
        r_cancel = f_cancel.result(timeout=5)
        r_approve = f_approve.result(timeout=5)
    final_op = srv.get_operation("op_race_2")
    assert final_op["status"] != "completed"
    assert (r_cancel.status_code == 200 and not r_approve and final_op["status"] == "cancelled") or (
        r_approve and r_cancel.status_code == 409 and final_op["status"] == "waiting_approval"
    )

    # 3. Disk persistence failure must fail explicitly (503) and keep memory unmodified
    client_d, _ = _issue_owner_client(scope, chat_id="c_disk", op_id="op_disk_fail", status="waiting_approval", srv=srv)
    before_count = len(srv.get_operation_events("op_disk_fail"))
    unwritable_dir = tmp_path / "dir_instead_of_file"
    unwritable_dir.mkdir()
    monkeypatch.setattr(events_mod, "AGENT_OPS_LOG_FILE", unwritable_dir)
    res_disk = client_d.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_disk_fail", "chat_id": "c_disk", "user_choice": "execute"},
    )
    assert res_disk.status_code == 503
    assert len(srv.get_operation_events("op_disk_fail")) == before_count
    assert srv.get_operation("op_disk_fail")["status"] == "waiting_approval"


def test_p04_sijil_search_with_50_other_users_ops_and_historical_disk_lookup(tmp_path, monkeypatch):
    monkeypatch.setattr(events_mod, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(events_mod, "AGENT_OPS_LOG_FILE", tmp_path / "agent_operations_log.jsonl")
    events_srv = AgentEventsService()
    monkeypatch.setattr(events_mod, "get_events_service", lambda: events_srv)

    scope_a = OdooExecutionScope("conn_a", {"db": "db_a"}, 17)
    scope_b = OdooExecutionScope("conn_a", {"db": "db_a"}, 18)

    with use_session_owner("owner_a"), use_odoo_scope(scope_a):
        op_a = events_srv.start_operation(
            user_query="فحص ملف الموظفين لشركة ألف",
            operation_type="conversation",
            company_id=17,
            connection_id="conn_a",
            operation_id="op_sijil_owned_a",
        )
        events_srv.emit_event(
            operation_id=op_a,
            agent="fahas",
            event_type="approval_execution_result",
            status="completed",
            description_ar="تحقق راجع مكتمل",
            plan_id="plan_owned_a",
            metadata={"readback_verified": True},
        )

    # Insert 55 newer operations for owner_b to verify owner_a is not crowded out of limit=50
    with use_session_owner("owner_b"), use_odoo_scope(scope_b):
        for i in range(55):
            events_srv.start_operation(
                user_query=f"عملية مستخدم آخر رقم {i}",
                operation_type="conversation",
                company_id=18,
                connection_id="conn_a",
                operation_id=f"op_other_b_{i:02d}",
            )

    monkeypatch.setattr(common, "browser_session_owner", lambda _req: "owner_a")
    monkeypatch.setattr(common, "verified_odoo_scope", lambda _con, _cid: scope_a)
    req = SimpleNamespace(state=SimpleNamespace())

    def visible_a(row):
        try:
            common.require_operation_owner(req, row)
            return True
        except HTTPException:
            return False

    sijil_a = SijilAuditService(logs_dir=tmp_path, operation_visible=visible_a)
    found_by_id = sijil_a.search_operations("op_sijil_owned_a")
    assert found_by_id["match_type"] == "single"
    assert found_by_id["operation"]["operation_id"] == "OP-AGENTS-op_sijil_owned_a"
    assert found_by_id["operation"]["verification_result"]["verified"] is True

    found_by_plan = sijil_a.search_operations("plan_owned_a")
    assert found_by_plan["match_type"] == "single"

    found_by_text = sijil_a.search_operations("شركة ألف")
    assert found_by_text["match_type"] == "single"

    # Must NEVER leak owner_b operations
    assert sijil_a.search_operations("op_other_b_54")["match_type"] == "none"
    assert sijil_a.search_operations("مستخدم آخر")["match_type"] == "none"

    # Direct & historical retrieval after clearing memory cache (disk fallback)
    events_srv.clear_memory()
    found_disk = sijil_a.search_operations("op_sijil_owned_a")
    assert found_disk["match_type"] == "single"
    detail_disk = sijil_a.get_operation_detail("op_sijil_owned_a")
    assert detail_disk["operation_id"] == "OP-AGENTS-op_sijil_owned_a"

    # Retrieval error vs not_found distinction when operations_page fails unexpectedly
    monkeypatch.setattr(events_srv, "operations_page", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk read error")))
    err_res = sijil_a.search_operations("op_nonexistent_trigger")
    assert err_res["status"] == "error"
    assert err_res["match_type"] == "error"


def _fail_ops_log_append_on_call(monkeypatch, log_path: Path, fail_on_call: int):
    """Fail append open() on a specific 1-based call index to AGENT_OPS_LOG_FILE."""
    real_open = builtins.open
    calls = {"count": 0}
    target = str(log_path)

    def _wrapped_open(file, mode="r", *args, **kwargs):
        if "a" in str(mode) and str(file) == target:
            calls["count"] += 1
            if calls["count"] == fail_on_call:
                raise OSError(f"synthetic audit log failure on write #{fail_on_call}")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _wrapped_open)
    return calls


def test_p05_first_write_failure_on_cancel_leaves_control_and_state_unmodified(tmp_path, monkeypatch):
    scope, srv = _setup_isolated_events_and_scopes(tmp_path, monkeypatch)
    client_a, _ = _issue_owner_client(scope, chat_id="chat_p05_1", op_id="op_p05_fail1", status="waiting_approval", srv=srv)
    log_file = tmp_path / "agent_operations_log.jsonl"
    before_events = list(srv.get_operation_events("op_p05_fail1"))

    with execution_scope("op_p05_fail1") as control:
        _fail_ops_log_append_on_call(monkeypatch, log_file, fail_on_call=1)
        res = client_a.post(
            "/api/approve-conditional",
            headers=AUTH_HEADERS,
            json={"operation_id": "op_p05_fail1", "chat_id": "chat_p05_1", "user_choice": "cancel"},
        )
        assert res.status_code == 503
        control.check()  # ExecutionControl must NOT be stopped
        op = srv.get_operation("op_p05_fail1")
        assert op["status"] == "waiting_approval"
        assert op.get("execution_stop") is None
        assert len(srv.get_operation_events("op_p05_fail1")) == len(before_events)

    # Second call with writable log can still proceed normally
    monkeypatch.undo()
    scope2, srv2 = _setup_isolated_events_and_scopes(tmp_path, monkeypatch)
    _, _ = _issue_owner_client(scope2, chat_id="chat_p05_1b", op_id="op_p05_fail1_direct", status="waiting_approval", srv=srv2)
    with execution_scope("op_p05_fail1_direct") as control2:
        _fail_ops_log_append_on_call(monkeypatch, log_file, fail_on_call=1)
        with pytest.raises(AuditLogPersistenceError):
            srv2.record_user_decision("op_p05_fail1_direct", "cancel", chat_id="chat_p05_1b")
        control2.check()
        assert srv2.get_operation("op_p05_fail1_direct")["status"] == "waiting_approval"
        assert srv2.begin_conversation_approval("op_p05_fail1_direct", "op_p05_fail1_direct") is True


@pytest.mark.parametrize("with_live_control", [True, False])
def test_p05_second_write_failure_preserves_stop_blocks_approval_and_reports_unpersisted(tmp_path, monkeypatch, with_live_control):
    import katib_service
    from seraj_llm_service import SerajLLMService
    from seraj_session_manager import SerajSessionManager

    scope, srv = _setup_isolated_events_and_scopes(tmp_path, monkeypatch)
    chat_id = f"chat_p05_2_{with_live_control}"
    op_id = f"op_p05_fail2_{with_live_control}"
    client_a, owner = _issue_owner_client(scope, chat_id=chat_id, op_id=op_id, status="waiting_approval", srv=srv)
    log_file = tmp_path / "agent_operations_log.jsonl"

    seraj = SerajLLMService()
    seraj.session_manager = SerajSessionManager()
    monkeypatch.setattr("seraj_llm_service.get_events_service", lambda: srv)
    katib_spy = Mock()
    monkeypatch.setattr(katib_service.KatibAgent, "execute_approved_action", katib_spy)

    with use_session_owner(owner), use_odoo_scope(scope):
        session = seraj.session_manager.get_session(chat_id)
        session.pending_action = {
            "plan_id": "plan_p05_blocked",
            "action_type": "update",
            "source_operation_id": op_id,
            "connection_identity": scope.target_identity,
        }

    def _run_cancel():
        _fail_ops_log_append_on_call(monkeypatch, log_file, fail_on_call=2)
        res = client_a.post(
            "/api/approve-conditional",
            headers=AUTH_HEADERS,
            json={"operation_id": op_id, "chat_id": chat_id, "user_choice": "cancel"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["operation_status"] == "cancelled"
        assert body["persisted"] is False
        assert body["audit_persisted"] is False
        assert "تعذّر حفظ" in body["message_ar"]

    if with_live_control:
        with execution_scope(op_id) as control:
            _run_cancel()
            with pytest.raises(ExecutionStopped) as stopped_exc:
                control.check()
            assert stopped_exc.value.status == "cancelled"
    else:
        _run_cancel()

    op = srv.get_operation(op_id)
    assert op["status"] == "cancelled"
    assert op["execution_stop"] == "cancelled"
    assert op["audit_persisted"] is False
    recorded_types = [e["event_type"] for e in srv.get_operation_events(op_id)]
    assert "user_decision_cancel" in recorded_types
    assert "execution_stopped" not in recorded_types

    # Subsequent approval attempts MUST ALL fail cleanly
    assert srv.begin_conversation_approval(op_id, op_id) is False
    res_exec = client_a.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": op_id, "chat_id": chat_id, "user_choice": "execute"},
    )
    assert res_exec.status_code == 409

    with use_session_owner(owner), use_odoo_scope(scope):
        reply = seraj.chat_turn("تأكيد", chat_id=chat_id)
    assert "أعد المعاينة" in reply
    katib_spy.assert_not_called()


def test_p05_concurrent_cancel_with_second_write_failure_vs_approval(tmp_path, monkeypatch):
    scope, srv = _setup_isolated_events_and_scopes(tmp_path, monkeypatch)
    _issue_owner_client(scope, chat_id="chat_p05_race", op_id="op_p05_race", status="waiting_approval", srv=srv)
    log_file = tmp_path / "agent_operations_log.jsonl"

    with execution_scope("op_p05_race") as control:
        _fail_ops_log_append_on_call(monkeypatch, log_file, fail_on_call=2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_cancel = pool.submit(lambda: srv.record_user_decision("op_p05_race", "cancel", chat_id="chat_p05_race"))
            f_approve = pool.submit(lambda: srv.begin_conversation_approval("op_p05_race", "op_p05_race"))
            c_ok, c_reason, _ = f_cancel.result(timeout=5)
            a_ok = f_approve.result(timeout=5)

    op = srv.get_operation("op_p05_race")
    if a_ok:
        assert c_ok is False
        assert c_reason == "approval_already_started"
        assert op["status"] == "waiting_approval"
        control.check()
    else:
        assert c_ok is True
        assert op["status"] == "cancelled"
        assert op["execution_stop"] == "cancelled"
        assert op["audit_persisted"] is False
        with pytest.raises(ExecutionStopped):
            control.check()
        assert srv.begin_conversation_approval("op_p05_race", "op_p05_race") is False


@pytest.mark.parametrize("second_write_fails", [False, True])
def test_p05_lost_response_after_write_dispatch_preserves_inconclusive_without_retry(tmp_path, monkeypatch, second_write_fails):
    scope, srv = _setup_isolated_events_and_scopes(tmp_path, monkeypatch)
    chat_id = f"chat_p05_lost_{second_write_fails}"
    op_id = f"op_p05_lost_{second_write_fails}"
    client_a, _ = _issue_owner_client(scope, chat_id=chat_id, op_id=op_id, status="waiting_approval", srv=srv)
    log_file = tmp_path / "agent_operations_log.jsonl"

    sent_calls = []

    def _lost_write_rpc():
        sent_calls.append("write_sent")
        raise TimeoutError("lost response after write transmission")

    with execution_scope(op_id) as control:
        with pytest.raises(TimeoutError):
            external_call(_lost_write_rpc, write=True)
        assert control.write_dispatched is True
        assert len(sent_calls) == 1

        if second_write_fails:
            _fail_ops_log_append_on_call(monkeypatch, log_file, fail_on_call=2)

        res = client_a.post(
            "/api/approve-conditional",
            headers=AUTH_HEADERS,
            json={"operation_id": op_id, "chat_id": chat_id, "user_choice": "cancel"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["operation_status"] == "inconclusive"
        assert body["persisted"] is (not second_write_fails)
        assert body["audit_persisted"] is (not second_write_fails)
        assert "دون تنفيذ كتابة" not in body["message_ar"]
        assert "غير محسومة" in body["message_ar"]
        with pytest.raises(ExecutionStopped) as stopped_exc:
            control.check()
        assert stopped_exc.value.status == "inconclusive"
        assert stopped_exc.value.write_dispatched is True

    op = srv.get_operation(op_id)
    assert op["status"] == "inconclusive"
    assert op["execution_stop"] == "cancelled"
    assert op["audit_persisted"] is (not second_write_fails)
    assert srv.begin_conversation_approval(op_id, op_id) is False
    assert len(sent_calls) == 1  # Never re-dispatches the write


def test_p06_rejects_disk_only_and_restarted_historical_operations_while_preserving_sijil_and_local_ops(tmp_path, monkeypatch):
    scope, srv1 = _setup_isolated_events_and_scopes(tmp_path, monkeypatch)
    client_a, owner = _issue_owner_client(scope, chat_id="chat_p06", op_id="op_p06_hist", status="waiting_approval", srv=srv1)
    srv1.emit_event(
        operation_id="op_p06_hist",
        agent="hares",
        event_type="checkpoint",
        status="waiting_approval",
        description_ar="خطة بانتظار الاعتماد على القرص",
    )
    log_file = tmp_path / "agent_operations_log.jsonl"
    initial_lines = log_file.read_text(encoding="utf-8").splitlines()

    # 1. Disk-only after clear_memory(): ALL decisions rejected, no anonymous event written, not added to _local_operations
    srv1.clear_memory()
    assert "op_p06_hist" not in srv1.operations
    assert "op_p06_hist" not in srv1._local_operations
    for choice in ("execute", "fix", "cancel"):
        accepted, reason, op_snap = srv1.record_user_decision("op_p06_hist", choice, chat_id="chat_p06")
        assert accepted is False
        assert reason == "historical_operation"
        assert op_snap is not None
        assert "op_p06_hist" not in srv1.operations
        assert "op_p06_hist" not in srv1._local_operations

        res = client_a.post(
            "/api/approve-conditional",
            headers=AUTH_HEADERS,
            json={"operation_id": "op_p06_hist", "chat_id": "chat_p06", "user_choice": choice},
        )
        assert res.status_code == 409
    assert log_file.read_text(encoding="utf-8").splitlines() == initial_lines

    # 2. Reloaded after simulated restart: waiting_approval loaded into operations from disk, NOT in _local_operations
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "event_id": "evt_op_p06_restarted_1",
            "operation_id": "op_p06_restarted",
            "sequence": 1,
            "timestamp": "2026-11-30T00:00:00+00:00",
            "agent": "hares",
            "event_type": "checkpoint",
            "action": "checkpoint",
            "status": "waiting_approval",
            "description_ar": "عملية تاريخية منتظرة للاعتماد",
            "operation_type": "conversation",
            "session_owner": owner,
            "session_target": scope.target_identity,
            "company_id": scope.company_id,
            "connection_id": scope.connection_id,
            "chat_id": "chat_p06",
            "metadata": {},
        }, ensure_ascii=False) + "\n")
    restarted_lines = log_file.read_text(encoding="utf-8").splitlines()

    srv_restarted = AgentEventsService()
    monkeypatch.setattr(events_mod, "get_events_service", lambda: srv_restarted)
    assert srv_restarted.operations["op_p06_restarted"]["status"] == "waiting_approval"
    assert "op_p06_restarted" not in srv_restarted._local_operations
    assert srv_restarted.begin_conversation_approval("op_p06_restarted", "op_p06_restarted") is False

    for choice in ("execute", "fix", "cancel"):
        accepted, reason, _ = srv_restarted.record_user_decision("op_p06_restarted", choice, chat_id="chat_p06")
        assert accepted is False
        assert reason == "historical_operation"
        assert "op_p06_restarted" not in srv_restarted._local_operations
        res = client_a.post(
            "/api/approve-conditional",
            headers=AUTH_HEADERS,
            json={"operation_id": "op_p06_restarted", "chat_id": "chat_p06", "user_choice": choice},
        )
        assert res.status_code == 409
    assert log_file.read_text(encoding="utf-8").splitlines() == restarted_lines

    # 3. Historical read & search in Sijil remain intact
    monkeypatch.setattr(common, "browser_session_owner", lambda _req: owner)
    monkeypatch.setattr(common, "verified_odoo_scope", lambda _con, _cid: scope)
    req = SimpleNamespace(state=SimpleNamespace())

    def _visible(row):
        try:
            common.require_operation_owner(req, row)
            return True
        except HTTPException:
            return False

    sijil = SijilAuditService(logs_dir=tmp_path, operation_visible=_visible)
    found = sijil.search_operations("op_p06_hist")
    assert found["match_type"] == "single"
    assert sijil.get_operation_detail("op_p06_hist")["operation_id"] == "OP-AGENTS-op_p06_hist"

    # 4. Genuinely eligible local operation created after restart works with full owner/scope/sequence integrity
    with use_session_owner(owner), use_odoo_scope(scope):
        srv_restarted.start_operation(
            user_query="معاينة محلية جديدة",
            operation_type="conversation",
            company_id=scope.company_id,
            connection_id=scope.connection_id,
            chat_id="chat_p06",
            operation_id="op_p06_live",
        )
        srv_restarted.update_operation_status("op_p06_live", "waiting_approval")

    res_live = client_a.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={"operation_id": "op_p06_live", "chat_id": "chat_p06", "user_choice": "execute"},
    )
    assert res_live.status_code == 200
    body_live = res_live.json()
    assert body_live["status"] == "success"
    assert body_live["persisted"] is True
    last_evt = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()][-1]
    assert last_evt["operation_id"] == "op_p06_live"
    assert last_evt["sequence"] >= 2
    assert last_evt["session_owner"] == owner
    assert last_evt["session_target"] == scope.target_identity
    assert last_evt["company_id"] == scope.company_id
    assert last_evt["connection_id"] == scope.connection_id
    assert last_evt["chat_id"] == "chat_p06"
    assert srv_restarted.begin_conversation_approval("op_p06_live", "op_p06_live") is True
