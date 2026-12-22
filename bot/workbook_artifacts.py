"""S2: select, verify and deliver one source-independent Telegram workbook."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic
from uuid import uuid4
from xml.etree import ElementTree
from zipfile import ZipFile

from bot.client import ROOT_DIR, is_user_authorized, log_telegram_audit
from bot.keyboards import TEMPLATES_CATALOG
from execution_control import ExecutionControl, ExecutionStopped

_FILE_LIMIT = 65_536
_EXPANDED_LIMIT = 262_144
_REQUEST_SECONDS = 60
_GENERATION_SECONDS = 30
_REPLAY_SECONDS = 86_400
_LEDGER_LIMIT = 4096
_PROFILE = json.loads(Path(__file__).with_name("workbook_profiles.json").read_text(encoding="ascii"))
_PACKAGE_PARTS = {
    "docProps/app.xml", "docProps/core.xml", "xl/theme/theme1.xml", "xl/styles.xml",
    "_rels/.rels", "xl/workbook.xml", "xl/_rels/workbook.xml.rels", "[Content_Types].xml",
}
_UNAVAILABLE = "إنشاء تقرير من بيانات Odoo الفعلية غير متاح في تيليجرام. يمكنك اختيار قالب مرفق أو إنشاء ملف تجريبي صراحةً."
_SOURCE_LABEL = "يحتوي الملف على أمثلة تجريبية ولا يتضمن بيانات Odoo الفعلية."
_MESSAGES = {
    "unavailable": "القالب غير متاح. يمكنك طلب نسخة تجريبية من قائمة القوالب.",
    "failed_generation": "تعذر إنشاء الملف التجريبي.",
    "invalid_artifact": "تعذر التحقق من ملف صالح للإرسال.",
    "denied": "لا يمكن إرسال الملف إلى هذه المحادثة.",
    "cancelled": "توقف طلب الملف قبل الإرسال.",
    "expired": "انتهت مهلة طلب الملف.",
    "rejected": "رفضت تيليجرام إرسال الملف.",
    "uncertain": "تعذر تأكيد إرسال الملف. تحقق من المحادثة قبل طلب ملف جديد.",
}

_lock = Lock()
_active = set()
_seen = {}
_uncertain = {}


@dataclass(frozen=True)
class Artifact:
    version: int
    artifact_id: str
    owner_ref: tuple[int, int]
    run_or_request_ref: str
    generation_mode: str
    workbook_type: str
    opaque_storage_ref: str
    format: str
    size: int
    digest: str
    verification_status: str
    expiry: float
    content: bytes = field(repr=False)


def _authorized(user, chat):
    return type(user) is int and type(chat) is int and user == chat and user > 0 and is_user_authorized(user, chat)


def _regular_file(root, path):
    root = root.absolute()
    if not path.is_absolute() or not path.is_relative_to(root) or path.suffix != ".xlsx":
        raise ValueError("Invalid workbook path")
    parts = path.relative_to(root).parts
    if not parts or ".." in parts:
        raise ValueError("Invalid workbook path")

    def metadata():
        current = root
        for part in ("", *parts[:-1]):
            current = current / part
            info = current.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                raise ValueError("Invalid workbook directory")
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or info.st_nlink != 1 or not 0 < info.st_size <= _FILE_LIMIT
        ):
            raise ValueError("Invalid workbook file")
        return info

    before = metadata()
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        identity = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
        for info in (os.fstat(stream.fileno()), metadata()):
            if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != identity:
                raise ValueError("Workbook changed during selection")
        content = stream.read(_FILE_LIMIT + 1)
        after = os.fstat(stream.fileno())
        if len(content) != before.st_size or after.st_mtime_ns != before.st_mtime_ns:
            raise ValueError("Workbook changed while reading")
    return content



_SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_REL_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
# The pinned bundles and offline generator use only these worksheet elements.
_WORKSHEET_TAGS = {
    _SHEET_NS + name for name in (
        "worksheet", "sheetPr", "outlinePr", "pageSetUpPr", "dimension", "sheetViews",
        "sheetView", "pane", "selection", "sheetFormatPr", "cols", "col", "sheetData",
        "row", "c", "f", "v", "is", "t", "sheetProtection", "mergeCells", "mergeCell",
        "dataValidations", "dataValidation", "formula1", "pageMargins",
    )
}


def _worksheet_formulas(xml, sheet_name):
    ns = _SHEET_NS
    sections = xml.findall(ns + "sheetData")
    if xml.tag != ns + "worksheet" or len(sections) != 1:
        raise ValueError("Invalid worksheet data section")
    parents = {child: node for node in xml.iter() for child in node}
    rows, cells, formulas = set(), set(), {}
    for node in xml.iter():
        if node.tag not in _WORKSHEET_TAGS:
            raise ValueError("Unsupported worksheet feature")
        parent = parents.get(node)
        if node.tag == ns + "sheetData" and node is not sections[0]:
            raise ValueError("Ambiguous worksheet data section")
        if node.tag == ns + "row":
            number = node.get("r", "")
            if parent is not sections[0] or not re.fullmatch(r"[1-9]|[12][0-9]|3[012]", number) or number in rows:
                raise ValueError("Invalid or duplicate worksheet row")
            rows.add(number)
        elif node.tag == ns + "c":
            coordinate = node.get("r", "")
            match = re.fullmatch(r"(?:[A-Z]|[AB][A-Z]|C[A-L])([1-9]|[12][0-9]|3[012])", coordinate)
            if (parent is None or parent.tag != ns + "row" or not match
                    or match[1] != parent.get("r") or coordinate in cells):
                raise ValueError("Invalid or duplicate worksheet cell")
            cells.add(coordinate)
            elements = node.findall(ns + "f")
            if elements:
                formula = elements[0]
                if len(elements) != 1 or formula.attrib or len(formula) or not formula.text:
                    raise ValueError("Invalid or duplicate cell formula")
                formulas[f"{sheet_name}!{coordinate}"] = "=" + formula.text
            if sum(len(text) for text in node.itertext()) > 2048:
                raise ValueError("Cell exceeds limits")
        elif node.tag == ns + "f":
            if parent is None or parent.tag != ns + "c":
                raise ValueError("Cell formula outside a worksheet cell")
        elif node.tag == ns + "dataValidation":
            if (parent is None or parent.tag != ns + "dataValidations"
                    or parents.get(parent) is not xml or node.get("type") != "list"
                    or len(node) != 1 or node[0].tag != ns + "formula1"):
                raise ValueError("Unsupported workbook data validation")
        elif node.tag == ns + "formula1":
            if (parent is None or parent.tag != ns + "dataValidation" or node.attrib or len(node)
                    or not re.fullmatch(r"=Reference!\$[A-Z]{1,2}\$2:\$[A-Z]{1,2}\$[0-9]{1,2}", node.text or "")):
                raise ValueError("Unsupported workbook validation formula")
    return formulas


def _validate(content, profile, synthetic, control):
    import openpyxl

    if not synthetic and sha256(content).hexdigest() != profile["sha256"]:
        raise ValueError("Bundle does not match the release catalog")
    names = (["Source"] if synthetic else []) + profile["sheets"]
    expected = _PACKAGE_PARTS | {f"xl/worksheets/sheet{i}.xml" for i in range(1, len(names) + 1)}
    with ZipFile(BytesIO(content)) as zipped:
        parts = zipped.infolist()
        if len(names) > 16 or len(parts) != len(expected) or {p.filename for p in parts} != expected:
            raise ValueError("Unexpected workbook package")
        if sum(p.file_size for p in parts) > _EXPANDED_LIMIT or any(p.flag_bits & 1 for p in parts):
            raise ValueError("Workbook package exceeds limits")
        relationship_targets = {
            "officeDocument": {"xl/workbook.xml"}, "core-properties": {"docProps/core.xml"},
            "extended-properties": {"docProps/app.xml"}, "styles": {"styles.xml", "xl/styles.xml"},
            "theme": {"theme/theme1.xml", "xl/theme/theme1.xml"},
            "worksheet": {f"xl/worksheets/sheet{i}.xml" for i in range(1, len(names) + 1)},
        }
        package_formulas = {}
        sheet_ids = []
        worksheet_relationships = {}
        for part in parts:
            control.check()
            raw = zipped.read(part)
            if not raw.startswith(b"<") or b"<!DOCTYPE" in raw or b"<!ENTITY" in raw or b"\x00" in raw:
                raise ValueError("Unexpected workbook XML")
            xml = ElementTree.fromstring(raw)
            worksheet = re.fullmatch(r"xl/worksheets/sheet([0-9]+)\.xml", part.filename)
            if worksheet:
                package_formulas.update(_worksheet_formulas(xml, names[int(worksheet[1]) - 1]))
                continue
            if part.filename == "xl/workbook.xml":
                sections = xml.findall(_SHEET_NS + "sheets")
                sheets = xml.findall(f".//{_SHEET_NS}sheet")
                if len(sections) != 1 or list(sections[0]) != sheets or [s.get("name") for s in sheets] != names:
                    raise ValueError("Ambiguous workbook sheet inventory")
                sheet_ids = [s.get(_REL_ID) for s in sheets]
                if None in sheet_ids or len(set(sheet_ids)) != len(names):
                    raise ValueError("Ambiguous workbook sheet IDs")
            relation_ids = set()
            for node in xml.iter():
                tag = node.tag.rsplit("}", 1)[-1]
                if tag in {"externalReference", "externalReferences", "oleObjects", "controls", "hyperlinks",
                           "definedName", "extLst", "legacyDrawing", "drawing", "connection", "f"} or tag.startswith("formula"):
                    raise ValueError("Unsupported workbook feature")
                if tag == "Relationship":
                    target = node.get("Target", "").lstrip("/")
                    kind = node.get("Type", "").rsplit("/", 1)[-1]
                    relation_id = node.get("Id")
                    if (not relation_id or relation_id in relation_ids or node.get("TargetMode")
                            or target not in relationship_targets.get(kind, set())):
                        raise ValueError("Unsupported or duplicate workbook relationship")
                    relation_ids.add(relation_id)
                    if kind == "worksheet":
                        if part.filename != "xl/_rels/workbook.xml.rels":
                            raise ValueError("Worksheet relationship outside the workbook")
                        worksheet_relationships[relation_id] = target
                if tag == "Override":
                    content_type = node.get("ContentType", "").lower()
                    if ("macro" in content_type or "vba" in content_type or "activex" in content_type
                            or node.get("PartName") == "/xl/workbook.xml" and content_type !=
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"):
                        raise ValueError("Unsupported workbook content type")
        expected_relationships = {
            relation_id: f"xl/worksheets/sheet{index}.xml"
            for index, relation_id in enumerate(sheet_ids, 1)
        }
        if worksheet_relationships != expected_relationships:
            raise ValueError("Worksheet relationships do not match the catalog")
        if package_formulas != profile["formulas"]:
            raise ValueError("Workbook XML formulas do not match the catalog")
    wb = openpyxl.load_workbook(BytesIO(content), read_only=True, keep_links=False)
    try:
        if wb.sheetnames != names:
            raise ValueError("Workbook type mismatch")
        if synthetic and wb["Source"]["A1"].value != "SYNTHETIC DEMONSTRATION DATA — NO LIVE ODOO DATA":
            raise ValueError("Missing synthetic source label")
        formulas = {}
        for sheet in wb:
            control.check()
            if sheet.max_row is None or sheet.max_row > 32 or sheet.max_column is None or sheet.max_column > 64:
                raise ValueError("Worksheet exceeds limits")
            for row in sheet.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str) and len(cell.value) > 2048:
                        raise ValueError("Cell exceeds limits")
                    if cell.data_type == "f":
                        formulas[f"{sheet.title}!{cell.coordinate}"] = cell.value
            if sheet.title in profile["headers"] and [c.value for c in sheet[2]] != profile["headers"][sheet.title]:
                raise ValueError("Workbook columns do not match the catalog")
        if formulas != profile["formulas"]:
            raise ValueError("Workbook formulas do not match the catalog")
        control.check()
    finally:
        wb.close()


def generate(destination, filename, control):
    environment = {key: value for key, value in os.environ.items()
                   if key.upper() in {"SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP"}}
    environment.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    deadline = monotonic() + _GENERATION_SECONDS
    with control.condition:
        control.check()
        process = subprocess.Popen(
            [sys.executable, "-s", str(ROOT_DIR / "scripts/generate_all_hr_templates.py"),
             "--output-dir", str(destination), "--workbook", filename],
            cwd=ROOT_DIR, env=environment, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, shell=False,
        )
    with process as child:
        try:
            while True:
                control.check()
                remaining = deadline - monotonic()
                if remaining <= 0:
                    control.stop("timeout")
                    control.check()
                try:
                    if child.wait(timeout=min(0.1, remaining)):
                        raise RuntimeError("Workbook generator failed")
                except subprocess.TimeoutExpired:
                    continue
                control.check()
                return
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


@contextmanager
def _claim(owner, callback, operation):
    now = monotonic()
    with _lock:
        for ledger in (_seen, _uncertain):
            for key in [key for key, expiry in ledger.items() if expiry <= now]:
                del ledger[key]
        claimed = (
            callback not in _seen and operation not in _uncertain and owner not in _active
            and len(_active) < 2 and len(_seen) < _LEDGER_LIMIT
            and len(_uncertain) + len(_active) < _LEDGER_LIMIT
        )
        if callback not in _seen and len(_seen) < _LEDGER_LIMIT:
            _seen[callback] = now + _REPLAY_SECONDS
        if claimed:
            _active.add(owner)
    try:
        yield claimed
    finally:
        if claimed:
            with _lock:
                _active.remove(owner)


def _deliver(bot, chat, user, request, artifact, caption, control):
    if (artifact.owner_ref != (user, chat) or artifact.run_or_request_ref != request
            or artifact.verification_status != "verified" or len(artifact.content) != artifact.size
            or sha256(artifact.content).hexdigest() != artifact.digest):
        raise PermissionError("Workbook owner or snapshot mismatch")

    def authorize():
        if not _authorized(user, chat):
            raise PermissionError("Workbook recipient authorization changed")

    with control.admission(before_dispatch=authorize):
        try:
            response = bot.send_document(
                chat, TEMPLATES_CATALOG[artifact.workbook_type]["file"], caption=caption,
                content=artifact.content, timeout=max(0.01, min(45, artifact.expiry - monotonic())),
            )
        except Exception:
            return "uncertain"
        if not isinstance(response, dict):
            return "uncertain"
        if response.get("ok") is False and type(response.get("error_code")) is int and 400 <= response["error_code"] < 500:
            return "rejected"
        result = response.get("result")
        if response.get("ok") is True and isinstance(result, dict):
            recipient = result.get("chat")
            document = result.get("document")
            if (isinstance(recipient, dict) and recipient.get("id") == chat
                    and type(result.get("message_id")) is int and result["message_id"] > 0
                    and isinstance(document, dict) and isinstance(document.get("file_id"), str)
                    and document["file_id"]):
                return "acknowledged"
        return "uncertain"


def handle_workbook(bot, chat, user, message, callback, data, *, control=None):
    """Handle only explicit catalog callbacks received from the existing private-chat adapter."""
    if (not _authorized(user, chat) or type(message) is not int or message <= 0
            or not isinstance(callback, str) or not 0 < len(callback) <= 128):
        return
    owner = (user, chat)
    operation = (owner, message, data)
    with _claim(owner, (owner, callback), operation) as claimed:
        bot.answer_callback_query(callback)
        if not claimed:
            return
        prefix, _, kind = data.partition(":")
        mode = {"get_tpl": "bundled", "gen_tpl": "synthetic"}.get(prefix, "actual_data")
        request = uuid4().hex
        trace = {"version": 1, "run_or_request_ref": request, "workbook_type": kind if kind in _PROFILE else None,
                 "generation_mode": mode, "generation_status": "not_started",
                 "verification_status": "not_verified", "delivery_status": "not_attempted"}
        status, cleanup = "unavailable", "not_required"
        owned_control = control is None
        control = control if control is not None else ExecutionControl()
        control.set_run_deadline(monotonic() + _REQUEST_SECONDS)
        try:
            if kind in _PROFILE and mode in {"bundled", "synthetic"}:
                tpl = TEMPLATES_CATALOG[kind]
                relative = tpl["file"]
                control.check()
                if mode == "synthetic":
                    status = "failed_generation"
                    with TemporaryDirectory(prefix=f"tg-workbook-{request}-") as workspace:
                        cleanup = "pending"
                        root = Path(workspace) / "output"
                        trace["generation_status"] = "started"
                        generate(root, relative.name, control)
                        trace["generation_status"] = "generated"
                        status = "invalid_artifact"
                        expected = root / relative.relative_to("templates")
                        content = _regular_file(root, expected)
                        for directory in (root / "master", root / "modular"):
                            info = directory.lstat()
                            if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                                raise ValueError("Unexpected generated directory")
                            if {child.name for child in directory.iterdir()} != (
                                {relative.name} if directory == expected.parent else set()
                            ):
                                raise ValueError("Unexpected generated output")
                        if {p.name for p in root.iterdir()} != {"master", "modular"}:
                            raise ValueError("Unexpected generated directory")
                    cleanup = "removed"
                else:
                    status = "invalid_artifact"
                    content = _regular_file(ROOT_DIR, ROOT_DIR / relative)
                    trace["generation_status"] = "bundled"
                control.check()
                _validate(content, _PROFILE[kind], mode == "synthetic", control)
                with control.condition:
                    control.check()
                    artifact_id = uuid4().hex
                    artifact = Artifact(1, artifact_id, owner, request, mode, kind, artifact_id, "xlsx",
                                        len(content), sha256(content).hexdigest(), "verified", control.run_deadline,
                                        content)
                    trace.update(artifact_id=artifact.artifact_id, opaque_storage_ref=artifact.opaque_storage_ref,
                                 verification_status=artifact.verification_status, size=artifact.size,
                                 digest=artifact.digest, format=artifact.format)
                status = "expired"
                try:
                    delivery = _deliver(bot, chat, user, request, artifact, tpl["caption"] + "\n" + _SOURCE_LABEL, control)
                except ExecutionStopped as stopped:
                    if stopped.status == "inconclusive":
                        trace["delivery_status"] = "uncertain"
                    raise
                trace["delivery_status"] = delivery
                status = "completed" if delivery == "acknowledged" else delivery
                if owned_control:
                    control.finish()
        except ExecutionStopped as stopped:
            if trace["delivery_status"] in {"acknowledged", "uncertain"}:
                trace["delivery_status"] = "uncertain"
                status = "uncertain"
            else:
                status = "expired" if stopped.reason == "timeout" else "cancelled"
        except PermissionError:
            if status != "failed_generation":
                status = "denied"
        except FileNotFoundError:
            if mode == "bundled":
                status = "unavailable"
        except Exception:
            # Keep diagnostics finite and never expose local paths, process output or transport errors.
            pass
        finally:
            if trace["generation_status"] == "started":
                trace["generation_status"] = "interrupted" if status in {"expired", "cancelled"} else "failed"
            if cleanup == "pending":
                cleanup = "removed" if not Path(workspace).exists() else "failed"
            if status == "uncertain":
                with _lock:
                    _uncertain[operation] = monotonic() + _REPLAY_SECONDS
            trace.update(status=status, cleanup=cleanup)
            log_telegram_audit(user, chat, "workbook_artifact", trace)
        if status != "completed" and _authorized(user, chat):
            bot.send_message(chat, _UNAVAILABLE if mode == "actual_data" else _MESSAGES[status])
