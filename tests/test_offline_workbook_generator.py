from pathlib import Path

import openpyxl
import pytest

from scripts.generate_all_hr_templates import generate_all


def test_bulk_workbooks_are_generated_in_a_new_directory(tmp_path: Path) -> None:
    destination = tmp_path / "workbooks"
    generate_all(destination)

    generated = sorted(destination.glob("modular/*.xlsx"))
    assert len(generated) == 13
    master = destination / "master" / "Master_Client_Onboarding_Template.xlsx"
    book = openpyxl.load_workbook(master, read_only=True)
    try:
        assert len(book.sheetnames) >= 13
        assert any(
            value == "شركة تجريبية 1"
            for sheet in book.worksheets
            for row in sheet.values
            for value in row
        )
    finally:
        book.close()

    original = generated[0].read_bytes()
    with pytest.raises(FileExistsError):
        generate_all(destination)
    assert generated[0].read_bytes() == original
