import os
import json
import tempfile
import unittest
import uuid
import shutil
from pathlib import Path
from unittest.mock import patch, MagicMock

from fastapi.testclient import TestClient
from openpyxl import Workbook

from approval_schema import new_approval_timestamps
from web_service import app
import parser


HEADERS = ["name", "work_email", "work_phone", "mobile_phone", "job_title", "company", "department", "job", "hiring_date"]


def create_sample_xlsx(path: Path):
    wb = Workbook()
    ws = wb.active
    ws.title = "Employees"
    ws.append(HEADERS)
    ws.append(["سارة الغامدي", "sara@example.com", "", "0501112233", "مهندس", "شركة النخبة الذكية للتقنية", "تقنية المعلومات", "مهندس برمجيات", "2026-10-06"])
    wb.save(path)


class WebServiceTests(unittest.TestCase):

    def setUp(self):
        self._orig_token = os.environ.get("WRITE_API_TOKEN")
        os.environ["WRITE_API_TOKEN"] = "unit-test-write-token"
        self.client = TestClient(app)
        self.tmpdir = Path("output") / f"test_tmp_{uuid.uuid4().hex[:8]}"
        self.tmpdir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        if self._orig_token is not None:
            os.environ["WRITE_API_TOKEN"] = self._orig_token
        else:
            os.environ.pop("WRITE_API_TOKEN", None)
        if hasattr(self, "tmpdir") and self.tmpdir.exists():
            shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_get_root_returns_html(self):
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn("بوابة أتمتة إدخال الموظفين في Odoo", response.text)

    def test_get_guide_returns_html(self):
        response = self.client.get("/guide")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn("دليل تشغيل استيراد الموظفين", response.text)

    def test_get_status_returns_json(self):
        response = self.client.get("/status")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "online")
        self.assertIn("odoo", data)
        self.assertIn("telegram", data)

    def test_get_runs_returns_list(self):
        response = self.client.get("/runs", headers={"X-API-Key": "unit-test-write-token"})
        self.assertEqual(response.status_code, 200)
        self.assertIsInstance(response.json(), list)

    def test_upload_endpoint_saves_file(self):
        xlsx_path = self.tmpdir / "upload_test.xlsx"
        create_sample_xlsx(xlsx_path)

        with open(xlsx_path, "rb") as f:
            res = self.client.post("/upload", files={"file": ("upload_test.xlsx", f, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "uploaded")
        self.assertTrue(Path(data["file_path"]).exists())
        self.assertGreater(data["size_bytes"], 0)

    def test_upload_endpoint_rejects_oversized_file(self):
        xlsx_path = self.tmpdir / "oversized.xlsx"
        create_sample_xlsx(xlsx_path)

        with patch.object(parser, "MAX_FILE_SIZE_BYTES", 10):
            with open(xlsx_path, "rb") as f:
                res = self.client.post("/upload", files={"file": ("oversized.xlsx", f, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
            self.assertEqual(res.status_code, 413)
            self.assertIn("يتجاوز الحد الأقصى", res.json()["detail"])

    def test_dry_run_rejects_non_xlsx(self):
        txt_file = self.tmpdir / "test.txt"
        txt_file.write_text("dummy")
        with open(txt_file, "rb") as f:
            response = self.client.post("/dry-run", files={"file": ("test.txt", f, "text/plain")})
        self.assertEqual(response.status_code, 400)
        self.assertIn("Excel", response.json()["detail"])

    @patch("dry_run_report.OdooReadonlyRepository")
    def test_dry_run_and_approval_flow(self, mock_repo_cls):
        mock_repo = MagicMock()
        mock_repo.get_session_info.return_value = {
            "odoo_url": "https://example.odoo.com",
            "odoo_db": "test_db",
            "uid": 1,
            "server_version": "19.0",
        }
        mock_repo.get_live_reference_snapshot.return_value = {
            "companies": [{"id": 15, "name": "شركة النخبة الذكية للتقنية", "active": True}],
            "departments": [{"id": 8, "name": "تقنية المعلومات", "complete_name": "تقنية المعلومات", "company_id": [15, "شركة النخبة الذكية للتقنية"], "active": True}],
            "jobs": [{"id": 22, "name": "مهندس برمجيات", "company_id": [15, "شركة النخبة الذكية للتقنية"], "active": True}],
        }
        mock_repo.search_employees_by_keys.return_value = []
        mock_repo_cls.return_value = mock_repo

        xlsx_path = self.tmpdir / "test_import.xlsx"
        create_sample_xlsx(xlsx_path)

        with open(xlsx_path, "rb") as f:
            dry_run_res = self.client.post(
                "/dry-run",
                headers={"X-API-Key": "unit-test-write-token"},
                files={"file": ("test_import.xlsx", f, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )

        self.assertEqual(dry_run_res.status_code, 200)
        report_data = dry_run_res.json()
        self.assertEqual(report_data["summary"]["row_count"], 1)
        self.assertEqual(report_data["rows"][0]["final_status"], "accepted")
        self.assertEqual(report_data["rows"][0]["display_name"], "سارة الغامدي")
        self.assertEqual(report_data["rows"][0]["display_hiring_date"], "2026-10-06")

        report_file_path = report_data["report_path"]
        input_file_path = report_data["input_path"]
        run_id = report_data["header"]["run_id"]

        # Test GET /dry-run/{run_id} (Section 3)
        get_res = self.client.get(f"/dry-run/{run_id}", headers={"X-API-Key": "unit-test-write-token"})
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(get_res.json()["run_id"], run_id)

        # Test POST /approve (Section 3)
        approval_res = self.client.post(
            "/approve",
            headers={"X-API-Key": "unit-test-write-token"},
            json={
                "report_path": report_file_path,
                "preview_hash": report_data["preview_hash"],
                "input_path": input_file_path,
                "approved_by": "خالد",
                "rows": [2],
            },
        )
        self.assertEqual(approval_res.status_code, 200)
        app_json = approval_res.json()
        self.assertEqual(app_json["status"], "success")
        self.assertEqual(app_json["approved_count"], 1)
        self.assertTrue(Path(app_json["approval_path"]).exists())

    def test_approve_rejects_unaccepted_row(self):
        fake_report = {
            "header": {"run_id": "r1", "source_hash": "h1"},
            "rows": [
                {"excel_row_number": 2, "final_status": "rejected", "row_hash": "hash2"},
            ],
        }
        from approval_schema import bind_excel_preview

        bind_excel_preview(fake_report)
        rep_file = self.tmpdir / "dry_run_report.json"
        rep_file.write_text(json.dumps(fake_report), encoding="utf-8")

        response = self.client.post(
            "/approve",
            headers={"X-API-Key": "unit-test-write-token"},
            json={
                "report_path": str(rep_file),
                "preview_hash": fake_report["preview_hash"],
                "input_path": "dummy.xlsx",
                "approved_by": "خالد",
                "rows": [2],
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("لا يمكن اعتماد صفوف مرفوضة", response.json()["detail"])

    # Acceptance Test 3.2.1: /write rejects without valid auth token
    def test_write_rejects_without_auth_token(self):
        res = self.client.post(
            "/write",
            json={"run_id": "dummy_run"},
        )
        self.assertEqual(res.status_code, 401)
        self.assertIn("غير مصرّح", res.json()["detail"])

    # Acceptance Test 3.2.2: /write rejects if not preceded by /approve for same run_id
    def test_write_rejects_without_prior_approval(self):
        res = self.client.post(
            "/write",
            headers={"X-API-Key": "unit-test-write-token"},
            json={"run_id": "non_existent_run"},
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("توقف الأمان", res.json()["detail"])

    # Acceptance Test 3.2.3: /write invokes run_writer() with exact signature
    @patch("writer.run_writer")
    @patch("web_service.OdooWriteGateway")
    @patch("odoo_agent_tools._get_repository")
    def test_write_calls_run_writer_with_exact_signature(self, mock_repo, mock_gw, mock_writer):
        mock_writer.return_value = {
            "footer": {"status_counts": {"created": 1, "failed": 0, "skipped": 0}},
            "rows": [{"status": "created", "odoo_id": 999, "name": "سارة"}],
            "results_path": "output/test.jsonl",
        }

        import hashlib

        from approval_schema import approval_report_hash, bind_excel_preview
        from odoo_config_manager import resolve_odoo_connection

        config = {"url": "https://odoo.invalid", "db": "fixture", "username": "fixture", "api_key": "fixture"}
        self.enterContext(patch("odoo_config_manager.get_active_odoo_config", return_value=config))
        mock_repo.return_value.get_company_ids.return_value = [15]
        inp_p = self.tmpdir / "test.xlsx"
        create_sample_xlsx(inp_p)
        source_hash = hashlib.sha256(inp_p.read_bytes()).hexdigest()
        scope = resolve_odoo_connection("default")

        report_data = {
            "header": {"run_id": "run_test_1", "source_hash": source_hash, "source_file_name": "test.xlsx",
                       "target_company_id": 15, "odoo_connection_identity": scope.identity},
            "rows": [{"excel_row_number": 2, "final_status": "accepted", "row_hash": "rowhash2"}],
        }
        bind_excel_preview(report_data)
        approval_data = {
            "run_id": "run_test_1",
            "source_hash": source_hash,
            "report_hash": approval_report_hash(report_data),
            "source_file_name": "test.xlsx",
            "approved_by": "خالد",
            **new_approval_timestamps(),
            "approved_row_hashes": ["rowhash2"],
        }
        rep_p = self.tmpdir / "dry_run_report.json"
        app_p = self.tmpdir / "approval.json"
        rep_p.write_text(json.dumps(report_data), encoding="utf-8")
        app_p.write_text(json.dumps(approval_data), encoding="utf-8")

        res = self.client.post(
            "/write",
            headers={"X-API-Key": "unit-test-write-token"},
            json={
                "input_path": str(inp_p),
                "report_path": str(rep_p),
                "approval_path": str(app_p),
                "company_id": 15,
                "max_rows": 5,
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        mock_writer.assert_called_once()
        args, kwargs = mock_writer.call_args
        self.assertEqual(Path(args[0]).resolve(), inp_p.resolve())
        self.assertEqual(Path(args[1]).resolve(), rep_p.resolve())
        self.assertEqual(Path(args[2]).resolve(), app_p.resolve())
        self.assertEqual(args[4].company_id, 15)
        self.assertIs(args[5], mock_gw.return_value)
        self.assertEqual(kwargs["company_id"], 15)
        self.assertEqual(kwargs["max_rows"], 5)

    # Acceptance Test 3.2.4: /write/{run_id}/stream reads lines as SSE
    def test_write_stream_reads_lines(self):
        from unittest.mock import Mock
        run_id = "stream_run_123"
        out_folder = Path("output") / f"{run_id}_20261005"
        out_folder.mkdir(parents=True, exist_ok=True)
        results_file = out_folder / f"writer_results_{run_id}.jsonl"
        from tests.conftest import signed_audit_fixture
        from dataclasses import replace
        from odoo_config_manager import resolve_odoo_connection

        scope = replace(resolve_odoo_connection("default"), company_id=7)
        _, binding, _ = signed_audit_fixture(self.client, scope=scope)
        with patch("odoo_agent_tools._get_repository", return_value=Mock(get_company_ids=lambda: [7])):
            results_file.write_text(
                json.dumps({**binding, "record_type": "header", "run_id": run_id, "target_company_id": 7}) + "\n" +
                json.dumps({"record_type": "row", "status": "created", "name": "أحمد"}) + "\n" +
            json.dumps({"record_type": "footer", "status_counts": {"created": 1}}) + "\n",
                encoding="utf-8",
            )
            res = self.client.get(f"/write/{run_id}/stream")
        self.assertEqual(res.status_code, 200)
        self.assertIn("text/event-stream", res.headers["content-type"])
        self.assertIn("data: ", res.text)
        self.assertIn("record_type", res.text)

    def test_download_template_returns_file(self):
        response = self.client.get("/download-template")
        self.assertEqual(response.status_code, 200)
        self.assertIn("spreadsheetml", response.headers["content-type"])


if __name__ == "__main__":
    unittest.main()
