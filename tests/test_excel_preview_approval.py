import hashlib
import json
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import approval_schema
import dry_run_report
import web_service
from api.routers import audit, excel
from odoo_config_manager import OdooExecutionScope


@pytest.fixture
def excel_http(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    source = output / "fixture.xlsx"
    source.write_bytes(b"synthetic approval workbook")
    monkeypatch.setattr(web_service, "OUTPUT_ROOT", output)
    monkeypatch.setenv("WRITE_API_TOKEN", "fixture-operator-review")
    gateway = Mock(side_effect=AssertionError("A mismatched preview must not construct the gateway"))
    monkeypatch.setattr(excel, "_get_write_gateway_cls", gateway)
    monkeypatch.setattr(audit, "_get_write_gateway_cls", gateway)
    scope = OdooExecutionScope("default", {"url": "https://fixture.invalid", "db": "fixture",
                                          "username": "fixture", "api_key": "synthetic"}, 7)
    monkeypatch.setattr("odoo_config_manager.resolve_odoo_connection", lambda *_: scope)
    monkeypatch.setattr(excel, "verified_odoo_scope", lambda *_: scope)
    monkeypatch.setattr(audit, "_get_upload_dir", lambda: output)
    monkeypatch.setattr(excel, "_get_upload_dir", lambda: output)
    monkeypatch.setattr(audit, "CompanyScopedReadonlyRepository",
                        lambda *a, **kw: Mock(**{"get_default_company.return_value": {"id": 7}}))
    client = TestClient(web_service.app, headers={"X-API-Key": "fixture-operator-review"})

    from tests.conftest import signed_audit_fixture

    monkeypatch.setattr("odoo_agent_tools._get_repository", lambda: Mock(get_company_ids=lambda: [7]))
    _, binding, _ = signed_audit_fixture(client, scope=scope)
    service = Mock()
    service.get_operation.return_value = {**binding, "operation_type": "file_upload"}
    monkeypatch.setattr("agent_events_service.get_events_service", lambda: service)

    def preview(folder="shared_first", *, legacy=False):
        report = {"header": {
            "run_id": "shared", "source_hash": hashlib.sha256(source.read_bytes()).hexdigest(),
            "source_file_name": source.name, "target_company_id": 7,
            "upload_operation_id": "op_fixture", "upload_chat_id": "web_upload_fixture",
            "upload_source_file": source.name, "odoo_connection_identity": scope.identity,
        }, "rows": [{"excel_row_number": 3, "final_status": "accepted", "row_hash": "row",
                    "resolved_ids": {"company_id": 7}, "fields": {"name": {"value": "Fixture A"}}}]}
        parent = output / folder
        if legacy:
            parent.mkdir()
            report_file = parent / "dry_run_report.json"
            report_file.write_text(json.dumps(report), encoding="utf-8")
        else:
            report_file = dry_run_report.write_report_files(report, parent)["json"]
        response = client.get(f"/api/runs/{folder}")
        assert response.status_code == 200, response.text
        return report_file, response.json().get("preview_hash")

    def approve(report, presented):
        return client.post("/api/approve", json={"report_path": str(report), "preview_hash": presented,
                                                "rows": [3], "input_path": str(source), "approved_by": "fixture"})

    return client, source, gateway, preview, approve


@pytest.mark.parametrize("route", ["separate", "quick", "agent"])
@pytest.mark.parametrize("change", ["report", "new_seal", "wrong_preview", "legacy"])
def test_http_rejects_report_other_than_displayed(excel_http, route, change):
    client, _, gateway, preview, approve = excel_http
    report, presented = preview(legacy=change == "legacy")
    if change in ("report", "new_seal"):
        data = json.loads(report.read_text(encoding="utf-8"))
        data["rows"][0]["fields"]["name"]["value"] = "Fixture B"
        if change == "new_seal":
            data["preview_hash"] = approval_schema.approval_report_hash({
                key: value for key, value in data.items() if key != "preview_hash"
            })
        report.write_text(json.dumps(data), encoding="utf-8")
    elif change == "wrong_preview":
        _, presented = preview("shared_second")
    if route == "separate":
        response = approve(report, presented)
    elif route == "quick":
        response = client.post("/api/approve-and-execute",
                               json={"run_id": report.parent.name, "preview_hash": presented})
    else:
        response = client.post("/api/agents/approve",
                               json={"chat_id": "web_upload_fixture", "operation_id": "op_fixture",
                                     "report_folder": report.parent.name, "preview_hash": presented})
    assert response.status_code == 409, response.text
    assert not (report.parent / "approval.json").exists()
    assert not (report.parent / ".approval-execution").exists()
    gateway.assert_not_called()


def test_persisted_displayed_report_issues_approval_for_exact_snapshot(excel_http):
    _, _, gateway, preview, approve = excel_http
    report, presented = preview()
    stored = json.loads(report.read_text(encoding="utf-8"))
    assert presented == stored["preview_hash"]
    response = approve(report, presented)
    assert response.status_code == 200, response.text
    assert response.json()["approval"]["report_hash"] == approval_schema.approval_report_hash(stored)
    gateway.assert_not_called()


def test_http_write_rejects_resealed_report_after_explicit_approval(excel_http):
    client, source, gateway, preview, approve = excel_http
    report, presented = preview()
    assert approve(report, presented).status_code == 200
    changed = json.loads(report.read_text(encoding="utf-8"))
    changed["rows"][0]["fields"]["name"]["value"] = "Fixture B"
    if "preview_hash" in changed:
        changed.pop("preview_hash")
        changed["preview_hash"] = approval_schema.approval_report_hash(changed)
    report.write_text(json.dumps(changed), encoding="utf-8")
    response = client.post("/api/write", json={"input_path": str(source), "report_path": str(report),
                           "approval_path": str(report.parent / "approval.json"), "company_id": 7})
    assert response.status_code == 400, response.text
    assert "لا يتطابق مع التقرير" in response.json()["detail"]
    assert not (report.parent / ".approval-execution").exists()
    gateway.assert_not_called()


def test_quick_approval_uses_exact_folder_when_source_was_previewed_twice(excel_http):
    client, _, gateway, preview, _ = excel_http
    first, proof_a = preview()
    second, proof_b = preview("shared_second")
    assert proof_a and proof_b and proof_a != proof_b
    result = client.post("/api/approve-and-execute", json={"run_id": "shared", "preview_hash": proof_a})
    assert result.status_code == 409
    assert not (first.parent / "approval.json").exists()
    assert not (second.parent / "approval.json").exists()
    gateway.assert_not_called()
