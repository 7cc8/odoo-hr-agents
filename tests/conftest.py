"""Test-wide settings.

The write-token tests used to rely on whatever WRITE_API_TOKEN the developer had in .env (which, following
the old CHAT_SETUP.md, was the value published in this repository). The server now refuses published values,
so the suite fixes its own token instead of depending on a developer's environment.
"""
from __future__ import annotations

import importlib
import os
import shutil
import tempfile
from pathlib import Path
import pytest

TEST_WRITE_TOKEN = "unit-test-write-token"

# Must run before web_service / telegram_bot are imported: both read the variable at import time, and
# load_dotenv() never overrides an existing variable.
os.environ["WRITE_API_TOKEN"] = TEST_WRITE_TOKEN


@pytest.fixture(autouse=True, scope="session")
def readonly_odoo_network_during_tests():
    """Real XML-RPC can read. Exercise mutations only through a test gateway."""
    import xmlrpc.client
    original = xmlrpc.client.Transport.request
    reads = {"read", "search", "search_read", "search_count", "read_group", "fields_get",
             "name_search", "name_get", "check_access_rights", "default_get", "get_metadata"}

    def guard(transport, host, handler, body, verbose=False):
        if "/xmlrpc" in handler:
            params, method = xmlrpc.client.loads(body)
            if method in {"execute_kw", "execute"}:
                if len(params) < 5 or params[4] not in reads:
                    pytest.fail("Test attempted a real Odoo mutation. Inject a test gateway.")
            elif method not in {"version", "authenticate", "login"}:
                pytest.fail("Unexpected Odoo RPC in test.")
        return original(transport, host, handler, body, verbose)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(xmlrpc.client.Transport, "request", guard)
        yield


@pytest.fixture(autouse=True, scope="session")
def isolate_test_logs():
    """
    عزل بيئة تشغيل الاختبارات ومنع تلوث سجلات النظام الحية logs/.
    يوجه كافة السجلات والدفاتر اللاتراجعية إلى مجلد مؤقت منعزل أثناء تشغيل الاختبارات.
    """
    temp_dir = tempfile.TemporaryDirectory()
    temp_path = Path(temp_dir.name)
    (temp_path / "agent_events").mkdir(parents=True, exist_ok=True)
    (temp_path / "pending_leave_approvals.json").write_text("{}", encoding="utf-8")

    os.environ["TEST_LOGS_DIR"] = str(temp_path)

    modules_to_patch = [
        ("agent_events_service", "LOGS_DIR", temp_path),
        ("agent_events_service", "AGENT_OPS_LOG_FILE", temp_path / "agent_operations_log.jsonl"),
        ("sijil_audit_service", "LOGS_DIR", temp_path),
        ("katib_service", "AUDIT_LOG_DIR", temp_path),
        ("katib_service", "AUDIT_LOG_FILE", temp_path / "writer_audit_log.jsonl"),
        ("katib_service", "DELETION_AUDIT_LOG_FILE", temp_path / "deletion_audit_log.jsonl"),
        ("warning_service", "WARNING_AUDIT_LOG_FILE", str(temp_path / "warning_audit_log.jsonl")),
        ("leave_service", "AUDIT_LOG_FILE", str(temp_path / "leave_audit_log.jsonl")),
        ("leave_service", "PENDING_APPROVALS_FILE", str(temp_path / "pending_leave_approvals.json")),
        ("attendance_service", "ATTENDANCE_AUDIT_LOG_FILE", str(temp_path / "attendance_audit_log.jsonl")),
        ("letter_service", "LETTER_AUDIT_LOG_FILE", str(temp_path / "letter_audit_log.jsonl")),
        ("expense_service", "EXPENSE_AUDIT_LOG_FILE", str(temp_path / "expense_audit_log.jsonl")),
        ("contract_service", "CONTRACT_AUDIT_LOG_FILE", str(temp_path / "contract_audit_log.jsonl")),
        ("disciplinary_service", "DISCIPLINARY_AUDIT_LOG_FILE", str(temp_path / "disciplinary_audit_log.jsonl")),
        ("eos_service", "EOS_AUDIT_LOG_FILE", str(temp_path / "eos_audit_log.jsonl")),
        ("loan_service", "LOAN_AUDIT_LOG_FILE", str(temp_path / "loan_audit_log.jsonl")),
        ("gr_service", "GR_AUDIT_LOG_FILE", str(temp_path / "gr_audit_log.jsonl")),
        ("appraisal_service", "APPRAISAL_AUDIT_LOG_FILE", str(temp_path / "appraisal_audit_log.jsonl")),
        ("payroll_service", "PAYROLL_AUDIT_LOG_FILE", str(temp_path / "payroll_audit_log.jsonl")),
        ("recruitment_service", "RECRUITMENT_AUDIT_LOG_FILE", str(temp_path / "recruitment_audit_log.jsonl")),
        ("document_expiry_service", "EXPIRY_AUDIT_LOG", str(temp_path / "expiry_monitor_log.jsonl")),
        ("agents.agent_events_service", "EVENTS_DIR", temp_path / "agent_events"),
    ]

    for mod_name, attr, val in modules_to_patch:
        try:
            mod = importlib.import_module(mod_name)
            setattr(mod, attr, val)
        except Exception:
            pass

    yield temp_path

    try:
        temp_dir.cleanup()
    except Exception:
        pass


@pytest.fixture
def schema_rpc(monkeypatch):
    import execution_control
    import odoo_readonly_repository
    from tests.test_schema_pinned_approvals import ApprovalRpc

    rpc = ApprovalRpc()
    for module in (execution_control, odoo_readonly_repository):
        monkeypatch.setattr(module, "controlled_rpc_proxy", lambda *args, **kwargs: rpc)
    return rpc


@pytest.fixture
def excel_upload_repository(monkeypatch, tmp_path):
    """Supply synthetic Odoo references while exercising the real workbook pipeline."""
    from unittest.mock import Mock

    import dry_run_report
    import odoo_config_manager
    from odoo_readonly_repository import OdooReadonlyRepository

    monkeypatch.setattr(odoo_config_manager, "CONFIG_FILE", tmp_path / "odoo.json")
    for variable in ("ODOO_URL", "ODOO_DB", "ODOO_USER", "ODOO_USERNAME", "ODOO_API_KEY", "ODOO_PASSWORD"):
        monkeypatch.delenv(variable, raising=False)

    name = "شركة النخبة الذكية للتقنية"
    company = {"id": 15, "name": name, "active": True}
    company_ref = [15, name]
    departments = [
        {"id": index, "name": label, "complete_name": label, "company_id": company_ref, "active": True}
        for index, label in enumerate(("الموارد البشرية", "المالية والمحاسبة"), 1)
    ]
    jobs = [
        {"id": index, "name": label, "company_id": company_ref, "active": True}
        for index, label in enumerate(("مدير الموارد", "أخصائي توظيف", "مسؤول محاسبة"), 1)
    ]
    repository = Mock(spec=OdooReadonlyRepository)
    repository.get_session_info.return_value = {"odoo_url": "https://odoo.invalid", "odoo_db": "fixture", "uid": 1}
    repository.get_live_reference_snapshot.return_value = {
        "companies": [company], "departments": departments, "jobs": jobs,
    }
    repository.get_default_company.return_value = company
    repository.get_employees.return_value = [
        {"id": 42, "name": "عبدالله بن محمد الغامدي", "identification_id": "1088776655",
         "company_id": company_ref, "active": True},
    ]
    repository.get_company_ids.return_value = [15]
    repository._execute_kw.return_value = []
    repository._base_context.return_value = {}
    repository.search_employee_email_candidates.return_value = []
    repository.get_leave_types.return_value = []
    repository.get_recruitment_stages.return_value = []
    monkeypatch.setattr(dry_run_report, "OdooReadonlyRepository", Mock(return_value=repository))
    return repository


@pytest.fixture
def offline_cockpit_odoo(monkeypatch, schema_rpc, tmp_path):
    """Use the real scope and schema checks against synthetic XML-RPC."""
    import odoo_config_manager

    config_path = tmp_path / "odoo.json"
    config_path.write_text(
        '{"url":"https://odoo.invalid","db":"fixture","username":"fixture","api_key":"fixture"}',
        encoding="utf-8",
    )
    monkeypatch.setattr(odoo_config_manager, "CONFIG_FILE", config_path)
    schema_rpc.companies[21] = 15
    schema_rpc.membership[21] = [15]
    return schema_rpc


@pytest.fixture
def offline_new_employee(offline_cockpit_odoo):
    offline_cockpit_odoo.overrides["hr.employee", "search_read"] = []


def signed_audit_fixture(client=None, *, scope=None):
    """Issue a synthetic signed browser binding with the real cookie contract."""
    from hashlib import sha256
    from secrets import token_urlsafe
    from time import time

    from starlette.requests import Request
    from api.common import _SESSION_COOKIE, _browser_signature, _configured_operator_token
    from odoo_config_manager import resolve_odoo_connection

    scope = scope or resolve_odoo_connection("default")
    cookie = client.cookies.get(_SESSION_COOKIE) if client is not None else None
    if not cookie:
        payload = f"{token_urlsafe(32)}.{int(time()) + 60}"
        cookie = f"{payload}.{_browser_signature(payload)}"
    token = _configured_operator_token()
    binding = {
        "session_owner": "web:" + sha256(cookie.encode()).hexdigest(),
        "session_target": scope.target_identity,
        "connection_id": scope.connection_id,
        "company_id": scope.company_id,
    }
    if client is not None:
        client.headers["X-API-Key"] = token
        client.cookies.set(_SESSION_COOKIE, cookie)
    request = Request({"type": "http", "headers": [
        (b"x-api-key", token.encode()), (b"cookie", f"{_SESSION_COOKIE}={cookie}".encode()),
    ]})
    return request, binding, scope


def start_owned_audit_fixture(events, client, **kwargs):
    from odoo_config_manager import use_odoo_scope
    from seraj_session_manager import use_session_owner

    _, binding, scope = signed_audit_fixture(client)
    with use_session_owner(binding["session_owner"]), use_odoo_scope(scope):
        return events.start_operation(**kwargs)
