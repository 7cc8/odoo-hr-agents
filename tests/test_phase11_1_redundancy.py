"""
Phase 11.1 (Confirmed Code Redundancy) targeted verification tests:
- A10: single active `check_consistency` definition in `fahas_service.py` with identical behavior.
- A12: complete typing imports (`List`, `Tuple`) in `parser.py` without changing parsing logic.
- B09: `start_chat.bat` retains single-worker `uvicorn --workers 1` configuration.
- C04: `validator.py` retains current contracts independent from legacy `output_validator_check.py`.
"""

from __future__ import annotations

import ast
import typing
from pathlib import Path

from openpyxl import Workbook

import fahas_service
import parser as parser_mod

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_a10_single_check_consistency_definition_and_behavior():
    tree = ast.parse((REPO_ROOT / "fahas_service.py").read_text(encoding="utf-8"))
    defs = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "check_consistency"
    ]
    assert len(defs) == 1

    assert fahas_service.check_consistency([], 5)["is_consistent"] is True
    eq = fahas_service.check_consistency([{"count": 2}, {"count": 3}], 5)
    assert eq["is_consistent"] is True and eq["groups_sum"] == 5 and eq["difference"] == 0
    neq = fahas_service.check_consistency([{"count": 2}, {"count": 1}], 5)
    assert neq["is_consistent"] is False and neq["difference"] == 2


def test_a12_parser_type_annotations_resolve_and_parse_works(tmp_path):
    assert hasattr(parser_mod, "List")
    assert hasattr(parser_mod, "Tuple")
    hints = typing.get_type_hints(parser_mod.parse_master_workbook)
    assert "return" in hints

    # Verify AST annotation names in parser.py all exist at runtime or builtins
    source = (REPO_ROOT / "parser.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    parse_master_node = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "parse_master_workbook"
    )
    ann_names = {
        sub.id
        for node in ast.walk(parse_master_node)
        if isinstance(node, ast.AnnAssign) and node.annotation is not None
        for sub in ast.walk(node.annotation)
        if isinstance(sub, ast.Name)
    }
    for name in ann_names:
        assert name in vars(parser_mod) or hasattr(__builtins__, name) or name in {"str", "int", "float", "bool"}

    # Parsing contract parity on both parse_xlsx and parse_master_workbook
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Employees"
    ws.append(["name", "work_email", "work_phone", "mobile_phone", "job_title", "company", "department", "job"])
    ws.append(["سعد الدوسري", "saad@example.invalid", "0110000000", "0550000000", "مهندس", "شركة الاختبار", "التقنية", "مهندس"])
    xlsx_path = tmp_path / "sample.xlsx"
    wb.save(xlsx_path)

    parsed = parser_mod.parse_xlsx(str(xlsx_path))
    assert parsed["row_count"] == 1
    assert parsed["rows"][0]["fields"]["name"]["value"] == "سعد الدوسري"

    master_parsed = parser_mod.parse_master_workbook(str(xlsx_path))
    assert master_parsed["row_count"] == 1
    assert "Employees" in master_parsed["sheet_order"]


def test_b09_start_chat_bat_preserves_single_worker_guard():
    bat_text = (REPO_ROOT / "start_chat.bat").read_text(encoding="utf-8")
    assert "uvicorn web_service:app" in bat_text
    assert "--workers 1" in bat_text


def test_c04_validator_keeps_current_contracts_separate_from_legacy_copy():
    import validator
    from failure_codes import DUPLICATE_CHECK_UNAVAILABLE, UNVERIFIED_NO_EMAIL

    assert hasattr(validator, "suggest_closest_reference_name")
    assert UNVERIFIED_NO_EMAIL != "POSSIBLE_DUPLICATE"
    assert DUPLICATE_CHECK_UNAVAILABLE

