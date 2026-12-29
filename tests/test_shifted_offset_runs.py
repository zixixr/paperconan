"""Synthetic traces with a known row shift and additive offset."""
import csv
import random

import numpy as np
import pytest

from paperconan import _audit, scan_dir
from paperconan._coverage import ScanCoverage
from paperconan._drill import overview
from paperconan._sheet import Sheet


def traces():
    rng = random.Random(17)
    a = [rng.randrange(-2500, -1800) for _ in range(256)]
    b = [rng.randrange(-3000, -2500) for _ in range(256)]
    b[80:240] = [x - 490 for x in a[16:176]]
    return np.array([a, b], dtype=float).T / 10000


def test_shifted_run_reaches_the_report(tmp_path):
    with (tmp_path / "signals.csv").open("w", newline="") as fh:
        csv.writer(fh).writerows([["Signal A", "Signal B"], *traces()])
    scan = scan_dir(str(tmp_path), str(tmp_path / "out"), write_md=False, write_html=False)
    (hit,) = [f for block in scan["relations_blocks"] for f in block["relations"]
              if f["kind"] == "shifted_offset_run"]
    assert hit["rows_a"] == [18, 177] and hit["rows_b"] == [82, 241]
    assert hit["row_shift"] == 64 and hit["run_length"] == hit["n"] == 160
    assert hit["offset"] == pytest.approx(-0.049)
    assert hit["severity"] == "high" and hit["profile_action"] == "kept"
    assert {18, 177, 82, 241} <= set(hit["evidence"]["highlight_rows"])
    assert hit["likely_benign"]
    first = overview(scan)["locations"][0]
    assert first["strongest"] == "high" and "shifted_offset_run" in first["families"]


def detect(values, **kwargs):
    sheet = Sheet.from_rows(values.tolist())
    return _audit.detect_shifted_offset_runs(sheet, 0, len(values), 0, 2, ["A", "B"], **kwargs)


@pytest.mark.parametrize("scale", [1.0, 1e-14, 1e12])
def test_negative_lag_and_scale(scale):
    (hit,) = detect(traces()[:, ::-1] * scale)
    assert hit["row_shift"] == -64 and hit["run_length"] == 160
    assert hit["offset"] / scale == pytest.approx(0.049)


def test_breaks_at_missing_or_mismatched_value():
    for value in [np.nan, np.inf, -0.27]:
        data = traces()
        data[112, 1] = value
        (hit,) = detect(data)
        assert hit["rows_a"] == [50, 176] and hit["rows_b"] == [114, 240]


def test_controls():
    a, b = traces().T
    rng = np.random.default_rng(42)
    t = np.arange(len(a))
    for x, y in [(a, a - 0.049), (a, np.roll(b, -64)), (a, np.roll(a, 64)),
                 (a, rng.permutation(b)), (a, rng.random(len(a))),
                 (t, t + 0.049), (t % 7, (t + 1) % 7 + 0.049),
                 (a, 2 * b), (a, b + t * 1e-10)]:
        assert detect(np.column_stack((x, y))) == []


def test_multiple_lags_do_not_reverify_the_shorter_run(monkeypatch):
    data = np.random.default_rng(29).random((9000, 2)).round(5)
    data[5000:6500, 1] = data[100:1600, 0] + 0.13
    data[7000:8200, 1] = data[100:1300, 0] + 0.13
    monkeypatch.setattr(_audit, "_SHIFT_BUDGET", 4000)
    coverage = ScanCoverage(1)
    (hit,) = detect(data, coverage=coverage)
    assert hit["rows_a"] == [101, 1600] and hit["rows_b"] == [5001, 6500]
    assert not coverage.limitations


@pytest.mark.parametrize("limit", ["_SHIFT_MAX_CELLS", "_SHIFT_BUDGET"])
def test_limits_are_visible(monkeypatch, limit):
    coverage = ScanCoverage(1)
    monkeypatch.setattr(_audit, limit, 1)
    assert detect(traces(), coverage=coverage) == []
    assert coverage.limitations == [dict(scope="detector", detector="detect_shifted_offset_runs",
                                         reason="detector_compute_budget_limit")]
