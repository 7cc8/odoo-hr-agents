from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import openpyxl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import parser


def test_ollama_path_discovery_retries_after_local_start(monkeypatch):
    import shutil

    import llm_config_manager as llm

    responses = [OSError("offline"), BytesIO(b'{"models":[{"name":"fixture:latest"}]}')]
    responses[1].status = 200
    opens = Mock(side_effect=responses)
    launch = Mock(return_value=(True, "started"))
    monkeypatch.setattr(llm.urllib.request, "urlopen", opens)
    monkeypatch.setattr(llm, "load_llm_config", lambda: {"local": {"model": "fixture"}})
    monkeypatch.setattr(llm, "start_local_ollama_process", launch)
    monkeypatch.setattr(llm.time, "sleep", Mock())
    monkeypatch.setattr(Path, "exists", lambda _: False)
    which = Mock(return_value="fixture-ollama")
    monkeypatch.setattr(shutil, "which", which)
    result = llm.check_local_health(base_url="http://ollama.invalid/v1")
    assert result["status"] == "online" and result["models"] == ["fixture:latest"]
    which.assert_called_once_with("ollama")
    launch.assert_called_once()
    assert opens.call_count == 2


@pytest.mark.parametrize("kind", ["letter", "expense"])
@pytest.mark.parametrize("selection", ["valid", "wrong_user", "wrong_company"])
def test_telegram_employee_callback_uses_current_scope(monkeypatch, kind, selection):
    from bot import callbacks, navigation
    from odoo_config_manager import OdooExecutionScope, current_odoo_scope, use_odoo_scope
    from seraj_session_manager import current_session_owner, use_session_owner

    scope = OdooExecutionScope("fixture", {"db": "fixture"}, 7)
    other = OdooExecutionScope("fixture", {"db": "fixture"}, 8)
    draft_scope = other if selection == "wrong_company" else scope
    draft = {"user_id": "42", "candidate_picker": kind + "_query", "candidate_ids": [71],
             "odoo_target": draft_scope.target_identity}
    monkeypatch.setitem(getattr(navigation, f"ACTIVE_{kind.upper()}_WIZARDS"), "17", draft)

    repo = Mock()
    repo.get_employee_approval_requests.return_value = [{"name": "fixture-letter"}]
    repo.get_hr_expenses.return_value = [{"name": "fixture-expense"}]

    def scoped_repo():
        assert current_odoo_scope() == scope
        assert current_session_owner() == "fixture-owner"
        return repo

    factory = Mock(side_effect=scoped_repo)
    monkeypatch.setattr(navigation, "OdooReadonlyRepository", factory)
    bot = Mock()
    with use_session_owner("fixture-owner"), use_odoo_scope(scope):
        callbacks.handle_callback_dispatch(
            bot, 17, 99 if selection == "wrong_user" else 42, "Fixture", 5, "cb",
            f"wiz_emp:{kind}_query:71:{draft_scope.target_identity[:24]}",
        )
    if selection != "valid":
        factory.assert_not_called()
        return
    factory.assert_called_once()
    assert f"fixture-{kind}" in bot.send_message.call_args.args[1]
    if kind == "letter":
        repo.get_employee_approval_requests.assert_called_once_with(71)
    else:
        repo.get_hr_expenses.assert_called_once_with(employee_id=71)



def fake_expiry_pdf(monkeypatch, build):
    from contextlib import contextmanager
    from urllib.parse import urlparse
    from urllib.request import url2pathname

    from playwright import sync_api

    @contextmanager
    def playwright():
        page = Mock()
        engine = Mock()
        engine.chromium.launch.return_value.new_page.return_value = page

        def goto(url):
            parsed = urlparse(url)
            page.html_path = Path(url2pathname(parsed.path))

        page.goto.side_effect = goto
        page.pdf.side_effect = lambda path, **options: build(page.html_path, Path(path))
        yield engine

    monkeypatch.setattr(sync_api, "sync_playwright", playwright)


def expiry_fixture(tmp_path, monkeypatch):
    import document_expiry_service as expiry

    monkeypatch.setattr(expiry, "EXPIRY_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setattr(expiry, "EXPIRY_AUDIT_LOG", str(tmp_path / "fixture.jsonl"))
    return expiry


@pytest.mark.parametrize("artifact", ["html", "pdf", "missing"])
def test_telegram_expiry_callback_falls_back_inside_service_output(tmp_path, monkeypatch, artifact):
    from bot import callbacks, domain_wizards

    expiry = expiry_fixture(tmp_path, monkeypatch)
    service = expiry.DocumentExpiryService(repo=Mock())
    service.scan_expiries = Mock(return_value=SimpleNamespace(scan_date="2026-01-02", total_alerts=1))
    service.render_html_report = Mock(return_value="<p>fixture</p>")
    if artifact == "missing":
        # A pre-existing file from the old shared naming scheme must never be sent.
        service.render_html_report.side_effect = OSError("synthetic render failure")
        (tmp_path / "expiry_report_20260102.html").write_text("stale", encoding="utf8")

    def build(html, pdf):
        if artifact != "pdf":
            raise RuntimeError("synthetic converter failure")
        pdf.write_bytes(b"%PDF-fixture")

    fake_expiry_pdf(monkeypatch, build)
    monkeypatch.setattr(domain_wizards, "get_expiry_service_for_bot", lambda: service)
    bot = Mock()
    callbacks.handle_callback_dispatch(bot, 17, 42, "Fixture", 5, "cb", "expiries:pdf")
    service.scan_expiries.assert_called_once_with(max_days=90)
    if artifact == "missing":
        bot.send_document.assert_not_called()
        assert "تعذّر" in bot.send_message.call_args.args[1]
    else:
        chat, path = bot.send_document.call_args.args
        assert chat == 17 and path.suffix == f".{artifact}"
        assert path.resolve().is_relative_to(tmp_path.resolve())
        assert path.read_bytes() == (b"%PDF-fixture" if artifact == "pdf" else b"<p>fixture</p>")


@pytest.mark.parametrize("first_pdf", [True, False])
@pytest.mark.parametrize("separation", ["same_scope", "company", "connection"])
def test_expiry_reports_keep_original_bytes_when_generation_interleaves(tmp_path, monkeypatch, separation, first_pdf):
    from bot import callbacks, domain_wizards
    from odoo_config_manager import OdooExecutionScope, current_odoo_scope, use_odoo_scope

    expiry = expiry_fixture(tmp_path, monkeypatch)
    scopes = [
        OdooExecutionScope("fixture", {"db": "fixture"}, 7),
        OdooExecutionScope("other" if separation == "connection" else "fixture",
                           {"db": "fixture"}, 8 if separation == "company" else 7),
    ]
    service = expiry.DocumentExpiryService(repo=Mock())
    expected_scope = {}
    def scan(*, max_days):
        assert max_days == 90
        assert current_odoo_scope() == expected_scope["active"]
        return SimpleNamespace(scan_date="2026-01-02", total_alerts=1, marker=expected_scope["marker"])
    service.scan_expiries = scan
    service.render_html_report = lambda result: result.marker
    monkeypatch.setattr(domain_wizards, "get_expiry_service_for_bot", lambda: service)
    bot = Mock()
    sent = {}
    bot.send_document.side_effect = lambda chat_id, path, **kw: sent.update(
        {chat_id: (path, path.read_text(encoding="utf8"))}
    )

    def send(index):
        expected_scope.update(active=scopes[index], marker=f"operation-{index}")
        with use_odoo_scope(scopes[index]):
            callbacks.handle_callback_dispatch(bot, 17 + index, 42 + index, "Fixture", 5, "cb", "expiries:pdf")

    interleaved = False
    def build(html, pdf):
        nonlocal interleaved
        if not interleaved:
            interleaved = True
            send(1)
            if not first_pdf:
                raise RuntimeError("synthetic PDF failure in operation 0")
        pdf.write_text(html.read_text(encoding="utf8"),encoding="utf8")

    fake_expiry_pdf(monkeypatch, build)
    send(0)
    assert sent[17][1] == "operation-0"
    assert sent[18][1] == "operation-1"
    assert sent[17][0].parent != sent[18][0].parent
    assert sent[17][0].suffix == (".pdf" if first_pdf else ".html")
    assert sent[18][0].suffix == ".pdf"


def test_expiry_pdf_legacy_call_still_returns_pdf_path(tmp_path, monkeypatch):
    expiry = expiry_fixture(tmp_path, monkeypatch)
    service = expiry.DocumentExpiryService(repo=Mock())
    service.render_html_report = Mock(return_value="<p>fixture</p>")
    fake_expiry_pdf(monkeypatch, lambda html, pdf: pdf.write_bytes(b"%PDF-fixture"))
    scan = SimpleNamespace(scan_date="2026-01-02")
    first = service.generate_pdf_report(scan, output_filename="requested.html")
    second = service.generate_pdf_report(scan, output_filename="requested.html")
    assert isinstance(first, str) and isinstance(second, str)
    assert Path(first).name == Path(second).name == "requested.pdf"
    assert first != second


def test_expiry_polling_still_rejects_unauthorized_sender(monkeypatch):
    from bot import polling

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    update = {"update_id": 1, "callback_query": {
        "id": "fixture", "from": {"id": 99},
        "message": {"chat": {"id": 17}, "message_id": 5}, "data": "expiries:pdf",
    }}
    bot = Mock()
    bot.get_updates.side_effect = [[update], KeyboardInterrupt()]
    dispatch = Mock()
    audit = Mock()
    monkeypatch.setattr(polling, "TelegramBotClient", lambda: bot)
    monkeypatch.setattr(polling, "handle_callback_dispatch", dispatch)
    monkeypatch.setattr(polling, "log_telegram_audit", audit)
    polling.run_telegram_bot_polling()
    dispatch.assert_not_called()
    audit.assert_called_once_with(99, 17, "silent_drop_unauthorized_callback")


def test_mobile_header_export_round_trips_to_employee_parser(tmp_path):
    from template_localizer import localize_workbook

    workbook = openpyxl.Workbook()
    workbook.active.title = "Employees"
    workbook.active.append(["name", "work_email", "work_phone", "رقم الجوال", "job_title", "company", "department", "job"])
    workbook.active.append(["Fixture", "fixture@example.invalid", "0500000000", "0511111111",
                            "Tester", "Fixture", "Lab", "Tester"])
    source = tmp_path / "source.xlsx"
    workbook.save(source)
    localized = localize_workbook(source, tmp_path / "local.xlsx", language="en")
    exported = openpyxl.load_workbook(localized)
    assert exported.active["D1"].value == "Mobile Phone"
    assert parser.parse_xlsx(str(localized))["rows"][0]["fields"]["mobile_phone"]["value"] == "0511111111"


@pytest.fixture
def excel_routes(tmp_path, monkeypatch):
    from api.routers import audit, excel

    staging = tmp_path / "uploads"
    staging.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(excel, "UPLOAD_DIR", staging)
    monkeypatch.setattr(excel, "_get_upload_dir", lambda: staging)
    monkeypatch.setattr(audit, "_get_upload_dir", lambda: staging)
    monkeypatch.setattr(audit, "verify_api_auth", Mock())
    monkeypatch.setattr(excel, "audit_log_access", Mock())
    monkeypatch.setattr(audit, "audit_log_access", Mock())
    monkeypatch.setattr("odoo_config_manager.resolve_odoo_connection",
                        lambda *_: SimpleNamespace(config={}))
    monkeypatch.setattr("agent_events_service.get_events_service", lambda: Mock())
    report = Mock(side_effect=RuntimeError("fixture blocks costly parsing"))
    monkeypatch.setattr(excel.dry_run_report, "build_full_report", report)
    app = FastAPI()
    app.include_router(excel.router)
    app.include_router(audit.router)
    return TestClient(app), staging, report


@pytest.mark.parametrize("route", ["/api/upload", "/api/dry-run", "/api/agents/upload"])
def test_excel_api_authoritatively_rejects_oversize_before_staging(excel_routes, route):
    client, staging, report = excel_routes
    size = parser.MAX_FILE_SIZE_BYTES + 1
    response = client.post(route, files={"file": ("fixture.xlsx", b"PK\x03\x04" + b"0" * (size - 4))})
    assert response.status_code == 413
    assert str(parser.MAX_FILE_SIZE_BYTES) in response.json()["detail"]
    assert "2 ميغابايت" not in response.json()["detail"]
    assert not list(staging.iterdir())
    report.assert_not_called()


@pytest.mark.parametrize("delta", [-1, 0])
def test_excel_upload_allows_boundary(excel_routes, delta):
    client, staging, _ = excel_routes
    size = parser.MAX_FILE_SIZE_BYTES + delta
    response = client.post("/api/upload", files={"file": ("fixture.xlsx", bytes(size))})
    assert response.status_code == 200
    assert response.json()["size_bytes"] == size
    assert next(staging.iterdir()).stat().st_size == size


@pytest.mark.parametrize("transport", ["multipart", "alternate_field", "raw", "file_path"])
def test_dry_run_rejects_oversize_in_every_transport(excel_routes, tmp_path, monkeypatch, transport):
    from api.routers import excel

    client, staging, report = excel_routes
    fallback = Mock(side_effect=AssertionError("must not parse"))
    monkeypatch.setattr(excel, "_build_offline_dry_run_report", fallback)
    size = parser.MAX_FILE_SIZE_BYTES + 1
    if transport == "file_path":
        path = tmp_path / "oversize.xlsx"
        with path.open("wb") as stream:
            stream.truncate(size)
        response = client.post("/api/dry-run", json={"file_path": str(path)})
        assert path.exists()
    else:
        data = b"PK\x03\x04" + b"x" * (size - 4)
        response = (
            client.post("/api/dry-run", content=data, headers={"Content-Type": "application/octet-stream"})
            if transport == "raw" else client.post("/api/dry-run",
                files={("file" if transport == "multipart" else "attachment"): ("fixture.xlsx", data)})
        )
    assert response.status_code == 413 and str(size - 1) in response.json()["detail"]
    assert not list(staging.iterdir())
    assert not (tmp_path / "output").exists()
    report.assert_not_called()
    fallback.assert_not_called()


def test_background_report_rejects_before_repository_or_unzip(tmp_path, monkeypatch):
    import dry_run_report

    path = tmp_path / "large.xlsx"
    with path.open("wb") as stream:
        stream.truncate(parser.MAX_FILE_SIZE_BYTES + 1)
    repository = Mock(side_effect=AssertionError("repository initialization before size check"))
    monkeypatch.setattr(dry_run_report, "OdooReadonlyRepository", repository)
    with pytest.raises(parser.ParserError, match="file_too_large"):
        dry_run_report.build_full_report(path)
    repository.assert_not_called()

@pytest.mark.parametrize("transport", ["multipart", "alternate_field", "raw"])
@pytest.mark.parametrize("offset", [-1, 0])
def test_direct_excel_dry_run_allows_files_through_limit(excel_routes, monkeypatch, transport, offset):
    from api.routers import excel

    client, staging, report = excel_routes
    report.side_effect = None
    report.return_value = {"header": {"run_id": "fixture"}, "summary": {}, "rows": []}
    monkeypatch.setattr(excel.dry_run_report, "write_report_files", Mock())
    monkeypatch.setattr(parser, "parse_xlsx", lambda path: {"rows": []})
    size = parser.MAX_FILE_SIZE_BYTES + offset
    data = b"PK\x03\x04" + bytes(size - 4)
    if transport == "raw":
        response = client.post("/api/dry-run", content=data, headers={"content-type": "application/octet-stream"})
    else:
        response = client.post("/api/dry-run", files={
            ("file" if transport == "multipart" else "attachment"): ("fixture.xlsx", data),
        })
    assert response.status_code == 200
    report.assert_called_once()
    assert next(staging.iterdir()).stat().st_size == size


@pytest.mark.parametrize("size_known", [True, False])
def test_telegram_oversize_document_stops_before_workbook_or_temporary_file(tmp_path, monkeypatch, size_known):
    from bot import client as bot_client
    from bot import media_handlers

    monkeypatch.setattr(media_handlers, "UPLOAD_DIR", tmp_path)
    source = BytesIO(bytes(parser.MAX_FILE_SIZE_BYTES + 1))
    fetch = Mock(return_value=source)
    monkeypatch.setattr(bot_client.urllib.request, "urlopen", fetch)
    report = Mock()
    monkeypatch.setattr(media_handlers.dry_run_report, "build_full_report", report)
    bot = bot_client.TelegramBotClient("fixture")
    post = Mock(return_value={"ok": True, "result": {"file_path": "fixture"}})
    send = Mock()
    monkeypatch.setattr(bot, "_post", post)
    monkeypatch.setattr(bot, "send_message", send)
    update = {"file_name": "fixture.xlsx", "file_id": "fixture"}
    if size_known:
        update["file_size"] = parser.MAX_FILE_SIZE_BYTES + 1
    media_handlers.handle_excel_document(bot, 17, 42, "Fixture", update, 5)
    assert (fetch.call_count, post.call_count) == ((0, 0) if size_known else (1, 1))
    assert str(parser.MAX_FILE_SIZE_BYTES) in send.call_args.args[1]
    report.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_dashboard_publishes_server_excel_limit(monkeypatch):
    import web_service

    monkeypatch.setattr(parser, "MAX_FILE_SIZE_BYTES", 12345)
    assert 'data-max-bytes="12345"' in web_service.get_main_dashboard_html()


def test_telegram_menu_fallback_works_without_a_provider(monkeypatch):
    from bot import polling

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    update = {"update_id": 1, "message": {
        "message_id": 5, "from": {"id": 42, "first_name": "Fixture"},
        "chat": {"id": 42, "type": "private"}, "text": "أريد قائمة الخيارات",
    }}
    bot = Mock()
    bot.get_updates.side_effect = [[update], KeyboardInterrupt()]
    menu = Mock()
    monkeypatch.setattr(polling, "TelegramBotClient", lambda: bot)
    monkeypatch.setattr(polling, "show_main_menu", menu)
    monkeypatch.setattr(polling, "log_telegram_audit", Mock())
    monkeypatch.setattr("seraj_llm_service.SerajLLMService.is_configured", lambda self: False)
    polling.run_telegram_bot_polling(poll_interval=0)
    menu.assert_called_once_with(bot, 42, "Fixture", message_id=None)


def test_telegram_polling_drops_group_commands_and_approval_callbacks(monkeypatch):
    from bot import polling

    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")
    user = {"id": 42, "first_name": "Fixture"}
    group = {"id": -123, "type": "supergroup"}
    private = {"id": 42, "type": "private"}
    updates = [
        {"update_id": 1, "message": {
            "message_id": 1, "from": user, "chat": group, "text": "/start",
        }},
        {"update_id": 2, "callback_query": {
            "id": "fixture", "from": user, "data": "approval",
            "message": {"message_id": 2, "chat": group},
        }},
        {"update_id": 3, "message": {
            "message_id": 3, "from": user, "chat": private, "text": "/start",
        }},
    ]
    bot = Mock()
    bot.get_updates.side_effect = [updates, KeyboardInterrupt()]
    menu, dispatch, audit = Mock(), Mock(), Mock()
    monkeypatch.setattr(polling, "TelegramBotClient", lambda: bot)
    monkeypatch.setattr(polling, "show_main_menu", menu)
    monkeypatch.setattr(polling, "handle_callback_dispatch", dispatch)
    monkeypatch.setattr(polling, "log_telegram_audit", audit)
    polling.run_telegram_bot_polling(poll_interval=0)
    dispatch.assert_not_called()
    menu.assert_called_once()
    assert menu.call_args.args[:2] == (bot, 42)
    assert [call.args[2] for call in audit.call_args_list[:2]] == [
        "silent_drop_unauthorized_message", "silent_drop_unauthorized_callback",
    ]


def test_sijil_pdf_renderer_failure_is_explicit(tmp_path, monkeypatch):
    import sys
    import sijil_audit_service as audit

    html, pdf = tmp_path / "report.html", tmp_path / "report.pdf"
    html.write_text("<p>Fixture</p>", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    monkeypatch.setattr(audit.os.path, "isfile", lambda _: False)
    with pytest.raises(audit.SijilPdfUnavailable):
        audit.SijilAuditService._render_html_to_pdf(html, pdf)
    assert not pdf.exists()
    assert not audit._rendered_pdf(b"%PDF-1.4\n% An incomplete file")
