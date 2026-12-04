from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import odoo_config_manager as config
from agent_events_service import AgentEventsService
from agents.checkpoint_manager import CheckpointManager
from api.routers import audit, chat
from memory.manager import MemoryManager
from seraj_hr_context import company_fact_context, recall_company_policies, save_company_policy_fact
from seraj_llm_service import SerajLLMService
from seraj_session_manager import SerajSessionManager, use_session_owner

AUTH = {"X-API-Key": "unit-test-write-token"}
COMPANY = {"company_id": 7}


@pytest.fixture
def access(tmp_path, monkeypatch):
    file = tmp_path / "odoo.json"
    file.write_text('{"url":"https://first.invalid","db":"first","username":"reader","api_key":"fake",'
                    '"connections":{"other":{"url":"https://second.invalid","db":"second","username":"reader","api_key":"fake"}}}')
    monkeypatch.setattr(config, "CONFIG_FILE", file)
    import odoo_agent_tools
    monkeypatch.setattr(odoo_agent_tools, "_get_repository",
                        lambda *_: SimpleNamespace(get_company_ids=lambda: [7, 9], get_default_company=lambda: {"id": 7, "name": "First"}))
    manager = SerajSessionManager()
    monkeypatch.setattr(SerajSessionManager, "_instance", manager)
    monkeypatch.setattr(MemoryManager, "_instance", None)
    monkeypatch.setattr("agent_events_service.AGENT_OPS_LOG_FILE", tmp_path / "ops.jsonl")
    events = AgentEventsService()
    monkeypatch.setattr("agent_events_service.get_events_service", lambda: events)
    monkeypatch.setattr("api.common.API_LOG_FILE", tmp_path / "access.jsonl")
    monkeypatch.setattr("llm_config_manager.load_llm_config", lambda: {"active_provider": "local"})
    attempts = []

    def turn(self, **kwargs):
        session = manager.get_session(kwargs["chat_id"])
        context = company_fact_context(session.connection_id, session.company_id)
        attempts.append((session.chat_id, context, [m["content"] for m in session.history]))
        session.add_message("user", kwargs["user_query"])
        session.add_message("assistant", "synthetic answer")
        return "synthetic answer"

    monkeypatch.setattr(SerajLLMService, "chat_turn", turn)
    app = FastAPI()
    app.include_router(chat.router)
    app.include_router(audit.router)
    return SimpleNamespace(app=app, manager=manager, attempts=attempts, events=events)


def client_for(access):
    return TestClient(access.app, headers=AUTH)


def ask(client, chat_id, message="Fixture question", **scope):
    return client.post("/api/seraj/chat", json={"chat_id": chat_id, "message": message, **scope})


def test_ownership_applies_before_chat_model_and_management(access):
    a, b = client_for(access), client_for(access)
    first = ask(a, "known-id", "secret transcript", company_id=7)
    assert first.status_code == 200
    operation_id = first.json()["operation_id"]
    assert "HttpOnly" in first.headers["Set-Cookie"]
    assert ask(b, "new-id", company_id=7).status_code == 200
    expected_calls = len(access.attempts)
    assert ask(b, "known-id", company_id=7, user_name="Original name", owner="owning-user").status_code == 404
    assert b.get("/api/seraj/session/known-id", params=COMPANY).status_code == 404
    assert b.delete("/api/seraj/session/known-id", params=COMPANY).status_code == 404
    assert b.post("/api/agents/approve", json={"chat_id": "known-id"}).status_code == 404
    assert b.post("/api/agents/cancel", json={"chat_id": "known-id", "operation_id": operation_id}).status_code == 404
    for suffix in ("", "/events", "/stream"):
        assert b.get(f"/api/agents/operations/{operation_id}{suffix}").status_code == 404
    assert b.get(f"/api/agent-traces/{operation_id}").status_code == 404
    assert b.post(f"/api/seraj/cancel/{operation_id}").status_code == 404
    assert "secret transcript" not in b.get("/api/agents/operations").text
    assert len(access.attempts) == expected_calls
    assert "secret transcript" in a.get("/api/seraj/session/known-id", params=COMPANY).text
    assert ask(a, "known-id", "another authorized turn", company_id=7).status_code == 200
    assert "secret transcript" in access.attempts[-1][2]
    assert b.delete("/api/seraj/sessions", params=COMPANY).status_code == 200
    assert a.get("/api/seraj/session/known-id", params=COMPANY).status_code == 200
    assert a.delete("/api/seraj/session/known-id", params=COMPANY).status_code == 200


def test_same_owner_cannot_reopen_from_other_company_or_connection(access):
    a = client_for(access)
    assert ask(a, "bound", company_id=7).status_code == 200
    assert ask(a, "bound", company_id=9).status_code == 404
    assert ask(a, "bound", company_id=7, connection_id="other").status_code == 404
    assert ask(a, "bound", company_id=77).status_code == 403
    assert a.get("/api/seraj/session/bound").status_code == 404
    assert a.get("/api/seraj/session/bound", params=COMPANY).status_code == 200


def test_unowned_legacy_sessions_and_memory_are_preserved_but_not_claimed(access):
    access.manager.get_session("old").add_message("user", "legacy private transcript")
    root = MemoryManager.get_instance()
    root.save_long_term_fact("legacy unattributed policy")
    a = client_for(access)
    assert a.get("/api/seraj/session/old").status_code == 404
    assert ask(a, "old").status_code == 404
    assert a.delete("/api/seraj/session/old").status_code == 404
    assert "legacy unattributed policy" not in a.get("/api/memory/items").text
    assert a.delete("/api/memory/clear").status_code == 200
    assert root.get_long_term_facts() and access.manager.find_session("old") is not None


def test_private_memory_and_company_policy_before_prompt(access):
    a, b = client_for(access), client_for(access)
    unauth = TestClient(access.app)
    assert unauth.get("/api/memory/items").status_code == 401
    assert unauth.get("/api/seraj/sessions").status_code == 401
    fact = a.post("/api/memory/items", params=COMPANY, json={"content": "private note from A"}).json()["item"]
    key = fact["id"]
    assert b.put(f"/api/memory/items/{key}", params=COMPANY, json={"content": "overwrite"}).status_code == 404
    assert b.delete(f"/api/memory/items/{key}", params=COMPANY).status_code == 404
    assert a.delete(f"/api/memory/items/{key}", params={"company_id": 9}).status_code == 404
    assert "private note from A" not in b.get("/api/memory/items", params=COMPANY).text
    with config.use_odoo_scope(config.OdooExecutionScope("default", config.resolve_odoo_connection().config, 7)):
        save_company_policy_fact("authorized company policy", company_id=7)
    assert ask(a, "authorized", company_id=7).status_code == 200
    assert "authorized company policy" in access.attempts[-1][1]
    assert "private note from A" in access.attempts[-1][1]
    assert ask(b, "same-company", company_id=7).status_code == 200
    assert "authorized company policy" in access.attempts[-1][1]
    assert "private note from A" not in access.attempts[-1][1]
    visible = b.get("/api/memory/items", params=COMPANY).json()["facts"]
    shared = next(fact for fact in visible if fact["content"] == "authorized company policy")
    assert shared["read_only"]
    assert b.delete(f"/api/memory/items/{shared['id']}", params=COMPANY).status_code == 404
    assert "authorized company policy" not in b.get("/api/memory/items", params={"company_id": 9}).text
    for params in ({"company_id": 9}, {"company_id": 7, "connection_id": "other"}):
        assert ask(a, "different-" + str(params), **params).status_code == 200
        assert "authorized company policy" not in access.attempts[-1][1]
        assert "private note from A" not in access.attempts[-1][1]


def test_checkpoint_and_episode_keys_are_not_authorization(access, tmp_path):
    memory_root = MemoryManager.get_instance()
    manager = CheckpointManager(str(memory_root.db_path))
    scope = config.resolve_odoo_connection()
    with config.use_odoo_scope(scope), use_session_owner("synthetic-first-owner"):
        manager.save_checkpoint("known", "session", "seraj", 1, {"data": "secret"})
        memory = MemoryManager.get_instance()
        episode = memory.save_episode("seraj", ["seraj"], "secret", "q", {}, {}, True, 1.0, [], [], 1)
        assert manager.get_checkpoints("known")[0]["state"] == {"data": "secret"}
        assert memory.get_episode(episode)
    with config.use_odoo_scope(scope), use_session_owner("synthetic-second-owner"):
        memory = MemoryManager.get_instance()
        assert not manager.get_checkpoints("known")
        assert not memory.get_episode(episode)
        assert not memory.search_episodes(query="secret")
        assert memory.get_episodes_list(q="secret")["total"] == 0


def test_telegram_group_users_do_not_share_a_seraj_conversation(access):
    from bot.polling import _telegram_seraj_access

    service = SerajLLMService()
    _telegram_seraj_access(-123, 101, service, user_query="First user's message")
    assert _telegram_seraj_access(-123, 202) is None
    _telegram_seraj_access(-123, 202, service, user_query="Second user")
    assert "First user's message" not in access.attempts[-1][2]
    assert _telegram_seraj_access(-123, 101).history[0]["content"] == "First user's message"

def test_legacy_thread_memory_never_reaches_another_owner(access, monkeypatch):
    provider = Mock(provider="local")
    sent = []

    def respond(*, messages, **_):
        sent.append([entry["content"] for entry in messages])
        return {"content": "Fixture response"}

    provider.call.side_effect = respond
    monkeypatch.setattr("agents.llm_provider.get_llm_provider", lambda: provider)
    a, b = client_for(access), client_for(access)
    assert a.post("/api/chat", json={"thread_id": "unique-thread", "message": "Private thread A"}).status_code == 200
    assert b.get("/api/chat/threads/unique-thread/history").status_code == 404
    assert b.post("/api/chat", json={"thread_id": "unique-thread", "message": "Wrong owner"}).status_code == 404
    assert b.post("/api/chat", json={"thread_id": "different-thread", "message": "Other conversation"}).status_code == 200
    assert all("Private thread A" not in entry for entry in sent[-1])
    assert "Private thread A" in a.get("/api/chat/threads/unique-thread/history").text


def test_c11_real_prompt_and_public_rag_stay_within_authorized_scope(access, monkeypatch):
    from dataclasses import replace

    from memory.local_rag import LocalRAG

    base = config.resolve_odoo_connection()
    company = replace(base, company_id=7)
    other = replace(base, company_id=9)
    with config.use_odoo_scope(company), use_session_owner("synthetic-first-owner"):
        save_company_policy_fact("C11 authorized housing policy", company_id=7)
        assert recall_company_policies(company_id=7)
        with pytest.raises(ValueError):
            recall_company_policies(company_id=9)
        MemoryManager.get_instance().save_long_term_fact("First owner's private note")
    agent = SerajLLMService(fahas_agent=Mock())
    with config.use_odoo_scope(company), use_session_owner("synthetic-second-owner"):
        session = access.manager.get_session("c11-second")
        prompt = agent._build_system_prompt(session, "Synthetic request")
        assert "C11 authorized housing policy" in prompt
        assert "First owner's private note" not in prompt
        public_result = LocalRAG.get_instance().get_article_by_number("84")
    with config.use_odoo_scope(other), use_session_owner("synthetic-second-owner"):
        session = access.manager.get_session("c11-other-company")
        prompt = agent._build_system_prompt(session, "Synthetic request")
        assert "C11 authorized housing policy" not in prompt
        assert public_result and LocalRAG.get_instance().get_article_by_number("84") == public_result

def test_private_operation_is_hidden_from_audit_facades(access):
    a, b = client_for(access), client_for(access)
    prepared = ask(a, "owned-audit", "Private audit phrase", company_id=7)
    assert prepared.status_code == 200
    identifier = prepared.json()["operation_id"]
    assert b.get(f"/api/sijil/operation/{identifier}").status_code == 404
    assert "Private audit phrase" not in b.get("/api/sijil/search", params={"q": identifier}).text
    assert a.get(f"/api/sijil/operation/{identifier}").status_code == 200
    assert b.post("/api/agents/upload", data={"operation_id": identifier},
                  files={"file": ("fixture.xlsx", b"PKsynthetic")}).status_code == 409
    assert access.events.get_operation(identifier)["user_query"] == "Private audit phrase"

def test_chat_without_client_identifier_issues_independent_sessions(access):
    a, b = client_for(access), client_for(access)
    first = a.post("/api/seraj/chat", json={"message": "first"})
    second = b.post("/api/seraj/chat", json={"message": "second"})
    assert first.status_code == second.status_code == 200
    assert first.json()["chat_id"] != second.json()["chat_id"]
    assert b.get("/api/seraj/session/" + first.json()["chat_id"]).status_code == 404


def test_deletion_audit_projects_private_fields_before_building_responses(access, tmp_path, monkeypatch):
    import json
    import sijil_audit_service as sijil

    client = client_for(access)
    assert ask(client, "owned-audit-deletion", company_id=7).status_code == 200
    owner_session = access.manager.sessions["owned-audit-deletion"]
    binding = {"session_owner": owner_session.owner, "session_target": owner_session.target_identity,
               "connection_id": "default", "company_id": 7}
    marker = "synthetic private deletion request"
    record = {**binding, "plan_id": "fixture-archive", "record_id": 42, "action": "archive", "status": "success",
              "original_request": marker, "conversation_snippet": [{"role": "user", "content": marker}]}
    bound = {**record, "plan_id": "another-owner", "session_owner": "synthetic-owner"}
    (tmp_path / "deletion_audit_log.jsonl").write_text(
        "\n".join([json.dumps(record), json.dumps(bound), json.dumps({"plan_id": "legacy-archive", "record_id": 43}), marker]), encoding="utf-8",
    )
    monkeypatch.setattr(sijil, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(sijil, "OUTPUT_DIR", tmp_path)
    monkeypatch.setattr(sijil, "ROOT_DIR", tmp_path)

    def render(html_path, pdf_path):
        output = html_path.read_bytes()
        assert marker.encode() not in output
        pdf_path.write_bytes(output)
        return output

    monkeypatch.setattr(sijil.SijilAuditService, "_render_html_to_pdf", staticmethod(render))
    paths = [
        "/operation/del_fixture-archive", "/search?q=del_fixture-archive", "/summary",
        "/report/html", "/recent", "/operation/del_fixture-archive/pdf?include_conversation=true",
    ]
    for path in paths:
        response = client.get("/api/sijil" + path)
        assert response.status_code == 200, path
        assert marker not in response.text, path
    operation = client.get("/api/sijil/operation/del_fixture-archive").json()["operation"]
    assert operation["plan_id"] == "fixture-archive"
    assert operation["change_details"]["target_record_id"] == 42
    assert operation["timeline"]
    summary = client.get("/api/sijil/summary").json()["summary"]
    assert any(row.get("plan_id") == "fixture-archive" for row in summary["records_sample"])
    assert all(row.get("action") != "SYSTEM_EVENT" for row in summary["records_sample"])
    assert client.get("/api/sijil/operation/del_legacy-archive").status_code == 404
    assert "another-owner" not in str(summary)
    assert client.get("/api/sijil/operation/del_another-owner").status_code == 404
    assert "another-owner" not in client.get("/api/sijil/recent").text


def test_browser_cookie_requires_server_issuance_and_is_not_logged(access, tmp_path):
    secure = TestClient(access.app, headers=AUTH, base_url="https://testserver")
    first = ask(secure, "issued-browser")
    assert first.status_code == 200
    flags = first.headers["set-cookie"].lower()
    assert all(flag in flags for flag in ("httponly", "samesite=strict", "secure", "max-age=2592000"))
    credential = secure.cookies["seraj_owner"]
    assert ask(secure, "issued-browser").status_code == 200
    invalid = ["a" * 43, credential[:-1] + ("a" if credential[-1] != "a" else "b")]
    for value in invalid:
        other = client_for(access)
        other.cookies.set("seraj_owner", value)
        rejected = ask(other, "forged-owner")
        assert rejected.status_code == 404
        assert "max-age=0" in rejected.headers["set-cookie"].lower()
        assert value not in rejected.text
    assert "forged-owner" not in access.manager.sessions
    http = ask(client_for(access), "local-http")
    assert "secure" not in http.headers["set-cookie"].lower()
    recorded = (tmp_path / "access.jsonl").read_text(encoding="utf-8")
    assert credential not in recorded
    assert all(value not in recorded for value in invalid)


def test_browser_cookie_expires_on_server(access, monkeypatch):
    import time
    from api import common

    clock = [int(time.time())]
    monkeypatch.setattr(common, "time", SimpleNamespace(time=lambda: clock[0]), raising=False)
    client = client_for(access)
    assert ask(client, "expiring").status_code == 200
    clock[0] += 30 * 86400 - 1
    assert ask(client, "expiring").status_code == 200
    clock[0] += 1
    assert ask(client, "expiring").status_code == 404
    fresh = client_for(access)
    assert ask(fresh, "new-browser").status_code == 200
    assert ask(fresh, "expiring").status_code == 404
    assert access.manager.sessions["expiring"].history


def test_browser_cookie_rotation_preserves_old_session_ownership(access, monkeypatch):
    client = client_for(access)
    assert ask(client, "before-rotation").status_code == 200
    previous_owner = access.manager.sessions["before-rotation"].owner
    monkeypatch.setenv("WRITE_API_TOKEN", "synthetic-rotated-operator-token")
    assert ask(client, "before-rotation").status_code == 401
    client.headers["X-API-Key"] = "synthetic-rotated-operator-token"
    assert ask(client, "before-rotation").status_code == 404
    client.cookies.clear()
    assert ask(client, "after-rotation").status_code == 200
    assert ask(client, "before-rotation").status_code == 404
    assert access.manager.sessions["before-rotation"].owner == previous_owner


def test_auto_company_starts_a_fresh_scope_without_transferring_state(access):
    client = client_for(access)
    original = ask(client, "general", "Synthetic general transcript").json()
    old = access.manager.sessions["general"]
    old.pending_action = {"operation_id": "synthetic-preview"}
    scoped = ask(client, "general", "احفظ في ذاكرتك الدائمة أن بدل النقل 10%", operation_id=original["operation_id"])
    assert scoped.status_code == 200
    result = scoped.json()
    assert result["session_changed"] is True
    assert result["company_id"] == 7
    assert result["chat_id"] != "general"
    assert result["operation_id"] != original["operation_id"]
    assert result["pending_action"] is None
    assert not access.attempts[-1][2]
    assert old.pending_action == {"operation_id": "synthetic-preview"}
    assert old.company_id is None
    assert "Synthetic general transcript" in old.history[0]["content"]
    assert ask(client_for(access), "general", "احفظ في ذاكرتك أن السياسة تخص المنشأة").status_code == 404


def test_auto_company_contract_and_followup_reuse_authorized_target(access):
    client = client_for(access)
    scoped = ask(client, "first-contract", "كم راتب الموظف باسم كيان اختباري؟")
    assert scoped.status_code == 200
    result = scoped.json()
    second = ask(client, result["chat_id"], "سؤال المتابعة")
    assert second.status_code == 200
    assert result["company_id"] == 7
    assert result["session_changed"] is False
    assert result["chat_id"] == "first-contract"
    assert access.manager.sessions[result["chat_id"]].company_id == 7
    assert second.json()["company_id"] == 7
    assert "كم راتب الموظف" in access.attempts[-1][2][0]
    assert ask(client, result["chat_id"], company_id=9).status_code == 404
    assert ask(client, result["chat_id"], connection_id="other").status_code == 404


@pytest.fixture
def secondary_audit(access, monkeypatch, tmp_path):
    import json
    import sijil_audit_service as sijil

    monkeypatch.setattr(sijil, "LOGS_DIR", tmp_path)
    monkeypatch.setattr(sijil, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(sijil, "OUTPUT_DIR", tmp_path)
    owner = client_for(access)
    other = client_for(access)
    assert ask(owner, "audit-record-owner", company_id=7).status_code == 200
    assert ask(other, "audit-other-reader", company_id=7).status_code == 200
    session = access.manager.sessions["audit-record-owner"]
    ownership = {
        "session_owner": session.owner, "session_target": session.target_identity,
        "connection_id": session.connection_id, "company_id": session.company_id,
    }

    other_session = access.manager.sessions["audit-other-reader"]
    other_ownership = {**ownership, "session_owner": other_session.owner}

    def write(relative, records):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(record) for record in records), encoding="utf-8")

    def render(html_path, pdf_path):
        data = html_path.read_bytes()
        pdf_path.write_bytes(data)
        return data

    monkeypatch.setattr(sijil.SijilAuditService, "_render_html_to_pdf", staticmethod(render))
    return SimpleNamespace(owner=owner, other=other, ownership=ownership, other_ownership=other_ownership, write=write)


@pytest.mark.parametrize(("filename", "prefix", "id_field"), [
    ("leave_audit_log.jsonl", "leave", "leave_id"),
    ("attendance_audit_log.jsonl", "attendance", "attendance_id"),
    ("warning_audit_log.jsonl", "warning", "warning_letter_id"),
    ("letter_audit_log.jsonl", "letter", "approval_request_id"),
    ("expense_audit_log.jsonl", "expense", "expense_id"),
])
def test_secondary_domain_search_hides_denied_results_and_details(secondary_audit, filename, prefix, id_field):
    fixture = secondary_audit
    fixture.write(filename, [
        {**fixture.ownership, id_field: 941057, "employee_id": 931057,
         "employee_name": "SearchGroup PrivateWorker", "reference_code": "DeniedMarker"},
        {**fixture.other_ownership, id_field: 940021, "employee_id": 930021,
         "employee_name": "SearchGroup SharedWorker"},
        {**fixture.ownership, id_field: 940022, "employee_id": 930022,
         "employee_name": "SearchGroup OwnerSecond"},
        {id_field: 940023, "employee_id": 930023, "employee_name": "SearchGroup LegacyWorker"},
    ])
    base = "/api/sijil"
    group = fixture.other.get(base + "/search", params={"q": "SearchGroup"})
    assert group.json()["match_type"] == "single"
    assert "SharedWorker" in group.text
    for marker in ("PrivateWorker", "931057", "941057", "DeniedMarker"):
        assert marker not in group.text
        assert marker not in fixture.other.get(base + "/recent").text
    for query in ("931057", "DeniedMarker"):
        assert fixture.other.get(base + "/search", params={"q": query}).json()["match_type"] == "none"
    detail = base + f"/operation/{prefix}_1_941057"
    assert fixture.other.get(detail).status_code == 404
    assert fixture.other.get(detail + "/pdf").status_code == 404
    assert fixture.owner.get(detail).status_code == 200
    owner_group = fixture.owner.get(base + "/search", params={"q": "SearchGroup"}).json()
    assert owner_group["match_type"] == "multiple"
    assert len(owner_group["candidates"]) == 2


def test_writer_search_and_export_project_headers_and_rows_before_matching(secondary_audit):
    fixture = secondary_audit
    fixture.write("output/mixed_20261128/writer_results_mixed.jsonl", [
        {"record_type": "header", "run_id": "mixed", "target_company_id": 7,
         "original_request": "PrivateHeaderText", **fixture.other_ownership},
        {"record_type": "row", "excel_row_number": 1, "odoo_employee_id": 831057,
         "attempted_name": "BatchGroup PrivateWriter", **fixture.ownership},
        {"record_type": "row", "excel_row_number": 2, "odoo_employee_id": 830021,
         "attempted_name": "BatchGroup SharedFirst"},
        {"record_type": "row", "excel_row_number": 3, "odoo_employee_id": 830022,
         "attempted_name": "BatchGroup SharedSecond"},
    ])
    fixture.write("output/hidden_20261128/writer_results_hidden.jsonl", [
        {"record_type": "header", "run_id": "hidden", "target_company_id": 7, **fixture.ownership},
        {"record_type": "row", "excel_row_number": 1, "odoo_employee_id": 831058,
         "attempted_name": "BatchGroup PrivateBatch"},
    ])
    base = "/api/sijil"
    group = fixture.other.get(base + "/search", params={"q": "BatchGroup"})
    assert group.json()["match_type"] == "multiple"
    assert len(group.json()["candidates"]) == 2
    for marker in ("PrivateWriter", "PrivateBatch", "831057", "831058", "PrivateHeaderText"):
        assert marker not in group.text
    assert fixture.other.get(base + "/search", params={"q": "831057"}).json()["match_type"] == "none"
    assert fixture.other.get(base + "/search", params={"q": "hidden"}).json()["match_type"] == "none"
    assert "run_hidden" not in fixture.other.get(base + "/recent").text
    assert fixture.other.get(base + "/search", params={"q": "830021"}).json()["match_type"] == "single"
    for hidden in ("writer_mixed_1", "writer_hidden_1", "run_hidden"):
        detail = base + "/operation/" + hidden
        assert fixture.other.get(detail).status_code == 404
        assert fixture.other.get(detail + "/pdf").status_code == 404
        assert fixture.owner.get(detail).status_code == (404 if hidden == "writer_mixed_1" else 200)
    for suffix in ("", "/pdf"):
        response = fixture.other.get(base + "/operation/run_mixed" + suffix)
        assert response.status_code == 200
        assert "SharedFirst" in response.text
        assert "PrivateWriter" not in response.text
        assert "831057" not in response.text
        assert "PrivateHeaderText" not in response.text


def test_sijil_scoped_batch_requires_a_readable_writer_header(secondary_audit):
    fixture = secondary_audit
    fixture.write("output/incomplete_20261128/dry_run_report.json", [{"generated_at": "2026-11-28T00:00:00Z"}])
    fixture.write("output/rowonly_20261128/writer_results_rowonly.jsonl", [
        {"record_type": "row", "excel_row_number": 1, "odoo_employee_id": 870512},
    ])
    base = "/api/sijil"
    for identifier in ("incomplete", "rowonly", "870512"):
        result = fixture.other.get(base + "/search", params={"q": identifier})
        assert result.status_code == 200 and result.json()["match_type"] == "none"
    recent = fixture.other.get(base + "/recent").text
    for identifier in ("run_incomplete", "run_rowonly"):
        assert identifier not in recent
        assert fixture.other.get(base + "/operation/" + identifier).status_code == 404


def test_sijil_recent_authorizes_batches_before_applying_limit(secondary_audit):
    fixture = secondary_audit
    for index in range(20):
        run_id = f"batch{index:02d}"
        binding = fixture.ownership if index < 16 else fixture.other_ownership
        fixture.write(f"output/{run_id}_20261128/writer_results_{run_id}.jsonl", [{
            "record_type": "header", "run_id": run_id, "target_company_id": 7,
            "executed_at": f"2026-11-28T00:{index:02d}:00Z", **binding,
        }])
    fixture.write("output/legacy_20261128/writer_results_legacy.jsonl", [{
        "record_type": "header", "run_id": "legacy", "target_company_id": 7,
        "source_file_name": "UnownedSynthetic.xlsx",
    }])
    base = "/api/sijil"
    for client, expected in [(fixture.other, ["run_batch19", "run_batch18"]),
                             (fixture.owner, ["run_batch15", "run_batch14"])]:
        result = client.get(base + "/recent", params={"limit": 2}).json()
        assert [op["identifier"] for op in result["operations"]] == expected
        assert "run_legacy" not in str(result)
        assert client.get(base + "/operation/run_legacy").status_code == 404
        assert client.get(base + "/operation/run_legacy/pdf").status_code == 404
        assert client.get(base + "/search", params={"q": "legacy"}).json()["match_type"] == "none"


def test_protected_agent_routes_authenticate_before_loading_sources(access, monkeypatch):
    events = Mock(side_effect=AssertionError("audit source opened before authentication"))
    monkeypatch.setattr("agent_events_service.get_events_service", events)
    health = Mock(side_effect=AssertionError("service checked before authentication"))
    monkeypatch.setattr("llm_config_manager.check_local_health", health)
    anonymous = TestClient(access.app)
    for path in ("/api/agents/overview", "/api/agents/operations", "/api/agents/operations/absent",
                 "/api/agents/operations/absent/events", "/api/agents/operations/absent/stream",
                 "/api/agent-traces/absent", "/api/sijil/report/pdf"):
        assert anonymous.get(path, params={"api_key": AUTH["X-API-Key"]}).status_code == 401
    assert anonymous.post("/api/settings/llm/start-local").status_code == 401
    events.assert_not_called()
    health.assert_not_called()


def test_owned_agent_stream_and_missing_or_unbound_operations(access):
    owner, other = client_for(access), client_for(access)
    response = ask(owner, "audit-stream-owner", company_id=7)
    op_id = response.json()["operation_id"]
    assert ask(other, "audit-stream-other", company_id=7).status_code == 200
    base = f"/api/agents/operations/{op_id}"
    with owner.stream("GET", base + "/stream") as stream:
        assert stream.status_code == 200
        data = b"".join(stream.iter_bytes())
        assert b"event: agent_event" in data and b"event: operation_ended" in data
    assert owner.get(base + "/events").json()["events"]
    assert other.get(base + "/stream").status_code == 404
    assert owner.get("/api/agents/operations/absent/stream").status_code == 404
    operation = access.events.operations[op_id]
    for dimension, value in (("company_id", 9), ("connection_id", "other")):
        original = operation[dimension]
        operation[dimension] = value
        try:
            assert owner.get(base + "/events").status_code == 404
        finally:
            operation[dimension] = original
    legacy = access.events.start_operation(user_query="Unbound audit fixture")
    assert owner.get(f"/api/agents/operations/{legacy}/events").status_code == 404
    assert "Unbound audit fixture" not in owner.get("/api/agents/operations").text


def test_writer_stream_checks_header_and_sends_only_authorized_ledger(secondary_audit):
    from api.routers import excel

    fixture = secondary_audit
    fixture.owner.app.include_router(excel.router)
    header = {"record_type": "header", "run_id": "fixture", "target_company_id": 7, **fixture.ownership}
    fixture.write("output/batch/writer_results_fixture.jsonl", [
        header,
        {"record_type": "row", "status": "created", "name": "Visible worker"},
        {"record_type": "row", "name": "Different owner", **fixture.other_ownership},
        {"record_type": "footer"},
    ])
    from sijil_audit_service import ROOT_DIR
    path = ROOT_DIR / "output/batch/writer_results_fixture.jsonl"
    with path.open("a", encoding="utf-8") as f:
        f.write("\n")
    target = "/api/write/fixture/stream"
    assert fixture.other.get(target).status_code == 404
    with fixture.owner.stream("GET", target) as stream:
        assert stream.status_code == 200
        lines = list(stream.iter_lines())
    data = "\n".join(lines)
    assert "Visible worker" in data and "event: done" in data
    assert "Different owner" not in data
