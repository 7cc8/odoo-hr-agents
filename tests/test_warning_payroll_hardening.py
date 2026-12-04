"""Targeted hardening tests for environment_policy, Warning, and Payroll gateways/services."""
from __future__ import annotations

import json
import os
from http.client import RemoteDisconnected
from unittest.mock import MagicMock
from xmlrpc.client import Fault, SafeTransport, loads

import pytest

import warning_service as ws_mod
from environment_policy import ALLOWED_DEV_DBS, ALLOWED_TEST_DBS, require_allowed_write_db
from execution_control import ExecutionStopped, execution_scope
from odoo_payroll_write_gateway import (
    ALLOWED_PAYROLL_METHODS,
    OdooPayrollWriteGateway,
    PayrollEnvironmentGuardError,
    PayrollWriteGatewayError,
)
from odoo_warning_write_gateway import (
    OdooWarningWriteGateway,
    WarningEnvironmentGuardError,
    WarningWriteGatewayError,
)
from odoo_write_gateway import InvalidOdooWriteAcknowledgement
from seraj_session_manager import use_session_owner
from warning_service import WARNING_LEVELS, WarningService

ALLOWED_TEST_DB = sorted(ALLOWED_TEST_DBS)[0]
ALLOWED_DEV_DB = sorted(ALLOWED_DEV_DBS)[0]


def _allow_synthetic_rpc_host(monkeypatch) -> None:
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


def _make_warning_repo(db: str = ALLOWED_TEST_DB):
    repo = MagicMock()
    repo.approval_connection_identity = f"https://rpc.invalid|{db}|fixture_user"
    repo._connection_id = "default"
    repo.url = "https://rpc.invalid"
    repo.db = db
    repo.username = "fixture_user"
    repo.get_employees.return_value = [
        {
            "id": 201,
            "name": "عبدالله فهد السبيعي",
            "identification_id": "1087654321",
            "job_id": [15, "مدير مبيعات"],
            "department_id": [25, "إدارة المبيعات"],
            "country_id": [1, "Saudi Arabia"],
        }
    ]
    repo.get_contracts.return_value = [{"id": 601, "employee_id": 201, "state": "open", "wage": 15000.0}]
    repo.get_warning_types.return_value = [
        {"id": 2, "name": WARNING_LEVELS["first_warning"]["title_ar"]},
    ]
    return repo


@pytest.fixture(autouse=True)
def _isolate_warning_outputs(tmp_path, monkeypatch):
    monkeypatch.setattr(ws_mod, "WARNING_AUDIT_LOG_FILE", str(tmp_path / "warning_audit_log.jsonl"))
    monkeypatch.setattr(ws_mod, "WARNINGS_OUTPUT_DIR", str(tmp_path / "warnings_out"))


@pytest.mark.parametrize("bad_db", ["", "   ", None, "prod_live_db", f"evil-{ALLOWED_DEV_DB}-prod", f"{ALLOWED_DEV_DB}-copy"])
def test_environment_policy_helper_rejects_empty_and_non_exact_dbs(bad_db):
    with pytest.raises(WarningEnvironmentGuardError):
        require_allowed_write_db(bad_db, WarningEnvironmentGuardError)


@pytest.mark.parametrize(
    ("cls", "err_cls"),
    [
        (OdooWarningWriteGateway, WarningEnvironmentGuardError),
        (OdooPayrollWriteGateway, PayrollEnvironmentGuardError),
    ],
)
@pytest.mark.parametrize(
    "bad_db",
    ["", "   ", "prod_live_db", f"evil-{ALLOWED_DEV_DB}-prod", f"{ALLOWED_DEV_DB}-copy"],
)
def test_warning_and_payroll_reject_empty_unauthorized_and_substring_dbs(cls, err_cls, bad_db, monkeypatch):
    monkeypatch.setenv("ODOO_DB", ALLOWED_TEST_DB)
    common, models = MagicMock(), MagicMock()
    with pytest.raises(err_cls):
        cls(url="https://rpc.invalid", db=bad_db, username="u", password="p", common=common, models=models)
    common.authenticate.assert_not_called()
    models.execute_kw.assert_not_called()


@pytest.mark.parametrize("valid_db", [ALLOWED_TEST_DB, ALLOWED_DEV_DB])
def test_warning_and_payroll_accept_exact_authorized_dbs_with_lazy_auth(valid_db):
    for cls in (OdooWarningWriteGateway, OdooPayrollWriteGateway):
        common, models = MagicMock(), MagicMock()
        gw = cls(url="https://rpc.invalid", db=valid_db, username="u", password="p", common=common, models=models)
        assert gw.db == valid_db
        common.authenticate.assert_not_called()


@pytest.mark.parametrize("bad_id", [True, False, 0, -1, "99"])
def test_warning_and_payroll_reject_invalid_created_and_read_ids(bad_id):
    common, models = MagicMock(), MagicMock()
    common.authenticate.return_value = 9
    models.execute_kw.return_value = bad_id

    wgw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)
    with pytest.raises(InvalidOdooWriteAcknowledgement):
        wgw.create_warning_letter({"name": "W-1", "employee_id": 201})
    with pytest.raises(InvalidOdooWriteAcknowledgement):
        wgw.create_warning_type("إنذار")
    with pytest.raises(WarningWriteGatewayError):
        wgw.read_warning_letter(bad_id)

    pgw = OdooPayrollWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)
    with pytest.raises(InvalidOdooWriteAcknowledgement):
        pgw.create_payslip(201, "2026-01-01", "2026-01-31")
    with pytest.raises(PayrollWriteGatewayError):
        pgw.read_payslip(bad_id)
    with pytest.raises(PayrollWriteGatewayError):
        pgw.update_payslip_state(bad_id, "verify")


def test_payroll_method_allowlist_preserves_legitimate_ops_and_blocks_others():
    assert ALLOWED_PAYROLL_METHODS == frozenset({"create", "write", "read"})
    common, models = MagicMock(), MagicMock()
    common.authenticate.return_value = 9
    models.execute_kw.side_effect = [701, True, [{"id": 701, "state": "draft"}]]

    pgw = OdooPayrollWriteGateway(url="https://rpc.invalid", db=ALLOWED_DEV_DB, username="u", password="p", common=common, models=models)
    common.authenticate.assert_not_called()

    assert pgw.create_payslip(201, "2026-01-01", "2026-01-31") == 701
    assert pgw.update_payslip_state(701, "verify") is True
    assert pgw.read_payslip(701) == {"id": 701, "state": "draft"}
    common.authenticate.assert_called_once()

    models.execute_kw.side_effect = None
    for forbidden in ("unlink", "unlink_all", "action_payslip_done", "compute_sheet", "arbitrary_rpc_method"):
        with pytest.raises(PayrollWriteGatewayError):
            pgw._call("hr.payslip", forbidden, [[701]])
    assert models.execute_kw.call_count == 3


@pytest.mark.parametrize(
    ("cls", "invoke"),
    [
        (OdooWarningWriteGateway, lambda g: g.create_warning_letter({"name": "W-1", "employee_id": 201})),
        (OdooPayrollWriteGateway, lambda g: g.create_payslip(201, "2026-01-01", "2026-01-31")),
    ],
)
def test_execution_stopped_during_authentication_propagates_without_write(cls, invoke):
    common, models = MagicMock(), MagicMock()
    gw = cls(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)

    with execution_scope() as control:
        def cancel_on_auth(*_args, **_kwargs):
            control.stop("cancelled")
            return 9

        common.authenticate.side_effect = cancel_on_auth
        with pytest.raises(ExecutionStopped) as caught:
            invoke(gw)

    assert caught.value.status == "inconclusive"
    assert caught.value.write_dispatched is False
    models.execute_kw.assert_not_called()


@pytest.mark.parametrize("scenario", ["fault_create", "lost_reply", "mismatch", "read_error", "read_fault", "verified"])
def test_warning_service_distinguishes_fault_lost_mismatch_read_unavailable_and_verified(scenario, monkeypatch):
    dispatched = []
    created_payload = {}
    secret_marker = "sk-synthetic-secret-warning-999"

    def parsed_single_request(self, host, handler, body, verbose=False):
        args, method = loads(body)
        if method == "authenticate":
            return (9,)
        if method == "execute_kw":
            rpc_method = args[4]
            if rpc_method == "create":
                dispatched.append("create")
                created_payload.update(args[5][0])
                if scenario == "fault_create":
                    raise Fault(4, f"ValidationError: {secret_marker}")
                if scenario == "lost_reply":
                    raise RemoteDisconnected("socket dropped after commit")
                return (9901,)
            if rpc_method == "read":
                dispatched.append("read")
                if scenario == "read_error":
                    raise ConnectionError(f"read failed: {secret_marker}")
                if scenario == "read_fault":
                    raise Fault(4, f"AccessError on read: {secret_marker}")
                row = {
                    "id": 9901,
                    "name": created_payload["name"],
                    "employee_id": [999 if scenario == "mismatch" else 201, "emp"],
                    "warning_type_id": [2, "type"],
                    "date_sent": created_payload["date_sent"],
                    "email_subject": created_payload["email_subject"],
                    "email_body": created_payload["email_body"],
                    "notes": created_payload["notes"],
                    "has_deduction": False,
                    "state": "draft",
                }
                return ([row],)
        raise AssertionError(f"Unexpected RPC {method}")

    _allow_synthetic_rpc_host(monkeypatch)
    monkeypatch.setattr(SafeTransport, "single_request", parsed_single_request)

    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p")
    repo = _make_warning_repo()
    svc = WarningService(repo=repo, gateway=gw)
    with use_session_owner("warning-tester"):
        dry = svc.dry_run_warning(employee_id=201, warning_level="first_warning", violation_description="تأخر متكرر")
        assert dry.is_valid is True
        res = svc.apply_warning(dry.approval_token, "تأكيد", executor="tester")

    assert secret_marker not in res.message_ar
    if scenario == "fault_create":
        assert dispatched == ["create"]
        assert res.is_success is False
        assert res.execution_status == "failed"
        assert res.readback_verified is None
        assert res.warning_letter_id is None
    elif scenario == "lost_reply":
        assert dispatched == ["create"]
        assert res.is_success is False
        assert res.execution_status == "inconclusive"
        assert res.readback_verified is None
        assert res.warning_letter_id is None
    elif scenario == "mismatch":
        assert dispatched == ["create", "read"]
        assert res.is_success is False
        assert res.execution_status == "failed"
        assert res.readback_verified is False
        assert res.warning_letter_id == 9901
        assert res.html_path is None
    elif scenario in ("read_error", "read_fault"):
        assert dispatched == ["create", "read"]
        assert res.is_success is False
        assert res.execution_status == "inconclusive"
        assert res.readback_verified is None
        assert res.warning_letter_id == 9901
        assert res.html_path is None
    else:
        assert dispatched == ["create", "read"]
        assert res.is_success is True
        assert res.execution_status == "success"
        assert res.readback_verified is True
        assert res.warning_letter_id == 9901
        assert res.audit_logged is True
        assert res.html_path is not None

    # Replay must always be blocked once token was consumed
    replay = svc.apply_warning(dry.approval_token, "تأكيد")
    assert replay.is_success is False
    assert replay.execution_status == "failed"


def test_warning_audit_failure_reported_without_reversing_verified_write(tmp_path, monkeypatch):
    common, models = MagicMock(), MagicMock()
    common.authenticate.return_value = 9
    created = {}

    def _exec(_db, _uid, _pwd, _model, method, args, _kwargs=None):
        if method == "create":
            created.update(args[0])
            return 9901
        return [{
            "id": 9901,
            "name": created["name"],
            "employee_id": [201, "emp"],
            "warning_type_id": [2, "type"],
            "date_sent": created["date_sent"],
            "email_subject": created["email_subject"],
            "email_body": created["email_body"],
            "notes": created["notes"],
            "has_deduction": False,
            "state": "draft",
        }]

    models.execute_kw.side_effect = _exec
    blocked_dir = tmp_path / "blocked_audit_dir"
    blocked_dir.mkdir()
    monkeypatch.setattr(ws_mod, "WARNING_AUDIT_LOG_FILE", str(blocked_dir))

    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)
    svc = WarningService(repo=_make_warning_repo(), gateway=gw)
    dry = svc.dry_run_warning(employee_id=201, warning_level="first_warning")

    res = svc.apply_warning(dry.approval_token, "تأكيد")
    assert res.is_success is True
    assert res.readback_verified is True
    assert res.warning_letter_id == 9901
    assert res.audit_logged is False


def test_warning_audit_success_records_readback_and_scope_metadata(tmp_path):
    common, models = MagicMock(), MagicMock()
    common.authenticate.return_value = 9
    created = {}

    def _exec(_db, _uid, _pwd, _model, method, args, _kwargs=None):
        if method == "create":
            created.update(args[0])
            return 9901
        return [{
            "id": 9901,
            "name": created["name"],
            "employee_id": [201, "emp"],
            "warning_type_id": [2, "type"],
            "date_sent": created["date_sent"],
            "email_subject": created["email_subject"],
            "email_body": created["email_body"],
            "notes": created["notes"],
            "has_deduction": False,
            "state": "draft",
        }]

    models.execute_kw.side_effect = _exec
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)
    svc = WarningService(repo=_make_warning_repo(), gateway=gw)
    with use_session_owner("warning-audit-owner"):
        dry = svc.dry_run_warning(employee_id=201, warning_level="first_warning")
        res = svc.apply_warning(dry.approval_token, "تأكيد")

    assert res.is_success is True
    assert res.audit_logged is True
    rows = [json.loads(line) for line in (tmp_path / "warning_audit_log.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["readback_verified"] is True
    assert rows[0]["execution_status"] == "success"
    assert rows[0]["session_owner"] == "warning-audit-owner"
    assert "session_target" in rows[0]


def test_warning_http_apply_preserves_inconclusive_409_and_failed_400(monkeypatch):
    from fastapi.testclient import TestClient

    import web_service
    from api.routers import hr_services
    from odoo_config_manager import OdooExecutionScope

    common, models = MagicMock(), MagicMock()
    common.authenticate.return_value = 9
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)
    repo = _make_warning_repo()
    svc = WarningService(repo=repo, gateway=gw)

    scope = OdooExecutionScope(
        "default",
        {"url": "https://rpc.invalid", "db": ALLOWED_TEST_DB, "username": "fixture_user", "api_key": "fixture_secret_value"},
        15,
    )
    monkeypatch.setattr(hr_services, "resolve_legacy_service_connection", lambda: scope)
    monkeypatch.setattr(hr_services, "_document_service", lambda *_a, **_kw: svc)

    headers = {"X-API-Key": os.environ["WRITE_API_TOKEN"]}
    client = TestClient(web_service.app, headers=headers)

    # 1. Unavailable readback -> HTTP 409 inconclusive
    dry_inc = svc.dry_run_warning(employee_id=201, warning_level="first_warning")
    models.execute_kw.side_effect = [9901, ConnectionError("read unavailable")]
    resp_inc = client.post("/api/warnings/apply", json={"approval_token": dry_inc.approval_token, "user_confirmation_text": "تأكيد"})
    assert resp_inc.status_code == 409
    assert resp_inc.json()["status"] == "inconclusive"

    # 2. Explicit Fault on create -> HTTP 400 failed
    dry_fail = svc.dry_run_warning(employee_id=201, warning_level="first_warning")
    models.execute_kw.side_effect = Fault(4, "ValidationError")
    resp_fail = client.post("/api/warnings/apply", json={"approval_token": dry_fail.approval_token, "user_confirmation_text": "تأكيد"})
    assert resp_fail.status_code == 400
    assert resp_fail.json()["status"] == "failed"

    # 3. Verified success -> HTTP 200 success
    from datetime import date
    dry_ok = svc.dry_run_warning(employee_id=201, warning_level="first_warning")
    models.execute_kw.side_effect = [
        9902,
        [{
            "id": 9902,
            "name": dry_ok.reference_code,
            "employee_id": [201, "emp"],
            "warning_type_id": [2, "type"],
            "date_sent": date.today().isoformat(),
            "email_subject": f"{dry_ok.warning_title_ar} - {dry_ok.employee_name} ({dry_ok.reference_code})",
            "email_body": f"<p>{dry_ok.preview_body_ar.replace(chr(10), '<br/>')}</p>",
            "notes": f"المخالفة: {dry_ok.violation_description} | السند النظامي: {dry_ok.labor_law_article}",
            "has_deduction": False,
            "state": "draft",
            "company_id": [15, "Co"],
        }],
    ]
    resp_ok = client.post("/api/warnings/apply", json={"approval_token": dry_ok.approval_token, "user_confirmation_text": "تأكيد"})
    assert resp_ok.status_code == 200
    assert resp_ok.json()["result"]["is_success"] is True
    assert resp_ok.json()["readback_verified"] is True


# ==============================================================================
# Phase 11.3 Closure Tests (P01 - P05)
# ==============================================================================


def _make_real_warning_repo(monkeypatch, contract_handler, db: str = ALLOWED_TEST_DB):
    from odoo_readonly_repository import OdooReadonlyRepository

    def fake_single_request(self, host, handler, body, verbose=False):
        args, method = loads(body)
        if method == "authenticate":
            return (9,)
        if method == "execute_kw":
            model, rpc_method = args[3], args[4]
            if model == "hr.employee":
                return ([
                    {
                        "id": 201,
                        "name": "عبدالله فهد السبيعي",
                        "identification_id": "1087654321",
                        "job_id": [15, "مدير مبيعات"],
                        "department_id": [25, "إدارة المبيعات"],
                        "country_id": [1, "Saudi Arabia"],
                        "company_id": [15, "شركة النخبة"],
                    }
                ],)
            if model == "warning.type":
                return ([
                    {"id": 2, "name": WARNING_LEVELS["first_warning"]["title_ar"]},
                    {"id": 3, "name": WARNING_LEVELS["second_warning"]["title_ar"]},
                ],)
            if model == "hr.version":
                res = contract_handler(args, rpc_method)
                return (res,)
        raise AssertionError(f"Unexpected readonly RPC: {method} {args}")

    _allow_synthetic_rpc_host(monkeypatch)
    monkeypatch.setattr(SafeTransport, "single_request", fake_single_request)
    return OdooReadonlyRepository(
        url="https://rpc.invalid",
        db=db,
        username="fixture_user",
        api_key="fixture_api_key",
    )


def test_p01_real_repo_hr_version_enforces_article_71_and_supports_hr_contract(monkeypatch):
    from odoo_readonly_repository import OdooReadonlyRepository

    # Real OdooReadonlyRepository returns hr.version rows WITHOUT a "state" field.
    repo = _make_real_warning_repo(
        monkeypatch,
        lambda _args, _m: [{"id": 601, "employee_id": [201, "عبدالله"], "wage": 15000.0, "date_start": "2026-01-01"}],
    )
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=MagicMock(), models=MagicMock())
    svc = WarningService(repo=repo, gateway=gw)

    assert svc.get_employee_daily_wage(201) == 500.0

    # Valid 2-day deduction passes
    ok = svc.dry_run_warning(
        employee_id=201,
        warning_level="second_warning",
        violation_description="تأخر",
        has_deduction=True,
        deduction_days=2.0,
    )
    assert ok.is_valid is True
    assert ok.daily_wage == 500.0
    assert ok.deduction_amount == 1000.0

    # 1,000,000 SAR deduction MUST be rejected by Article 71 ceiling (max 5 days = 2,500 SAR)
    bad = svc.dry_run_warning(
        employee_id=201,
        warning_level="second_warning",
        violation_description="تأخر",
        has_deduction=True,
        deduction_amount=1000000.0,
    )
    assert bad.is_valid is False
    assert any("المادة 71" in e for e in bad.errors)
    assert bad.approval_token not in svc._pending_tokens

    # Also verify spec'd OdooReadonlyRepository mock works without non-existent get_contracts()
    spec_repo = MagicMock(spec=OdooReadonlyRepository)
    spec_repo.get_employees.return_value = repo.get_employees()
    spec_repo.get_warning_types.return_value = repo.get_warning_types()
    spec_repo.get_employee_contracts.return_value = [
        {"id": 701, "employee_id": [201, "emp"], "state": "cancel", "wage": 90000.0},
        {"id": 702, "employee_id": [201, "emp"], "state": "open", "wage": 9000.0},
    ]
    spec_svc = WarningService(repo=spec_repo, gateway=gw)
    assert spec_svc.get_employee_daily_wage(201) == 300.0


def test_p01_unknown_or_zero_wage_blocks_deduction_but_allows_non_financial_and_rejects_bad_amounts(monkeypatch):
    import math

    # Unreadable/missing contract returns [] -> cannot prove statutory ceiling
    repo_empty = _make_real_warning_repo(monkeypatch, lambda _a, _m: [])
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=MagicMock(), models=MagicMock())
    svc = WarningService(repo=repo_empty, gateway=gw)

    assert svc.get_employee_daily_wage(201) == 0.0
    blocked = svc.dry_run_warning(
        employee_id=201,
        warning_level="second_warning",
        violation_description="غياب",
        has_deduction=True,
        deduction_amount=1000000.0,
    )
    assert blocked.is_valid is False
    assert blocked.errors
    assert blocked.approval_token not in svc._pending_tokens

    blocked_days = svc.dry_run_warning(
        employee_id=201,
        warning_level="second_warning",
        violation_description="غياب",
        has_deduction=True,
        deduction_days=1.0,
    )
    assert blocked_days.is_valid is False

    # Non-financial warning still works even with no contract wage
    non_fin = svc.dry_run_warning(
        employee_id=201,
        warning_level="first_warning",
        violation_description="تنبيه إداري",
        has_deduction=False,
    )
    assert non_fin.is_valid is True

    # Invalid monetary values rejected even if wage exists
    repo_ok = _make_real_warning_repo(
        monkeypatch,
        lambda _a, _m: [{"id": 601, "employee_id": [201, "عبدالله"], "wage": 15000.0}],
    )
    svc_ok = WarningService(repo=repo_ok, gateway=gw)
    for kw in (
        {"has_deduction": True, "deduction_days": -1.0},
        {"has_deduction": True, "deduction_amount": -50.0},
        {"has_deduction": True, "deduction_amount": math.nan},
        {"has_deduction": True, "deduction_amount": math.inf},
        {"has_deduction": False, "deduction_amount": 100.0},
    ):
        inv = svc_ok.dry_run_warning(employee_id=201, warning_level="second_warning", **kw)
        assert inv.is_valid is False


def test_p01_execution_stopped_propagates_from_contract_lookup(monkeypatch):
    def stop_on_contract(_args, _method):
        raise ExecutionStopped("cancelled", "cancelled", False)

    repo = _make_real_warning_repo(monkeypatch, stop_on_contract)
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=MagicMock(), models=MagicMock())
    svc = WarningService(repo=repo, gateway=gw)
    with execution_scope():
        with pytest.raises(ExecutionStopped):
            svc.dry_run_warning(employee_id=201, warning_level="second_warning", has_deduction=True, deduction_days=1.0)


@pytest.mark.parametrize(
    "tamper_field",
    ["name", "date_sent", "email_subject", "notes", "email_body", "deduction_amount", "deduction_date", "company_id"],
)
def test_p02_readback_catches_tampered_fields_and_blocks_artifacts(tamper_field, monkeypatch, tmp_path):
    from datetime import date
    from odoo_config_manager import OdooExecutionScope, use_odoo_scope

    dispatched = []
    today_iso = date.today().isoformat()

    def parsed_single_request(self, host, handler, body, verbose=False):
        args, method = loads(body)
        if method == "authenticate":
            return (9,)
        if method == "execute_kw":
            rpc_method = args[4]
            if rpc_method == "create":
                dispatched.append(("create", args[5][0]))
                return (9950,)
            if rpc_method == "read":
                dispatched.append(("read", args[5][0]))
                created_vals = dict(dispatched[0][1])
                row = {
                    "id": 9950,
                    "name": created_vals["name"],
                    "employee_id": [201, "emp"],
                    "warning_type_id": [created_vals["warning_type_id"], "type"],
                    "date_sent": created_vals["date_sent"],
                    "email_subject": created_vals["email_subject"],
                    "email_body": f"<div>{created_vals['email_body']}</div>",
                    "notes": created_vals["notes"],
                    "state": "draft",
                    "has_deduction": True,
                    "deduction_amount": 1000.0,
                    "deduction_date": today_iso,
                    "company_id": [15, "شركة النخبة"],
                }
                if tamper_field == "name":
                    row["name"] = "TAMPERED-REF"
                elif tamper_field == "date_sent":
                    row["date_sent"] = "2020-01-01"
                elif tamper_field == "email_subject":
                    row["email_subject"] = "موضوع مزوّر"
                elif tamper_field == "notes":
                    row["notes"] = "ملاحظات معدّلة"
                elif tamper_field == "email_body":
                    row["email_body"] = "<p>محتوى إنذار مزوّر بالكامل</p>"
                elif tamper_field == "deduction_amount":
                    row["deduction_amount"] = 2000.0
                elif tamper_field == "deduction_date":
                    row["deduction_date"] = "2020-01-01"
                elif tamper_field == "company_id":
                    row["company_id"] = [99, "Other Company"]
                return ([row],)
        raise AssertionError(f"Unexpected RPC {method}")

    _allow_synthetic_rpc_host(monkeypatch)
    monkeypatch.setattr(SafeTransport, "single_request", parsed_single_request)

    scope = OdooExecutionScope(
        "default",
        {"url": "https://rpc.invalid", "db": ALLOWED_TEST_DB, "username": "u", "api_key": "p"},
        15,
    )
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p")
    repo = _make_warning_repo()
    repo.get_warning_types.return_value.append({"id": 3, "name": WARNING_LEVELS["second_warning"]["title_ar"]})
    repo.company_id = 15
    svc = WarningService(repo=repo, gateway=gw)

    with use_odoo_scope(scope), use_session_owner("p02-owner"):
        dry = svc.dry_run_warning(
            employee_id=201,
            warning_level="second_warning",
            violation_description="تأخر متكرر",
            has_deduction=True,
            deduction_days=2.0,
        )
        assert dry.is_valid is True
        res = svc.apply_warning(dry.approval_token, "تأكيد")

    assert [op for op, _ in dispatched] == ["create", "read"]
    assert res.is_success is False
    assert res.readback_verified is False
    assert res.execution_status == "failed"
    assert res.html_path is None
    assert res.pdf_path is None
    assert not list((tmp_path / "warnings_out").glob("*")) if (tmp_path / "warnings_out").exists() else True


def test_p02_readback_accepts_reformatted_html_body_and_verifies_full_contract(monkeypatch):
    from datetime import date
    from odoo_config_manager import OdooExecutionScope, use_odoo_scope

    dispatched = []
    captured_vals = {}

    def parsed_single_request(self, host, handler, body, verbose=False):
        args, method = loads(body)
        if method == "authenticate":
            return (9,)
        if method == "execute_kw":
            rpc_method = args[4]
            if rpc_method == "create":
                dispatched.append("create")
                captured_vals.update(args[5][0])
                return (9951,)
            if rpc_method == "read":
                dispatched.append("read")
                # Odoo fields.Html reformats <br/> to <br> and wraps in <div>
                reformatted_html = f'<div class="o_mail">{captured_vals["email_body"].replace("<br/>", "<br>")}</div>'
                return ([{
                    "id": 9951,
                    "name": captured_vals["name"],
                    "employee_id": [201, "emp"],
                    "warning_type_id": [captured_vals["warning_type_id"], "type"],
                    "date_sent": date.today().isoformat(),
                    "email_subject": captured_vals["email_subject"],
                    "email_body": reformatted_html,
                    "notes": captured_vals["notes"],
                    "state": "draft",
                    "has_deduction": True,
                    "deduction_amount": 1000.0,
                    "deduction_date": date.today().isoformat(),
                    "company_id": [15, "شركة النخبة"],
                }],)
        raise AssertionError(f"Unexpected RPC {method}")

    _allow_synthetic_rpc_host(monkeypatch)
    monkeypatch.setattr(SafeTransport, "single_request", parsed_single_request)

    scope = OdooExecutionScope(
        "default",
        {"url": "https://rpc.invalid", "db": ALLOWED_TEST_DB, "username": "u", "api_key": "p"},
        15,
    )
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p")
    repo = _make_warning_repo()
    repo.get_warning_types.return_value.append({"id": 3, "name": WARNING_LEVELS["second_warning"]["title_ar"]})
    repo.company_id = 15
    svc = WarningService(repo=repo, gateway=gw)

    with use_odoo_scope(scope), use_session_owner("p02-owner"):
        dry = svc.dry_run_warning(
            employee_id=201,
            warning_level="second_warning",
            violation_description="تأخر متكرر",
            has_deduction=True,
            deduction_days=2.0,
        )
        res = svc.apply_warning(dry.approval_token, "تأكيد")

    assert dispatched == ["create", "read"]
    assert res.is_success is True
    assert res.readback_verified is True
    assert res.execution_status == "success"
    assert res.html_path is not None and os.path.exists(res.html_path)


def test_p03_warning_and_letter_documents_enforce_auth_owner_scope_and_provenance(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    import letter_service as ls_mod
    import web_service
    from api.routers import hr_services
    from letter_service import LetterService
    from odoo_config_manager import OdooExecutionScope
    from odoo_letter_write_gateway import OdooLetterWriteGateway

    monkeypatch.setattr(ls_mod, "LETTER_AUDIT_LOG_FILE", str(tmp_path / "letter_audit_log.jsonl"))
    monkeypatch.setattr(ls_mod, "LETTERS_OUTPUT_DIR", str(tmp_path / "letters_out"))
    (tmp_path / "letters_out").mkdir(parents=True, exist_ok=True)
    (tmp_path / "warnings_out").mkdir(parents=True, exist_ok=True)

    # Render tiny deterministic PDF files in tests without requiring external browser binary
    def fake_pdf(self, html_path, pdf_path):
        with open(pdf_path, "wb") as f:
            f.write(b"%PDF-1.4\n%synthetic\n")
        return True

    monkeypatch.setattr(WarningService, "_render_html_to_pdf", fake_pdf)
    monkeypatch.setattr(LetterService, "_render_html_to_pdf_playwright", fake_pdf)

    common, models = MagicMock(), MagicMock()
    common.authenticate.return_value = 9

    scope_a = OdooExecutionScope(
        "default",
        {"url": "https://rpc.invalid", "db": ALLOWED_TEST_DB, "username": "fixture_user", "api_key": "fixture_secret"},
        None,
    )
    scope_b = OdooExecutionScope(
        "default",
        {"url": "https://rpc.invalid", "db": ALLOWED_DEV_DB, "username": "fixture_user", "api_key": "fixture_secret"},
        None,
    )
    active_scope = {"value": scope_a}
    monkeypatch.setattr(hr_services, "resolve_legacy_service_connection", lambda: active_scope["value"])
    monkeypatch.setattr("odoo_config_manager.resolve_odoo_connection", lambda conn=None: active_scope["value"])

    # Warning setup
    wgw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)
    w_repo = _make_warning_repo(db=ALLOWED_TEST_DB)
    w_svc = WarningService(repo=w_repo, gateway=wgw)

    # Letter setup
    lgw = OdooLetterWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)
    l_repo = MagicMock()
    l_repo.approval_connection_identity = scope_a.identity
    l_repo._connection_id = "default"
    l_repo.url = "https://rpc.invalid"
    l_repo.db = ALLOWED_TEST_DB
    l_repo.username = "fixture_user"
    l_repo.get_employees.return_value = w_repo.get_employees()
    l_repo.get_employee_contracts.return_value = [{"id": 601, "employee_id": 201, "wage": 15000.0}]
    l_repo.get_contracts.return_value = [{"id": 601, "employee_id": 201, "state": "open", "wage": 15000.0}]
    l_repo.get_approval_categories.return_value = [{"id": 3, "name": "الخطابات الرسمية"}]
    l_svc = LetterService(repo=l_repo, gateway=lgw)

    def _service_factory(service_cls, _gateway_cls):
        return w_svc if service_cls is WarningService else l_svc

    monkeypatch.setattr(hr_services, "_document_service", _service_factory)

    token = os.environ["WRITE_API_TOKEN"]
    headers = {"X-API-Key": token}
    anon = TestClient(web_service.app)
    owner_a = TestClient(web_service.app, headers=headers)
    owner_b = TestClient(web_service.app, headers=headers)

    # Mint distinct browser session cookies for Owner A and Owner B via chat
    monkeypatch.setattr("seraj_llm_service.SerajLLMService", lambda *a, **k: MagicMock(
        last_provider_used=None, last_model_used=None, chat_turn=lambda **kw: "ok"
    ))
    monkeypatch.setattr("odoo_agent_tools._get_repository", lambda: MagicMock(get_company_ids=lambda: [1]))
    assert owner_a.post("/api/seraj/chat", json={"message": "مرحبا", "chat_id": "p03_a"}).status_code == 200
    assert owner_b.post("/api/seraj/chat", json={"message": "مرحبا", "chat_id": "p03_b"}).status_code == 200

    # Issue Warning as Owner A on DB A (id 9961)
    dry_w = owner_a.post("/api/warnings/dry-run", json={"employee_id": 201, "warning_level": "first_warning", "violation_description": "تأخر"})
    assert dry_w.status_code == 200
    w_tok = dry_w.json()["dry_run"]["approval_token"]
    w_ref = dry_w.json()["dry_run"]["reference_code"]
    w_body = dry_w.json()["dry_run"]["preview_body_ar"]
    from datetime import date
    models.execute_kw.side_effect = [
        9961,
        [{
            "id": 9961,
            "name": w_ref,
            "employee_id": [201, "emp"],
            "warning_type_id": [2, "type"],
            "date_sent": date.today().isoformat(),
            "email_subject": f"{WARNING_LEVELS['first_warning']['title_ar']} - عبدالله فهد السبيعي ({w_ref})",
            "email_body": f"<p>{w_body.replace(chr(10), '<br/>')}</p>",
            "notes": f"المخالفة: تأخر | السند النظامي: {WARNING_LEVELS['first_warning']['labor_law_article']}",
            "has_deduction": False,
            "state": "draft",
        }],
    ]
    res_w = owner_a.post("/api/warnings/apply", json={"approval_token": w_tok, "user_confirmation_text": "تأكيد"})
    assert res_w.status_code == 200

    # Issue Letter as Owner A on DB A (id 8861)
    dry_l = owner_a.post("/api/letters/dry-run", json={"employee_id": 201, "letter_type": "salary_certificate"})
    assert dry_l.status_code == 200
    l_draft = dry_l.json()["dry_run"]
    models.execute_kw.side_effect = [
        8861,
        [{
            "id": 8861,
            "request_employee_id": [201, "emp"],
            "category_id": [l_draft["category_id"], "General"],
            "to": l_draft["recipient"],
            "purpose": l_draft["purpose"],
            "letter_language": "arabic",
            "chamber_of_commerce_stamp": False,
            "request_status": "new",
        }],
    ]
    res_l = owner_a.post("/api/letters/apply", json={"approval_token": l_draft["approval_token"], "user_confirmation_text": "تأكيد"})
    assert res_l.status_code == 200

    # Drop orphan unverified/legacy files on disk to verify glob alone cannot expose them
    (tmp_path / "warnings_out" / "warning_55555_LEGACY.html").write_text("<html>orphan</html>", encoding="utf-8")
    (tmp_path / "warnings_out" / "warning_55555_LEGACY.pdf").write_bytes(b"%PDF-1.4\norphan\n")
    (tmp_path / "letters_out" / "letter_55555_LEGACY.html").write_text("<html>orphan</html>", encoding="utf-8")
    (tmp_path / "letters_out" / "letter_55555_LEGACY.pdf").write_bytes(b"%PDF-1.4\norphan\n")

    for url in (
        "/api/warnings/9961/html",
        "/api/warnings/9961/pdf",
        "/api/letters/8861/html",
        "/api/letters/8861/pdf",
    ):
        # 1) Unauthenticated -> 401
        assert anon.get(url).status_code == 401
        assert anon.get(url, headers={"X-API-Key": "wrong"}).status_code == 401
        # 2) Different authenticated owner -> 404
        assert owner_b.get(url).status_code == 404
        # 3) Owner A succeeds on DB A
        assert owner_a.get(url).status_code == 200

    # 4) Cross-DB collision: switch active scope to DB B -> Owner A cannot read DB A's 9961/8861
    active_scope["value"] = scope_b
    for url in (
        "/api/warnings/9961/html",
        "/api/warnings/9961/pdf",
        "/api/letters/8861/html",
        "/api/letters/8861/pdf",
    ):
        assert owner_a.get(url).status_code == 404

    # 5) Legacy/unowned files without verified audit provenance -> 404 even for authenticated Owner A
    active_scope["value"] = scope_a
    for url in (
        "/api/warnings/55555/html",
        "/api/warnings/55555/pdf",
        "/api/letters/55555/html",
        "/api/letters/55555/pdf",
    ):
        assert owner_a.get(url).status_code == 404


def test_p04_payroll_update_ack_and_create_payslip_and_warning_id_contracts():
    assert ALLOWED_PAYROLL_METHODS == frozenset({"create", "write", "read"})
    common, models = MagicMock(), MagicMock()
    common.authenticate.return_value = 9
    pgw = OdooPayrollWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)

    # Non-boolean write acknowledgements MUST raise InvalidOdooWriteAcknowledgement, never coerce to True
    for bad_ack in (1, "false", {"ok": False}, None, "true", [True]):
        models.execute_kw.return_value = bad_ack
        with pytest.raises(InvalidOdooWriteAcknowledgement):
            pgw.update_payslip_state(701, "verify")

    models.execute_kw.return_value = True
    assert pgw.update_payslip_state(701, "verify") is True
    models.execute_kw.return_value = False
    assert pgw.update_payslip_state(701, "verify") is False

    # create_payslip must strictly validate employee_id and optional struct_id before RPC
    models.execute_kw.reset_mock()
    for bad_id in (True, False, 0, -1, "201", None):
        with pytest.raises(PayrollWriteGatewayError):
            pgw.create_payslip(bad_id, "2026-01-01", "2026-01-31")
    for bad_struct in (True, False, 0, -1, "5"):
        with pytest.raises(PayrollWriteGatewayError):
            pgw.create_payslip(201, "2026-01-01", "2026-01-31", struct_id=bad_struct)
    models.execute_kw.assert_not_called()

    # Valid struct_id=None and positive int struct_id still work
    models.execute_kw.side_effect = [801, 802]
    assert pgw.create_payslip(201, "2026-01-01", "2026-01-31", struct_id=None) == 801
    assert pgw.create_payslip(201, "2026-01-01", "2026-01-31", struct_id=5) == 802

    # Warning gateway ID contracts inside create_warning_letter
    wgw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)
    models.execute_kw.reset_mock()
    for bad_id in (True, False, 0, -1, "201"):
        with pytest.raises(WarningWriteGatewayError):
            wgw.create_warning_letter({"name": "W-1", "employee_id": bad_id})
        with pytest.raises(WarningWriteGatewayError):
            wgw.create_warning_letter({"name": "W-1", "employee_id": 201, "warning_type_id": bad_id})
    models.execute_kw.assert_not_called()


def test_p05_warning_audit_records_warning_letter_and_sijil_preserves_legacy_hr_warning(tmp_path):
    from datetime import date
    from odoo_config_manager import OdooExecutionScope, use_odoo_scope
    from sijil_audit_service import SijilAuditService

    common, models = MagicMock(), MagicMock()
    common.authenticate.return_value = 9
    scope = OdooExecutionScope(
        "default",
        {"url": "https://rpc.invalid", "db": ALLOWED_TEST_DB, "username": "fixture_user", "api_key": "p"},
        15,
    )
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)
    repo = _make_warning_repo()
    repo.get_warning_types.return_value.append({"id": 3, "name": WARNING_LEVELS["second_warning"]["title_ar"]})
    repo.company_id = 15
    svc = WarningService(repo=repo, gateway=gw)

    with use_odoo_scope(scope), use_session_owner("p05-owner"):
        dry = svc.dry_run_warning(employee_id=201, warning_level="first_warning", violation_description="تأخر")
        models.execute_kw.side_effect = [
            9971,
            [{
                "id": 9971,
                "name": dry.reference_code,
                "employee_id": [201, "emp"],
                "warning_type_id": [2, "type"],
                "date_sent": date.today().isoformat(),
                "email_subject": f"{dry.warning_title_ar} - {dry.employee_name} ({dry.reference_code})",
                "email_body": f"<p>{dry.preview_body_ar.replace(chr(10), '<br/>')}</p>",
                "notes": f"المخالفة: {dry.violation_description} | السند النظامي: {dry.labor_law_article}",
                "has_deduction": False,
                "state": "draft",
                "company_id": [15, "Co"],
            }],
        ]
        res = svc.apply_warning(dry.approval_token, "تأكيد")

    assert res.is_success is True
    audit_file = tmp_path / "warning_audit_log.jsonl"
    # Append a legacy historical record explicitly referencing hr.warning AND another owner's private record
    with audit_file.open("a", encoding="utf-8") as f:
        f.write(json.dumps({
            "timestamp": "2026-01-01T00:00:00+00:00",
            "action": "create_warning_letter",
            "warning_letter_id": 9970,
            "reference_code": "WARN-LEGACY-9970",
            "employee_id": 201,
            "employee_name": "سجل تاريخي",
            "model": "hr.warning",
            "readback_verified": True,
            "execution_status": "success",
            "session_owner": "p05-owner",
            "session_target": scope.target_identity,
            "connection_id": "default",
            "company_id": 15,
        }, ensure_ascii=False) + "\n")
        f.write(json.dumps({
            "timestamp": "2026-01-02T00:00:00+00:00",
            "action": "create_warning_letter",
            "warning_letter_id": 9972,
            "reference_code": "WARN-OTHER-9972",
            "employee_id": 202,
            "employee_name": "سجل آخر",
            "model": "warning.letter",
            "readback_verified": True,
            "execution_status": "success",
            "session_owner": "other-owner",
            "session_target": scope.target_identity,
            "connection_id": "default",
            "company_id": 15,
        }, ensure_ascii=False) + "\n")

    sijil = SijilAuditService(
        logs_dir=tmp_path,
        operation_visible=lambda op: op.get("session_owner") == "p05-owner",
    )
    new_detail = sijil.get_operation_detail("warning_1_9971")
    legacy_detail = sijil.get_operation_detail("warning_2_9970")
    assert new_detail["scope"]["model"] == "warning.letter"
    assert legacy_detail["scope"]["model"] == "hr.warning"
    assert new_detail["scope"]["model"] != legacy_detail["scope"]["model"]
    with pytest.raises(ValueError):
        sijil.get_operation_detail("warning_3_9972")


# ==============================================================================
# Phase 11.3 Final Warning Integrity Closure Tests (P06 - P08)
# ==============================================================================


@pytest.mark.parametrize(
    "contract_rows",
    [
        [{"id": 1, "employee_id": [201, "emp"], "date_start": "2019-01-01", "date_end": "2020-12-31", "wage": 30000.0}],
        [{"id": 2, "employee_id": [201, "emp"], "date_start": "2099-01-01", "wage": 30000.0}],
        [{"id": 3, "employee_id": [201, "emp"], "state": "draft", "date_start": "2024-01-01", "wage": 30000.0}],
        [{"id": 4, "employee_id": [201, "emp"], "state": "close", "date_start": "2024-01-01", "wage": 30000.0}],
        [{"id": 5, "employee_id": [201, "emp"], "date_start": "not-a-date", "wage": 30000.0}],
        [{"id": 6, "employee_id": [201, "emp"], "date_start": "2024-01-01", "date_end": "2026-99-99", "wage": 30000.0}],
    ],
)
def test_p06_rejects_expired_future_draft_close_and_invalid_date_contracts(contract_rows, monkeypatch):
    repo = _make_real_warning_repo(monkeypatch, lambda _a, _m: contract_rows)
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=MagicMock(), models=MagicMock())
    svc = WarningService(repo=repo, gateway=gw)

    assert svc.get_employee_daily_wage(201) == 0.0
    blocked = svc.dry_run_warning(
        employee_id=201,
        warning_level="second_warning",
        violation_description="تأخر",
        has_deduction=True,
        deduction_days=1.0,
    )
    assert blocked.is_valid is False
    assert blocked.approval_token not in svc._pending_tokens

    # Non-financial warning remains supported
    non_fin = svc.dry_run_warning(
        employee_id=201,
        warning_level="first_warning",
        violation_description="تنبيه إداري",
        has_deduction=False,
    )
    assert non_fin.is_valid is True


def test_p06_multi_contract_deterministic_selection_and_ambiguity_block(monkeypatch):
    from datetime import date, timedelta

    today = date.today()
    past_end = (today - timedelta(days=30)).isoformat()
    future_start = (today + timedelta(days=30)).isoformat()

    # Mix of expired, future, draft, close, and two valid effective contracts out of order
    mixed_rows = [
        {"id": 10, "employee_id": [201, "emp"], "date_start": "2019-01-01", "date_end": past_end, "wage": 90000.0},
        {"id": 11, "employee_id": [201, "emp"], "date_start": future_start, "wage": 75000.0},
        {"id": 12, "employee_id": [201, "emp"], "state": "draft", "date_start": "2025-01-01", "wage": 60000.0},
        {"id": 13, "employee_id": [201, "emp"], "state": "close", "date_start": "2025-01-01", "wage": 60000.0},
        {"id": 14, "employee_id": [201, "emp"], "date_start": "2023-01-01", "wage": 12000.0},
        {"id": 15, "employee_id": [201, "emp"], "date_start": "2025-06-01", "wage": 18000.0},
    ]
    repo = _make_real_warning_repo(monkeypatch, lambda _a, _m: mixed_rows)
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=MagicMock(), models=MagicMock())
    svc = WarningService(repo=repo, gateway=gw)
    # Must deterministically pick latest effective contract (2025-06-01, 18000 / 30 = 600.0)
    assert svc.get_employee_daily_wage(201) == 600.0

    # Ambiguous tie (same start date, no distinguishing id, different positive wages) -> block deduction
    ambiguous_rows = [
        {"employee_id": [201, "emp"], "date_start": "2025-01-01", "wage": 12000.0},
        {"employee_id": [201, "emp"], "date_start": "2025-01-01", "wage": 18000.0},
    ]
    repo_amb = _make_real_warning_repo(monkeypatch, lambda _a, _m: ambiguous_rows)
    svc_amb = WarningService(repo=repo_amb, gateway=gw)
    assert svc_amb.get_employee_daily_wage(201) == 0.0
    res_amb = svc_amb.dry_run_warning(
        employee_id=201,
        warning_level="second_warning",
        violation_description="غياب",
        has_deduction=True,
        deduction_days=1.0,
    )
    assert res_amb.is_valid is False

    # Contract read failure must block deduction while ExecutionStopped still propagates
    repo_err = _make_real_warning_repo(monkeypatch, lambda _a, _m: (_ for _ in ()).throw(ConnectionError("contract rpc down")))
    svc_err = WarningService(repo=repo_err, gateway=gw)
    res_err = svc_err.dry_run_warning(
        employee_id=201,
        warning_level="second_warning",
        violation_description="غياب",
        has_deduction=True,
        deduction_days=1.0,
    )
    assert res_err.is_valid is False

    def stop_rpc(_a, _m):
        raise ExecutionStopped("cancelled", "cancelled", False)

    repo_stop = _make_real_warning_repo(monkeypatch, stop_rpc)
    svc_stop = WarningService(repo=repo_stop, gateway=gw)
    with execution_scope(), pytest.raises(ExecutionStopped):
        svc_stop.dry_run_warning(employee_id=201, warning_level="second_warning", has_deduction=True, deduction_days=1.0)


@pytest.mark.parametrize(
    "change_mode",
    ["wage_dropped_below_ceiling", "wage_changed_within_ceiling", "contract_expired", "contract_unavailable"],
)
def test_p07_apply_revalidates_wage_and_blocks_changes_without_write_or_replay(change_mode, monkeypatch):
    contract_state = {"rows": [{"id": 601, "employee_id": [201, "emp"], "date_start": "2024-01-01", "wage": 30000.0}]}

    def contract_handler(_args, _m):
        val = contract_state["rows"]
        if isinstance(val, Exception):
            raise val
        return val

    repo = _make_real_warning_repo(monkeypatch, contract_handler)
    common, models = MagicMock(), MagicMock()
    common.authenticate.return_value = 9
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)
    svc = WarningService(repo=repo, gateway=gw)

    dry = svc.dry_run_warning(
        employee_id=201,
        warning_level="second_warning",
        violation_description="تأخر",
        has_deduction=True,
        deduction_amount=4000.0,
    )
    assert dry.is_valid is True
    assert dry.daily_wage == 1000.0
    assert dry.deduction_amount == 4000.0

    # Mutate contract/wage between dry_run and apply
    if change_mode == "wage_dropped_below_ceiling":
        contract_state["rows"] = [{"id": 601, "employee_id": [201, "emp"], "date_start": "2024-01-01", "wage": 3000.0}]
    elif change_mode == "wage_changed_within_ceiling":
        contract_state["rows"] = [{"id": 601, "employee_id": [201, "emp"], "date_start": "2024-01-01", "wage": 27000.0}]
    elif change_mode == "contract_expired":
        contract_state["rows"] = [{"id": 601, "employee_id": [201, "emp"], "date_start": "2020-01-01", "date_end": "2020-12-31", "wage": 30000.0}]
    else:
        contract_state["rows"] = []

    res = svc.apply_warning(dry.approval_token, "تأكيد")
    assert res.is_success is False
    assert res.execution_status == "failed"
    assert res.warning_letter_id is None
    assert res.html_path is None
    models.execute_kw.assert_not_called()

    # Token stays consumed even if wage reverts back to original 30000.0
    contract_state["rows"] = [{"id": 601, "employee_id": [201, "emp"], "date_start": "2024-01-01", "wage": 30000.0}]
    replay = svc.apply_warning(dry.approval_token, "تأكيد")
    assert replay.is_success is False
    models.execute_kw.assert_not_called()


def test_p07_execution_stopped_during_revalidation_and_unchanged_success(monkeypatch):
    from datetime import date

    contract_state = {"rows": [{"id": 601, "employee_id": [201, "emp"], "date_start": "2024-01-01", "wage": 30000.0}], "stop": False}

    def contract_handler(_args, _m):
        if contract_state["stop"]:
            raise ExecutionStopped("cancelled", "cancelled", False)
        return contract_state["rows"]

    repo = _make_real_warning_repo(monkeypatch, contract_handler)
    common, models = MagicMock(), MagicMock()
    common.authenticate.return_value = 9
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p", common=common, models=models)
    svc = WarningService(repo=repo, gateway=gw)

    # 1. ExecutionStopped during pre-dispatch revalidation -> propagates without write
    dry_stop = svc.dry_run_warning(employee_id=201, warning_level="second_warning", has_deduction=True, deduction_days=2.0)
    contract_state["stop"] = True
    with execution_scope(), pytest.raises(ExecutionStopped) as caught:
        svc.apply_warning(dry_stop.approval_token, "تأكيد")
    assert caught.value.write_dispatched is False
    models.execute_kw.assert_not_called()

    # 2. Unchanged contract/wage -> dispatches once and verifies
    contract_state["stop"] = False
    dry_ok = svc.dry_run_warning(employee_id=201, warning_level="second_warning", violation_description="غياب", has_deduction=True, deduction_days=2.0)
    today_iso = date.today().isoformat()
    models.execute_kw.side_effect = [
        9981,
        [{
            "id": 9981,
            "name": dry_ok.reference_code,
            "employee_id": [201, "emp"],
            "warning_type_id": [3, "type"],
            "date_sent": today_iso,
            "email_subject": f"{dry_ok.warning_title_ar} - {dry_ok.employee_name} ({dry_ok.reference_code})",
            "email_body": f"<p>{dry_ok.preview_body_ar.replace(chr(10), '<br/>')}</p>",
            "notes": f"المخالفة: {dry_ok.violation_description} | السند النظامي: {dry_ok.labor_law_article}",
            "state": "draft",
            "has_deduction": True,
            "deduction_amount": 2000.0,
            "deduction_date": today_iso,
            "company_id": [15, "شركة النخبة"],
        }],
    ]
    res_ok = svc.apply_warning(dry_ok.approval_token, "تأكيد")
    assert res_ok.is_success is True
    assert res_ok.readback_verified is True
    assert models.execute_kw.call_count == 2


@pytest.mark.parametrize(
    ("mode", "expected_verified", "expected_status"),
    [
        ("missing_email_body", None, "inconclusive"),
        ("none_email_body", None, "inconclusive"),
        ("empty_email_body", False, "failed"),
        ("false_email_body", False, "failed"),
        ("different_email_body", False, "failed"),
        ("missing_company_id", None, "inconclusive"),
        ("false_company_id", None, "inconclusive"),
        ("different_company_id", False, "failed"),
        ("reformatted_html_and_company_match", True, "success"),
    ],
)
def test_p08_essential_email_body_and_company_id_readback_enforcement(mode, expected_verified, expected_status, monkeypatch, tmp_path):
    from odoo_readonly_repository import OdooReadonlyRepository

    dispatched = []
    captured_vals = {}

    def parsed_single_request(self, host, handler, body, verbose=False):
        args, method = loads(body)
        if method == "authenticate":
            return (9,)
        if method == "execute_kw":
            model, rpc_method = args[3], args[4]
            if model == "hr.employee":
                return ([{
                    "id": 201,
                    "name": "عبدالله فهد السبيعي",
                    "identification_id": "1087654321",
                    "job_id": [15, "مدير مبيعات"],
                    "department_id": [25, "إدارة المبيعات"],
                    "country_id": [1, "Saudi Arabia"],
                    "company_id": [15, "شركة النخبة"],
                }],)
            if model == "warning.type":
                return ([{"id": 2, "name": WARNING_LEVELS["first_warning"]["title_ar"]}],)
            if model == "hr.version":
                return ([{"id": 601, "employee_id": [201, "emp"], "date_start": "2024-01-01", "wage": 15000.0}],)
            if model == "warning.letter" and rpc_method == "create":
                dispatched.append("create")
                captured_vals.update(args[5][0])
                return (9990,)
            if model == "warning.letter" and rpc_method == "read":
                dispatched.append("read")
                row = {
                    "id": 9990,
                    "name": captured_vals["name"],
                    "employee_id": [201, "emp"],
                    "warning_type_id": [captured_vals["warning_type_id"], "type"],
                    "date_sent": captured_vals["date_sent"],
                    "email_subject": captured_vals["email_subject"],
                    "email_body": f"<div>{captured_vals['email_body'].replace('<br/>', '<br>')}</div>",
                    "notes": captured_vals["notes"],
                    "state": "draft",
                    "has_deduction": False,
                    "company_id": [15, "شركة النخبة"],
                }
                if mode == "missing_email_body":
                    del row["email_body"]
                elif mode == "none_email_body":
                    row["email_body"] = None
                elif mode == "empty_email_body":
                    row["email_body"] = ""
                elif mode == "false_email_body":
                    row["email_body"] = False
                elif mode == "different_email_body":
                    row["email_body"] = "<p>نص مختلف</p>"
                elif mode == "missing_company_id":
                    del row["company_id"]
                elif mode == "false_company_id":
                    row["company_id"] = False
                elif mode == "different_company_id":
                    row["company_id"] = [99, "شركة أخرى"]
                return ([row],)
        raise AssertionError(f"Unexpected RPC {method} {args}")

    _allow_synthetic_rpc_host(monkeypatch)
    monkeypatch.setattr(SafeTransport, "single_request", parsed_single_request)

    # active_company is None (unscoped repo), while employee record in repo carries company_id=[15, ...]
    repo = OdooReadonlyRepository(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", api_key="p")
    gw = OdooWarningWriteGateway(url="https://rpc.invalid", db=ALLOWED_TEST_DB, username="u", password="p")
    svc = WarningService(repo=repo, gateway=gw)
    dry = svc.dry_run_warning(employee_id=201, warning_level="first_warning", violation_description="تأخر")
    assert dry.is_valid is True

    res = svc.apply_warning(dry.approval_token, "تأكيد")
    assert dispatched == ["create", "read"]
    assert res.readback_verified is expected_verified
    assert res.execution_status == expected_status
    if expected_verified is True:
        assert res.is_success is True
        assert res.html_path is not None and os.path.exists(res.html_path)
    else:
        assert res.is_success is False
        assert res.html_path is None
        assert res.pdf_path is None
        assert not (list((tmp_path / "warnings_out").glob("*")) if (tmp_path / "warnings_out").exists() else [])
