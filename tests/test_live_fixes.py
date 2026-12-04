import pytest
import time
from contextlib import contextmanager
from hashlib import sha256
from unittest.mock import Mock
from starlette.testclient import TestClient
from web_service import app
from seraj_llm_service import SerajLLMService
from seraj_session_manager import SerajSessionManager

client = TestClient(app)
AUTH_HEADERS = {"X-API-Key": "unit-test-write-token"}

def test_real_odoo_writes_are_blocked_before_transport():
    from xmlrpc.client import ServerProxy
    with ServerProxy("https://example.invalid/xmlrpc/2/object") as server:
        with pytest.raises(pytest.fail.Exception, match="real Odoo mutation"):
            server.execute_kw("fixture", 1, "fixture", "hr.employee", "create", [{}])

@pytest.fixture
def empty_odoo_employee_search(monkeypatch):
    """Keep the real Fahas search and Seraj drafting flow with an empty Odoo result."""
    from fahas_service import FahasAgent

    repository = Mock(db="fixture-db", uid=1, api_key="fixture-key")
    repository.get_company_ids.return_value = [1]
    repository._models.execute_kw.return_value = []
    monkeypatch.setattr(FahasAgent, "get_repository", lambda self, connection_id=None: repository)


def test_name_extraction_variants(empty_odoo_employee_search):
    seraj = SerajLLMService()
    
    # 1. Full name with preposition
    res1 = seraj.chat_turn("اضف موظف جديد بأسم ناصر الزهراني", chat_id="test_name_1")
    assert "ناصر الزهراني" in res1
    assert "بأسم" not in res1.split("الاسم المقترح:")[1].split("\n")[0].strip()

    # 2. Add employee without name
    res2 = seraj.chat_turn("اضف موظف جديد", chat_id="test_name_2")
    assert "**الاسم المقترح:** (يرجى كتابة الاسم" in res2
    assert "الاسم المقترح:** جديد" not in res2

@contextmanager
def authenticated_test_scope():
    from odoo_config_manager import resolve_odoo_connection, use_odoo_scope
    from seraj_session_manager import use_session_owner

    assert client.get("/api/seraj/sessions", headers=AUTH_HEADERS).status_code == 200
    credential = client.cookies["seraj_owner"]
    with use_session_owner("web:" + sha256(credential.encode()).hexdigest()), use_odoo_scope(resolve_odoo_connection()):
        yield


def test_approve_conversational_with_department_not_hijacked(monkeypatch, tmp_path):
    import approval_plan_schema
    from unittest.mock import MagicMock
    from katib_service import KatibAgent
    execute = MagicMock(return_value={"ok": True, "action": "create", "record_id": 301, "readback_verified": True})
    monkeypatch.setattr(KatibAgent, "execute_approved_action", execute)
    # Supply the pending draft directly. This test covers approval dispatch.
    chat_id = "web_test_add_full"
    with authenticated_test_scope():
        session = SerajSessionManager.get_instance().get_session(chat_id)
        monkeypatch.setattr(approval_plan_schema, "PLANS_DIR", tmp_path)
        values = {"name": "موظف اختبار", "department_id": 1, "job_title": "مطور برمجيات اول"}
        draft = approval_plan_schema.ApprovalPlan.create("create", "hr.employee", [], {"values": values}, chat_id)
        draft.save()
        plan_id = draft.plan_id
        session.pending_action = {
            "action_type": "create", "model": "hr.employee", "plan_id": plan_id,
            "values": values, "name": values["name"],
            "created_at": time.time(),
        }

    # 2. Approve via API with modified payload (department and job)
    res_api = client.post(
        "/api/agents/approve",
        headers=AUTH_HEADERS,
        json={
            "chat_id": chat_id,
            "operation_id": "op_test_123",
            "plan_id": plan_id,
            "modified_payload": {
                "name": "ناصر الزهراني",
                "department_id": "1",
                "job_title": "مطور برمجيات اول"
            }
        }
    )
    assert res_api.status_code == 409
    execute.assert_not_called()
    res_api = client.post("/api/agents/approve", headers=AUTH_HEADERS, json={
        "chat_id": chat_id, "operation_id": "op_test_123", "plan_id": plan_id,
    })
    assert res_api.status_code == 200
    data = res_api.json()
    assert data["status"] == "success"
    execute.assert_called_once()
    assert execute.call_args.args[0]["values"]["department_id"] == 1
    assert execute.call_args.args[0]["values"]["job_title"] == "مطور برمجيات اول"
    # Verify it was NOT hijacked by excel batch
    assert "تعذر تنفيذ السجلات في Odoo" not in data["response"]
    assert ("تم إنشاء الموظف بنجاح" in data["response"] or "ID #" in data["response"])

def test_approve_conditional_json_and_form():
    from agent_events_service import get_events_service

    srv = get_events_service()
    with authenticated_test_scope():
        op_1 = srv.start_operation(
            "فحص مشروط JSON", operation_type="conversation", chat_id="web_test", operation_id="op_cond_1",
        )
        srv.update_operation_status(op_1, "waiting_approval")
        op_2 = srv.start_operation(
            "فحص مشروط Form", operation_type="conversation", chat_id="web_test_form", operation_id="op_cond_2",
        )
        srv.update_operation_status(op_2, "waiting_approval")

    # Test JSON payload
    res_json = client.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        json={
            "operation_id": op_1,
            "chat_id": "web_test",
            "user_choice": "execute",
        },
    )
    assert res_json.status_code == 200
    assert res_json.json()["status"] == "success"
    assert res_json.json()["operation_status"] == "waiting_approval"

    # Test Form payload
    res_form = client.post(
        "/api/approve-conditional",
        headers=AUTH_HEADERS,
        data={
            "operation_id": op_2,
            "chat_id": "web_test_form",
            "user_choice": "cancel",
        },
    )
    assert res_form.status_code == 200
    assert res_form.json()["status"] == "success"
    assert res_form.json()["operation_status"] == "cancelled"

def test_cancel_operation_cleans_status(empty_odoo_employee_search):
    from agent_events_service import get_events_service
    srv = get_events_service()
    seraj = SerajLLMService()
    chat_id = "web_test_cancel_flow"
    op_id = "op_test_cancel_456"

    # 1. Create a plan
    with authenticated_test_scope():
        srv.start_operation("fixture", operation_type="conversation", chat_id=chat_id, operation_id=op_id)
        res = seraj.chat_turn("اضف موظف جديد بأسم خالد العتيبي", chat_id=chat_id, operation_id=op_id)
        session = SerajSessionManager.get_instance().get_session(chat_id)
        assert session.pending_action is not None

    # 2. Cancel via API
    res_cancel = client.post(
        "/api/agents/cancel",
        headers=AUTH_HEADERS,
        json={"chat_id": chat_id, "operation_id": op_id}
    )
    assert res_cancel.status_code == 200
    data = res_cancel.json()
    assert data["status"] == "success"
    assert data["execution_status"] == "cancelled"
    
    # 3. Verify status in events service is cancelled
    op = srv.get_operation(op_id)
    assert op is not None
    assert op["status"] == "cancelled"
    assert session.pending_action is None
