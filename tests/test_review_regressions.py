"""Synthetic end-to-end review, input budget and detector cases."""
import subprocess
import sys

import numpy as np
import openpyxl
import pytest

from paperconan import _audit as audit, _drill as drill, collisions, io
from paperconan._adjudicated_html import _match_finding, _visible_scan_findings
from paperconan._drill_render import render_explain
from paperconan._formula_cache import OoxmlFormulaInspectionLimit, inspect_ooxml_formula_cache
from paperconan._sheet import Sheet
from paperconan.fetch import _http
from paperconan.fetch._resolve import match_signals


def test_cross_file_sheet_flags():
    scan = dict(scan_stats=dict(sheets=[dict(file=f, sheet="S") for f in "abc"]),
                cross_sheet_findings=[dict(kind="cross_sheet_value_overlap", file_a="a", file_b="b",
                                           sheet_a="a::S", sheet_b="b::S", severity="medium")])
    assert [r["has_findings"] for r in drill.sheets(scan)["sheets"]] == [True, True, False]


def test_summary_records_are_not_unrouted_signals():
    scan = dict(digit_distribution=[dict(p=1e-8, fdr_significant=False)],
                decimal_endings=[dict(top=[])])
    assert drill.overview(scan)["coverage"]["routing_complete"]
    scan["decimal_endings"].append(dict(top=[[34, 15]]))
    scan["digit_distribution"].append(dict(fdr_significant=True))
    assert drill.overview(scan)["coverage"]["families_not_seeded"] == {
        "digit_distribution": 1, "decimal_endings": 1}


def test_ranking_and_disambiguated_report_refs():
    blocks = []
    for i, (kind, severity) in enumerate([("constant_ratio", "high")] * 3 + [("exact_linear", "medium")]):
        f = dict(kind=kind, severity=severity, rule="check", likely_benign="check units")
        blocks.append(dict(file=str(i), sheet="S", block=dict(rows="1-8", cols="1-2"),
                           relations=[f, dict(f, likely_benign="check scale")]))
    scan = dict(relations_blocks=blocks)
    assert [l["strongest"] for l in drill.overview(scan)["locations"]] == ["high"] * 3 + ["medium"]
    key = next(key for key, _ in drill._raw_seed_pairs(scan) if key.endswith("#1"))
    assert "check scale" in render_explain(drill.explain(scan, key))
    item = _match_finding(_visible_scan_findings(scan), {"finding_id": key})
    assert item["finding"] is blocks[0]["relations"][1]


def test_full_refuses_before_read(tmp_path, monkeypatch):
    p = tmp_path / "a.csv"
    p.write_text("1,2")
    root = tmp_path / "input"
    root.mkdir()
    (root / "link.csv").symlink_to(p)
    (root / "a.csv").write_text("3,4")
    monkeypatch.setattr(audit, "load_table", lambda path: pytest.fail("unexpected read"))
    scan = dict(input_dir=str(root), scan_stats=dict(files=[dict(file="a.csv", size=0, mtime_ns=0)]))
    for name in ("../a.csv", "a.csv", "link.csv"):
        seed = dict(file=name, sheet="S", block_rows="1-2", block_cols="1-2")
        assert "unavailable" in drill._reread_evidence(scan, seed, {})


def test_worksheet_xml_limit(tmp_path, monkeypatch):
    wb = openpyxl.Workbook()
    wb.active["A1"] = "a" * 5000
    path = tmp_path / "large.xlsx"
    wb.save(path)
    monkeypatch.setenv("PAPERCONAN_OOXML_FORMULA_METADATA_BYTES", "2048")
    with pytest.raises(OoxmlFormulaInspectionLimit) as error:
        inspect_ooxml_formula_cache(path)
    assert error.value.details["member"].startswith("xl/worksheets/")


@pytest.mark.parametrize("host", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "[::1]",
                                  "[::ffff:127.0.0.1]", "0x7f000001", "localhost."])
def test_non_public_address_rejected(host):
    with pytest.raises(_http.URLPolicyError):
        _http.resolve_http_url("https://example.org", f"http://{host}/")


def test_direct_and_related_match():
    for candidate in (dict(doi="ABC"), dict(related_dois=["ABC"])):
        assert match_signals(candidate, dict(doi="abc"))["doi_in_related"]


def test_dimensionless_sheet_and_ragged_cap(monkeypatch):
    monkeypatch.setattr(io, "_MAX_CELLS", 1000)
    sheet, cells = io._fill_sheet_from_rows(([i] for i in range(900)), 0, 0, 0)
    assert cells == 900 and sheet.cell(899, 0) == 899
    assert sheet._ints.dtype == np.bool_
    assert io._fill_sheet_from_rows([[1] * 600, [1]], 0, 0, 0)[0] is None


def test_read_only_cli_avoids_scientific_imports(tmp_path):
    path = tmp_path / "scan.json"
    path.write_text('{"relations_blocks":[]}')
    subprocess.run([sys.executable, "-c",
                    "import sys, paperconan; paperconan.main(['overview', sys.argv[1]]); "
                    "assert not {'scipy','numpy','openpyxl'}.intersection(sys.modules)", str(path)], check=True)


def test_outlier_and_offset_drift():
    def kinds(x, y):
        sheet = Sheet.from_rows(np.column_stack([x, y]).tolist())
        return {f["kind"] for f in audit.detect_relations(sheet, 0, len(x), 0, 2, ["a", "b"])}

    rng = np.random.default_rng(233)
    x = rng.uniform(1, 2, 30)
    assert "sum_constant" in kinds(x, 50 - x)
    assert "sum_constant" not in kinds(np.r_[x, 1e10], np.r_[50 - x + rng.random(30), 50 - 1e10])
    y = x + .375
    y[24:] += rng.random(6)
    assert "partial_constant_offset" in kinds(x, y)
    assert "partial_constant_offset" not in kinds(x, y + np.arange(30) * 8e-10)
    assert "partial_constant_offset" not in kinds(np.r_[x, 1e10], np.r_[x + rng.random(30) + 50, 0])


def test_shifted_values_beside_shared_axis():
    values = np.random.default_rng(53).random(12)
    a = {(i, 0): i + .25 for i in range(12)}
    b = dict(a)
    a.update({(i, 1): float(v) for i, v in enumerate(values)})
    b.update({(i, 1): float(v) for i, v in enumerate(np.roll(values, 1))})
    hits = audit.detect_collisions({("a", "X"): a, ("b", "Y"): b})
    shifted = next(f for f in hits if f["kind"] == "cross_sheet_value_overlap")
    assert shifted["shared_value_count"] == 12
    assert shifted["fraction_of_smaller"] == 1
    assert not shifted.get("axis_overlap")


def test_pdf_budget_precedes_extraction(monkeypatch):
    from paperconan._extract import tables_to_sheets

    class Table:
        cells = [(0, 1, 1, 2), (1, 2, 2, 3)]

        def extract(self):
            pytest.fail("oversized PDF table reached extraction")

    monkeypatch.setattr(io, "_MAX_CELLS", 3)
    assert tables_to_sheets("d", [("a", Table())]) == {"d!a": None}


def test_tail_signature_cache_is_bounded_and_optional(monkeypatch):
    grids = {("a", str(j)): {(i, 0): j + i + .1234567 for i in range(10)} for j in range(4)}
    original = collisions._decimal_tail_signature
    calls = []

    def counting(value, **kwargs):
        calls.append(value)
        return original(value, **kwargs)

    monkeypatch.setattr(collisions, "_decimal_tail_signature", counting)
    cached = audit.detect_collisions(grids)
    assert len(calls) == 40
    monkeypatch.setattr(io, "_MAX_CELLS", 1)
    assert audit.detect_collisions(grids) == cached
    assert len(calls) > 80


def test_image_budget_precedes_metadata_read(tmp_path, monkeypatch):
    image = pytest.importorskip("PIL.Image")
    from paperconan.image._assets import prepare_image_assets

    source = tmp_path / "input"
    source.mkdir()
    image.new("RGB", (25, 25)).save(source / "panel.png")
    monkeypatch.setenv("PAPERCONAN_MAX_IMAGE_PIXELS", "100")
    monkeypatch.setattr(image.Image, "getexif", lambda self: pytest.fail("read metadata before cap"))
    assets, errors = prepare_image_assets(str(source), str(tmp_path / "out"))
    assert not assets and "PAPERCONAN_MAX_IMAGE_PIXELS=100" in errors[0]["error"]


def test_overview_keeps_planted_offsets_beside_count_grids(tmp_path):
    """Track the reader's first page on a mixture of grids and continuous measurements."""
    targets = set()
    for i in range(24):
        rng = np.random.default_rng(83 + i)
        name = f"sample{i:02}.csv"
        if i < 12:
            level = rng.integers(50, 200, 24)
            a, b = np.round((level + rng.integers(-2, 3, (2, 24))) / (193 + i), 6)
        else:
            a, b = np.round(rng.uniform(0, 1, (2, 40)), 8)
            b[10:16] = np.round(a[10:16] + .175351, 8)
            targets.add(name)
        np.savetxt(tmp_path / name, np.c_[a, b], delimiter=",", fmt="%.8f")
    scan = audit.scan_dir(tmp_path, tmp_path / "audit", write_html=False, write_json=False)
    page = drill.overview(scan)["locations"]
    visible = {p["location"].split(" :: ")[0] for p in page if "local_offset_run" in p["families"]}
    assert visible == targets
