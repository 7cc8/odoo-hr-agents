"""
Targeted integrity reproduction and verification tests for Expense & Letter
gateways and services (Phase 10 Follow-up: Expense & Letter Integrity).

Covers all 8 integrity cases using real gateways/services with synthetic RPC
transports (no mock bypassing gateway/service logic):
1. Missing ExecutionControl binding (ExecutionStopped propagation, cancel before dispatch,
   write_dispatched tracking).
2. Re-sending write on lost response (SafeTransport retry vs controlled_rpc_proxy single send).
3. Accepting boolean True (or invalid non-positive values) as created/read record ID.
4. Accepting empty/whitespace or unauthorized database names.
5. Fabricating readback payloads when read fails or returns None.
6. Declaring success without sufficient evidence (distinguishing Fault vs lost reply vs
   readback mismatch vs unavailable readback across service and bot/API callers).
7. Swallowing audit log write failures instead of reporting audit_logged=False while
   preserving external write outcome.
8. Insufficient connection-scope / actor binding on letter approvals.
"""

from __future__ import annotations

import json
from http.client import RemoteDisconnected
from unittest.mock import MagicMock
from xmlrpc.client import Fault, SafeTransport, loads

import pytest

import expense_service as expense_service_mod
import letter_service as letter_service_mod
from environment_policy import ALLOWED_TEST_DBS
from execution_control import ExecutionStopped, current_execution, execution_scope
from expense_service import ExpenseService
from letter_service import LetterService
from odoo_expense_write_gateway import (
    ExpenseEnvironmentGuardError,
    ExpenseWriteGatewayError,
    OdooExpenseWriteGateway,
)
from odoo_letter_write_gateway import (
    LetterEnvironmentGuardError,
    LetterWriteGatewayError,
    OdooLetterWriteGateway,
)
from odoo_write_gateway import InvalidOdooWriteAcknowledgement
from seraj_session_manager import use_session_owner


ALLOWED_DB = sorted(ALLOWED_TEST_DBS)[0]


def _allow_synthetic_rpc_host(monkeypatch) -> None:
    """Permit stdlib Transport.request for synthetic 'rpc.invalid' while keeping conftest guard for real hosts."""
    import xmlrpc.client

    current_guard = xmlrpc.client.Transport.request
    original = next(
        (
            cell.cell_contents
            for cell in (getattr(current_guard, "__closure__", None) or ())
            if callable(cell.cell_contents) and getattr(cell.cell_contents, "__name__", "") == "request"
        ),
        None,
    )
    if original is None:
        return

    def wrapped(transport, host, handler, body, verbose=False):
        if host == "rpc.invalid":
            return original(transport, host, handler, body, verbose)
        return current_guard(transport, host, handler, body, verbose)

    monkeypatch.setattr(xmlrpc.client.Transport, "request", wrapped)


def _make_expense_repo(identity: str = "https://rpc.invalid|db-a|user-a"):
    repo = MagicMock()
    repo.approval_connection_identity = identity
    repo._connection_id = "default"
    repo.url = "https://rpc.invalid"
    repo.db = ALLOWED_DB
    repo.username = "fixture_user"
    repo.get_employees.return_value = [
        {
            "id": 301,
            "name": "سلطان المطيري",
            "identification_id": "1076543210",
            "job_id": [18, "مهندس مشاريع"],
            "department_id": [28, "العمليات"],
            "company_id": [15, "شركة الاختبار"],
            "currency_id": [148, "SAR"],
            "country_id": [1, "Saudi Arabia"],
        }
    ]
    return repo


def _make_letter_repo(identity: str = "https://rpc.invalid|db-a|user-a"):
    repo = MagicMock()
    repo.approval_connection_identity = identity
    repo._connection_id = "default"
    repo.url = "https://rpc.invalid"
    repo.db = ALLOWED_DB
    repo.username = "fixture_user"
    repo.get_employees.return_value = [
        {
            "id": 101,
            "name": "سعد الدوسري",
            "identification_id": "1098765432",
            "job_id": [11, "مهندس برمجيات"],
            "department_id": [21, "تقنية المعلومات"],
            "hiring_date": "2022-01-15",
            "country_id": [1, "Saudi Arabia"],
        }
    ]
    repo.get_contracts.return_value = [
        {
            "id": 501,
            "employee_id": 101,
            "state": "open",
            "wage": 12000.0,
            "housing_allowance": 3000.0,
            "transportation_allowance": 1200.0,
            "other_allowance": 800.0,
        }
    ]
    repo.get_approval_categories.return_value = [
        {"id": 3, "name": "General Approval", "has_amount": "optional", "has_date": "optional"},
    ]
    return repo


@pytest.fixture(autouse=True)
def _isolated_logs_and_output(tmp_path, monkeypatch):
    monkeypatch.setattr(expense_service_mod, "EXPENSE_AUDIT_LOG_FILE", str(tmp_path / "expense_audit_log.jsonl"))
    monkeypatch.setattr(expense_service_mod, "EXPENSES_OUTPUT_DIR", str(tmp_path / "expenses_out"))
    monkeypatch.setattr(letter_service_mod, "LETTER_AUDIT_LOG_FILE", str(tmp_path / "letter_audit_log.jsonl"))
    monkeypatch.setattr(letter_service_mod, "LETTERS_OUTPUT_DIR", str(tmp_path / "letters_out"))
    expense_service_mod._SHARED_PENDING_EXPENSE_TOKENS.clear()
    yield
    expense_service_mod._SHARED_PENDING_EXPENSE_TOKENS.clear()


def _build_gateway(kind: str, common, models, *, db: str = ALLOWED_DB):
    cls = OdooExpenseWriteGateway if kind == "expense" else OdooLetterWriteGateway
    return cls(
        url="https://rpc.invalid",
        db=db,
        username="fixture_user",
        password="fixture_secret_value",
        common=common,
        models=models,
    )


def _create_via_gateway(gw, kind: str):
    if kind == "expense":
        return gw.create_expense({"name": "Travel", "employee_id": 301, "product_id": 7, "total_amount": 500.0})
    return gw.create_letter_request({"name": "Salary Cert", "request_employee_id": 101, "category_id": 3})


def _read_via_gateway(gw, kind: str, record_id):
    if kind == "expense":
        return gw.read_expense(record_id)
    return gw.read_letter_request(record_id)


def _apply_through_service(kind: str, gw, *, repo=None, audit_file=None):
    if kind == "expense":
        repo = repo or _make_expense_repo()
        svc = ExpenseService(repo=repo, gateway=gw)
        dry = svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=1150.0, description="رحلة عمل")
        assert dry.is_valid is True
        return dry, svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="تأكيد", executor="tester")
    repo = repo or _make_letter_repo()
    svc = LetterService(repo=repo, gateway=gw)
    dry = svc.dry_run_letter(employee_id=101, letter_type="salary_certificate", recipient="بنك الرياض", purpose="تمويل")
    assert dry.is_valid is True
    return dry, svc.apply_letter(approval_token=dry.approval_token, user_confirmation_text="تأكيد", executor="tester")


# ==============================================================================
# Case 1: Missing ExecutionControl binding
# ==============================================================================


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_case1_gateway_aborts_when_execution_scope_stopped(kind):
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    models.execute_kw.return_value = 5001
    gw = _build_gateway(kind, common, models)

    with execution_scope() as control:
        control.stop("cancelled")
        with pytest.raises(ExecutionStopped):
            _create_via_gateway(gw, kind)

    models.execute_kw.assert_not_called()


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_case1_gateway_tracks_write_dispatched_and_propagates_execution_stopped(kind):
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    models.execute_kw.side_effect = ConnectionError("lost connection")
    gw = _build_gateway(kind, common, models)

    with execution_scope() as control:
        with pytest.raises((ExpenseWriteGatewayError, LetterWriteGatewayError)):
            _create_via_gateway(gw, kind)
        assert control.write_dispatched is True

    models.execute_kw.side_effect = ExecutionStopped("cancelled", "cancelled", False)
    with execution_scope():
        with pytest.raises(ExecutionStopped):
            _create_via_gateway(gw, kind)


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_case1_service_apply_aborts_when_execution_stopped(kind):
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    models.execute_kw.return_value = 5001
    gw = _build_gateway(kind, common, models)
    repo = _make_expense_repo() if kind == "expense" else _make_letter_repo()
    svc = ExpenseService(repo=repo, gateway=gw) if kind == "expense" else LetterService(repo=repo, gateway=gw)
    dry = (
        svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=500.0)
        if kind == "expense"
        else svc.dry_run_letter(employee_id=101, letter_type="salary_certificate")
    )

    with execution_scope() as control:
        control.stop("cancelled")
        with pytest.raises(ExecutionStopped):
            if kind == "expense":
                svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="تأكيد")
            else:
                svc.apply_letter(approval_token=dry.approval_token, user_confirmation_text="تأكيد")

    models.execute_kw.assert_not_called()


# ==============================================================================
# Case 2: Re-sending write on lost response (ServerProxy vs controlled_rpc_proxy)
# ==============================================================================


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_case2_gateway_single_send_on_lost_response_without_retry(kind, monkeypatch):
    dispatched_writes = []

    def single_request(self, host, handler, body, verbose=False):
        args, method = loads(body)
        if method == "authenticate":
            return (9,)
        if method == "version":
            return ({"server_version": "18.0"},)
        if method == "execute_kw":
            model, rpc_method = args[3], args[4]
            if rpc_method == "create":
                dispatched_writes.append((model, rpc_method))
                raise RemoteDisconnected("synthetic dropped response after Odoo commit")
        raise AssertionError(f"Unexpected RPC call: {method} {args}")

    _allow_synthetic_rpc_host(monkeypatch)
    monkeypatch.setattr(SafeTransport, "single_request", single_request)
    gw_cls = OdooExpenseWriteGateway if kind == "expense" else OdooLetterWriteGateway
    gw = gw_cls(url="https://rpc.invalid", db=ALLOWED_DB, username="fixture_user", password="fixture_password")

    _, result = _apply_through_service(kind, gw)

    assert len(dispatched_writes) == 1
    assert result.is_success is False
    assert result.execution_status == "inconclusive"
    assert result.readback_verified is None
    assert (result.expense_id if kind == "expense" else result.approval_request_id) is None


# ==============================================================================
# Case 3: Accepting True as a record ID
# ==============================================================================


@pytest.mark.parametrize("kind", ["expense", "letter"])
@pytest.mark.parametrize("bad_id", [True, False, 0, -3, "8801"])
def test_case3_gateway_rejects_boolean_and_invalid_created_record_id(kind, bad_id):
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    models.execute_kw.return_value = bad_id
    gw = _build_gateway(kind, common, models)

    with pytest.raises((InvalidOdooWriteAcknowledgement, ExpenseWriteGatewayError, LetterWriteGatewayError)):
        _create_via_gateway(gw, kind)


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_case3_gateway_read_rejects_boolean_true_id(kind):
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    gw = _build_gateway(kind, common, models)

    with pytest.raises((ExpenseWriteGatewayError, LetterWriteGatewayError)):
        _read_via_gateway(gw, kind, True)
    models.execute_kw.assert_not_called()


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_case3_service_rejects_boolean_true_returned_from_gateway(kind):
    stub_gw = MagicMock(spec=OdooExpenseWriteGateway if kind == "expense" else OdooLetterWriteGateway)
    if kind == "expense":
        stub_gw.create_expense.return_value = True
    else:
        stub_gw.create_letter_request.return_value = True

    _, result = _apply_through_service(kind, stub_gw)

    assert result.is_success is False
    assert result.execution_status == "inconclusive"
    assert result.readback_verified is None
    assert (result.expense_id if kind == "expense" else result.approval_request_id) is None
    if kind == "expense":
        stub_gw.read_expense.assert_not_called()
    else:
        stub_gw.read_letter_request.assert_not_called()


# ==============================================================================
# Case 4: Empty or unauthorized database
# ==============================================================================


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_case4_gateway_rejects_unauthorized_nonempty_db(kind):
    expected_err = ExpenseEnvironmentGuardError if kind == "expense" else LetterEnvironmentGuardError
    cls = OdooExpenseWriteGateway if kind == "expense" else OdooLetterWriteGateway
    with pytest.raises(expected_err):
        cls(url="https://rpc.invalid", db="prod_live_unauthorized_db", username="u", password="p")


@pytest.mark.parametrize("kind", ["expense", "letter"])
@pytest.mark.parametrize("empty_db", ["", "   "])
def test_case4_gateway_rejects_empty_or_whitespace_db(kind, empty_db, monkeypatch):
    monkeypatch.delenv("ODOO_DB", raising=False)
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    expected_err = ExpenseEnvironmentGuardError if kind == "expense" else LetterEnvironmentGuardError
    cls = OdooExpenseWriteGateway if kind == "expense" else OdooLetterWriteGateway

    with pytest.raises(expected_err):
        gw = cls(url="https://rpc.invalid", db=empty_db, username="u", password="p", common=common, models=models)
        _create_via_gateway(gw, kind)

    common.authenticate.assert_not_called()
    models.execute_kw.assert_not_called()


# ==============================================================================
# Case 5: Fabricated readback on read failure
# ==============================================================================


@pytest.mark.parametrize("kind", ["expense", "letter"])
@pytest.mark.parametrize("read_outcome", ["error", "none"])
def test_case5_service_does_not_fabricate_readback_when_read_fails(kind, read_outcome):
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()

    def rpc(db, uid, password, model, method, args, kwargs):
        if method == "create":
            return 7701 if kind == "expense" else 8801
        if method == "read":
            if read_outcome == "error":
                raise ConnectionError("readback RPC failed")
            return []
        raise AssertionError(f"Unexpected method {method}")

    models.execute_kw.side_effect = rpc
    gw = _build_gateway(kind, common, models)

    _, result = _apply_through_service(kind, gw)

    assert result.is_success is False
    assert result.readback_verified is None
    assert result.execution_status == "inconclusive"
    assert result.readback_data is None
    created_id = result.expense_id if kind == "expense" else result.approval_request_id
    assert created_id == (7701 if kind == "expense" else 8801)


# ==============================================================================
# Case 6: Declaring success without sufficient evidence
# ==============================================================================


@pytest.mark.parametrize("kind", ["expense", "letter"])
@pytest.mark.parametrize("scenario", ["fault", "lost_reply", "mismatch", "verified"])
def test_case6_service_distinguishes_fault_lost_mismatch_and_verified(kind, scenario, monkeypatch):
    dispatched = []
    secret_marker = "sk-synthetic-secret-token-999"

    # SafeTransport.single_request returns the parsed tuple directly (via self.parse_response).
    def parsed_single_request(self, host, handler, body, verbose=False):
        args, method = loads(body)
        if method == "authenticate":
            return (9,)
        if method == "execute_kw":
            rpc_method = args[4]
            if rpc_method == "create":
                dispatched.append("create")
                if scenario == "fault":
                    raise Fault(4, f"Odoo AccessError: {secret_marker}")
                if scenario == "lost_reply":
                    raise RemoteDisconnected("socket closed before response")
                return (7701 if kind == "expense" else 8801,)
            if rpc_method == "read":
                dispatched.append("read")
                if kind == "expense":
                    row = {
                        "id": 7701,
                        "employee_id": [999 if scenario == "mismatch" else 301, "emp"],
                        "product_id": [7, "Travel"],
                        "total_amount": 1150.0,
                        "company_id": [15, "TestCo"],
                        "state": "draft",
                    }
                else:
                    row = {
                        "id": 8801,
                        "request_employee_id": [999 if scenario == "mismatch" else 101, "emp"],
                        "category_id": [3, "General"],
                        "to": "بنك الرياض",
                        "purpose": "تمويل",
                        "letter_language": "arabic",
                        "chamber_of_commerce_stamp": False,
                        "request_status": "new",
                    }
                return ([row],)
        raise AssertionError(f"Unexpected RPC {method}")

    _allow_synthetic_rpc_host(monkeypatch)
    monkeypatch.setattr(SafeTransport, "single_request", parsed_single_request)
    gw_cls = OdooExpenseWriteGateway if kind == "expense" else OdooLetterWriteGateway
    gw = gw_cls(url="https://rpc.invalid", db=ALLOWED_DB, username="fixture_user", password="fixture_password")

    _, result = _apply_through_service(kind, gw)
    created_id = result.expense_id if kind == "expense" else result.approval_request_id

    if scenario == "fault":
        assert dispatched == ["create"]
        assert result.is_success is False
        assert result.execution_status == "failed"
        assert result.readback_verified is None
        assert created_id is None
    elif scenario == "lost_reply":
        assert dispatched == ["create"]
        assert result.is_success is False
        assert result.execution_status == "inconclusive"
        assert result.readback_verified is None
        assert created_id is None
    elif scenario == "mismatch":
        assert dispatched == ["create", "read"]
        assert result.is_success is False
        assert result.execution_status == "failed"
        assert result.readback_verified is False
        assert created_id == (7701 if kind == "expense" else 8801)
    else:
        assert dispatched == ["create", "read"]
        assert result.is_success is True
        assert result.execution_status == "success"
        assert result.readback_verified is True
        assert created_id == (7701 if kind == "expense" else 8801)


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_case6_telegram_caller_does_not_claim_success_when_readback_unverified(kind, monkeypatch):
    from bot import domain_wizards

    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    models.execute_kw.side_effect = [7701 if kind == "expense" else 8801, ConnectionError("read lost")]
    gw = _build_gateway(kind, common, models)
    repo = _make_expense_repo() if kind == "expense" else _make_letter_repo()

    bot = MagicMock()
    if kind == "expense":
        svc = ExpenseService(repo=repo, gateway=gw)
        dry = svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=500.0)
        monkeypatch.setattr(domain_wizards, "get_expense_service_for_bot", lambda: svc)
        domain_wizards.execute_expense_via_service(bot, chat_id=123, token=dry.approval_token)
    else:
        svc = LetterService(repo=repo, gateway=gw)
        dry = svc.dry_run_letter(employee_id=101, letter_type="salary_certificate")
        monkeypatch.setattr(domain_wizards, "get_letter_service_for_bot", lambda: svc)
        domain_wizards.execute_letter_via_service(bot, chat_id=123, token=dry.approval_token)

    final_msg = bot.send_message.call_args_list[-1][0][1]
    assert "Readback Verified" not in final_msg
    assert "فشل" in final_msg or "تعذر" in final_msg


# ==============================================================================
# Case 7: Swallowing audit save failures without reversing external write outcome
# ==============================================================================


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_case7_audit_write_failure_reported_without_reversing_verified_write(kind, tmp_path, monkeypatch):
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    if kind == "expense":
        models.execute_kw.side_effect = [
            7701,
            [{"id": 7701, "employee_id": [301, "emp"], "product_id": [7, "Travel"], "total_amount": 1150.0, "company_id": [15, "Co"], "state": "draft"}],
        ]
    else:
        models.execute_kw.side_effect = [
            8801,
            [{"id": 8801, "request_employee_id": [101, "emp"], "category_id": [3, "General"], "to": "بنك الرياض", "purpose": "تمويل", "letter_language": "arabic", "chamber_of_commerce_stamp": False, "request_status": "new"}],
        ]
    gw = _build_gateway(kind, common, models)

    # Point audit log path to an existing directory so open(..., "a") raises IsADirectoryError/PermissionError
    blocked_dir = tmp_path / "audit_is_a_directory"
    blocked_dir.mkdir()
    if kind == "expense":
        monkeypatch.setattr(expense_service_mod, "EXPENSE_AUDIT_LOG_FILE", str(blocked_dir))
    else:
        monkeypatch.setattr(letter_service_mod, "LETTER_AUDIT_LOG_FILE", str(blocked_dir))

    _, result = _apply_through_service(kind, gw)

    assert result.is_success is True
    assert result.execution_status == "success"
    assert result.readback_verified is True
    assert (result.expense_id if kind == "expense" else result.approval_request_id) == (7701 if kind == "expense" else 8801)
    assert result.audit_logged is False


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_case7_audit_write_success_sets_audit_logged_and_scoped_metadata(kind, tmp_path):
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    if kind == "expense":
        models.execute_kw.side_effect = [
            7701,
            [{"id": 7701, "employee_id": [301, "emp"], "product_id": [7, "Travel"], "total_amount": 1150.0, "company_id": [15, "Co"], "state": "draft"}],
        ]
    else:
        models.execute_kw.side_effect = [
            8801,
            [{"id": 8801, "request_employee_id": [101, "emp"], "category_id": [3, "General"], "to": "بنك الرياض", "purpose": "تمويل", "letter_language": "arabic", "chamber_of_commerce_stamp": False, "request_status": "new"}],
        ]
    gw = _build_gateway(kind, common, models)

    with use_session_owner("owner-audit"):
        _, result = _apply_through_service(kind, gw)

    assert result.is_success is True
    assert result.audit_logged is True
    audit_path = tmp_path / ("expense_audit_log.jsonl" if kind == "expense" else "letter_audit_log.jsonl")
    rows = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["readback_verified"] is True
    assert rows[0]["execution_status"] == "success"
    assert rows[0]["session_owner"] == "owner-audit"
    assert "session_target" in rows[0]


# ==============================================================================
# Case 8: Insufficient connection-scope binding on letter approvals
# ==============================================================================


def test_case8_letter_approval_blocks_cross_connection_and_cross_owner_replay():
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    models.execute_kw.return_value = 8801
    gw = _build_gateway("letter", common, models)

    repo_a = _make_letter_repo(identity="https://odoo-a.invalid|db-a|u1")
    repo_b = _make_letter_repo(identity="https://odoo-b.invalid|db-b|u1")

    svc = LetterService(repo=repo_a, gateway=gw)
    with use_session_owner("owner-1"):
        dry = svc.dry_run_letter(employee_id=101, letter_type="salary_certificate")
    assert dry.is_valid is True

    # 1) Cross-connection replay must be blocked
    svc.repo = repo_b
    with use_session_owner("owner-1"):
        cross_conn = svc.apply_letter(approval_token=dry.approval_token, user_confirmation_text="تأكيد")
    assert cross_conn.is_success is False
    models.execute_kw.assert_not_called()

    # 2) Cross-owner replay on same connection must also be blocked
    svc.repo = repo_a
    with use_session_owner("owner-2"):
        cross_owner = svc.apply_letter(approval_token=dry.approval_token, user_confirmation_text="تأكيد")
    assert cross_owner.is_success is False
    models.execute_kw.assert_not_called()


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_case6_http_apply_rejects_unverified_readback_and_succeeds_when_verified(kind, tmp_path, monkeypatch):
    import os
    from fastapi.testclient import TestClient

    import web_service
    from api.routers import hr_services
    from odoo_config_manager import OdooExecutionScope

    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    gw = _build_gateway(kind, common, models)
    scope = OdooExecutionScope(
        "default",
        {"url": "https://rpc.invalid", "db": ALLOWED_DB, "username": "fixture_user", "api_key": "fixture_secret_value"},
        15,
    )
    monkeypatch.setattr(hr_services, "resolve_legacy_service_connection", lambda: scope)
    for k, v in (
        ("ODOO_URL", "https://rpc.invalid"),
        ("ODOO_DB", ALLOWED_DB),
        ("ODOO_USER", "fixture_user"),
        ("ODOO_USERNAME", "fixture_user"),
        ("ODOO_API_KEY", "fixture_secret_value"),
    ):
        monkeypatch.setenv(k, v)

    headers = {"X-API-Key": os.environ["WRITE_API_TOKEN"]}
    client = TestClient(web_service.app, headers=headers)

    if kind == "expense":
        repo = _make_expense_repo()
        svc = ExpenseService(repo=repo, gateway=gw)
        dry = svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=1150.0)
        monkeypatch.setattr(expense_service_mod, "ExpenseService", lambda *a, **kw: svc)

        # Unverified readback -> HTTP 400 (no false success)
        models.execute_kw.side_effect = [7701, ConnectionError("read unavailable")]
        res_fail = client.post(
            "/api/expenses/apply",
            json={"approval_token": dry.approval_token, "user_confirmation_text": "تأكيد"},
        )
        assert res_fail.status_code == 409
        assert res_fail.json()["status"] == "inconclusive"

        # Fresh dry-run + verified readback -> HTTP 200 with full evidence
        dry_ok = svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=1150.0)
        models.execute_kw.side_effect = [
            7702,
            [{"id": 7702, "employee_id": [301, "emp"], "product_id": [7, "Travel"], "total_amount": 1150.0, "company_id": [15, "Co"], "state": "draft"}],
        ]
        res_ok = client.post(
            "/api/expenses/apply",
            json={"approval_token": dry_ok.approval_token, "user_confirmation_text": "تأكيد"},
        )
        assert res_ok.status_code == 200
        body = res_ok.json()["result"]
        assert body["is_success"] is True
        assert body["readback_verified"] is True
        assert body["execution_status"] == "success"
        assert body["audit_logged"] is True

    else:
        repo = _make_letter_repo()
        svc = LetterService(repo=repo, gateway=gw)
        dry = svc.dry_run_letter(employee_id=101, letter_type="salary_certificate")
        monkeypatch.setattr(hr_services, "_document_service", lambda *_a, **_kw: svc)

        models.execute_kw.side_effect = [8801, ConnectionError("read unavailable")]
        res_fail = client.post(
            "/api/letters/apply",
            json={"approval_token": dry.approval_token, "user_confirmation_text": "تأكيد"},
        )
        assert res_fail.status_code == 409
        assert res_fail.json()["status"] == "inconclusive"

        dry_ok = svc.dry_run_letter(employee_id=101, letter_type="salary_certificate")
        models.execute_kw.side_effect = [
            8802,
            [{"id": 8802, "request_employee_id": [101, "emp"], "category_id": [3, "General"], "to": dry_ok.recipient, "purpose": dry_ok.purpose, "letter_language": "arabic", "chamber_of_commerce_stamp": False, "request_status": "new"}],
        ]
        res_ok = client.post(
            "/api/letters/apply",
            json={"approval_token": dry_ok.approval_token, "user_confirmation_text": "تأكيد"},
        )
        assert res_ok.status_code == 200
        body = res_ok.json()["result"]
        assert body["is_success"] is True
        assert body["readback_verified"] is True
        assert body["execution_status"] == "success"
        assert body["audit_logged"] is True


# ==============================================================================
# Follow-up Integrity Verification Tests (Concurrency, Cancel, Scope, Letter Fields, HTTP/Telegram, Sijil)
# ==============================================================================


def test_followup_expense_concurrent_apply_executes_at_most_once():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Event

    entered = Event()
    release = Event()
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    create_calls = []

    def rpc(db, uid, password, model, method, args, kwargs):
        if method == "create":
            create_calls.append(args[0])
            entered.set()
            release.wait(timeout=3)
            return 7701
        if method == "read":
            return [{"id": 7701, "employee_id": [301, "emp"], "product_id": [7, "Travel"], "total_amount": 1150.0, "company_id": [15, "Co"], "state": "draft"}]
        raise AssertionError(f"Unexpected method {method}")

    models.execute_kw.side_effect = rpc
    gw = _build_gateway("expense", common, models)
    repo = _make_expense_repo()
    svc = ExpenseService(repo=repo, gateway=gw)
    with use_session_owner("owner-concurrent"):
        dry = svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=1150.0)

    def worker():
        with use_session_owner("owner-concurrent"):
            return svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="تأكيد")

    barrier = Barrier(2)

    def synchronized_worker():
        barrier.wait(timeout=3)
        return worker()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(synchronized_worker)
        f2 = pool.submit(synchronized_worker)
        entered.wait(timeout=3)
        release.set()
        results = [f1.result(timeout=5), f2.result(timeout=5)]

    assert len(create_calls) == 1
    assert sum(1 for r in results if r.is_success) == 1
    assert sum(1 for r in results if not r.is_success and r.execution_status == "failed") == 1


def test_followup_expense_cancel_after_dispatch_consumes_token_and_blocks_reuse():
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    create_calls = []
    repo = _make_expense_repo()
    gw = _build_gateway("expense", common, models)
    svc = ExpenseService(repo=repo, gateway=gw)

    with use_session_owner("owner-cancel"):
        dry = svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=1150.0)

    with execution_scope() as control:
        def rpc_then_stop(db, uid, password, model, method, args, kwargs):
            if method == "create":
                create_calls.append(args[0])
                control.stop("cancelled")
                return 7701
            raise AssertionError(f"Unexpected method {method}")

        models.execute_kw.side_effect = rpc_then_stop
        with use_session_owner("owner-cancel"):
            with pytest.raises(ExecutionStopped) as caught:
                svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="تأكيد")
            assert caught.value.status == "inconclusive"
            assert caught.value.write_dispatched is True

    # Token must NOT remain reusable after inconclusive/cancelled dispatched write
    models.execute_kw.side_effect = None
    models.execute_kw.return_value = 7702
    with use_session_owner("owner-cancel"):
        replay = svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="تأكيد")
    assert replay.is_success is False
    assert replay.execution_status == "failed"
    assert len(create_calls) == 1


def test_followup_expense_distinguishes_bad_confirm_cancel_before_dispatch_and_inconclusive():
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    models.execute_kw.side_effect = [
        7701,
        [{"id": 7701, "employee_id": [301, "emp"], "product_id": [7, "Travel"], "total_amount": 1150.0, "company_id": [15, "Co"], "state": "draft"}],
    ]
    gw = _build_gateway("expense", common, models)
    svc = ExpenseService(repo=_make_expense_repo(), gateway=gw)

    with use_session_owner("owner-state"):
        dry = svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=1150.0)

        # 1) Wrong confirmation -> rejected cleanly, token remains valid
        bad_confirm = svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="موافق")
        assert bad_confirm.is_success is False
        assert bad_confirm.state == "rejected"
        assert bad_confirm.execution_status == "rejected"
        models.execute_kw.assert_not_called()

        # 2) Cancelled BEFORE dispatch -> ExecutionStopped("cancelled"), token remains valid
        with execution_scope() as control:
            control.stop("cancelled")
            with pytest.raises(ExecutionStopped) as caught:
                svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="تأكيد")
            assert caught.value.status == "cancelled"
            assert caught.value.write_dispatched is False
        models.execute_kw.assert_not_called()

        # 3) Now execute validly -> succeeds once
        ok = svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="تأكيد")
        assert ok.is_success is True


def test_followup_expense_blocks_cross_owner_cross_connection_and_cross_company():
    from odoo_config_manager import OdooExecutionScope, use_odoo_scope

    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    gw = _build_gateway("expense", common, models)
    repo_a = _make_expense_repo(identity="https://odoo-a.invalid|db-a|u1")
    repo_b = _make_expense_repo(identity="https://odoo-b.invalid|db-b|u1")
    scope_15 = OdooExecutionScope("default", {"url": "https://rpc.invalid", "db": ALLOWED_DB, "username": "u"}, company_id=15)
    scope_16 = OdooExecutionScope("default", {"url": "https://rpc.invalid", "db": ALLOWED_DB, "username": "u"}, company_id=16)

    svc = ExpenseService(repo=repo_a, gateway=gw)
    with use_odoo_scope(scope_15), use_session_owner("owner-1"):
        dry = svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=1150.0)
    assert dry.is_valid is True

    # Cross-owner blocked
    with use_odoo_scope(scope_15), use_session_owner("owner-2"):
        r_owner = svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="تأكيد")
    assert r_owner.is_success is False
    models.execute_kw.assert_not_called()

    # Cross-connection blocked
    svc.repo = repo_b
    with use_odoo_scope(scope_15), use_session_owner("owner-1"):
        r_conn = svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="تأكيد")
    assert r_conn.is_success is False
    models.execute_kw.assert_not_called()

    # Cross-company scope blocked
    svc.repo = repo_a
    with use_odoo_scope(scope_16), use_session_owner("owner-1"):
        r_comp = svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="تأكيد")
    assert r_comp.is_success is False
    models.execute_kw.assert_not_called()


@pytest.mark.parametrize("kind", ["expense", "letter"])
def test_followup_approval_expiry_blocks_apply(kind, monkeypatch):
    import odoo_readonly_repository as repo_mod

    clock = [1000.0]
    monkeypatch.setattr(repo_mod.time, "time", lambda: clock[0])
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    gw = _build_gateway(kind, common, models)
    repo = _make_expense_repo() if kind == "expense" else _make_letter_repo()

    if kind == "expense":
        svc = ExpenseService(repo=repo, gateway=gw)
        dry = svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=500.0)
        clock[0] = 1400.0  # > 300s TTL
        res = svc.apply_expense(approval_token=dry.approval_token, user_confirmation_text="تأكيد")
    else:
        svc = LetterService(repo=repo, gateway=gw)
        dry = svc.dry_run_letter(employee_id=101, letter_type="salary_certificate")
        clock[0] = 1400.0
        res = svc.apply_letter(approval_token=dry.approval_token, user_confirmation_text="تأكيد")

    assert res.is_success is False
    assert res.execution_status == "failed"
    models.execute_kw.assert_not_called()


@pytest.mark.parametrize("tampered_field,bad_value", [
    ("to", "جهة مختلفة غير المعتمدة"),
    ("purpose", "غرض مختلف غير المعتمد"),
    ("chamber_of_commerce_stamp", False),
])
def test_followup_letter_readback_rejects_mismatch_in_to_purpose_or_stamp(tampered_field, bad_value):
    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    read_row = {
        "id": 8801,
        "request_employee_id": [101, "emp"],
        "category_id": [3, "General"],
        "to": "بنك الإنماء",
        "purpose": "فتح حساب راتب",
        "letter_language": "arabic",
        "chamber_of_commerce_stamp": True,
        "request_status": "new",
    }
    read_row[tampered_field] = bad_value
    models.execute_kw.side_effect = [8801, [read_row]]
    gw = _build_gateway("letter", common, models)
    svc = LetterService(repo=_make_letter_repo(), gateway=gw)
    dry = svc.dry_run_letter(
        employee_id=101,
        letter_type="bank_letter",
        recipient="بنك الإنماء",
        purpose="فتح حساب راتب",
        language="arabic",
        chamber_of_commerce_stamp=True,
    )
    res = svc.apply_letter(approval_token=dry.approval_token, user_confirmation_text="تأكيد")

    assert res.is_success is False
    assert res.readback_verified is False
    assert res.execution_status == "failed"
    assert res.approval_request_id == 8801
    assert res.html_path is None


@pytest.mark.parametrize("kind", ["expense", "letter"])
@pytest.mark.parametrize("scenario", ["fault", "mismatch", "inconclusive", "verified"])
def test_followup_http_preserves_fault_mismatch_inconclusive_and_verified(kind, scenario, monkeypatch):
    import os
    from fastapi.testclient import TestClient

    import web_service
    from api.routers import hr_services
    from odoo_config_manager import OdooExecutionScope

    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    gw = _build_gateway(kind, common, models)
    scope = OdooExecutionScope(
        "default",
        {"url": "https://rpc.invalid", "db": ALLOWED_DB, "username": "fixture_user", "api_key": "fixture_secret_value"},
        15,
    )
    monkeypatch.setattr(hr_services, "resolve_legacy_service_connection", lambda: scope)
    for k, v in (
        ("ODOO_URL", "https://rpc.invalid"),
        ("ODOO_DB", ALLOWED_DB),
        ("ODOO_USER", "fixture_user"),
        ("ODOO_USERNAME", "fixture_user"),
        ("ODOO_API_KEY", "fixture_secret_value"),
    ):
        monkeypatch.setenv(k, v)

    client = TestClient(web_service.app, headers={"X-API-Key": os.environ["WRITE_API_TOKEN"]})

    if kind == "expense":
        svc = ExpenseService(repo=_make_expense_repo(), gateway=gw)
        dry = svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=1150.0)
        monkeypatch.setattr(expense_service_mod, "ExpenseService", lambda *a, **kw: svc)
        if scenario == "fault":
            models.execute_kw.side_effect = Fault(4, "AccessError: disallowed")
        elif scenario == "inconclusive":
            models.execute_kw.side_effect = [7701, ConnectionError("read lost")]
        elif scenario == "mismatch":
            models.execute_kw.side_effect = [7701, [{"id": 7701, "employee_id": [999, "wrong"], "product_id": [7, "Travel"], "total_amount": 1150.0, "company_id": [15, "Co"], "state": "draft"}]]
        else:
            models.execute_kw.side_effect = [7701, [{"id": 7701, "employee_id": [301, "emp"], "product_id": [7, "Travel"], "total_amount": 1150.0, "company_id": [15, "Co"], "state": "draft"}]]
        resp = client.post("/api/expenses/apply", json={"approval_token": dry.approval_token, "user_confirmation_text": "تأكيد"})
    else:
        svc = LetterService(repo=_make_letter_repo(), gateway=gw)
        dry = svc.dry_run_letter(employee_id=101, letter_type="bank_letter", recipient="مصرف", purpose="تمويل", chamber_of_commerce_stamp=True)
        monkeypatch.setattr(hr_services, "_document_service", lambda *_a, **_kw: svc)
        if scenario == "fault":
            models.execute_kw.side_effect = Fault(4, "AccessError: disallowed")
        elif scenario == "inconclusive":
            models.execute_kw.side_effect = [8801, ConnectionError("read lost")]
        elif scenario == "mismatch":
            models.execute_kw.side_effect = [8801, [{"id": 8801, "request_employee_id": [101, "emp"], "category_id": [3, "General"], "to": "جهة خاطئة", "purpose": "تمويل", "letter_language": "arabic", "chamber_of_commerce_stamp": True, "request_status": "new"}]]
        else:
            models.execute_kw.side_effect = [8801, [{"id": 8801, "request_employee_id": [101, "emp"], "category_id": [3, "General"], "to": "مصرف", "purpose": "تمويل", "letter_language": "arabic", "chamber_of_commerce_stamp": True, "request_status": "new"}]]
        resp = client.post("/api/letters/apply", json={"approval_token": dry.approval_token, "user_confirmation_text": "تأكيد"})

    body = resp.json()
    if scenario == "fault":
        assert resp.status_code == 400
        assert body["status"] == "failed"
        assert body["execution_status"] == "failed"
        assert body["readback_verified"] is None
    elif scenario == "mismatch":
        assert resp.status_code == 400
        assert body["status"] == "failed"
        assert body["execution_status"] == "failed"
        assert body["readback_verified"] is False
    elif scenario == "inconclusive":
        assert resp.status_code == 409
        assert body["status"] == "inconclusive"
        assert body["execution_status"] == "inconclusive"
        assert body["readback_verified"] is None
    else:
        assert resp.status_code == 200
        assert body["status"] == "success"
        assert body["execution_status"] == "success"
        assert body["readback_verified"] is True


@pytest.mark.parametrize("kind", ["expense", "letter"])
@pytest.mark.parametrize("scenario", ["fault", "mismatch", "inconclusive", "verified"])
def test_followup_telegram_preserves_outcome_categories(kind, scenario, monkeypatch):
    from bot import domain_wizards

    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()
    gw = _build_gateway(kind, common, models)
    bot = MagicMock()

    if kind == "expense":
        svc = ExpenseService(repo=_make_expense_repo(), gateway=gw)
        dry = svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=1150.0)
        if scenario == "fault":
            models.execute_kw.side_effect = Fault(4, "AccessError: disallowed")
        elif scenario == "inconclusive":
            models.execute_kw.side_effect = [7701, ConnectionError("read lost")]
        elif scenario == "mismatch":
            models.execute_kw.side_effect = [7701, [{"id": 7701, "employee_id": [999, "wrong"], "product_id": [7, "Travel"], "total_amount": 1150.0, "company_id": [15, "Co"], "state": "draft"}]]
        else:
            models.execute_kw.side_effect = [7701, [{"id": 7701, "employee_id": [301, "emp"], "product_id": [7, "Travel"], "total_amount": 1150.0, "company_id": [15, "Co"], "state": "draft"}]]
        monkeypatch.setattr(domain_wizards, "get_expense_service_for_bot", lambda: svc)
        domain_wizards.execute_expense_via_service(bot, chat_id=123, token=dry.approval_token)
    else:
        svc = LetterService(repo=_make_letter_repo(), gateway=gw)
        dry = svc.dry_run_letter(employee_id=101, letter_type="bank_letter", recipient="مصرف", purpose="تمويل", chamber_of_commerce_stamp=True)
        if scenario == "fault":
            models.execute_kw.side_effect = Fault(4, "AccessError: disallowed")
        elif scenario == "inconclusive":
            models.execute_kw.side_effect = [8801, ConnectionError("read lost")]
        elif scenario == "mismatch":
            models.execute_kw.side_effect = [8801, [{"id": 8801, "request_employee_id": [101, "emp"], "category_id": [3, "General"], "to": "مصرف", "purpose": "غرض آخر", "letter_language": "arabic", "chamber_of_commerce_stamp": True, "request_status": "new"}]]
        else:
            models.execute_kw.side_effect = [8801, [{"id": 8801, "request_employee_id": [101, "emp"], "category_id": [3, "General"], "to": "مصرف", "purpose": "تمويل", "letter_language": "arabic", "chamber_of_commerce_stamp": True, "request_status": "new"}]]
        monkeypatch.setattr(domain_wizards, "get_letter_service_for_bot", lambda: svc)
        domain_wizards.execute_letter_via_service(bot, chat_id=123, token=dry.approval_token)

    msgs = [call.args[1] for call in bot.send_message.call_args_list]
    if scenario == "verified":
        assert any("Readback Verified" in m for m in msgs)
    else:
        assert not any("Readback Verified" in m for m in msgs)
        if scenario == "mismatch":
            assert any("لا يطابق" in m for m in msgs)
        elif scenario == "inconclusive":
            assert any("تعذر إثبات" in m for m in msgs)
        else:
            assert any("فشل" in m or "لم تؤكد" in m for m in msgs)


def test_followup_sijil_letter_model_and_authorized_visibility(tmp_path):
    from sijil_audit_service import SijilAuditService

    common = MagicMock()
    common.authenticate.return_value = 9
    models = MagicMock()

    # 1) Create verified letter by owner-a + inconclusive expense by owner-a
    models.execute_kw.side_effect = [
        8801,
        [{"id": 8801, "request_employee_id": [101, "emp"], "category_id": [3, "General"], "to": "بنك الراجحي", "purpose": "تمويل", "letter_language": "arabic", "chamber_of_commerce_stamp": True, "request_status": "new"}],
    ]
    letter_svc = LetterService(repo=_make_letter_repo(), gateway=_build_gateway("letter", common, models))
    with use_session_owner("owner-a"):
        l_dry = letter_svc.dry_run_letter(employee_id=101, letter_type="bank_letter", recipient="بنك الراجحي", purpose="تمويل", chamber_of_commerce_stamp=True)
        l_res = letter_svc.apply_letter(approval_token=l_dry.approval_token, user_confirmation_text="تأكيد")
    assert l_res.is_success is True and l_res.audit_logged is True

    models.execute_kw.side_effect = [7701, ConnectionError("read lost")]
    exp_svc = ExpenseService(repo=_make_expense_repo(), gateway=_build_gateway("expense", common, models))
    with use_session_owner("owner-a"):
        e_dry = exp_svc.dry_run_expense(employee_id=301, expense_category="travel", total_amount=1150.0)
        e_res = exp_svc.apply_expense(approval_token=e_dry.approval_token, user_confirmation_text="تأكيد")
    assert e_res.is_success is False and e_res.execution_status == "inconclusive" and e_res.audit_logged is True

    authorized_sijil = SijilAuditService(logs_dir=tmp_path, operation_visible=lambda r: r.get("session_owner") == "owner-a")
    unauthorized_sijil = SijilAuditService(logs_dir=tmp_path, operation_visible=lambda r: r.get("session_owner") == "owner-b")

    # Authorized sees accurate letter model ('approval.request') & inconclusive expense
    l_detail = authorized_sijil.get_operation_detail("letter_1_8801")
    assert l_detail["scope"]["model"] == "approval.request"
    assert l_detail["final_status_code"] == "success"
    e_detail = authorized_sijil.get_operation_detail("expense_1_7701")
    assert e_detail["scope"]["model"] == "hr.expense"
    assert e_detail["final_status_code"] == "inconclusive"

    recent_auth = authorized_sijil.get_recent_operations(limit=50)
    assert any(op["action"] == "expense" and op["status_raw"] == "inconclusive" for op in recent_auth)
    assert any(op["action"] == "letter" and op["status_raw"] == "success" for op in recent_auth)

    # Unauthorized sees nothing from owner-a
    assert unauthorized_sijil.search_operations("8801")["match_type"] == "none"
    assert unauthorized_sijil.search_operations("7701")["match_type"] == "none"
    assert not any(op["action"] in {"letter", "expense"} for op in unauthorized_sijil.get_recent_operations(limit=50))
    with pytest.raises(ValueError):
        unauthorized_sijil.get_operation_detail("letter_1_8801")
    with pytest.raises(ValueError):
        unauthorized_sijil.get_operation_detail("expense_1_7701")

    assert authorized_sijil.search_operations("8801")["operation"]["scope"]["model"] == "approval.request"
    assert authorized_sijil.search_operations("7701")["operation"]["final_status_code"] == "inconclusive"

