"""Approval navigation follows the server-bound Excel execution scope."""
import pytest
from fastapi import HTTPException

from execution_control import current_execution

from api.routers.audit import _approved_excel_odoo_link
from odoo_config_manager import OdooExecutionScope
from tests.test_excel_approved_writes import CONFIG, Gateway, row
from tests.test_excel_approved_writes import import_http as import_http


@pytest.mark.parametrize(
    ("url", "template", "expected"),
    [
        ("https://alpha.invalid", "employee", "https://alpha.invalid/odoo/employees"),
        ("https://beta.invalid:8443/", "recruitment", "https://beta.invalid:8443/odoo/recruitment"),
        ("https://alpha.invalid", "appraisal", None),
        ("", "employee", None),
        (None, "employee", None),
        (123, "employee", None),
        ("not-a-web-origin", "employee", None),
        ("https://operator:fixture-only@alpha.invalid", "employee", None),
        ("https://alpha.invalid/?key=fixture-only", "employee", None),
        ("https://alpha.invalid/unexpected", "employee", None),
        ("https://alpha.invalid:99999", "employee", None),
    ],
)
def test_approved_link_requires_a_bare_server_origin(url, template, expected):
    scope = OdooExecutionScope("fixture", {"url": url, "api_key": "fixture-only"}, 7)
    assert _approved_excel_odoo_link(scope, template) == expected


def test_completed_approval_returns_only_the_pinned_navigation_destination(import_http, monkeypatch):
    invoke, repo, _ = import_http
    repo.jobs = [{"id": 61, "name": "Engineer", "company_id": [7, "Example"]}]

    class SwitchAfterDispatch(Gateway):
        def create_record(self, model, values):
            assert current_execution() is not None
            monkeypatch.setattr("odoo_config_manager.get_active_odoo_config",
                                lambda: {**CONFIG, "url": "https://new-selection.invalid"})
            return super().create_record(model, values)

    gateway = SwitchAfterDispatch()
    item = row("recruitment", 3, resolved={"job_id": 61}, name="Fixture A", job="Engineer", status="مقابلة أولى")
    result = invoke([item], gateway, preview=lambda: None)
    assert result["status"] == "success"
    assert result["odoo_link"] == "https://synthetic.invalid/odoo/recruitment"
    assert len(gateway.calls) == 1
    assert result["confirmed_write_count"] == 1


def test_changed_connection_rejects_approval_before_dispatch(import_http, monkeypatch):
    invoke, _, _ = import_http
    gateway = Gateway()

    def after_preview():
        monkeypatch.setattr("odoo_config_manager.get_active_odoo_config",
                            lambda: {**CONFIG, "url": "https://changed.invalid"})

    with pytest.raises(HTTPException) as exc:
        invoke([row("recruitment", 3, name="Fixture A")], gateway, preview=after_preview)
    assert exc.value.status_code == 404
    assert gateway.calls == []
