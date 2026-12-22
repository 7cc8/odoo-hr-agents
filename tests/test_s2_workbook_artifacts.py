from io import BytesIO
from itertools import count
from threading import Event, Thread
from zipfile import ZipFile
from unittest.mock import Mock

import openpyxl
import pytest

from bot import callbacks
from bot.keyboards import TEMPLATES_CATALOG

CASES = count(100)


@pytest.fixture
def invoke(monkeypatch):
    monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "41,42")
    calls = count(next(CASES) * 100)
    bot = Mock()
    bot.send_document.return_value = {
        "ok": True, "result": {"message_id": 9, "chat": {"id": 41}, "document": {"file_id": "synthetic"}},
    }
    from bot import workbook_artifacts as lane
    monkeypatch.setattr(lane, "_active", set())
    monkeypatch.setattr(lane, "_seen", {})
    monkeypatch.setattr(lane, "_uncertain", {})
    audit = Mock()
    monkeypatch.setattr(lane, "log_telegram_audit", audit)

    def call(data, *, user=41, chat=41, message=5, callback=None):
        callbacks.handle_callback_dispatch(bot, chat, user, "Fixture", message,
                                           callback or f"fixture-{next(calls)}", data)
    return call, bot, audit


@pytest.mark.parametrize("kind", TEMPLATES_CATALOG)
def test_bundle_delivery_is_verified_and_has_no_generation(invoke, monkeypatch, kind):
    call, bot, audit = invoke
    generator = Mock(side_effect=AssertionError("unexpected generation"))
    monkeypatch.setattr("bot.workbook_artifacts.generate", generator)
    call(f"get_tpl:{kind}")
    generator.assert_not_called()
    bot.send_document.assert_called_once()
    content = bot.send_document.call_args.kwargs["content"]
    assert content == TEMPLATES_CATALOG[kind]["file"].read_bytes()
    proof = audit.call_args.args[3]
    assert proof["generation_mode"] == "bundled"
    assert proof["verification_status"] == "verified"
    assert proof["delivery_status"] == "acknowledged"
    assert proof["size"] == len(content)


@pytest.mark.parametrize("kind", TEMPLATES_CATALOG)
def test_real_generator_explicit_synthetic_delivery(invoke, kind):
    call, bot, audit = invoke
    call(f"gen_tpl:{kind}")
    bot.send_document.assert_called_once()
    with BytesIO(bot.send_document.call_args.kwargs["content"]) as data:
        book = openpyxl.load_workbook(data)
        assert book["Source"]["A1"].value.startswith("SYNTHETIC")
        assert any(sheet.title != "Source" for sheet in book)
        if kind == "overtime":
            assert any(c.data_type == "f" for row in book["Overtime"] for c in row)
    assert audit.call_args.args[3]["generation_mode"] == "synthetic"


def test_old_odoo_button_cannot_generate_or_substitute(invoke, monkeypatch):
    call, bot, audit = invoke
    generator = Mock()
    monkeypatch.setattr("bot.workbook_artifacts.generate", generator)
    call("odoo:regen_templates")
    generator.assert_not_called()
    bot.send_document.assert_not_called()
    assert audit.call_args.args[3]["status"] == "unavailable"


@pytest.mark.parametrize("user,chat", [(55, 55), (41, 42), (41, -100)])
def test_workbook_rejects_non_owned_destination(invoke, user, chat):
    call, bot, _ = invoke
    call("get_tpl:emp", user=user, chat=chat)
    bot.send_document.assert_not_called()


@pytest.mark.parametrize("ack,status", [
    ({"ok": False, "error_code": 400}, "rejected"),
    ({"ok": False, "error_code": 500}, "uncertain"),
    ({"ok": True}, "uncertain"),
    ({"ok": True, "result": {"message_id": 8, "chat": {"id": 42}, "document": {"file_id": "x"}}}, "uncertain"),
])
def test_delivery_requires_matching_telegram_acknowledgement(invoke, ack, status):
    call, bot, audit = invoke
    bot.send_document.return_value = ack
    call("get_tpl:emp")
    assert audit.call_args.args[3]["delivery_status"] == status


def test_uncertain_delivery_does_not_restart_from_same_message(invoke):
    call, bot, audit = invoke
    bot.send_document.side_effect = TimeoutError
    call("get_tpl:emp", callback="once", message=88)
    call("get_tpl:emp", callback="once", message=88)
    call("get_tpl:emp", callback="different-click", message=88)
    bot.send_document.assert_called_once()
    assert audit.call_args.args[3]["delivery_status"] == "uncertain"


@pytest.mark.parametrize("kind", ["missing", "zero", "wrong_type", "not_xlsx", "oversized", "unexpected"])
def test_invalid_generated_artifact_blocks_send_and_cleans(invoke, monkeypatch, kind):
    from bot import workbook_artifacts as lane

    call, bot, audit = invoke
    paths = []

    def generate(root, filename, control):
        paths.append(root)
        (root / "master").mkdir(parents=True)
        (root / "modular").mkdir()
        target = root / "modular" / filename
        if kind == "not_xlsx":
            with ZipFile(target, "w") as package:
                package.writestr("notes.txt", "fictional spreadsheet")
        elif kind == "wrong_type":
            target.write_bytes(TEMPLATES_CATALOG["payroll"]["file"].read_bytes())
        elif kind == "zero":
            target.touch()
        elif kind == "oversized":
            target.write_bytes(b"x" * (lane._FILE_LIMIT + 1))
        elif kind == "unexpected":
            target.with_name("unexpected.xlsx").write_bytes(b"fixture")

    monkeypatch.setattr(lane, "generate", generate)
    call("gen_tpl:emp")
    bot.send_document.assert_not_called()
    assert audit.call_args.args[3]["status"] == "invalid_artifact"
    assert audit.call_args.args[3]["cleanup"] == "removed"
    assert not paths[0].parent.exists()


@pytest.mark.parametrize("data", ["get_tpl:../employee", "gen_tpl:unknown", "get_tpl:C:/sample.xlsx"])
def test_unknown_workbook_selection_never_reaches_storage(invoke, monkeypatch, data):
    call, bot, _ = invoke
    storage = Mock(side_effect=AssertionError("unexpected storage read"))
    monkeypatch.setattr("bot.workbook_artifacts._regular_file", storage)
    call(data)
    storage.assert_not_called()
    bot.send_document.assert_not_called()


def test_generation_failure_cleans_and_never_sends(invoke, monkeypatch):
    call, bot, audit = invoke
    paths = []

    def fail(root, filename, control):
        root.mkdir()
        paths.append(root)
        raise RuntimeError("fictional generator failure")

    monkeypatch.setattr("bot.workbook_artifacts.generate", fail)
    call("gen_tpl:emp")
    bot.send_document.assert_not_called()
    assert audit.call_args.args[3]["status"] == "failed_generation"
    assert audit.call_args.args[3]["cleanup"] == "removed"
    assert not paths[0].parent.exists()


def test_bundle_never_selects_a_stale_alternate(invoke, monkeypatch, tmp_path):
    from bot import workbook_artifacts as lane

    call, bot, audit = invoke
    dest = tmp_path / TEMPLATES_CATALOG["emp"]["file"]
    dest.parent.mkdir(parents=True)
    dest.with_stem(dest.stem + "_updated").write_bytes(TEMPLATES_CATALOG["emp"]["file"].read_bytes())
    monkeypatch.setattr(lane, "ROOT_DIR", tmp_path)
    call("get_tpl:emp")
    bot.send_document.assert_not_called()
    assert audit.call_args.args[3]["status"] == "unavailable"


def test_authority_revoked_after_validation_never_dispatches(invoke, monkeypatch):
    from bot import workbook_artifacts as lane

    call, bot, audit = invoke
    validate = lane._validate

    def revoke(*args):
        validate(*args)
        monkeypatch.setenv("TELEGRAM_ALLOWED_USERS", "42")

    monkeypatch.setattr(lane, "_validate", revoke)
    call("get_tpl:emp")
    bot.send_document.assert_not_called()
    assert audit.call_args.args[3]["status"] == "denied"
    assert audit.call_args.args[3]["verification_status"] == "verified"


@pytest.mark.parametrize("when", ["before", "after_validation", "in_flight"])
@pytest.mark.parametrize("reason", ["cancelled", "timeout"])
def test_stop_respects_delivery_admission(invoke, monkeypatch, when, reason):
    from bot import workbook_artifacts as lane
    from execution_control import ExecutionControl

    _, bot, audit = invoke
    control = ExecutionControl()
    validate = lane._validate

    def stop_after_validation(*args):
        validate(*args)
        control.stop(reason)

    def stop_in_transport(*args, **kwargs):
        control.stop(reason)
        return {"ok": True, "result": {"message_id": 9, "chat": {"id": 41}, "document": {"file_id": "x"}}}

    if when == "before":
        control.stop(reason)
    elif when == "after_validation":
        monkeypatch.setattr(lane, "_validate", stop_after_validation)
    else:
        bot.send_document.side_effect = stop_in_transport

    lane.handle_workbook(bot, 41, 41, 8, "stop-fixture", "get_tpl:emp", control=control)
    proof = audit.call_args.args[3]
    if when == "in_flight":
        assert bot.send_document.call_count == 1
        assert proof["status"] == proof["delivery_status"] == "uncertain"
    else:
        bot.send_document.assert_not_called()
        assert proof["status"] == ("expired" if reason == "timeout" else "cancelled")


def test_fixed_snapshot_is_what_transport_uploads(invoke, monkeypatch, tmp_path):
    from bot import workbook_artifacts as lane
    from bot.client import TelegramBotClient

    call, bot, _ = invoke
    dest = tmp_path / TEMPLATES_CATALOG["emp"]["file"]
    dest.parent.mkdir(parents=True)
    original_bytes = TEMPLATES_CATALOG["emp"]["file"].read_bytes()
    dest.write_bytes(original_bytes)
    monkeypatch.setattr(lane, "ROOT_DIR", tmp_path)
    post = Mock()
    post.return_value.json.return_value = bot.send_document.return_value
    monkeypatch.setattr("httpx.post", post)
    client = TelegramBotClient("synthetic-token")

    def upload(*args, **kwargs):
        dest.write_bytes(b"different fixture bytes")
        return client.send_document(*args, **kwargs)

    bot.send_document.side_effect = upload
    call("get_tpl:emp")
    assert post.call_args.kwargs["files"]["document"][1] == original_bytes


def test_generator_text_values_remain_text_with_intentional_formulas(tmp_path):
    from scripts.generate_all_hr_templates import build_standalone_template, get_contracts_spec

    path = tmp_path / "controlled.xlsx"
    spec = get_contracts_spec()
    canaries = ["=1+1", "+1", "-1", "@sample", "  =1+1", "\t=1+1"]
    spec["example"][:len(canaries)] = canaries
    spec["example"][6] = -7
    build_standalone_template(spec, {"fixture": canaries}, path, synthetic=True)
    workbook = openpyxl.load_workbook(path)
    for index, value in enumerate(canaries, 1):
        cell = workbook["Contracts"].cell(3, index)
        assert (cell.value, cell.data_type) == (value, "s")
        assert workbook["Reference"].cell(index + 1, 1).data_type == "s"
    assert workbook["Contracts"]["G3"].value == -7
    assert any(c.data_type == "f" for c in workbook["Contracts"][3])


def test_two_owners_and_duplicate_during_active_delivery(invoke):
    call, bot, audit = invoke
    entered, release = Event(), Event()
    callbacks_finished = []

    def send(chat, *args, **kwargs):
        if chat == 41:
            entered.set()
            assert release.wait(10)
        return {"ok": True, "result": {"message_id": 9, "chat": {"id": chat}, "document": {"file_id": "x"}}}

    def first():
        call("get_tpl:emp", callback="concurrent-fixture")
        callbacks_finished.append(True)

    bot.send_document.side_effect = send
    worker = Thread(target=first)
    worker.start()
    try:
        assert entered.wait(10)
        call("get_tpl:emp", callback="concurrent-fixture")
        call("get_tpl:emp", user=42, chat=42)
    finally:
        release.set()
        worker.join(10)
    assert callbacks_finished == [True]
    assert [c.args[0] for c in bot.send_document.call_args_list] == [41, 42]
    assert len({c.args[3]["artifact_id"] for c in audit.call_args_list}) == 2


def test_stopped_generation_does_not_launch_child(monkeypatch, tmp_path):
    from bot import workbook_artifacts as lane
    from execution_control import ExecutionControl, ExecutionStopped

    launch = Mock()
    monkeypatch.setattr(lane.subprocess, "Popen", launch)
    control = ExecutionControl()
    control.stop()
    with pytest.raises(ExecutionStopped):
        lane.generate(tmp_path / "output", "template_employees.xlsx", control)
    launch.assert_not_called()


def test_late_generation_cleans_without_accepted_evidence(invoke, monkeypatch):
    from bot import workbook_artifacts as lane
    from execution_control import ExecutionControl

    _, bot, audit = invoke
    control = ExecutionControl()
    roots = []
    actual_generate = lane.generate

    def interrupted(root, filename, execution):
        actual_generate(root, filename, execution)
        roots.append(root)
        control.stop()

    monkeypatch.setattr(lane, "generate", interrupted)
    lane.handle_workbook(bot, 41, 41, 5, "late-generation", "gen_tpl:emp", control=control)
    bot.send_document.assert_not_called()
    proof = audit.call_args.args[3]
    assert proof["status"] == "cancelled" and proof["verification_status"] == "not_verified"
    assert not roots[0].parent.exists()


def test_distinct_generated_workspaces_across_owners(invoke, monkeypatch):
    from bot import workbook_artifacts as lane

    call, bot, audit = invoke
    actual_generate = lane.generate
    first_ready, release = Event(), Event()
    roots = []

    def generate(root, filename, control):
        actual_generate(root, filename, control)
        roots.append(root)
        if len(roots) == 1:
            first_ready.set()
            if not release.wait(10):
                raise TimeoutError

    def send(chat, *args, **kwargs):
        return {"ok": True, "result": {"message_id": 9, "chat": {"id": chat}, "document": {"file_id": "x"}}}

    monkeypatch.setattr(lane, "generate", generate)
    bot.send_document.side_effect = send
    worker = Thread(target=call, args=("gen_tpl:emp",))
    worker.start()
    try:
        assert first_ready.wait(10)
        call("gen_tpl:emp", user=42, chat=42)
    finally:
        release.set()
        worker.join(10)
    assert not worker.is_alive()
    assert len(set(roots)) == 2 and all(not root.parent.exists() for root in roots)
    assert [c.args[0] for c in bot.send_document.call_args_list] == [42, 41]
    assert all(c.args[3]["status"] == "completed" for c in audit.call_args_list)


@pytest.mark.parametrize("case", ["over_limit", "extra_part", "missing_source", "wrong_dimensions"])
def test_validator_rejects_invalid_workbook_metadata(invoke, monkeypatch, case):
    from bot import workbook_artifacts as lane

    call, bot, audit = invoke
    generate = lane.generate

    def modify(root, filename, control):
        generate(root, filename, control)
        path = root / "modular" / filename
        output = BytesIO()
        with ZipFile(path) as original, ZipFile(output, "w", compression=8) as changed:
            for part in original.namelist():
                content = original.read(part)
                if part == "xl/worksheets/sheet1.xml":
                    if case == "over_limit":
                        content = b"<placeholder>" + b"a" * lane._EXPANDED_LIMIT + b"</placeholder>"
                    if case == "wrong_dimensions":
                        content = content.replace(b'dimension ref="A1:A2"', b'dimension ref="A1:BA99"')
                    if case == "missing_source":
                        content = content.replace(b"SYNTHETIC DEMONSTRATION DATA", b"TEST PLACEHOLDER")
                changed.writestr(part, content)
            if case == "extra_part":
                changed.writestr("placeholder.xml", "<fixture/>")
        path.write_bytes(output.getvalue())

    monkeypatch.setattr(lane, "generate", modify)
    call("gen_tpl:emp")
    bot.send_document.assert_not_called()
    assert audit.call_args.args[3]["status"] == "invalid_artifact"


def worksheet_contract_fixture(data, case):
    """Adjust one harmless workbook fixture to exercise the layout contract."""
    from copy import deepcopy
    from xml.etree import ElementTree as ET

    if case == "original":
        return data
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    output = BytesIO()
    with ZipFile(BytesIO(data)) as original, ZipFile(output, "w", compression=8) as changed:
        for part in original.namelist():
            content = original.read(part)
            if part == "xl/worksheets/sheet3.xml":
                sheet = ET.fromstring(content)
                rows = sheet.find(ns + "sheetData")
                row = rows.find(f'{ns}row[@r="3"]')
                cell = row.find(f'{ns}c[@r="H3"]')
                formula = cell.find(ns + "f")
                assert formula.text == "E3*F3*G3"
                if case == "incorrect_formula":
                    formula.text = "1+1"
                elif case == "duplicate_cell":
                    earlier = deepcopy(cell)
                    earlier.find(ns + "f").text = "1+1"
                    row.insert(list(row).index(cell), earlier)
                elif case == "two_formulas":
                    ET.SubElement(cell, ns + "f").text = "1+1"
                elif case == "conditional_formula":
                    formatting = ET.SubElement(sheet, ns + "conditionalFormatting", sqref="H3")
                    rule = ET.SubElement(formatting, ns + "cfRule", type="expression", priority="1")
                    ET.SubElement(rule, ns + "formula").text = "1+1"
                elif case == "duplicate_row":
                    rows.insert(list(rows).index(row), deepcopy(row))
                elif case == "wrong_row":
                    row.find(f'{ns}c[@r="A3"]').set("r", "A4")
                elif case == "unbound_list_formula":
                    ET.SubElement(sheet, ns + "formula1").text = "=Reference!$A$2:$A$3"
                content = ET.tostring(sheet, encoding="utf-8")
            if part == "xl/_rels/workbook.xml.rels" and case == "duplicate_relationship":
                relations = ET.fromstring(content)
                relations.append(deepcopy(relations[2]))
                content = ET.tostring(relations, encoding="utf-8")
            changed.writestr(part, content)
    return output.getvalue()


@pytest.mark.parametrize("case", [
    "original", "incorrect_formula", "duplicate_cell", "two_formulas", "conditional_formula",
    "duplicate_row", "wrong_row", "duplicate_relationship", "unbound_list_formula",
])
def test_workspace_formula_contract_controls_delivery(invoke, monkeypatch, case, record_property):
    from bot import workbook_artifacts as lane

    call, bot, audit = invoke
    real_generate = lane.generate
    workspaces = []

    def generate(root, filename, control):
        real_generate(root, filename, control)
        workspaces.append(root.parent)
        artifact = root / "modular" / filename
        artifact.write_bytes(worksheet_contract_fixture(artifact.read_bytes(), case))

    monkeypatch.setattr(lane, "generate", generate)
    call("gen_tpl:overtime")
    proof = audit.call_args.args[3]
    for key in ("status", "verification_status", "delivery_status", "cleanup"):
        record_property(key, proof[key])
    record_property("document_attempts", bot.send_document.call_count)
    assert len(workspaces) == 1 and not workspaces[0].exists()
    assert proof["cleanup"] == "removed"
    if case == "original":
        bot.send_document.assert_called_once()
        assert proof["verification_status"] == "verified"
        data = bot.send_document.call_args.kwargs["content"]
        workbook = openpyxl.load_workbook(BytesIO(data))
        assert workbook["Overtime"]["H3"].value == "=E3*F3*G3"
        assert workbook["Overtime"].data_validations.dataValidation
        assert all(rule.formula1.startswith("=Reference!") for rule in workbook["Overtime"].data_validations.dataValidation)
        workbook.close()
    else:
        bot.send_document.assert_not_called()
        assert proof["status"] == "invalid_artifact"
        assert proof["verification_status"] == "not_verified"
        assert proof["delivery_status"] == "not_attempted"
        assert "artifact_id" not in proof and "digest" not in proof
        message = bot.send_message.call_args.args[1]
        assert message == "تعذر التحقق من ملف صالح للإرسال."
        assert str(workspaces[0]) not in str(proof)
