"""Public detector exports, legacy imports and the offline experiment boundary."""
from __future__ import annotations

import subprocess
import sys
import textwrap

from paperconan import _audit, _local_runs, _sheet, collisions, detectors, io


def test_engineering_modules_expose_scanner_boundaries():
    from paperconan import collisions, detectors, io, schema

    assert callable(io.load_table)
    assert callable(detectors.detect_relations)
    assert callable(detectors.prefilter_relation_finding)
    assert callable(collisions.detect_collisions)
    assert schema.VALID_PROFILES == ("review", "forensic", "triage")


def test_image_modules_expose_report_integration_boundaries():
    from paperconan.image import ImageDependencyError
    from paperconan.image._evidence import EvidenceBudget, registered_preview_data_uri

    assert issubclass(ImageDependencyError, RuntimeError)
    assert EvidenceBudget(1).consume(1)
    assert callable(registered_preview_data_uri)


def test_scanner_detectors_are_exported_by_their_domain_modules():
    public = set(detectors.__all__) | set(collisions.__all__)
    for name, function in vars(_audit).items():
        if name.startswith("detect_"):
            assert name in public
            owner = collisions if name in collisions.__all__ else detectors
            assert getattr(owner, name) is function
    assert detectors.detect_relations.__module__ == detectors.__name__
    assert collisions.detect_collisions.__module__ == collisions.__name__
    assert detectors.detect_local_pair_runs is _local_runs.detect_local_pair_runs


def test_offline_ratio_helpers_are_lazy_and_still_importable(tmp_path):
    code = """
        import sys
        from paperconan import _audit
        _audit.scan_dir(sys.argv[1], sys.argv[1] + "/audit")
        assert 'paperconan._ratio_experiments' not in sys.modules
        from paperconan._audit import _classify_ratio_structure
        from paperconan import _ratio_experiments
        assert _classify_ratio_structure is _ratio_experiments._classify_ratio_structure
    """
    (tmp_path / "table.csv").write_text("a,b\n1,2\n3,4\n", encoding="utf-8")
    subprocess.run([sys.executable, "-c", textwrap.dedent(code), str(tmp_path)], check=True)


def test_reader_trims_labels_but_in_memory_sheet_preserves_source_text():
    assert io.is_num is _audit.is_num is _sheet.is_num
    assert io._coerce_cell is _audit._coerce_cell is _sheet._coerce_cell
    row = ["  label  ", "  ", " 1.25 ", " NaN "]
    assert list(map(io._coerce_cell, row)) == ["label", None, 1.25, "NaN"]
    sheet = _sheet.Sheet.from_rows([row])
    assert [sheet.cell(0, i) for i in range(len(row))] == ["  label  ", None, 1.25, " NaN "]
