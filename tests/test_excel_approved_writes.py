import hashlib
import json
from http.client import RemoteDisconnected
from unittest.mock import Mock
from xmlrpc.client import Fault, SafeTransport, loads

import pytest
from fastapi import HTTPException

import writer
from api.routers import audit
from approval_schema import new_approval_timestamps
from odoo_config_manager import OdooExecutionScope
from odoo_write_gateway import ALLOWED_WRITE_DBS, EnvironmentGuardError


CONFIG = {"url": "https://synthetic.invalid", "db": sorted(ALLOWED_WRITE_DBS)[0],
          "username": "operator", "api_key": "synthetic"}
SCOPE = OdooExecutionScope("default", CONFIG, 7)


class Repository:
    approval_connection_identity = SCOPE.identity
    company_id = 7

    def __init__(self):
        self.jobs = []
        self.departments = []
        self.stages = [{"id": 501, "name": "First Interview"}]

    def get_default_company(self):
        return {"id": 7, "name": "Example"}

    def get_session_info(self):
        return {"odoo_url": CONFIG["url"], "odoo_db": CONFIG["db"], "uid": 1}

    def get_employees(self):
        return []

    def get_live_reference_snapshot(self):
        return {"companies": [self.get_default_company()], "departments": self.departments, "jobs": self.jobs}

    def get_jobs(self, *args):
        return self.jobs

    def get_departments(self, *args):
        return self.departments

    def get_companies(self):
        return [self.get_default_company()]

    def get_recruitment_stages(self):
        return self.stages

    def get_employee(self, employee_id):
        return {"id": employee_id, "company_id": [7, "Example"]}


class Gateway:
    def __init__(self, errors=None):
        self.calls = []
        self.errors = errors or {}

    def create_record(self, model, values):
        self.calls.append((model, dict(values)))
        if error := self.errors.get(len(self.calls)):
            raise error
        return 900 + len(self.calls)

    def create_employee(self, values):
        return self.create_record("hr.employee", values)

    def read_record(self, model, record_id, fields):
        stored_model, values = self.calls[record_id - 901]
        assert model == stored_model
        return {"id": record_id, **values}


def row(domain, number, resolved=None, **fields):
    return {"domain": domain, "sheet_name": domain, "excel_row_number": number,
            "row_hash": f"row-{number}", "final_status": "accepted", "reasons": [],
            "display_name": fields.get("name", ""), "resolved_ids": resolved or {},
            "fields": {name: {"value": value} for name, value in fields.items()}}


@pytest.fixture
def import_http(tmp_path, monkeypatch):
    repo = Repository()
    source = tmp_path / "workbook.xlsx"
    source.write_bytes(b"synthetic workbook bytes")
    report_file = tmp_path / "dry_run_report.json"
    events = Mock()
    events.get_operation.return_value = {"status": "waiting_approval"}
    monkeypatch.setattr(audit, "_get_upload_dir", lambda: tmp_path)
    monkeypatch.setattr(audit, "CompanyScopedReadonlyRepository", lambda *a, **kw: repo)
    monkeypatch.setattr("odoo_config_manager.get_active_odoo_config", lambda: CONFIG)
    from tests.conftest import signed_audit_fixture

    owned_request, binding, _ = signed_audit_fixture()
    events.get_operation.return_value.update(binding, operation_type="file_upload")

    def invoke(rows, gateway, template="recruitment", preview=None):
        report = {"header": {"run_id": "demo", "template_type": template,
                             "upload_operation_id": "op_demo", "upload_chat_id": "web_upload_demo",
                             "odoo_connection_identity": SCOPE.identity, "target_company_id": 7,
                             "upload_source_file": source.name,
                             "source_hash": hashlib.sha256(source.read_bytes()).hexdigest()},
                  "summary": {}, "rows": rows}
        if preview is not None:
            prepare = getattr(writer, "prepare_excel_writes", None)
            if prepare:
                prepare(report, repo, 7)
            preview()
        from approval_schema import bind_excel_preview

        bind_excel_preview(report)
        report_file.write_text(json.dumps(report), encoding="utf-8")
        monkeypatch.setattr(audit, "_get_write_gateway_cls", lambda: lambda *a, **kw: gateway)
        payload = audit.AgentApprovalApiRequest(chat_id="web_upload_demo", operation_id="op_demo",
                                                preview_hash=report["preview_hash"])
        return audit._execute_excel_approval(payload, report_file, events, owned_request)

    return invoke, repo, events


@pytest.mark.parametrize("domain", ["recruitment", "employee", "master"])
def test_old_preview_never_sends_implicit_writes(import_http, domain):
    invoke, _, _ = import_http
    gateway = Gateway()
    rows = [row(domain if domain != "master" else "employee", 3, name="Fixture A",
                company="Other company", job="New job", job_title="New job", department="New department")]
    with pytest.raises(HTTPException) as exc:
        invoke(rows, gateway, template=domain)
    assert exc.value.status_code == 409
    assert gateway.calls == []


def test_recruitment_uses_exact_approved_stage_and_job(import_http):
    invoke, repo, _ = import_http
    repo.jobs = [{"id": 61, "name": "Engineer", "company_id": [7, "Example"]}]
    gateway = Gateway()
    item = row("recruitment", 3, resolved={"job_id": 61}, name="Fixture A", job="Engineer", status="مقابلة أولى")
    result = invoke([item], gateway, preview=lambda: None)
    assert item["approved_writes"][0]["values"]["stage_id"] == 501
    assert result["status"] == "success"
    assert gateway.calls == [("hr.applicant", {
        "partner_name": "Fixture A", "company_id": 7, "job_id": 61, "stage_id": 501,
    })]


@pytest.mark.parametrize("changed", ["job", "department", "stage", "planned_job", "renamed_job"])
def test_changed_references_reject_whole_preview_before_any_write(import_http, changed):
    invoke, repo, _ = import_http
    repo.jobs = [] if changed == "planned_job" else [{"id": 61, "name": "Engineer", "company_id": [7, "Example"]}]
    repo.departments = [{"id": 16, "name": "Research", "company_id": [7, "Example"]}]
    gateway = Gateway()
    item = row("recruitment", 3, name="Fixture A", job="Engineer", dept="Research", status="مقابلة أولى")

    def change():
        if changed in ("job", "planned_job"):
            repo.jobs = [{"id": 62, "name": "Engineer", "company_id": [7, "Example"]}]
        elif changed == "department":
            repo.departments = [{"id": 16, "name": "Research", "company_id": [8, "Other"]}]
        elif changed == "renamed_job":
            repo.jobs = [{"id": 61, "name": "Different position", "company_id": [7, "Example"]}]
        else:
            repo.stages = [{"id": 502, "name": "First Interview"}]

    with pytest.raises(HTTPException) as exc:
        invoke([item], gateway, preview=change)
    assert exc.value.status_code == 409
    assert gateway.calls == []


def test_unknown_explicit_stage_does_not_fall_back_to_a_number(import_http):
    invoke, _, _ = import_http
    gateway = Gateway()
    item = row("recruitment", 3, name="Fixture A", job="Engineer", status="Absent stage")
    result = invoke([item], gateway, preview=lambda: None)
    assert item["final_status"] == "rejected"
    assert result["status"] == "error"
    assert gateway.calls == []


@pytest.mark.parametrize(
    ("error", "status", "expected_calls"),
    [(TimeoutError("reply lost"), "inconclusive", 2),
     (RemoteDisconnected("reply lost"), "inconclusive", 2),
     (Fault(1, "server rejected"), "partial", 3),
     (EnvironmentGuardError("rejected before dispatch"), "partial", 3)],
)
def test_dependent_recruitment_loss_stops_or_skips_and_preserves_confirmed_writes(import_http, error, status, expected_calls):
    invoke, repo, events = import_http
    repo.jobs = [{"id": 61, "name": "Existing", "company_id": [7, "Example"]}]
    gateway = Gateway({2: error})
    rows = [row("recruitment", 3, name="Fixture A", job="Existing"),
            row("recruitment", 4, name="Fixture B", job="New job"),
            row("recruitment", 5, name="Fixture C", job="Existing")]
    result = invoke(rows, gateway, preview=lambda: None)
    assert result["status"] == status
    assert len(gateway.calls) == expected_calls
    assert gateway.calls[1] == ("hr.job", {"name": "New job", "company_id": 7})
    assert all(values.get("partner_name") != "Fixture B" for _, values in gateway.calls)
    assert result["created_items"][0]["id"] == 901
    expected_issue = "rejected" if isinstance(error, Fault) else (
        "not_sent" if isinstance(error, EnvironmentGuardError) else "inconclusive"
    )
    assert result["write_issues"][0]["status"] == expected_issue
    if status == "inconclusive":
        assert result["created_count"] == 1 and result["uncertain_count"] == 1
        assert any(call.kwargs.get("metadata", {}).get("items") == result["created_items"]
                   for call in events.emit_event.call_args_list)


@pytest.mark.parametrize("template", ["employee", "master"])
def test_department_loss_preserves_completed_job_and_stops_dependent_employee(import_http, template):
    invoke, _, _ = import_http
    gateway = Gateway({2: TimeoutError("synthetic lost department reply")})
    rows = [row("employee", 3, name="Fixture A", department="New department", job_title="Engineer"),
            row("employee", 4, name="Fixture B", department="New department", job_title="Engineer")]
    result = invoke(rows, gateway, template=template, preview=lambda: None)
    assert result["status"] == "inconclusive"
    assert [model for model, _ in gateway.calls] == ["hr.job", "hr.department"]
    assert [item["id"] for item in result["created_items"]] == [901]
    assert result["created_count"] == 0 and result["confirmed_write_count"] == 1
    assert result["write_issues"] == [{"row": 3, "model": "hr.department", "status": "inconclusive"}]


def test_confirmed_dependency_without_completed_row_is_partial(import_http):
    invoke, _, _ = import_http
    gateway = Gateway({2: Fault(1, "applicant rejected")})
    result = invoke([row("recruitment", 3, name="Fixture A", job="New job")], gateway, preview=lambda: None)
    assert result["status"] == "partial"
    assert result["created_count"] == 0 and result["confirmed_write_count"] == 1
    assert result["created_items"][0]["model"] == "hr.job"
    assert result["write_issues"][0]["status"] == "rejected"


def test_master_executes_explicit_company_and_department_then_links_approved_employee(import_http):
    invoke, _, _ = import_http
    gateway = Gateway()
    rows = [row("company", 3, name_ar="New company"),
            row("employee", 4, name="Fixture A", department="New department", job_title="Engineer"),
            row("contract", 5, resolved={"employee_match_id": "pending_emp_row-4"},
                emp_name="Fixture A", wage="100", start_date="2026-01-01")]
    result = invoke(rows, gateway, template="master", preview=lambda: None)
    assert result["status"] == "success"
    assert [name for name, _ in gateway.calls] == ["res.company", "hr.job", "hr.department", "hr.employee", "hr.contract"]
    assert gateway.calls[3][1]["company_id"] == 7
    assert gateway.calls[3][1]["department_id"] == 903
    assert gateway.calls[4][1]["employee_id"] == 904


@pytest.mark.parametrize("missing", [True, False])
def test_master_never_substitutes_missing_employee_reference(import_http, missing):
    invoke, repo, _ = import_http
    gateway = Gateway()
    resolved = {} if missing else {"employee_match_id": 42}
    item = row("contract", 3, resolved=resolved, emp_name="Fixture A", wage="100")

    def preview():
        repo.get_employee = lambda _: None

    if missing:
        assert invoke([item], gateway, template="master", preview=preview)["status"] == "error"
    else:
        with pytest.raises(HTTPException) as exc:
            invoke([item], gateway, template="master", preview=preview)
        assert exc.value.status_code == 409
    assert gateway.calls == []


@pytest.fixture
def legacy_writer(tmp_path, monkeypatch):
    from tests.test_writer import FakeGateway, FakeRepository, FakeValidator, parsed_row, h, DESTINATION, IDENTITY, IDS

    source = tmp_path / "workbook.xlsx"
    source.write_bytes(b"synthetic workbook bytes")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    report = tmp_path / "dry_run_report.json"
    approval = tmp_path / "approval.json"
    output = tmp_path / "results"
    header = {"run_id": "demo", "source_hash": digest, "odoo_connection_identity": IDENTITY,
              "target_company_id": 15, "odoo_url": DESTINATION["url"], "odoo_db": DESTINATION["db"], "uid": 1}
    rows = [parsed_row(2, h("a")), parsed_row(3, h("b"))]
    approval.write_text(json.dumps({
        "run_id": "demo", "source_hash": digest, "source_file_name": source.name,
        "approved_by": "test-operator", "approved_row_hashes": [r["row_hash"] for r in rows],
        **new_approval_timestamps(),
    }), encoding="utf-8")
    parsed = {"run_id": "demo", "source_hash": digest, "rows": rows}

    def save(*, bind=True):
        data = {"header": header, "rows": [
            {**r, "resolved_ids": IDS, "final_status": "accepted"} for r in rows
        ]}
        report.write_text(json.dumps(data), encoding="utf-8")
        if bind:
            approval_data = json.loads(approval.read_text(encoding="utf-8"))
            approval_data["report_hash"] = hashlib.sha256(
                json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            approval.write_text(json.dumps(approval_data), encoding="utf-8")

    def apply(gateway, company_id=15, *, bind=True):
        save(bind=bind)
        return writer.run_writer(source, report, approval, output, FakeRepository(), gateway, company_id,
                                 parse_fn=lambda _: parsed, validator_factory=lambda _: FakeValidator())

    return header, FakeGateway, apply, parsed, save, (source, report, approval, output)


@pytest.mark.parametrize("changed", ["target_company_id", "odoo_connection_identity", "account", "company"])
def test_standalone_writer_requires_complete_destination_binding(legacy_writer, changed):
    header, factory, apply, *_ = legacy_writer
    gateway = factory()
    if changed in header:
        del header[changed]
    elif changed == "account":
        original_info = gateway.get_session_info()
        gateway.get_session_info = lambda: {**original_info, "login": "different", "uid": 2}
    with pytest.raises(writer.WriterAbort) as exc:
        apply(gateway, company_id=16 if changed == "company" else 15)
    assert exc.value.code == writer.ABORT_ENVIRONMENT_MISMATCH
    assert gateway.create_calls == []


def test_approved_report_cannot_be_replaced_even_when_source_and_rows_match(legacy_writer):
    header, factory, apply, _, save, _ = legacy_writer
    save()
    header["version"] = "replaced preview"
    gateway = factory()
    with pytest.raises(writer.WriterAbort) as exc:
        apply(gateway, bind=False)
    assert exc.value.code == writer.ABORT_APPROVAL_REPORT_MISMATCH
    assert gateway.create_calls == []


def test_real_master_preview_binds_pending_employee_by_approved_row(tmp_path):
    from openpyxl import Workbook
    from dry_run_report import build_full_report

    workbook = Workbook()
    employees = workbook.active
    employees.title = "2_Employees"
    employees.append(["name", "company", "department", "job_title"])
    employees.append(["Fixture Engineer", "Example", "Research", "Engineer"])
    contracts = workbook.create_sheet("3_Contracts")
    contracts.append(["emp_id", "emp_name", "contract_type", "start_date", "wage", "probation_days"])
    contracts.append(["1000000000", "Fixture Engineer", "fixed", "2026-01-01", 150, 60])
    source = tmp_path / "master_onboarding.xlsx"
    workbook.save(source)

    repo = Repository()
    report = build_full_report(source, repo)
    employees, contracts = report["rows"]
    assert employees["final_status"] == contracts["final_status"] == "accepted"
    assert report["header"]["odoo_connection_identity"] == SCOPE.identity
    assert contracts["approved_writes"][0]["values"]["employee_id"] == {
        "step": employees["approved_writes"][-1]["id"],
    }
    gateway = Gateway()
    result = writer.execute_master_onboarding_sheets(source, report["rows"], repo, gateway, 7)
    assert result["created_count"] == 2 and result["failed_count"] == 0
    assert len(result["created_items"]) == 4
    assert gateway.calls[-1][1]["employee_id"] == 903


def test_cli_write_transport_sends_at_most_once_when_reply_is_lost(legacy_writer, monkeypatch):
    from tests.test_writer import FakeRepository, FakeValidator
    from odoo_write_gateway import OdooWriteGateway

    header, _, _, parsed, save, paths = legacy_writer
    header.update(odoo_connection_identity=SCOPE.identity, odoo_db=CONFIG["db"], odoo_url=CONFIG["url"])
    save()
    repo = FakeRepository()
    repo.approval_connection_identity = SCOPE.identity
    repo.get_session_info = lambda: {"uid": 1, "odoo_db": CONFIG["db"], "odoo_url": CONFIG["url"]}
    monkeypatch.setattr("odoo_readonly_repository.CompanyScopedReadonlyRepository", lambda *_a, **_kw: repo)
    monkeypatch.setattr("odoo_readonly_repository.OdooReadonlyRepository", lambda: repo)
    monkeypatch.setattr("parser.parse_xlsx", lambda _: parsed)
    monkeypatch.setattr("validator.Validator", lambda _: FakeValidator())
    for name, key in (("ODOO_URL", "url"), ("ODOO_DB", "db"), ("ODOO_USERNAME", "username"), ("ODOO_API_KEY", "api_key")):
        monkeypatch.setenv(name, CONFIG[key])

    calls = []

    def single_request(self, host, handler, body, verbose=False):
        args, method = loads(body)
        if method == "authenticate":
            return (1,)
        if method == "version":
            return ({"server_version": "synthetic"},)
        assert args[3:5] == ("hr.employee", "create")
        calls.append((args[3], args[4]))
        raise RemoteDisconnected("synthetic lost reply")

    monkeypatch.setattr(SafeTransport, "single_request", single_request)
    assert writer.main([arg for key, path in zip(
        ("--input", "--report", "--approval", "--output-dir", "--company-id"),
        (*paths, 15), strict=True,
    ) for arg in (key, str(path))]) == 1
    assert calls == [("hr.employee", "create")]
    records = [json.loads(line) for line in next(paths[-1].glob("writer_results_*.jsonl")).read_text(encoding="utf-8").splitlines()]
    assert records[-1]["status_counts"] == {"outcome_uncertain": 1, "not_attempted": 1}
