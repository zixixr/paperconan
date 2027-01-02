"""Synthetic scanner and evidence regression cases."""
import io
import zipfile

import numpy as np
import pytest

from paperconan import _audit as audit, io as table_io
from paperconan._extract import tables_to_sheets
from paperconan._html import _render_cross_sheet_examples
from paperconan._sheet import Sheet
from paperconan.fetch._download import _tabular_content_error
from paperconan.fetch._files import is_tabular


@pytest.mark.parametrize("ext", ["xls", "xlsm", "xlsb"])
def test_excel_attachments(ext):
    name = "Supplement." + ext.upper()
    assert is_tabular(name)
    assert _tabular_content_error(name, b"plain text")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as workbook:
        workbook.writestr("[Content_Types].xml", "")
        workbook.writestr("xl/workbook.bin" if ext == "xlsb" else "xl/workbook.xml", "")
    data = bytes.fromhex("d0cf11e0a1b11ae1") if ext == "xls" else buf.getvalue()
    assert _tabular_content_error(name, data) is None


def test_small_distinct_numbers_and_true_repeats():
    assert audit.last_significant_digit(1.236e-5) == "6"
    assert audit.last_significant_digit(1.236e15) == "6"
    values = np.linspace(1.1e-5, 9e-5, 100)

    def repeats():
        sheet = Sheet.from_rows([[v] for v in values])
        return [f for f in audit.detect_within_column_patterns(sheet, 0, 100, 0, 1, ["v"])
                if f["kind"] == "within_col_value_duplication"]

    assert not repeats()
    values[:60] = 1.123e-5
    assert repeats()[0]["dup_count"] == 60


def test_identifier_precision():
    row = ["1" * 400, str(2**53 + 1), str(2**53 - 1)]
    for sheet in (Sheet.from_rows([row]), audit._fill_sheet_from_rows([row], 0, 0, 0)[0]):
        assert [sheet.cell(0, c) for c in range(3)] == row[:2] + [2**53 - 1]
    assert type(audit._calamine_cell(float(2**53))) is float


def test_docx_anchor(tmp_path):
    document = pytest.importorskip("docx").Document()
    table = document.add_table(rows=2, cols=3)
    table.cell(0, 0).merge(table.cell(1, 1)).text = "23"
    table.cell(1, 2).text = "23"
    document.save(tmp_path / "d.docx")
    sheet = audit.load_table(tmp_path / "d.docx")["d!t1"]
    assert sheet.cell(0, 0) == sheet.cell(1, 2) == 23
    assert sheet.cell(0, 1) is sheet.cell(1, 0) is sheet.cell(1, 1) is None


def test_document_budget_counts_padding_and_prior_tables(monkeypatch):
    monkeypatch.setattr(table_io, "_MAX_CELLS", 5)
    tables = [("a", [["1", "2"]]), ("b", [["3"], ["4", "5"]])]
    assert tables_to_sheets("d", tables) == {"d!a": [[1, 2]], "d!b": None}


def test_combined_extent_deduplicates_before_cap(tmp_path, monkeypatch):
    (tmp_path / "panels.csv").write_text(
        "Mean foci count,n\n1,3\n2,4\n3,5\n4,6\n5,7\n\n"
        "Percent,n\n1.23,3\n2.36,4\n3.21,5\n4.12,6\n5.22,7\n")
    monkeypatch.setattr(audit, "_MAX_FINDINGS_PER_BLOCK", 1)
    monkeypatch.setattr(audit, "detect_relations", lambda *args: [
        dict(kind="identical_column", rule="same pair", severity="high")])
    extra = dict(kind="local_ratio_run", orientation="cols", rule="across", severity="high")
    monkeypatch.setattr(audit, "detect_local_pair_runs",
                        lambda *args, panels, **kwargs: [extra] if panels else [])
    original = audit.detect_grim_grimmer
    spans = []

    def probe(sheet, start, end, *args):
        spans.append((start, end))
        return original(sheet, start, end, *args)

    monkeypatch.setattr(audit, "detect_grim_grimmer", probe)
    scan = audit.scan_dir(tmp_path, tmp_path / "out", write_html=False, evidence=False)
    assert spans == [(1, 6), (8, 13)]
    assert scan["relations_blocks"][-1]["relations"][0]["rule"] == "across"


def test_tail_report_and_severity(tmp_path):
    cross = dict(kind="cross_sheet_decimal_tail_reuse", file="s", rule="check",
                 examples=[dict(decimal_tail="123456", row_a=2, value_a=1.123456, row_b=4)])
    assert "123456" in _render_cross_sheet_examples(cross)
    scan = dict(input_dir=".", n_files=1, n_blocks_with_findings=1, digit_distribution=[],
                decimal_endings=[], cross_sheet_findings=[cross], relations_blocks=[
                    dict(file="s", sheet="a", block=dict(rows="1-9"),
                         relations=[dict(kind="constant_offset", severity="low")])])
    audit.write_markdown_report(scan, tmp_path / "r.md")
    text = (tmp_path / "r.md").read_text()
    assert "123456" in text and "Medium-severity findings (0)" in text
    assert "Low-severity findings (1)" in text


def test_workbook_large_integral_numbers_agree(tmp_path):
    import openpyxl

    book = openpyxl.Workbook()
    book.active.append([2**53, 2**53 + 2, 10**20, str(2**53 + 1)])
    path = str(tmp_path / "numbers.xlsx")
    book.save(path)
    left = audit._load_workbook_calamine(path)["Sheet"]
    right = audit._load_workbook_openpyxl(path)["Sheet"]
    for c in range(4):
        assert left.cell(0, c) == right.cell(0, c)
        assert type(left.cell(0, c)) is type(right.cell(0, c))
    assert left.cell(0, 3) == str(2**53 + 1)
