"""Cross-panel, cross-file and row reuse detectors."""
from __future__ import annotations

import math
import os
import re
import sys
from collections import Counter

import numpy as np

from . import io
from ._detector_common import (
    _AXIS_CONTEXT_LABEL_RE,
    _ROW_REL_MAX_ROWS,
    _ROW_REL_MIN_COLS,
    _attach_benign,
    _excel_column_ranges,
    _longest_constant_ratio_run,
    _norm_label,
    _note_detector_cap,
    _row_label,
    _shared_frac_is_small_denominator,
    _sig_frac_digits,
)
from ._precision import _sigfigs_and_frac
from ._profiles import apply_profile_to_findings
from .io import col_array, find_numeric_blocks, header_for

__all__ = [
    "_axis_columns",
    "_grid_from_rows",
    "_is_axis_progression",
    "_value_delta",
    "detect_collisions",
    "detect_cross_sheet_column_duplicates",
    "detect_recurring_row_vectors",
    "detect_row_pair_shared_fraction",
    "detect_scaled_row_reuse",
    "detect_short_row_reuse",
    "detect_within_row_shared_fraction",
    "detect_within_sheet_fraction_reuse",
    "figure_key",
    "value_tweak_subtype",
]


# Short-run row reuse (detect_short_row_reuse): the long-run detectors above miss the
# "Supporting Data Values" layout, where each sub-panel is its own 1-4 row block and the
# copied/scaled segment is only 3-8 columns, so this path accepts a much shorter run.
#
# What makes such a run improbable is the TOLERANCE, not the size of the numbers: the
# per-column ratios of two independent rows spread over O(0.1-1), so a second column
# landing within _SHORT_ROW_RTOL of the first is ~1e-4 and a 3-cell run ~1e-8. The
# precision floor below exists for a different reason — coarse or integer data lives on a
# grid fine enough to manufacture exact ties, which no tolerance argument covers.
#
# That floor therefore counts FRACTIONAL DIGITS: how finely the value was recorded.
# Significant figures conflate precision with magnitude — at three decimals 12.346 and
# 7.891 are the same measurement precision but 5 vs 4 sig figs — and one rejected cell in
# the middle of a run splits it below _SHORT_ROW_MIN_COLS, taking the whole relation with
# it. tests/test_short_row_precision_gate.py pins that pair of cases, and the separation
# between this bar and `_can_pin_a_ratio` that had to come with it.
_SHORT_ROW_MIN_COLS = int(os.environ.get("PAPERCONAN_SHORT_ROW_MIN_COLS", "3"))
_SHORT_ROW_MIN_FRAC_DIGITS = int(os.environ.get("PAPERCONAN_SHORT_ROW_MIN_FRAC_DIGITS", "3"))
# Tighter than _ROW_REL_RTOL: a short ratio run has fewer cells to corroborate the
# constant, so the constancy must be crisp to stay clear of chance.
_SHORT_ROW_RTOL = float(os.environ.get("PAPERCONAN_SHORT_ROW_RTOL", "1e-4"))
# A constant ratio between two ADJACENT rows is a smooth-curve step only when it spans ~the
# whole row (every column scales together). A run over a proper sub-range is a copied+scaled
# segment, not a curve — so the low-divisor pass fires only on runs BELOW this fraction of the
# comparable (both-finite) columns.
_SHORT_ROW_WHOLE_FRAC = float(os.environ.get("PAPERCONAN_SHORT_ROW_WHOLE_FRAC", "0.85"))
# Per-sheet cap on high-precision candidate rows (bounds the O(rows^2) pair loop).
_SHORT_ROW_MAX_ROWS_PER_SHEET = int(os.environ.get("PAPERCONAN_SHORT_ROW_MAX_ROWS", "400"))
# A run value that recurs often across the sheet is QUANTIZED (a k/19 normalization grid,
# a dose-response plateau), so two rows sharing it is not distinctive — the same trap
# `detect_decimal_tail_clustering` guards. A genuine reuse duplicates values that are
# otherwise unique to the two rows (freq 2-4); anything above this is a common-pool match.
_SHORT_ROW_MAX_VALUE_FREQ = int(os.environ.get("PAPERCONAN_SHORT_ROW_MAX_VALUE_FREQ", "8"))
# The remaining detector compute budgets. Module constants rather than in-function
# literals so a truncation they cause can be reproduced in a test and tuned by an
# operator, per the PAPERCONAN_* convention — as in-function literals they could
# only be driven by editing the source, which is why their wiring went unverified.
_RECURRING_VEC_BUDGET = int(os.environ.get("PAPERCONAN_RECURRING_VEC_BUDGET", "3000000"))
_WITHIN_ROW_VEC_BUDGET = int(os.environ.get("PAPERCONAN_WITHIN_ROW_VEC_BUDGET", "2000000"))
_SCALED_ROW_BUDGET = int(os.environ.get("PAPERCONAN_SCALED_ROW_BUDGET", "4000000"))
# How many row pairs a folded rectangle names. The reader needs the shape of the
# match and a few rows to check against the paper; the count carries the rest.
_ROW_REUSE_EXAMPLE_ROWS = int(os.environ.get("PAPERCONAN_ROW_REUSE_EXAMPLE_ROWS", "5"))
# How many label pairs a fold retains for consumers that must decide about the
# whole rectangle. Past this the finding says so and those consumers abstain.
_ROW_REUSE_LABEL_CAP = int(os.environ.get("PAPERCONAN_ROW_REUSE_LABEL_CAP", "200"))
_SHORT_ROW_BUDGET = int(os.environ.get("PAPERCONAN_SHORT_ROW_BUDGET", "4000000"))
_WITHIN_ROW_FRAC_BUDGET = int(os.environ.get("PAPERCONAN_WITHIN_ROW_FRAC_BUDGET", "8000000"))
_ROW_PAIR_FRAC_BUDGET = int(os.environ.get("PAPERCONAN_ROW_PAIR_FRAC_BUDGET", "40000000"))


def _grid_from_rows(sheet, min_decimal_places=3, max_rows=200):
    """Build {(r, c): rounded_value} of decimal-bearing numeric cells from a Sheet.
    Only keeps non-integer values with >= min_decimal_places decimals in a sane range —
    these are the values whose bit-identical reuse across tables is suspicious."""
    grid = {}
    nm = sheet.numeric
    rmax = min(sheet.nrows, max_rows)
    for ri in range(rmax):
        for ci in range(sheet.ncols):
            fv = nm[ri, ci]
            if math.isnan(fv):
                continue
            if fv != int(fv) and 0.001 <= abs(fv) < 100000:
                s = repr(float(fv))
                if "." in s and "e" not in s.lower():
                    frac = s.split(".", 1)[1]
                    if len(frac) >= min_decimal_places:
                        grid[(ri, ci)] = round(fv, 9)
    return grid




# Matches a figure id inside a sheet name: an optional "extended/ED/ex" marker
# followed by a figure number, e.g. "Figure 5o", "exFig.6b-e", "ED_Fig8b", " exFig.6i".
# Three namespaces, because a supplementary or extended-data figure is a DIFFERENT
# display item from the main figure of the same number. Reading them as one is not a
# cosmetic mislabel: `figure_key` equality is what annotates an overlap as expected and
# downgrades its severity, so collapsing them suppresses real cross-figure duplication.
# Separators are permissive (`SourceData_ED_Fig6`, `Extended Data Figure 6`) and the
# marker may follow "fig" as well as precede it (`Fig S2b`).
_FIG_RE = re.compile(
    r"(?:(?P<lead>ext(?:ended)?(?:[\s._-]*data)?|ed|ex|supp(?:l(?:ementary|emental)?)?)"
    r"[\s._-]*)?"
    r"fig(?:ure)?[\s._-]*"
    r"(?:(?P<trail>s|e)(?=[\s._-]*\d))?[\s._-]*"
    r"0*(?P<number>\d+)",
    re.I,
)
_FIG_EXTENDED_RE = re.compile(r"^(?:ext|ed|ex)", re.I)
_FIG_SUPPLEMENTARY_RE = re.compile(r"^(?:supp|s$)", re.I)
_CONTROL_BASELINE_LABEL_RE = re.compile(
    r"\b(?:control|ctrl|baseline|vehicle|untreated|wt|wild[- ]?type|reference|mock|"
    r"naive|sham|pbs|dmso)\b|参照|对照|基线",
    re.I,
)
def figure_key(sheet_name):
    """Normalize a sheet name into a figure identity like 'main:5' or 'ext:6'.

    Returns None when no figure number can be parsed (e.g. 'Sheet1'). Two sheets
    with the SAME key are panels of the same display item — sharing data between
    them (a combined growth curve and its per-replicate breakdown) is expected and
    should not read as a cross-experiment duplication.
    """
    if not sheet_name:
        return None
    m = _FIG_RE.search(str(sheet_name))
    if not m:
        return None
    marker = (m.group("lead") or m.group("trail") or "").lower()
    if _FIG_EXTENDED_RE.match(marker):
        namespace = "ext"
    elif _FIG_SUPPLEMENTARY_RE.match(marker):
        namespace = "supp"
    else:
        namespace = "main"
    return f"{namespace}:{m.group('number')}"


def _value_delta(ga, gb):
    """Characterize HOW two near-duplicate grids differ, so a clean re-plot can be
    told apart from a copy-then-tweak.

    - modified_cells: same (row,col) position, different value — only meaningful when
      the two tables share a layout; the copy-then-tweak fingerprint.
    - only_in_a / only_in_b: value-multiset members unique to each side (layout-robust).
    - pattern:
        value_tweaked : >=1 cell changed in place (most interesting — possible edit)
        perfect_dup   : identical value multisets, no in-place edits (clean re-plot)
        superset      : one side's values strictly contain the other's (e.g. an extra
                        replicate column — main shows n=5, extended shows n=6)
        value_divergent : both sides hold values the other lacks (partial overlap)
    """
    modified = sum(1 for k, v in ga.items() if k in gb and gb[k] != v)
    ca, cb = Counter(ga.values()), Counter(gb.values())
    shared = sum((ca & cb).values())
    only_a = sum(ca.values()) - shared
    only_b = sum(cb.values()) - shared
    # The value multiset is layout-robust, so decide on it FIRST: identical content is
    # a perfect_dup even if the two tables lay it out at different offsets (modified_cells
    # is then just a layout-shift artifact, meaningful only when layouts align).
    if only_a == 0 and only_b == 0:
        pattern = "perfect_dup"
    elif only_a == 0 or only_b == 0:
        pattern = "superset"
    elif modified > 0:
        pattern = "value_tweaked"
    else:
        pattern = "value_divergent"
    return dict(pattern=pattern, modified_cells=modified,
                shared_values=shared, only_in_a=only_a, only_in_b=only_b)


def value_tweak_subtype(delta: dict | None) -> str | None:
    """Sub-classify a ``value_tweaked`` cross-sheet overlap from an existing ``_value_delta``
    result, without changing detector output (reads fields only).

    - ``copy_then_edit``: a near-perfect copy with only a handful of cells retyped — the
      strongest manual-edit fingerprint (the page #8 pattern). Worth surfacing to judges.
    - ``block_edit``: a heavier rewrite of a shared block.
    - ``None``: not a ``value_tweaked`` pattern.

    Descriptive only — KEEP/DROP is unchanged; ``perfect_dup`` / ``mass`` / high-fraction
    overlaps stay KEEP-protected exactly as before.
    """
    if not delta or delta.get("pattern") != "value_tweaked":
        return None
    modified = delta.get("modified_cells") or 0
    shared = delta.get("shared_values") or 0
    denom = shared + modified
    if modified <= 3 or (denom and modified / denom <= 0.02):
        return "copy_then_edit"
    return "block_edit"


def _decimal_tail_signature(v, min_tail_digits=5, skip_decimal_digits=1):
    """Return a low-order decimal fingerprint for copy-then-edit detection.

    A common manual-edit fingerprint is that the leading integer/decimal digit is
    changed while the long fractional tail is left intact. For example,
    0.808902488 -> 0.908902488 preserves ``08902488`` after the first decimal
    digit. Short displayed decimals are ignored so ordinary one-decimal grids do
    not become tail matches.
    """
    try:
        fv = abs(float(v))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(fv):
        return None
    s = f"{fv:.9f}".rstrip("0").rstrip(".")
    if "." not in s:
        return None
    frac = s.split(".", 1)[1]
    if len(frac) < skip_decimal_digits + min_tail_digits:
        return None
    tail = frac[skip_decimal_digits:]
    # Padded/quantized tails such as 00000 or 99999 have little forensic value.
    if len(set(tail)) <= 1:
        return None
    return tail


def _tail_entries(grid, min_digits=5, skip=1):
    for pos, value in grid.items():
        sig = _decimal_tail_signature(value, min_tail_digits=min_digits, skip_decimal_digits=skip)
        if sig:
            yield pos, value, sig


def _tail_inverse(entries):
    inverse = {}
    for pos, value, sig in entries:
        bucket = inverse.setdefault(sig, [])
        # Keep one extra entry to mark a tail too frequent for the pair search.
        if len(bucket) <= 20:
            bucket.append((pos, value))
    return inverse


def _detect_decimal_tail_reuse_for_pair(
    ga,
    gb,
    *,
    min_tail_digits=5,
    skip_decimal_digits=1,
    min_matches=8,
    entries=None, inv=None,
):
    """Find one aligned block where values differ but decimal tails are reused.

    This is layout-tolerant: if a table is pasted a few rows lower/upper, matching
    cells still share the same (row_delta, col_delta). Grouping by that offset
    distinguishes a copied block from isolated coincidental tail matches.
    """
    if entries is None:
        entries = _tail_entries(ga, min_tail_digits, skip_decimal_digits)
    if inv is None:
        inv = _tail_inverse(_tail_entries(gb, min_tail_digits, skip_decimal_digits))
    by_offset = {}
    for ka, va, sig in entries:
        matches = inv.get(sig) or []
        # A very frequent tail is usually a quantization artifact; do not let it
        # create a combinatorial cloud of weak matches.
        if len(matches) > 20:
            continue
        for kb, vb in matches:
            if math.isclose(float(va), float(vb), rel_tol=1e-9, abs_tol=1e-12):
                continue
            off = (kb[0] - ka[0], kb[1] - ka[1])
            by_offset.setdefault(off, []).append((ka, kb, float(va), float(vb), sig))

    if not by_offset:
        return None
    off, pairs = max(by_offset.items(), key=lambda kv: len(kv[1]))
    if len(pairs) < min_matches:
        return None
    pairs = sorted(pairs, key=lambda p: (p[0][0], p[0][1], p[1][0], p[1][1]))
    return {
        "offset": off,
        "pairs": pairs,
        "tail_match_count": len(pairs),
        "min_tail_digits": min_tail_digits,
        "skip_decimal_digits": skip_decimal_digits,
    }


def _decimal_tail_constant_transform(pairs):
    """True if the matched value pairs share a constant additive offset (vb = va + k) or a constant
    ratio (vb = va * r). That is a benign linear/derived relationship between the two sheets (a shift,
    rescale, or baseline correction that incidentally preserves the fractional tail), NOT the
    irregular leading-digit edit pattern the detector targets."""
    vp = [(va, vb) for _ka, _kb, va, vb, _sig in pairs if va is not None and vb is not None]
    if len(vp) < 3:
        return False

    def _constant(vals):
        lo, hi = min(vals), max(vals)
        return (hi - lo) <= 1e-4 * max(abs(lo), abs(hi), 1e-9)

    if _constant([vb - va for va, vb in vp]):
        return True
    ratios = [vb / va for va, vb in vp if va not in (None, 0)]
    return len(ratios) >= 3 and _constant(ratios)


_DT_FIXED_DENOM_MAX_N = 400
_DT_FIXED_DENOM_TOL = 1e-6
_DT_FIXED_DENOM_FRAC = 0.85
_DT_AXIS_MIN_N = 6
_DT_FEWTAIL_MIN_PAIRS = 12
_DT_FEWTAIL_DOMINANCE = 0.80
_DT_PERCOL_MIN_GROUP = 3
_DT_LOGLABEL_RE = re.compile(
    r"\b("
    r"titer|titre|cfu|pfu|growth|log ?2|log ?10|log10|log2|"
    r"nt50|ic50|ec50|dilution|dilut|fold|"
    r"od600|od|absorbance|copy|copies|copy number|viral load|"
    r"qpcr|rt-qpcr|pcr|ct|cq|cycle threshold"
    r")\b",
    re.I,
)


def _dt_is_fractional(v):
    return v is not None and abs(float(v) - round(float(v))) > 1e-6


def _dt_fixed_denominator(pairs):
    """Return a benign reason when most decimal-tail values are k/N rates."""
    vals = [
        float(v)
        for _ka, _kb, va, vb, _s in pairs
        for v in (va, vb)
        if v is not None and _dt_is_fractional(v)
    ]
    if len(vals) < 6:
        return None
    need = max(6, math.ceil(_DT_FIXED_DENOM_FRAC * len(vals)))
    for n in range(2, _DT_FIXED_DENOM_MAX_N + 1):
        hit = sum(
            1
            for v in vals
            if abs(v * n - round(v * n)) < _DT_FIXED_DENOM_TOL * max(1, abs(v) * n)
        )
        if hit >= need:
            return f"fixed_denominator:1/{n}"
    return None


def _dt_progression(seq):
    """Conservative arithmetic/geometric progression test for axis-like values."""
    vals = [float(v) for v in seq if v is not None]
    if len(vals) < _DT_AXIS_MIN_N:
        return False
    if len({round(v, 9) for v in vals}) < _DT_AXIS_MIN_N:
        return False
    diffs = [vals[i + 1] - vals[i] for i in range(len(vals) - 1)]
    increasing = all(d > 1e-12 for d in diffs)
    decreasing = all(d < -1e-12 for d in diffs)
    if not (increasing or decreasing):
        return False

    base = min(abs(d) for d in diffs)
    if base and all(
        abs(d / base - round(d / base)) < 1e-4 * max(1, abs(d / base))
        for d in diffs
    ):
        return True

    if all(v != 0 for v in vals) and (all(v > 0 for v in vals) or all(v < 0 for v in vals)):
        ratios = [vals[i + 1] / vals[i] for i in range(len(vals) - 1)]
        return (max(ratios) - min(ratios)) < 1e-3 * max(abs(max(ratios)), abs(min(ratios)), 1e-9)
    return False


def _dt_axis(pairs):
    a = [va for _ka, _kb, va, _vb, _s in sorted(pairs, key=lambda p: (p[0][0], p[0][1]))]
    b = [vb for _ka, _kb, _va, vb, _s in sorted(pairs, key=lambda p: (p[1][0], p[1][1]))]
    return _dt_progression(a) and _dt_progression(b)


def _dt_few_tails(pairs):
    if len(pairs) < _DT_FEWTAIL_MIN_PAIRS:
        return False
    tails = [str(s) for _ka, _kb, _va, _vb, s in pairs if s is not None]
    if not tails:
        return False
    top = max(Counter(tails).values())
    return top >= _DT_FEWTAIL_DOMINANCE * len(tails)


def _dt_per_column_constant(pairs):
    """Return per-column constant offset/ratio reason, or None."""
    groups = {}
    for ka, _kb, va, vb, _s in pairs:
        if va is None or vb is None:
            continue
        groups.setdefault(ka[1], []).append((float(va), float(vb)))
    groups = {c: g for c, g in groups.items() if len(g) >= _DT_PERCOL_MIN_GROUP}
    if len(groups) < 2:
        return None

    def _const(xs):
        lo, hi = min(xs), max(xs)
        return (hi - lo) <= 1e-4 * max(abs(lo), abs(hi), 1e-9)

    offsets = []
    for c, g in sorted(groups.items()):
        diffs = [vb - va for va, vb in g]
        ratios = [vb / va for va, vb in g if va]
        if _const(diffs):
            offsets.append("c%d:%+.4g" % (c, sum(diffs) / len(diffs)))
        elif len(ratios) == len(g) and _const(ratios):
            offsets.append("c%d:x%.4g" % (c, sum(ratios) / len(ratios)))
        else:
            return None
    return "per_column_constant:[%s]" % ",".join(offsets)


def _dt_label_values(v):
    if not v:
        return []
    if isinstance(v, str):
        return [v]
    if isinstance(v, (list, tuple, set)):
        return [str(x) for x in v if x is not None]
    return [str(v)]


def _dt_label_blob(labels):
    parts = []
    for lc in labels or ():
        if not isinstance(lc, dict):
            continue
        for key in ("column_labels", "row_labels", "nearby_labels", "text"):
            parts.extend(_dt_label_values(lc.get(key)))
    return " ".join(parts)


def _dt_log_dilution_candidate(pairs, labels):
    """Return a note-only reason for likely log/dilution integer shifts."""
    diffs = [
        float(vb) - float(va)
        for _ka, _kb, va, vb, _s in pairs
        if va is not None and vb is not None
    ]
    if len(diffs) < 6:
        return None
    near_int = sum(1 for d in diffs if abs(d - round(d)) < 1e-6)
    if near_int < 0.8 * len(diffs):
        return None
    return (
        "log_or_dilution_integer_shift_candidate"
        if _DT_LOGLABEL_RE.search(_dt_label_blob(labels))
        else None
    )


def _decimal_tail_low_reason(pairs):
    if _decimal_tail_constant_transform(pairs):
        return "constant_transform"
    return _dt_fixed_denominator(pairs) or _dt_per_column_constant(pairs)


def _decimal_tail_note_reason(pairs, labels=None):
    if _dt_axis(pairs):
        return "axis_progression"
    if _dt_few_tails(pairs):
        return "constant_fraction_tail"
    return _dt_log_dilution_candidate(pairs, labels)


def _column_cells(grid, c):
    """Row-ordered [(row, value)] for column ``c`` of a decimal grid."""
    return sorted(((r, v) for (r, cc), v in grid.items() if cc == c), key=lambda t: t[0])


def _is_axis_progression(grid, c, min_n=4, rel_tol=1e-4, geo_tol=1e-3):
    """True when column ``c`` is a swept axis: its values lie on an arithmetic
    (constant step) or geometric (constant ratio) progression in row order.

    Catches dose ladders / serial dilutions (1:3 → geometric), time / frequency /
    voltage sweeps (linear → arithmetic) and integer-step index axes. Gaps from
    dropped integer rows are tolerated by fitting against the row index. ``geo_tol``
    is looser than ``rel_tol`` so a serial dilution stored at 3 significant figures
    (33.3 / 11.1 / 3.70 …) still reads as geometric.

    Blind spot worth noting: a *measurement* column that happens to be an exact
    arithmetic/geometric ramp is indistinguishable from an axis here. That is rare in
    real data, and paperconan's within-column arithmetic/geometric detectors flag such
    a column HIGH independently — so a copied exact-progression column is not silenced
    overall, only this one cross-sheet finding would be downgraded.
    """
    cells = _column_cells(grid, c)
    if len(cells) < min_n:
        return False
    rs = [r for r, _ in cells]
    vs = [v for _, v in cells]
    span = rs[-1] - rs[0]
    if span <= 0:
        return False
    # arithmetic: v linear in row index, non-flat
    step = (vs[-1] - vs[0]) / span
    if abs(step) > 1e-12:
        scale = max(abs(v) for v in vs) or 1.0
        if all(abs(v - (vs[0] + step * (r - rs[0]))) <= rel_tol * scale for r, v in cells):
            return True
    # geometric: same-sign nonzero values that are linear in log space
    if all(v != 0 for v in vs) and (all(v > 0 for v in vs) or all(v < 0 for v in vs)):
        logs = [math.log(abs(v)) for v in vs]
        lstep = (logs[-1] - logs[0]) / span
        if abs(lstep) > 1e-9:
            if all(abs(lg - (logs[0] + lstep * (r - rs[0]))) <= geo_tol for (r, _), lg in zip(cells, logs)):
                return True
    return False


def _axis_columns(grids, recur_min=3):
    """Classify, per (file, sheet), which columns are 'axis-like' so a cross-sheet
    overlap that lands only on them can be recognized as a shared-x-axis artifact.

    A column is axis-like if either:
      (A) its values form an arithmetic/geometric progression (a swept axis), or
      (B) its exact value-set recurs as a column across >= ``recur_min`` distinct
          (file, sheet) grids — i.e. the same axis was reused across many panels.
    """
    # (B) fingerprint columns by their value-set; count how many sheets carry each.
    fp_counts = Counter()
    col_fps = {}
    for key, grid in grids.items():
        cols = {c for (_, c) in grid}
        for c in cols:
            vals = frozenset(v for (r, cc), v in grid.items() if cc == c)
            if len(vals) >= 4:
                col_fps[(key, c)] = vals
                fp_counts[vals] += 1
    recurring = {fp for fp, n in fp_counts.items() if n >= recur_min}

    axis = {}
    for key, grid in grids.items():
        cols = {c for (_, c) in grid}
        axis[key] = {c for c in cols
                     if _is_axis_progression(grid, c) or col_fps.get((key, c)) in recurring}
    return axis


def _text_cell(sheet, r, c):
    if sheet is None or r < 0 or c < 0 or r >= sheet.nrows or c >= sheet.ncols:
        return ""
    v = sheet.cell(r, c)
    if isinstance(v, str):
        return v.strip()
    return ""


def _label_context_for_matches(sheet, shared, max_labels=40):
    if sheet is None:
        return {"column_labels": [], "row_labels": [], "nearby_labels": [], "text": ""}
    col_labels, row_labels, nearby = [], [], []
    for (r, c), _v in shared[:max_labels]:
        for rr in range(max(0, r - 3), r):
            label = _text_cell(sheet, rr, c)
            if label:
                col_labels.append(label)
        for cc in range(max(0, c - 3), c):
            label = _text_cell(sheet, r, cc)
            if label:
                row_labels.append(label)
        for rr in range(max(0, r - 2), min(sheet.nrows, r + 3)):
            for cc in range(max(0, c - 2), min(sheet.ncols, c + 3)):
                label = _text_cell(sheet, rr, cc)
                if label:
                    nearby.append(label)

    def uniq(vals):
        out, seen = [], set()
        for val in vals:
            key = val.lower()
            if key not in seen:
                seen.add(key)
                out.append(val)
        return out[:max_labels]

    ctx = {
        "column_labels": uniq(col_labels),
        "row_labels": uniq(row_labels),
        "nearby_labels": uniq(nearby),
    }
    ctx["text"] = " ".join(ctx["column_labels"] + ctx["row_labels"] + ctx["nearby_labels"])
    return ctx


def _shared_cross_sheet_context(ctx_a, ctx_b, pattern, fraction):
    text_a = (ctx_a or {}).get("text", "")
    text_b = (ctx_b or {}).get("text", "")
    both_control = bool(
        _CONTROL_BASELINE_LABEL_RE.search(text_a)
        and _CONTROL_BASELINE_LABEL_RE.search(text_b)
    )
    either_axis = bool(_AXIS_CONTEXT_LABEL_RE.search(text_a) or _AXIS_CONTEXT_LABEL_RE.search(text_b))
    non_perfect = pattern != "perfect_dup" and (fraction is None or fraction < 0.9)
    reason = None
    if non_perfect and both_control:
        reason = "matched cells are labelled as shared control/baseline/reference context"
    elif non_perfect and either_axis:
        reason = "matched cells are labelled as shared axis/coordinate context"
    return {
        "shared_control_or_baseline": bool(non_perfect and both_control),
        "shared_axis_or_coordinate": bool(non_perfect and either_axis),
        "context_reason": reason,
    }


def detect_collisions(grids, profile="review", sheets=None):
    """Find pairs of tables (sheets and/or flat files) with many bit-identical decimal
    values at the SAME (row, col). Catches copy-then-edit data inconsistencies,
    whether the copy lives in another sheet of the same workbook or in a separate file.

    `grids` maps (file, sheet) -> grid (from _grid_from_rows). Returns one dict per
    suspicious pair, with file_a/file_b set so same-file and cross-file pairs are
    distinguishable.

    Severity is context-aware on two axes:

    - SAME figure id (e.g. exFig.6i ↔ exFig.6k-n): the expected combined-vs-individual
      re-plot, downgraded to "low" with an explanatory `context`.
    - SHARED AXIS: when the bit-identical (row,col) cells concentrate (>=80%) on a
      column that is a swept axis / serial-dilution ladder / index reused across panels,
      AND the rest of the table diverges (pattern != perfect_dup), the overlap is just a
      shared x-axis (dose / time / frequency) — downgraded to "low" with `axis_overlap`.
      A full-table duplicate (perfect_dup) is NOT downgraded by this rule.

    Cross-figure overlaps that survive both checks keep their base severity.
    """
    findings = []
    keys = list(grids.keys())
    axis_cols = _axis_columns(grids)
    indexes = {}
    cache_cells = min(io._MAX_CELLS, 200_000)

    def indexed(key):
        nonlocal cache_cells
        if key not in indexes:
            if len(grids[key]) > cache_cells:
                return None, None
            cache_cells -= len(grids[key])
            entries = list(_tail_entries(grids[key]))
            indexes[key] = entries, _tail_inverse(entries)
        return indexes[key]

    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            (fa, sa), (fb, sb) = keys[i], keys[j]
            ga, gb = grids[keys[i]], grids[keys[j]]
            size_a, size_b = len(ga), len(gb)
            smaller = min(size_a, size_b)
            if smaller < 5:
                continue
            same_file = fa == fb
            # label_a / label_b disambiguate sheets when the pair spans two files
            la = sa if same_file else f"{fa}::{sa}"
            lb = sb if same_file else f"{fb}::{sb}"
            scope = "sheets" if same_file else "files"

            fig_a, fig_b = figure_key(sa), figure_key(sb)
            same_figure = bool(same_file and fig_a and fig_b and fig_a == fig_b)
            context = None
            if same_figure:
                context = (f"both sheets belong to the same display item ({fig_a}); "
                           f"a combined panel and its per-replicate breakdown share data "
                           f"by design, so this overlap is expected, not a cross-experiment reuse")

            same_pos = sum(1 for k, v in ga.items() if k in gb and gb[k] == v)
            vals_a, vals_b = set(ga.values()), set(gb.values())
            same_val = len(vals_a & vals_b)

            ctx_fields = dict(figure_a=fig_a, figure_b=fig_b, same_figure=same_figure,
                              delta=_value_delta(ga, gb))
            if context:
                ctx_fields["context"] = context

            position_hit = same_pos >= max(6, smaller * 0.15)
            axis_only = False
            overlap_fields = ctx_fields.copy()
            if position_hit:
                shared = [(k, v) for k, v in ga.items() if k in gb and gb[k] == v]
                examples = shared[:5]
                label_context_a = _label_context_for_matches((sheets or {}).get(keys[i]), shared)
                label_context_b = _label_context_for_matches((sheets or {}).get(keys[j]), shared)
                fraction_of_smaller = same_pos / smaller
                shared_context = _shared_cross_sheet_context(
                    label_context_a,
                    label_context_b,
                    ctx_fields["delta"]["pattern"],
                    fraction_of_smaller,
                )
                # Shared-axis downgrade: if the bit-identical cells concentrate on a
                # column that is a swept/recurring axis AND the rest diverges, this is a
                # shared x-axis, not cross-experiment reuse. A perfect_dup spans every
                # column (incl. measurements), so it is excluded and stays high.
                pair_axis = axis_cols.get(keys[i], set()) | axis_cols.get(keys[j], set())
                on_axis = sum(1 for (_, c), _ in shared if c in pair_axis)
                non_axis_shared = len(shared) - on_axis
                # Downgrade only when the overlap is essentially confined to axis
                # columns: >=80% of shared cells on an axis AND no more than a couple of
                # stray matches off-axis (absolute backstop, so a wide axis can't drag a
                # real measurement overlap under the ratio). A perfect_dup spans every
                # column and is excluded above.
                axis_only = (not same_figure and on_axis >= 0.8 * len(shared)
                             and non_axis_shared <= 3 and same_pos < smaller)
                axis_overlap = axis_only and ctx_fields["delta"]["pattern"] != "perfect_dup"
                if axis_overlap:
                    ctx_fields["axis_overlap"] = True
                    axis_note = ("the bit-identical cells fall on a shared x-axis column "
                                 "(serial-dilution dose, time/frequency sweep, or an index "
                                 "reused across panels), while the measured values differ — "
                                 "a shared axis, not cross-experiment data reuse")
                    ctx_fields["context"] = axis_note
                    ctx_fields["likely_benign"] = axis_note
                if same_figure or axis_overlap:
                    sev = "low"
                else:
                    sev = "high"
                findings.append(dict(
                    kind="cross_sheet_position_identical",
                    file=fa if same_file else f"{fa} + {fb}",
                    file_a=fa, file_b=fb, same_file=same_file,
                    sheet_a=la, sheet_b=lb,
                    size_a=size_a, size_b=size_b,
                    same_position_count=same_pos,
                    fraction_of_smaller=fraction_of_smaller,
                    label_context_a=label_context_a,
                    label_context_b=label_context_b,
                    shared_context=shared_context,
                    examples=[dict(row=k[0] + 1, col=k[1] + 1, value=v) for k, v in examples],
                    severity=sev,
                    **ctx_fields,
                    rule=f"{la} and {lb} share {same_pos}/{smaller} ({same_pos/smaller*100:.0f}%) decimal values at SAME (row,col) across 2 {scope}",
                ))
            overlap_size = smaller
            if axis_only:
                # A shared axis explains the aligned cells, but not a shifted
                # measurement series. Compare the remaining cells separately.
                a = [v for (_, c), v in ga.items() if c not in pair_axis]
                b = [v for (_, c), v in gb.items() if c not in pair_axis]
                vals_a, vals_b = set(a), set(b)
                same_val = len(vals_a & vals_b)
                overlap_size = min(len(a), len(b))
                overlap_fields["non_axis_cells"] = overlap_size
            if (not position_hit or axis_only) and same_val >= max(8, overlap_size * 0.4):
                examples = sorted(list(vals_a & vals_b))[:5]
                findings.append(dict(
                    kind="cross_sheet_value_overlap",
                    file=fa if same_file else f"{fa} + {fb}",
                    file_a=fa, file_b=fb, same_file=same_file,
                    sheet_a=la, sheet_b=lb,
                    size_a=size_a, size_b=size_b,
                    shared_value_count=same_val,
                    fraction_of_smaller=same_val / overlap_size,
                    examples=examples,
                    severity="low" if same_figure else "medium",
                    **overlap_fields,
                    rule=f"{la} and {lb} share {same_val} bit-identical decimal values ({same_val/overlap_size*100:.0f}% of smaller{' non-axis region' if axis_only else ''}) across 2 {scope}",
                ))

            tail_min_matches = max(8, min(20, math.ceil(smaller * 0.03)))
            tail_reuse = _detect_decimal_tail_reuse_for_pair(
                ga,
                gb,
                min_matches=tail_min_matches,
                entries=indexed(keys[i])[0], inv=indexed(keys[j])[1],
            )
            if tail_reuse:
                pairs = tail_reuse["pairs"]
                cells_a = [(ka, va) for ka, _kb, va, _vb, _sig in pairs]
                cells_b = [(kb, vb) for _ka, kb, _va, vb, _sig in pairs]
                label_context_a = _label_context_for_matches((sheets or {}).get(keys[i]), cells_a)
                label_context_b = _label_context_for_matches((sheets or {}).get(keys[j]), cells_b)
                fraction_of_smaller = tail_reuse["tail_match_count"] / smaller
                off_r, off_c = tail_reuse["offset"]
                low_reason = None if same_figure else _decimal_tail_low_reason(pairs)
                note_reason = None
                if same_figure:
                    sev = "low"
                elif low_reason:
                    # Strong benign decimal-tail structures: constant transform,
                    # fixed-denominator rates, or per-column shifts/ratios.
                    sev = "low"
                elif tail_reuse["tail_match_count"] >= 12 or fraction_of_smaller >= 0.10:
                    sev = "high"
                    note_reason = _decimal_tail_note_reason(pairs, (label_context_a, label_context_b))
                else:
                    sev = "medium"
                    note_reason = _decimal_tail_note_reason(pairs, (label_context_a, label_context_b))
                examples = [
                    {
                        "row_a": ka[0] + 1,
                        "col_a": ka[1] + 1,
                        "value_a": va,
                        "row_b": kb[0] + 1,
                        "col_b": kb[1] + 1,
                        "value_b": vb,
                        "decimal_tail": sig,
                    }
                    for ka, kb, va, vb, sig in pairs[:8]
                ]
                tail_fields = dict(overlap_fields)
                tail_fields.pop("non_axis_cells", None)
                if same_figure and "context" not in tail_fields:
                    tail_fields["context"] = context
                tail_benign_reason = low_reason or note_reason
                if tail_benign_reason:
                    tail_fields["tail_benign_reason"] = tail_benign_reason
                findings.append(dict(
                    kind="cross_sheet_decimal_tail_reuse",
                    file=fa if same_file else f"{fa} + {fb}",
                    file_a=fa, file_b=fb, same_file=same_file,
                    sheet_a=la, sheet_b=lb,
                    size_a=size_a, size_b=size_b,
                    tail_match_count=tail_reuse["tail_match_count"],
                    fraction_of_smaller=fraction_of_smaller,
                    offset_rows=off_r,
                    offset_cols=off_c,
                    min_tail_digits=tail_reuse["min_tail_digits"],
                    skip_decimal_digits=tail_reuse["skip_decimal_digits"],
                    label_context_a=label_context_a,
                    label_context_b=label_context_b,
                    examples=examples,
                    severity=sev,
                    **tail_fields,
                    rule=(
                        f"{la} and {lb} share {tail_reuse['tail_match_count']}/{smaller} "
                        f"changed decimal cells with the same long fractional tail at "
                        f"offset ({off_r}, {off_c}) across 2 {scope}"
                    ),
                ))
    apply_profile_to_findings(findings, profile)
    return findings


def _column_axis_like(a):
    """True if a numeric column is an axis/index whose recurrence across panels is mundane: a
    (near-)constant column, a perfect ARITHMETIC progression (time/dose grid), or a perfect
    GEOMETRIC progression (serial-dilution axis) — the latter is legitimately shared across
    dose-response panels and must not read as a cross-experiment duplication."""
    if len(a) < 2:
        return True
    if len({round(float(v), 9) for v in a}) <= 1:
        return True                                   # constant
    scale = max(float(np.max(np.abs(a))), 1e-300)
    diffs = np.diff(a)
    if np.allclose(diffs, diffs[0], atol=1e-9 * scale, rtol=1e-9) and abs(diffs[0]) > 1e-9 * scale:
        return True                                   # arithmetic ladder
    if np.all(np.abs(a) > 1e-12):                     # geometric ladder (serial dilution)
        ratios = a[1:] / a[:-1]
        if np.allclose(ratios, ratios[0], atol=1e-9, rtol=1e-9) and abs(ratios[0] - 1) > 1e-9:
            return True
    return False


def detect_cross_sheet_column_duplicates(grid_sheets, profile="review", min_len=12):
    """B1 — full-column duplication ACROSS different (file, sheet) panels, including the
    integer / 1-decimal columns that `detect_collisions` misses (it grids only >=3-decimal
    values). Two panels that should be independent measurements carrying a byte-identical
    ordered column is a cross-experiment reuse fingerprint (e.g. a comet-assay 'No IR' column
    reproduced across two different figures). Same-figure panels are downgraded to low
    (a combined plot and its per-replicate breakdown legitimately share a column)."""
    if len(grid_sheets) < 2:
        return []                                     # a cross-panel duplicate needs >=2 panels
    # 1) collect candidate columns, deduped to the longest per (file, sheet, col_idx)
    best = {}
    for (fname, sname), sheet in grid_sheets.items():
        for (r0, r1, c0, c1) in find_numeric_blocks(sheet):
            header = header_for(sheet, r0, c0, c1)
            for c in range(c0, c1):
                a = col_array(sheet, r0, r1, c)
                a = a[~np.isnan(a)]
                if len(a) < min_len or _column_axis_like(a):
                    continue
                if len({round(float(v), 9) for v in a}) < max(6, len(a) // 2):
                    continue                          # low-cardinality column recurs benignly
                key = (fname, sname, c)
                if key not in best or len(a) > len(best[key][3]):
                    best[key] = (fname, sname, header[c - c0], a)

    # 2) bucket by exact rounded value-sequence; a bucket with >=2 distinct panels is a dup
    buckets = {}
    for (fname, sname, c), (_f, _s, label, a) in best.items():
        sig = tuple(round(float(v), 6) for v in a)
        buckets.setdefault(sig, []).append((fname, sname, c, label, a))

    findings = []
    for sig, group in buckets.items():
        panels = {(g[0], g[1]) for g in group}
        if len(panels) < 2:
            continue                                  # same-panel identical cols are identical_column's job
        a = group[0][4]
        n = len(a)
        all_int = all(abs(float(v) - round(float(v))) < 1e-9 for v in a)
        # all-integer sequences recur far more benignly (counts, indices) → require length + variety
        if all_int and (n < 25 or len({round(float(v), 9) for v in a}) < max(12, int(0.7 * n))):
            continue
        emitted = 0
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                fa, sa_name, _ca, la, _a = group[i]
                fb, sb_name, _cb, lb, _b = group[j]
                if (fa, sa_name) == (fb, sb_name):
                    continue                          # different columns, same sheet → identical_column
                fig_a, fig_b = figure_key(sa_name), figure_key(sb_name)
                same_figure = fig_a is not None and fig_a == fig_b
                same_file = fa == fb
                scope = "sheets" if same_file else "files"
                sev = "low" if (same_figure or all_int) else "high"
                findings.append(dict(
                    kind="cross_sheet_column_duplicate",
                    file=fa if same_file else f"{fa} + {fb}",
                    file_a=fa, file_b=fb, same_file=same_file,
                    sheet_a=sa_name, sheet_b=sb_name,
                    col_a=la, col_b=lb,
                    size_a=n, size_b=n,
                    same_position_count=n,
                    fraction_of_smaller=1.0,
                    figure_a=fig_a, figure_b=fig_b, same_figure=same_figure,
                    delta={"pattern": "column_duplicate"},
                    examples=[{"value": float(v)} for v in a[:5]],
                    severity=sev,
                    rule=(f"column '{la}' ({sa_name}) and column '{lb}' ({sb_name}) match to 6 decimal "
                          f"places over all {n} values across 2 {scope}"),
                ))
                emitted += 1
                if emitted >= 10:                     # cap per bucket
                    break
            if emitted >= 10:
                break
    apply_profile_to_findings(findings, profile)
    return findings


def _vector_is_patterned(vec):
    """Reject low-information tuples whose recurrence is mundane: near-constant, arithmetic or
    geometric ladders, and all-round-number (multiples of 10 / boundary) tuples."""
    if len({round(v, 6) for v in vec}) < 3:
        return True                                   # near-constant / too few distinct
    d = [vec[i + 1] - vec[i] for i in range(len(vec) - 1)]
    if all(abs(x - d[0]) < 1e-9 for x in d):
        return True                                   # arithmetic ladder
    nz = [v for v in vec if abs(v) > 1e-12]
    if len(nz) == len(vec):
        rat = [vec[i + 1] / vec[i] for i in range(len(vec) - 1)]
        if all(abs(r - rat[0]) < 1e-9 for r in rat):
            return True                               # geometric ladder
    if all(abs(v - round(v / 10.0) * 10.0) < 1e-9 for v in vec):
        return True                                   # all multiples of 10
    return False


# Per-row cell cap for the within-row pass: bounds the O(width * k) window build so one huge
# row (a wide genomics matrix) cannot balloon memory before the budget check fires.
_WR_MAX_ROW_CELLS = int(os.environ.get("PAPERCONAN_WR_MAX_ROW_CELLS", "20000"))

# How wide a repeated within-row segment must be. The floor here is ALREADY graded by what
# the values are and not only by how many there are: an all-integer tuple needs k>=5 with
# >=4 distinct values where anything else needs k>=4. The grading dimension was integer-ness
# alone, and at the short end that orders the evidence backwards -- three values recorded to
# several decimals, repeated exactly at two places, is far more agreement than four values
# recorded to two decimals, which the same floor waves through. So precision is a second
# dimension: a segment may be one column shorter when every cell in it was written finely
# enough that the match cannot be read as coarse-grid coincidence.
#
# WITHIN-ROW ONLY. The cross-figure pass in the same function keeps `min_k`; its docstring
# calls it the most false-positive-prone pass in the engine and it is not what any recorded
# gap asks for.
_WR_SEGMENT_MIN_COLS = int(os.environ.get("PAPERCONAN_WR_SEGMENT_MIN_COLS", "4"))
# The shorter length a finely-recorded segment may use.
_WR_SEGMENT_FINE_MIN_COLS = int(os.environ.get("PAPERCONAN_WR_SEGMENT_FINE_MIN_COLS", "3"))
# Decimals every cell of a short segment must carry. Counted on the round-6 key the window
# index is built from, so 6 is the most this can ask for; asking for more would reject
# everything in silence.
_WR_SEGMENT_FINE_MIN_FRAC_DIGITS = int(
    os.environ.get("PAPERCONAN_WR_SEGMENT_FINE_MIN_FRAC_DIGITS", "5"))
# Short windows get their OWN budget, and cannot spend the one the existing widths spend.
# Sharing it meant each start position cost one window more, the shared budget ran out
# sooner on a large sheet, and the pass reported LESS than before this capability existed --
# measured, as a four-wide finding that vanished from a corpus file whose scan already
# prints "within-row coverage bounded". A capability that subtracts coverage elsewhere is
# not a capability. With a separate counter the wider widths deplete exactly as they did,
# so their reach is unchanged whatever the short pass does.
_WR_SHORT_SEGMENT_BUDGET = int(
    os.environ.get("PAPERCONAN_WR_SHORT_SEGMENT_BUDGET", str(_WITHIN_ROW_VEC_BUDGET // 4)))


def _wr_frac_digits(v):
    """Decimals in `v` as the window index stores it (already rounded to 6)."""
    text = f"{float(v):.6f}".rstrip("0")
    return len(text.split(".")[1]) if "." in text else 0


def _wr_segment_is_long_enough(vec):
    """Is this repeated segment wide enough, given how finely its cells were recorded?"""
    if len(vec) >= _WR_SEGMENT_MIN_COLS:
        return True
    return (len(vec) >= _WR_SEGMENT_FINE_MIN_COLS
            and all(_wr_frac_digits(v) >= _WR_SEGMENT_FINE_MIN_FRAC_DIGITS for v in vec))


def detect_recurring_row_vectors(grid_sheets, profile="review",
                                 min_k=4, max_k=8, max_rows=300, max_findings=20,
                                 coverage=None):
    """B2 — a fixed ordered numeric tuple recurring as a contiguous row-slice across >=3 places
    spanning >=2 figure namespaces. Six independent mice cannot yield the identical six-value
    vector in several arms; a specific high-information tuple reappearing across unrelated figures
    is a copy fingerprint. Guarded hard (this is the most FP-prone pass): >=3 distinct values, no
    arithmetic/geometric/round-number ladders, >=3 occurrences in >=2 figure namespaces, and
    all-integer tuples need k>=5 with >=4 distinct values."""
    # The cross-FIGURE finding needs >=2 distinct figure namespaces; the within-ROW sibling
    # (a segment repeated inside one row) does not. Build the window index whenever EITHER is
    # possible — only the truly trivial single-sheet, unnamed corpus with no wide rows is
    # skipped (bounded by the budget below regardless).
    cross_figure_possible = (
        len({figure_key(s) for (_f, s) in grid_sheets if figure_key(s) is not None}) >= 2)
    occ = {}   # rounded tuple -> list of (file, sheet, figure_key, row, start_col)
    budget = _RECURRING_VEC_BUDGET   # worst-case work on genome-scale papers
    # The window index feeds ONLY the cross-figure path; skip building it entirely otherwise
    # (the within-row pass below scans rows directly).
    for (fname, sname), sheet in (grid_sheets.items() if cross_figure_possible else ()):
        fk = figure_key(sname)
        for (r0, r1, c0, c1) in find_numeric_blocks(sheet):
            for r in range(r0, min(r1, r0 + max_rows)):
                row = []
                for c in range(c0, c1):
                    v = sheet.cell(r, c)
                    row.append(float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None)
                for start in range(len(row)):
                    for k in range(min_k, max_k + 1):
                        window = row[start:start + k]
                        if len(window) < k or any(w is None for w in window):
                            continue
                        key = tuple(round(w, 6) for w in window)
                        occ.setdefault(key, []).append((fname, sname, fk, r, c0 + start))
                        budget -= 1
                if budget <= 0:
                    break
            if budget <= 0:
                break
        if budget <= 0:
            break
    if cross_figure_possible and budget <= 0:
        # The second budget in this function. The within-row pass below has its
        # own; wiring only that one left the cross-figure index — the higher-value
        # signal, a tuple recurring across figures — truncating in silence.
        _note_detector_cap(coverage, "detect_recurring_row_vectors",
                           "detector_cross_figure_budget_limit")

    cands = []
    for vec, places in (occ.items() if cross_figure_possible else ()):
        if len(places) < 3 or _vector_is_patterned(list(vec)):
            continue
        namespaces = {p[2] for p in places if p[2] is not None}
        if len(namespaces) < 2:
            continue                                  # recurrence within one figure is expected
        all_int = all(abs(v - round(v)) < 1e-9 for v in vec)
        if all_int and (len(vec) < 5 or len({round(v, 6) for v in vec}) < 4):
            continue
        # distinct (sheet,row) occurrences so the same cells aren't counted twice
        sites = {(p[0], p[1], p[3]) for p in places}
        if len(sites) < 3:
            continue
        # cells physically covered by all occurrences (file, sheet, row, col) — used to merge the
        # many overlapping windows that a single long recurring row-run produces. The file is part
        # of the key so two files that share a sheet name ('Sheet1') are not conflated.
        cells = {(p[0], p[1], p[3], p[4] + off) for p in places for off in range(len(vec))}
        cands.append((vec, places, namespaces, sites, cells))

    # Dedup by occurrence-cell overlap: a long recurring row-segment yields many overlapping
    # windows (k=4..8, shifted) at the SAME cells. Keep the strongest (most occurrences, then
    # longest) and drop any candidate whose covered cells overlap >=50% with a kept one, so one
    # physical recurring run reports as one finding.
    cands.sort(key=lambda x: (-len(x[3]), -len(x[0])))
    kept = []
    for c in cands:
        cells = c[4]
        if any(len(cells & k[4]) >= 0.5 * min(len(cells), len(k[4])) for k in kept):
            continue
        kept.append(c)

    findings = []
    _capped = False   # set only where a loop is actually abandoned
    # Cells of every finding this call emits, from BOTH passes. The within-row note below
    # asks what the reader can see, and the two kinds share this list, this `max_findings`
    # and one page -- scoping it to the within-row pass alone called a place uncovered
    # while its cross-figure sibling was reporting it.
    reported_cells = set()
    for vec, places, namespaces, sites, _cells in kept:
        sheets_hit = sorted({p[1] for p in places})
        loc = "; ".join(sheets_hit[:6])
        files_hit = sorted({p[0] for p in places})
        findings.append(dict(
            kind="recurring_row_vector",
            file="; ".join(files_hit)[:120],
            file_a=files_hit[0], file_b=files_hit[-1], same_file=len(files_hit) == 1,
            sheet="; ".join(sheets_hit)[:120],
            sheet_a=sheets_hit[0], sheet_b=sheets_hit[-1],
            vector=[float(v) for v in vec],
            size_a=len(sites), size_b=len(sites),
            same_position_count=len(sites),
            fraction_of_smaller=1.0,
            n_occurrences=len(sites),
            n_figures=len(namespaces),
            same_figure=False,
            delta={"pattern": "recurring_row_vector"},
            pattern="recurring_row_vector",
            examples=[{"value": float(v)} for v in vec],
            severity="high" if (len(vec) >= 5 and len(sites) >= 3) else "medium",
            rule=(f"the {len(vec)}-value vector {list(vec)} recurs at {len(sites)} places across "
                  f"{len(namespaces)} figures ({loc})")))
        reported_cells |= _cells
        if len(findings) >= max_findings:
            _capped = True
            break

    # Within-ROW member of the same family: the identical high-precision segment appearing at
    # >=2 NON-OVERLAPPING positions of ONE row (two cohorts of a row carrying the same tuple —
    # JCI196944 Fig S2H's CNO row). Scanned per-row DIRECTLY, not via the block index above: a
    # sparse sub-panel (S2H sits in columns the grid segmentation never blocks) would otherwise
    # be invisible. Same gates as the cross-figure path; the repeat corroborates itself, so one
    # figure namespace is enough.
    wr_budget = _WITHIN_ROW_VEC_BUDGET
    wr_short_budget = _WR_SHORT_SEGMENT_BUDGET
    wr_cands = []
    for (fname, sname), sheet in grid_sheets.items():
        fk = figure_key(sname)
        for r in range(sheet.nrows):
            seq = []
            for c in range(sheet.ncols):
                v = sheet.cell(r, c)
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    seq.append((c, float(v)))
                    if len(seq) >= _WR_MAX_ROW_CELLS:  # cap width so one huge row can't OOM
                        break
            # The within-row pass has its own shortest segment, so this precondition
            # must use THAT: keeping `min_k` here would drop every row too narrow for
            # two four-wide copies before a three-wide pair was ever considered.
            if len(seq) < 2 * min(min_k, _WR_SEGMENT_FINE_MIN_COLS):
                continue
            # per-row value frequency, keyed with the SAME quantization as the window (round-6)
            # so bucket and key agree at every magnitude: a value from a small quantized pool
            # (k/19 grid, dose plateau) recurs far more than the copies, unlike a copied segment.
            row_freq = Counter(round(v, 6) for _c, v in seq)
            wins = {}
            wr_min_k = min(min_k, _WR_SEGMENT_FINE_MIN_COLS)
            # Which cells were recorded finely enough for a SHORT segment to be allowed.
            # Computed once per row so the check below costs a lookup, and consulted before
            # a short window is indexed at all: widening the width range without this made
            # every start position cost an extra window, the within-row budget ran out
            # sooner on a large sheet, and the pass reported LESS than before the capability
            # was added. Measured -- a four-wide finding disappeared from a corpus file that
            # prints "within-row coverage bounded". A short window that cannot pass the
            # precision gate later is work that buys nothing, so it is never indexed.
            fine = [_wr_frac_digits(v) >= _WR_SEGMENT_FINE_MIN_FRAC_DIGITS for _c, v in seq]
            for start in range(len(seq)):
                for k in range(wr_min_k, max_k + 1):
                    if start + k > len(seq):
                        break
                    if k < _WR_SEGMENT_MIN_COLS:
                        # A short window that cannot clear the precision gate later is work
                        # that buys nothing, so it is not indexed at all.
                        if wr_short_budget <= 0 or not all(fine[start:start + k]):
                            continue
                        wr_short_budget -= 1
                    else:
                        wr_budget -= 1
                    wins.setdefault(tuple(round(seq[start + o][1], 6) for o in range(k)),
                                    []).append(start)
                if wr_budget <= 0:                     # gate INSIDE the loop, not per-row
                    break
            for vec, starts in wins.items():
                if len(starts) < 2 or _vector_is_patterned(list(vec)) or len(set(vec)) < 3:
                    continue
                if not _wr_segment_is_long_enough(vec):
                    continue
                all_int = all(abs(v - round(v)) < 1e-9 for v in vec)
                if all_int and (len(vec) < 5 or len(set(vec)) < 4):
                    continue
                chosen, last_end = [], -1
                for s in sorted(set(starts)):
                    if s >= last_end:                 # non-overlapping occurrences only
                        chosen.append(s)
                        last_end = s + len(vec)
                # quantized-pool signature is freq >> copies (not merely > copies): suppress only
                # when a value recurs beyond twice the copy count, else a genuine repeat whose
                # value happens to appear a couple extra times in a wide row is wrongly dropped.
                if len(chosen) >= 2 and max(row_freq[v] for v in vec) <= 2 * len(chosen):
                    cells = {(fname, sname, r, seq[s + o][0])
                             for s in chosen for o in range(len(vec))}
                    source_columns = [
                        [seq[s + offset][0] for offset in range(len(vec))]
                        for s in chosen
                    ]
                    wr_cands.append((
                        vec, fname, sname, fk, r, chosen, cells, source_columns,
                    ))
            if wr_budget <= 0:
                break
        if wr_budget <= 0:
            break
    if wr_budget <= 0:
        print("[paperconan] detect_recurring_row_vectors: within-row coverage bounded",
              file=sys.stderr)
        _note_detector_cap(coverage, "detect_recurring_row_vectors",
                           "detector_within_row_budget_limit")
    if wr_short_budget <= 0:
        # Reported separately: this one bounds only the short-segment widths, and reading it
        # as the line above would overstate what was left unscanned.
        _note_detector_cap(coverage, "detect_recurring_row_vectors",
                           "detector_within_row_short_budget_limit")
    # One physical repeat yields many overlapping windows (k=4..8) — keep the strongest (most
    # copies, then longest) per row, dropping >=50%-cell-overlap duplicates.
    # Short candidates are ranked AFTER every wider one, then by the existing key. A
    # three-wide window sitting inside a genuine four-wide repeat can occur at a third
    # place the fourth column does not agree on, which gives it more copies -- so under
    # the copies-first key alone it won the pool and the four-wide finding was dropped
    # against it as an overlapping duplicate. The reader then lost the fourth column's
    # agreement entirely: a shorter, weaker statement REPLACING a longer one rather than
    # being added beside it. The leading term is constant False for every candidate at or
    # above the ordinary width, so their order among themselves is untouched.
    wr_cands.sort(key=lambda x: (len(x[0]) < _WR_SEGMENT_MIN_COLS, -len(x[5]), -len(x[0])))
    wr_kept = []
    wr_folded = []
    for c in wr_cands:
        absorbed = next((kc for kc in wr_kept
                         if c[1:5] == kc[1:5]
                         and len(c[6] & kc[6]) >= 0.5 * min(len(c[6]), len(kc[6]))), None)
        if absorbed is not None:
            # The fold is right for the shifted windows one physical repeat produces, and
            # those are what it almost always sees. It is NOT right when the folded
            # candidate also repeats somewhere the kept finding never reaches: that place
            # corroborates nothing already on the page, and it leaves with the candidate.
            #
            # Selection is deliberately unchanged. Rescuing such a candidate whole was
            # tried and withdrawn: it enters `wr_kept` carrying its overlapping
            # occurrences too, becomes a suppressor for later candidates, and drops
            # findings the fold used to keep -- silently, and without moving the finding
            # count, so a count-based check cannot see it. A cure for a silent loss must
            # not be one. What is fixed here is the silence: the drop is recorded, so a
            # reader is told the pass held something back rather than being shown a page
            # that looks complete.
            wr_folded.append(c)
            continue
        wr_kept.append(c)
    for vec, fn, sn, fk, r, chosen, _cells, source_columns in wr_kept:
        occurrences = []
        for zero_based_columns in source_columns:
            columns = [column + 1 for column in zero_based_columns]
            ranges = _excel_column_ranges(columns)
            occurrences.append({
                "row": r + 1,
                "col_start": columns[0],
                "col_end": columns[-1],
                "columns": columns,
                "ranges": ranges,
                "range": ",".join(ranges),
            })
        coordinate_text = " ↔ ".join(
            occurrence["range"]
            for occurrence in occurrences
        )
        findings.append(dict(
            kind="within_row_repeated_segment",
            file=fn, file_a=fn, file_b=fn, same_file=True,
            sheet=sn, sheet_a=sn, sheet_b=sn, same_sheet=True,
            vector=[float(v) for v in vec],
            row=r + 1, row_idx=r, occurrences=occurrences,
            # same_position_count = matched CELLS (values x copies), consistent with the sibling
            # cross-sheet kinds, so evidence weighting isn't driven by the bare copy count.
            size_a=len(vec) * len(chosen), size_b=len(vec) * len(chosen),
            same_position_count=len(vec) * len(chosen),
            fraction_of_smaller=1.0, n_occurrences=len(chosen),
            figure_a=fk, figure_b=fk, same_figure=fk is not None,
            delta={"pattern": "within_row_repeat"}, pattern="within_row_repeat",
            examples=[{"value": float(v)} for v in vec],
            severity="high",
            rule=(f"the {len(vec)}-value segment {[round(float(v), 6) for v in vec]} repeats at "
                  f"{len(chosen)} non-overlapping positions within row {r + 1} of {sn} "
                  f"({coordinate_text})")))
        reported_cells |= _cells
        if len(findings) >= max_findings:
            _capped = True
            break

    # Asked of what REACHED the reader, and so only once that is settled. Asking it of
    # everything the fold selected is a wider set: the loop above stops at `max_findings`,
    # so a selected candidate can contribute cells to the answer and never appear on any
    # page. The note then stays silent about a place nothing covers -- a false all-clear,
    # which is the direction `_note_detector_cap` exists to avoid, and review found real
    # papers hitting that cap on this detector.
    folded_independent = sum(
        1 for c in wr_folded
        if any(not ({(c[1], c[2], c[4], col) for col in cols} & reported_cells)
               for cols in c[7]))
    if folded_independent:
        _note_detector_cap(coverage, "detect_recurring_row_vectors",
                           "detector_within_row_folded_independent_repeat",
                           count=folded_independent)

    if _capped:
        _note_detector_cap(coverage, "detect_recurring_row_vectors", "detector_finding_limit",
                           limit=max_findings)
    apply_profile_to_findings(findings, profile)
    return findings


def detect_within_sheet_fraction_reuse(grid_sheets, profile="review", min_cells=10):
    """B3 — two numeric blocks in the SAME sheet whose positionally-corresponding cells reproduce
    each other's HIGH-PRECISION decimal fractions while their integer parts differ by whole numbers
    (e.g. two dose-response matrices where every cell shares the 5-decimal fraction but the value
    was shifted by an integer). detect_relations only compares columns within one block and
    detect_collisions only compares distinct sheets, so this matrix-to-matrix within-sheet reuse
    has no other detector. The precision + integer-shift + coverage requirements make chance
    coincidence negligible."""
    findings = []
    for (fname, sname), sheet in grid_sheets.items():
        grids = []
        for (r0, r1, c0, c1) in find_numeric_blocks(sheet):
            cells = {}
            for r in range(r0, r1):
                for c in range(c0, c1):
                    v = sheet.cell(r, c)
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        cells[(r - r0, c - c0)] = float(v)
            if len(cells) >= min_cells:
                grids.append(((r0, r1, c0, c1), cells))
        best = None                                            # keep only the strongest pair per sheet
        for i in range(len(grids)):
            for j in range(i + 1, len(grids)):
                (ba, ca), (bb, cb) = grids[i], grids[j]
                common = [k for k in ca if k in cb]
                if len(common) < min_cells:
                    continue
                shared = int_diffs = hp = 0
                fracs, diffset = set(), set()
                for k in common:
                    x, y = ca[k], cb[k]
                    d = y - x
                    # Per-cell tolerance at THIS cell's magnitude, not the block-wide max. A single
                    # extreme value (a huge integer coordinate like distanceToTSS ~3.6e6, or a
                    # placeholder) must not inflate the tolerance so that every cell reads as an
                    # integer difference — that produced spurious whole-block fraction_reuse (M2-1).
                    tol = 1e-6 * max(abs(x), abs(y), 1.0)
                    if abs(d - round(d)) < tol:                 # integer difference => same fraction
                        shared += 1
                        if abs(round(d)) >= 1:
                            int_diffs += 1
                            diffset.add(round(d))
                        if _sig_frac_digits(x) >= 3:
                            hp += 1
                            fracs.add(round(x - round(x), 6))
                if (shared >= max(min_cells, int(round(0.8 * len(common))))
                        and hp >= max(6, int(round(0.5 * len(common))))
                        and int_diffs >= 3 and len(diffset) >= 2 and len(fracs) >= 5
                        and (best is None or shared > best[0])):
                    best = (shared, ba, bb, len(common))
        if best is not None:
            shared, ba, bb, ncommon = best
            findings.append(dict(
                kind="within_table_fraction_reuse",
                file=fname, file_a=fname, file_b=fname, same_file=True,
                sheet_a=sname, sheet_b=sname,
                size_a=ncommon, size_b=ncommon,
                same_position_count=shared,
                fraction_of_smaller=shared / ncommon,
                # both blocks live in ONE sheet, so there is no "two figures" to compare — leave
                # figure_a/b unset (None) rather than equal-but-not-same_figure (contradictory).
                figure_a=None, figure_b=None, same_figure=False,
                delta={"pattern": "fraction_reuse"},
                block_a=f"rows {ba[0]+1}-{ba[1]}, cols {ba[2]+1}-{ba[3]}",
                block_b=f"rows {bb[0]+1}-{bb[1]}, cols {bb[2]+1}-{bb[3]}",
                severity="high",
                rule=(f"two blocks in '{sname}' share identical decimal fractions on "
                      f"{shared}/{ncommon} positionally-corresponding cells but differ "
                      f"by whole numbers")))
    apply_profile_to_findings(findings, profile)
    return findings


def _longest_identical_run(a, b, c0, c1):
    """Longest contiguous column run where a[c] == b[c] (bit-identical to a tight
    relative tolerance). `a`, `b` are full row slices (may contain NaN); a NaN in
    either breaks the run. Returns (run_length, x_values_in_run) or None."""
    best_len, best_start = 0, 0
    cur_len, cur_start = 0, 0
    for idx in range(c1 - c0):
        av, bv = a[idx], b[idx]
        if math.isnan(av) or math.isnan(bv) or abs(av - bv) > 1e-9 * max(abs(av), abs(bv), 1e-300):
            cur_len = 0
            continue
        if cur_len == 0:
            cur_start = idx
        cur_len += 1
        if cur_len > best_len:
            best_len, best_start = cur_len, cur_start
    if best_len == 0:
        return None
    return best_len, a[best_start:best_start + best_len].astype(float)


def _row_bands(sheet):
    """Maximal runs of consecutive DATA rows (>= _ROW_REL_MIN_COLS finite cells),
    split by header/blank rows. A 'band' is one cohort/condition block laid out with
    conditions in rows. Yields (r_start, r_end) half-open row ranges."""
    is_data = []
    for r in range(sheet.nrows):
        finite = int(np.count_nonzero(~np.isnan(sheet.numeric[r, :])))
        is_data.append(finite >= _ROW_REL_MIN_COLS)
    bands, start = [], None
    for r, d in enumerate(is_data):
        if d and start is None:
            start = r
        elif not d and start is not None:
            bands.append((start, r))
            start = None
    if start is not None:
        bands.append((start, sheet.nrows))
    return bands


def _scaled_row_candidate_key(candidate):
    """Canonical identity and comparison order for a scaled-row candidate."""
    # ``row`` is the absolute sheet row, so it already orders bands within a
    # sheet; the band range is fold metadata, not part of candidate ordering.
    return (candidate["file"], candidate["sheet"], candidate["row"])


def _scaled_row_candidates(grid_sheets):
    """Collect high-information data-rows from row-oriented bands, tagged by band so
    same-band pairs (detect_row_relations' job) are excluded downstream.

    Candidates are returned in canonical file/sheet/row order.  Workbook tab
    order is discovery metadata, not detector input: normalizing it here keeps
    truncation, pair direction, fold representatives, and output independent of
    ``grid_sheets`` insertion order.
    """
    cands = []
    for (fname, sname), sheet in grid_sheets.items():
        for bi, (r0, r1) in enumerate(_row_bands(sheet)):
            if (r1 - r0) < 2 or (r1 - r0) > _ROW_REL_MAX_ROWS:
                # Second site sharing _ROW_REL_MAX_ROWS, and a cost cap here
                # too, not orientation: a band's height says nothing about
                # whether a row in it is a scalar multiple of a row in another
                # band or sheet. A 61-row band drops out entirely, taking
                # identical_row_reuse with it. Raising the ceiling needs
                # _SCALED_ROW_BUDGET raised with it, since this detector pools
                # candidates across every sheet.
                continue
            for r in range(r0, r1):
                a = sheet.numeric[r, :]
                finite = a[~np.isnan(a)]
                if len(finite) < _ROW_REL_MIN_COLS or np.ptp(finite) <= 0 or len(np.unique(finite)) < 6:
                    continue
                if _vector_is_patterned(list(finite)):
                    continue                              # ladders / round-number rows recur benignly
                label = _row_label(sheet, r, 1)
                if _AXIS_CONTEXT_LABEL_RE.search(label):
                    continue
                cands.append(dict(file=fname, sheet=sname, band=(fname, sname, bi),
                                  rows=(r0, r1), row=r, label=label, a=a))
    return sorted(cands, key=_scaled_row_candidate_key)


def _stratified_head(cands, limit):
    """Select `limit` candidates by sheet rotation, then restore canonical order.

    Rotation controls which rows survive a coverage cap; it must not also control
    pair direction or fold representation.  Sorting both the incoming queues and
    the selected result keeps this helper independent of caller iteration order.
    """
    by_sheet: dict[tuple, list] = {}
    for c in sorted(cands, key=_scaled_row_candidate_key):
        by_sheet.setdefault((c["file"], c["sheet"]), []).append(c)
    picked: list = []
    # by_sheet inherits the canonical first-seen order from the sorted stream.
    queues = list(by_sheet.values())
    depth = 0
    while len(picked) < limit:
        took = False
        for q in queues:
            if depth < len(q):
                picked.append(q[depth])
                took = True
                if len(picked) >= limit:
                    break
        if not took:
            break
        depth += 1
    return sorted(picked, key=_scaled_row_candidate_key)


def detect_scaled_row_reuse(grid_sheets, profile="review", max_candidates=1500,
                            max_findings=40, coverage=None):
    """Two DATA ROWS in DIFFERENT blocks (cross-block within a sheet) or different
    sheets that hold `row_B == row_A * k` over a long contiguous run of positionally-
    aligned columns — the scalar-multiple case (k != 1, `scaled_row_reuse`) and its
    k == 1 special case, a bit-identical data group reappearing under another cohort
    (`identical_row_reuse`).

    The Extended Data Fig. 5B pattern: the same condition measured under two
    treatments, where one cohort's row is an exact scalar multiple of the other's
    across ~200 cells. detect_row_relations only compares rows inside ONE block, so
    this cross-block reuse has no other detector. A whole power-of-ten ratio is a
    unit/percentage restatement (benign); an arbitrary constant is unexplained. An
    identical row across cohorts/figures may be a disclosed shared control — confirm
    against the legend.
    """
    cands = _scaled_row_candidates(grid_sheets)
    truncated = len(cands) > max_candidates
    # Captured before the slice: len(cands) afterwards is always max_candidates,
    # so reporting it would print the cap back at the reader and lose the one
    # quantity that says how much was dropped.
    pool_size = len(cands)
    if truncated:
        # Round-robin across sheets, not the first max_candidates in iteration
        # order. The pool is built file by file, so a positional cut examines the
        # early files exhaustively and the later ones not at all -- measured on
        # one paper, 11,804 candidates cut to 1,500 meant whole workbooks were
        # never compared, and which ones depended on filename order. Taking a
        # turn from each sheet keeps every sheet represented, and a cross-sheet
        # detector cannot see a match at all unless both of its sides survive.
        cands = _stratified_head(cands, max_candidates)
    findings = []
    by_rect: dict[tuple, dict] = {}
    _capped = False   # set only where a loop is actually abandoned
    budget = _SCALED_ROW_BUDGET
    for i in range(len(cands)):
        for j in range(i + 1, len(cands)):
            # Candidate collection and the optional stratified cut both restore
            # this order.  Thus i < j fixes A/B ownership and the measurement
            # direction once for every downstream fold field.
            A, B = cands[i], cands[j]
            if A["band"] == B["band"]:
                continue                                  # same block → detect_row_relations
            a, b = A["a"], B["a"]
            m = min(len(a), len(b))
            budget -= m
            if budget <= 0:
                break
            # Prefer the identical run (k==1) when it is at least as long as the best
            # scaling run — an exact duplicate is a cleaner statement than a ratio.
            ident = _longest_identical_run(a[:m], b[:m], 0, m)
            ratio = _longest_constant_ratio_run(a[:m], b[:m], 0, m)
            ident_ok = ident is not None and ident[0] >= _ROW_REL_MIN_COLS and len(np.unique(ident[1])) >= 6
            ratio_ok = ratio is not None and ratio[1] >= _ROW_REL_MIN_COLS and len(np.unique(ratio[2])) >= 6
            if ident_ok and (not ratio_ok or ident[0] >= ratio[1]):
                kind, k, run_len, x_run = "identical_row_reuse", 1.0, ident[0], ident[1]
            elif ratio_ok:
                kind, k, run_len, x_run = "scaled_row_reuse", ratio[0], ratio[1], ratio[2]
            else:
                continue
            fa, fb = A["file"], B["file"]
            sa_name, sb_name = A["sheet"], B["sheet"]
            fig_a, fig_b = figure_key(sa_name), figure_key(sb_name)
            same_file = fa == fb
            same_sheet = same_file and sa_name == sb_name
            scope = "blocks" if same_sheet else ("sheets" if same_file else "files")
            # k is mean(b/a), so B = k x A.  A/B come from the canonical
            # candidate stream; the sentence below follows that same direction.
            rel = (f"== row '{B['label']}'" if kind == "identical_row_reuse"
                   else f"-> row '{B['label']}' ({sb_name}) = this row * {k:.6g}")
            # One duplicated rectangle is one event, not one event per row.
            # Two blocks that share a leading run of columns match row-for-row
            # down their whole height, so the loop emitted a finding per row --
            # measured, 117 for a single shared control cohort, truncated by
            # max_findings to 40, which then evicted three unrelated cross-file
            # findings and put the rectangle at the top of the report. Rows fold
            # into the finding for their rectangle; only distinct rectangles
            # count against the cap.
            # A and B are already in canonical order, so the key is too.
            rect = ((fa, sa_name, A["rows"]), (fb, sb_name, B["rows"]),
                    kind, round(k, 9), run_len)
            prior = by_rect.get(rect)
            if prior is not None:
                prior["rows_matched"] += 1
                # Pairs, not rows: one row repeated nine times in the other panel
                # is nine pairs and one row. Counted on both sides and gated on
                # the smaller, because counting only one side made the answer
                # depend on which sheet the loop reached first -- nine replicates
                # of one row read as nine rows whenever the replicate panel
                # sorted first, and got the shared-control note.
                prior["_rows_a"].add(A["row"])
                prior["_rows_b"].add(B["row"])
                prior["_any_named"] = prior["_any_named"] or bool(
                    _norm_label(A["label"]) or _norm_label(B["label"]))
                prior["_all_same_named"] = prior["_all_same_named"] and bool(
                    _norm_label(A["label"])
                    and _norm_label(A["label"]) == _norm_label(B["label"]))
                if len(prior["_label_pairs"]) < _ROW_REUSE_LABEL_CAP:
                    prior["_label_pairs"].append((A["label"], B["label"]))
                else:
                    prior["_labels_complete"] = False
                prior["distinct_rows_matched"] = min(len(prior["_rows_a"]),
                                                     len(prior["_rows_b"]))
                if len(prior["matched_row_pairs"]) < _ROW_REUSE_EXAMPLE_ROWS:
                    prior["matched_row_pairs"].append([A["label"], B["label"]])
                continue

            finding = dict(
                kind=kind,
                file=fa if same_file else f"{fa} + {fb}",
                file_a=fa, file_b=fb, same_file=same_file, same_sheet=same_sheet,
                sheet_a=sa_name, sheet_b=sb_name,
                row_a=A["label"], row_b=B["label"],
                size_a=run_len, size_b=run_len,
                same_position_count=run_len,
                fraction_of_smaller=1.0,
                ratio=k, run_length=run_len,
                figure_a=fig_a, figure_b=fig_b,
                same_figure=(fig_a is not None and fig_a == fig_b),
                delta={"pattern": "identical_row" if kind == "identical_row_reuse" else "scaled_row"},
                block_a=f"rows {A['rows'][0] + 1}-{A['rows'][1]}",
                block_b=f"rows {B['rows'][0] + 1}-{B['rows'][1]}",
                examples=[{"row": A["label"], "col": None, "value": float(v)}
                          for v in x_run[:5]],
                severity="high",
                rows_matched=1,
                distinct_rows_matched=1,
                all_rows_unnamed=True,
                matched_row_pairs=[[A["label"], B["label"]]],
                rule=(f"row '{A['label']}' ({sa_name}) {rel} over a run of {run_len} "
                      f"positionally-aligned columns across 2 {scope}"))
            finding["_rows_a"] = {A["row"]}
            finding["_rows_b"] = {B["row"]}
            # Accumulated over the whole fold, not read off one representative
            # pair: row_a/row_b are the labels of whichever pair built the
            # rectangle first, so a blank first row let a rectangle of named
            # treatment arms answer "unnamed".
            finding["_any_named"] = bool(_norm_label(A["label"])
                                         or _norm_label(B["label"]))
            finding["_all_same_named"] = bool(
                _norm_label(A["label"])
                and _norm_label(A["label"]) == _norm_label(B["label"]))
            # Every label pair the fold saw, so a consumer deciding about the
            # rectangle is not left reading whichever pair happened to build it.
            # Capped, with a flag when it overflows: a consumer that needs all of
            # them must treat an incomplete list as "cannot conclude".
            finding["_label_pairs"] = [(A["label"], B["label"])]
            finding["_labels_complete"] = True
            by_rect[rect] = finding
            findings.append(finding)
            if len(findings) >= max_findings:
                _capped = True
                break
        if budget <= 0 or len(findings) >= max_findings:
            # This `if` fires on either arm; only the result-cap arm is a
            # finding limit, since a spent compute budget is reported separately
            # and may have found nothing. Belt-and-braces: the inner break
            # already sets _capped on the result-cap path, so this re-assert is
            # a no-op today. It is kept so a future append path that forgets the
            # inner flag still attributes correctly rather than silently.
            _capped = _capped or len(findings) >= max_findings
            break
    if truncated or budget <= 0:
        # Never silently cap coverage — say what was bounded, on stderr for a human
        # watching the run and in scan.json for every downstream consumer. Real
        # condition-layout papers stay far under these limits.
        print(f"[paperconan] detect_scaled_row_reuse: coverage bounded "
              f"(candidates={pool_size}{'+truncated' if truncated else ''}, "
              f"budget_exhausted={budget <= 0})", file=sys.stderr)
        # Two distinct causes, reported separately: a truncated candidate pool is
        # not a spent compute budget, and naming the wrong one sends a reader to
        # the wrong knob. The stderr line above already prints both flags.
        if truncated:
            _note_detector_cap(coverage, "detect_scaled_row_reuse",
                               "detector_candidate_pool_limit",
                               candidates=pool_size, limit=max_candidates)
        if budget <= 0:
            _note_detector_cap(coverage, "detect_scaled_row_reuse",
                               "detector_compute_budget_limit")
    # Restated after folding: a finding that turned out to cover 40 rows must not
    # keep the wording of the first row it was built from.
    for f in findings:
        # Fail closed: an emit path that skipped the accumulators must not read
        # as "unnamed" or "all the same name", both of which grant an excuse.
        f["all_rows_unnamed"] = not f.pop("_any_named", True)
        f["all_rows_same_named"] = f.pop("_all_same_named", False)
        f["row_labels"] = [list(x) for x in f.pop("_label_pairs", [])]
        f["row_labels_complete"] = f.pop("_labels_complete", False)
        f.pop("_rows_a", None)
        f.pop("_rows_b", None)
        if f["rows_matched"] > 1:
            scope = ("blocks" if f["same_sheet"]
                     else ("sheets" if f["same_file"] else "files"))
            # Stated in the direction the ratio was measured: k is mean(b/a),
            # so sheet_b is k x sheet_a.  Candidate canonicalization fixes that
            # direction before the fold and every accumulated row keeps it.
            #
            # Not "positionally matching" either: the loop pairs any row with
            # any row, and on real data two of three matches were off-diagonal.
            noun = "row" if f["distinct_rows_matched"] == 1 else "rows"
            if f["kind"] == "identical_row_reuse":
                body = (f"{f['distinct_rows_matched']} {noun} of {f['sheet_a']} "
                        f"({f['block_a']}) are identical to rows of "
                        f"{f['sheet_b']} ({f['block_b']})")
            else:
                body = (f"{f['distinct_rows_matched']} {noun} of {f['sheet_b']} "
                        f"({f['block_b']}) are {f['ratio']:.6g} x rows of "
                        f"{f['sheet_a']} ({f['block_a']})")
            f["rule"] = (f"{body} over a run of {f['run_length']} columns "
                         f"across 2 {scope} ({f['rows_matched']} row pairs)")

    # Attached here rather than only at the call site, so the detector's own
    # output is complete for anyone calling it directly. benign_reason reads the
    # folded counts, which are final by this point.
    _attach_benign(findings)

    if _capped:
        _note_detector_cap(coverage, "detect_scaled_row_reuse", "detector_finding_limit",
                           limit=max_findings)
    apply_profile_to_findings(findings, profile)
    return findings


def _is_short_hp(v):
    """A value is 'high-precision' for short-run matching only if it was RECORDED finely —
    >=_SHORT_ROW_MIN_FRAC_DIGITS fractional digits. Requiring a fractional part is what
    keeps collision-prone INTEGER data (read counts, IDs, genomic coordinates) — where a
    3-cell match is easy chance — out of the detector entirely.

    The count is of DECIMALS, not significant figures, so two cells written to the same
    precision get the same verdict whether they happen to sit above or below ten — see the
    note over _SHORT_ROW_MIN_FRAC_DIGITS for why that distinction cost whole relations.

    Widening this predicate reaches further than the runs themselves: it feeds the sheet-wide
    frequency counter behind the `_rare` gate, and it sets candidate membership, which is
    what the band test reads. Both change the verdict for pairs that never leave pass 1 — on
    the corpus measured for this change they accounted for every one of the losses. It no
    longer decides which PASS sees a pair; `_can_pin_a_ratio` does, precisely so that moving
    this bar cannot move that boundary."""
    if math.isnan(v):
        return False
    _, frac = _sigfigs_and_frac(v)
    return frac >= _SHORT_ROW_MIN_FRAC_DIGITS


def _can_pin_a_ratio(v):
    """Can this cell hold a ratio to `_SHORT_ROW_RTOL` on its OWN?

    A value written to d decimals moves in steps of 10^-d, so its own contribution to a
    ratio is granular to 10^-d/|v|. Once that exceeds the tolerance a run is judged at, the
    cell cannot pin the constant by itself and needs a more precise partner to do it —
    which is precisely the case detect_short_row_reuse's second pass exists for.

    This is a RELATIVE question and `_is_short_hp` is an ABSOLUTE one, and using a single
    predicate for both is what the sig-figs gate got wrong. "Does this grid manufacture
    exact ties?" depends on the decimal step alone; "can this cell pin a ratio?" depends on
    the step measured against the value. Derived from _SHORT_ROW_RTOL rather than being a
    second knob: at the current 1e-4 this is exactly the old >=5-significant-figure bar, and
    it tracks the tolerance automatically if that ever moves.

    ONE CAVEAT on that model, because the clean statement above is not quite what runs. `d`
    is the decimals visible in the STORED FLOAT, not the decimals the author recorded: a
    sheet holding 42.130 parses to the same float as 42.13, so the trailing zero is gone
    before this ever sees it and the cell reads one decade coarser PER trailing zero —
    42.100 by two, and 42.000 by three, which also drops it from `_is_short_hp` entirely.
    42.130 and 42.131 are
    written to identical precision and get opposite verdicts here. That is the same species
    of error this predicate exists to remove, moved from magnitude onto the last digit's
    value, and it is not fixable at this layer — the information is destroyed at parse.
    `_is_short_hp` and `_short_row_candidates` carry the same bias. A trailing-zero-heavy
    divisor reads coarser and sends the pair to pass 2; a trailing-zero-heavy dividend reads
    coarser and gets the pair dropped, so it errs in both directions."""
    if not math.isfinite(v) or abs(v) <= 1e-12:
        return False
    _, frac = _sigfigs_and_frac(v)
    return 10.0 ** (-frac) / abs(v) <= _SHORT_ROW_RTOL


def _row_can_pin_a_ratio(vals):
    """Whether a whole row can pin a ratio unaided: enough cells that individually can, and
    enough DISTINCT ones. Distinctness is the load-bearing half — three cells holding the
    same precise number are a plateau, which fixes no ratio anywhere else in the row.

    At the default `_SHORT_ROW_MIN_COLS` of 3 the count is implied by the distinct count
    and no test can separate them; it is kept so the predicate follows that floor if it is
    ever raised, and mirrors the shape of the candidate test so the two read alike."""
    pinning = [v for v in vals if _can_pin_a_ratio(v)]
    return len(pinning) >= _SHORT_ROW_MIN_COLS and len(set(pinning)) >= 3


def _near_power_of_ten(k):
    """True if k is a whole power of ten to the SAME relative tolerance a short ratio run is
    accepted at. `_is_round_power_of_ten` only matches to 1e-9, but a run holds to
    _SHORT_ROW_RTOL, so a unit conversion between two panels stored at different decimal
    precision yields a mean ratio ~1e-5 off an exact power of ten — still a benign
    restatement, not two independent measurements. Checked both k and 1/k directions."""
    ak = abs(float(k))
    if ak <= 1e-300 or not math.isfinite(ak):
        return False
    e = round(math.log10(ak))
    return abs(ak - 10.0 ** e) <= _SHORT_ROW_RTOL * (10.0 ** e)


def _longest_hp_identical_run(a, b):
    """Longest contiguous run where a[c] == b[c] (tight tol) AND both cells are
    high-precision (>=_SHORT_ROW_MIN_FRAC_DIGITS decimals). A low-precision or NaN column
    breaks the run, so a coincidental match on small integers can never extend one.
    Returns (run_len, x_run)."""
    best_len, best_start = 0, 0
    cur_len, cur_start = 0, 0
    for i in range(len(a)):
        av, bv = a[i], b[i]
        if (not _is_short_hp(av) or not _is_short_hp(bv)
                or abs(av - bv) > 1e-9 * max(abs(av), abs(bv), 1e-300)):
            cur_len = 0
            continue
        if cur_len == 0:
            cur_start = i
        cur_len += 1
        if cur_len > best_len:
            best_len, best_start = cur_len, cur_start
    if best_len == 0:
        return None
    return best_len, a[best_start:best_start + best_len].astype(float)


def _scan_ratio_run(a, b, accept):
    """Longest contiguous run where b[c] == k * a[c] for a fixed k != 1, held to
    _SHORT_ROW_RTOL, over cells passing accept(av, bv). Shared core for the both-hp and
    low-divisor ratio scanners so their k-anchoring / tolerance / mean-k finalization stay in
    ONE place. Returns (k, run_len, a_run, b_run) or None; a_run is the divisor slice, b_run
    the dividend slice."""
    best_len, best_start, best_k = 0, 0, None
    cur_len, cur_k, cur_start = 0, None, 0
    for i in range(len(a)):
        av, bv = a[i], b[i]
        if math.isnan(av) or math.isnan(bv) or abs(av) <= 1e-12 or not accept(av, bv):
            cur_len, cur_k = 0, None
            continue
        r = bv / av
        if cur_k is None or abs(r - cur_k) > _SHORT_ROW_RTOL * max(abs(cur_k), 1e-300):
            cur_k, cur_len, cur_start = r, 1, i
        else:
            cur_len += 1
        if cur_len > best_len and abs(cur_k - 1.0) > _SHORT_ROW_RTOL:
            best_len, best_start, best_k = cur_len, cur_start, cur_k
    if best_len == 0 or best_k is None:
        return None
    a_run = a[best_start:best_start + best_len].astype(float)
    b_run = b[best_start:best_start + best_len].astype(float)
    k = float(np.mean(b_run / a_run))
    if abs(k - 1.0) <= _SHORT_ROW_RTOL or abs(k) <= 1e-9:
        return None
    return k, best_len, a_run, b_run


def _longest_hp_ratio_run(a, b):
    """Longest contiguous run where b[c] == k * a[c] (k != 1), every cell high-precision.
    Returns (k, run_len, x_run, y_run) or None (callers may use only the first three)."""
    return _scan_ratio_run(a, b, lambda av, bv: _is_short_hp(av) and _is_short_hp(bv))


def _lowdiv_accept(av, bv):
    """A column may join a low-divisor ratio run iff the dividend is high-precision and the
    divisor is a non-integer measurement. Shared by the run scanner's accept and the whole-row
    eligibility gate so the two predicates cannot drift (the NaN / near-zero guards are applied
    by the callers)."""
    return _is_short_hp(bv) and av != math.floor(av)


def _longest_lowdiv_ratio_run(divisor, dividend):
    """Longest contiguous run where dividend[c] == k * divisor[c] (k != 1), where the DIVIDEND
    cell is high-precision but the DIVISOR may be lower precision (non-integer). The copy-then-
    scale case the both-sides-hp scanner drops (Group A at 2 decimals, Group B at 6): the
    constant exact ratio is pinned by the high-precision dividend, so one precise side suffices,
    and the tight 1e-4 tolerance keeps a >=3-column run's chance ~(1e-4)^2. Returns
    (k, run_len, divisor_run, dividend_run) or None. Used ONLY by the isolated low-divisor pass."""
    return _scan_ratio_run(divisor, dividend, _lowdiv_accept)


def _longest_hp_offset_run(a, b):
    """Longest contiguous run where b[c] == a[c] + c for a fixed NON-zero constant c, every
    cell high-precision, c held to a tight absolute tolerance (a genuine copy+shift is exact).
    The row twin of `constant_offset`. Returns (c, run_len, x_run) or None."""
    best_len, best_start, best_c = 0, 0, None
    cur_len, cur_c, cur_start, cur_scale = 0, None, 0, 1.0
    for i in range(len(a)):
        av, bv = a[i], b[i]
        if not _is_short_hp(av) or not _is_short_hp(bv):
            cur_len, cur_c = 0, None
            continue
        d = bv - av
        # membership tolerance scales with the CELL magnitude (no fixed floor): for near-zero
        # rows a fixed 1e-4 floor is huge relative to the values, so unrelated small rows read
        # as a constant difference; a genuine copy+shift matches to read precision (~1e-9).
        tol = _SHORT_ROW_RTOL * max(abs(av), abs(bv), 1e-300)
        if cur_c is None or abs(d - cur_c) > tol:
            cur_c, cur_len, cur_start = d, 1, i
            cur_scale = max(abs(av), abs(bv), 1e-300)    # anchor magnitude, fixed for the run
        else:
            cur_len += 1
        # non-triviality is anchored to the run START magnitude, not the current cell — a
        # per-cell threshold flips as the run crosses magnitudes and truncates genuine runs
        # when a large cell lands at the tail.
        if cur_len > best_len and abs(cur_c) > _SHORT_ROW_RTOL * cur_scale:
            best_len, best_start, best_c = cur_len, cur_start, cur_c
    if best_len == 0 or best_c is None:
        return None
    x_run = a[best_start:best_start + best_len].astype(float)
    y_run = b[best_start:best_start + best_len].astype(float)
    c = float(np.mean(y_run - x_run))
    if abs(c) <= 1e-9:
        return None
    # `y_run` so a caller that trims the run can recompute the constant over the cells
    # it will actually show. The mean here is over the whole run, and the membership
    # tolerance scales per cell, so one large cell can join a run of small ones with a
    # very different difference and drag this number away from all of them.
    return c, best_len, x_run, y_run


def _short_row_candidates(grid_sheets, coverage=None):
    """Every data row carrying >=_SHORT_ROW_MIN_COLS high-precision values with >=3
    DISTINCT such values — including ISOLATED single rows that `_scaled_row_candidates`
    drops (its bands need >=2 rows of >=12 finite cells). Grouped by sheet downstream."""
    cands = []
    for (fname, sname), sheet in grid_sheets.items():
        rows = []
        for r in range(sheet.nrows):
            a = sheet.numeric[r, :]
            hp = [v for v in a if _is_short_hp(v)]
            if len(hp) < _SHORT_ROW_MIN_COLS or len(set(hp)) < 3:
                continue
            if _vector_is_patterned(hp):
                continue
            label = _row_label(sheet, r, 1)
            if _AXIS_CONTEXT_LABEL_RE.search(label):
                continue
            rows.append(dict(file=fname, sheet=sname, row=r, label=label, a=a))
            if len(rows) >= _SHORT_ROW_MAX_ROWS_PER_SHEET:
                # Same construct as detect_scaled_row_reuse's max_candidates,
                # which is wired: a candidate pool cut short, so later rows are
                # never compared. Was silent on every channel, including stderr.
                print(f"[paperconan] detect_short_row_reuse: {sname} candidate rows "
                      f"capped at {_SHORT_ROW_MAX_ROWS_PER_SHEET} — later rows not "
                      "compared", file=sys.stderr)
                _note_detector_cap(coverage, "detect_short_row_reuse",
                                   "detector_candidate_pool_limit",
                                   limit=_SHORT_ROW_MAX_ROWS_PER_SHEET)
                break
        cands.extend(rows)
    return cands


def detect_short_row_reuse(grid_sheets, profile="review", max_findings=60,
                           coverage=None):
    """SHORT high-precision identical or constant-ratio runs (3..11 columns) between two
    data rows of one sheet — the JCI "Supporting Data Values" fingerprint that the >=12
    column `detect_scaled_row_reuse` and `detect_row_relations` cannot see: a control
    block copied verbatim across two sub-panels, a whole condition row shared by two
    different genes, or one panel's row = another's * a constant (e.g. Group B = 0.8409 *
    Group A). Every run cell must be recorded to >=_SHORT_ROW_MIN_FRAC_DIGITS decimals, so
    integer and coarse-grid data — where a short exact match is easy chance — never enters
    a run. A whole power-of-ten ratio is a unit restatement (benign) and is skipped.
    Signal, not verdict — confirm against the legend/Methods before drawing any conclusion.

    Two questions this detector asks are deliberately kept apart, because using one
    predicate for both is how a change to one silently moved the other. What may join a RUN
    is `_is_short_hp`, an ABSOLUTE question about the decimal grid. Which PASS judges an
    adjacent pair is `_can_pin_a_ratio`, a RELATIVE question derived from _SHORT_ROW_RTOL.
    Pass 1 drops every same-band pair; pass 2 owns a neighbouring pair whose divisor cannot
    pin the ratio alone, and asks the finer question -- sub-range or whole row.

    Pass 1's blanket drop stays blanket ON MEASUREMENT. Giving it the same sub-range test
    took the local corpus from 312 findings to 582, and to 460 when limited to immediate
    neighbours, with several sheets pinned at the result cap. Deciding ownership by a
    precision GRADIENT between the two rows instead reached 346: no losses, but every one of
    the 39 additions was a minimum-length 3-column run between adjacent rows, several at
    ratios within 0.3% of 1.0 -- curve steps. Pass 2 stays narrow because its premise is an
    asymmetry, not a gradient, and that narrowness is load-bearing.
    tests/test_short_row_precision_gate.py pins both halves."""
    by_sheet = {}
    for c in _short_row_candidates(grid_sheets, coverage=coverage):
        by_sheet.setdefault((c["file"], c["sheet"]), []).append(c)
    findings = []
    _capped = False   # set only where a loop is actually abandoned
    budget = _SHORT_ROW_BUDGET
    for (fname, sname), rows in by_sheet.items():
        fig = figure_key(sname)
        # Sheet-wide frequency of each high-precision value, BUCKETED to 5 significant
        # figures: a value shared by many rows is a quantized grid (k/19) or a fitted-curve
        # plateau (a saturated asymptote repeats across many consecutive rows, wobbling in
        # the last digit) — not a distinctive duplicate. The coarse bucket keeps a plateau's
        # 24.670713/24.670714 wobble in ONE bin so it is counted as common, not many rares.
        def _freq_key(v):
            return float(f"{float(v):.5g}")
        freq = Counter(_freq_key(v) for R in rows for v in R["a"] if _is_short_hp(v))

        def _rare(run):
            return all(freq.get(_freq_key(v), 0) <= _SHORT_ROW_MAX_VALUE_FREQ for v in run)

        def _rare_span_slice(run):
            """Just the values, for the arm whose relation carries no constant."""
            start, length = _rare_span(run)
            return run[start:start + length]

        def _rare_span(run):
            """Start and length of the longest stretch of `run` whose values are all
            uncommon.

            The gate used to be all-or-nothing: one common value anywhere rejected the
            whole run. That made the detector non-monotone in its own admission floor.
            Lowering `_SHORT_ROW_MIN_FRAC_DIGITS` lets a coarser cell -- an ordinary
            round number like 0.25 -- join a matched run it had previously broken in
            two; being ordinary it is common, and the whole run died, including the
            rare part the narrower floor had reported on its own. Admitting more
            evidence removed a finding.

            Admission decides which cells are looked at. It must not decide what a run
            has to clear once it is looked at, and trimming to the rare stretch is what
            separates the two: whatever the wider floor makes of the extra cell, the
            narrower floor's evidence is still there.
            """
            best_start = best_len = cur_start = cur_len = 0
            for index, value in enumerate(run):
                if freq.get(_freq_key(value), 0) <= _SHORT_ROW_MAX_VALUE_FREQ:
                    if cur_len == 0:
                        cur_start = index
                    cur_len += 1
                    if cur_len > best_len:
                        best_start, best_len = cur_start, cur_len
                else:
                    cur_len = 0
            return best_start, best_len

        # A smooth fitted curve (dose-response, binding) sampled along an axis makes every
        # consecutive row an approximate scalar multiple of the next — a benign ~1.01 step,
        # not a copied panel. Those rows sit in ONE contiguous data band; a genuine cross-
        # panel scaling (Group B = 0.84 * Group A) is separated by a header/blank row, i.e.
        # a DIFFERENT band. So a SCALED (ratio) pair with no non-data row between them is a
        # curve step and is dropped. Identical pairs are kept (a curve never repeats a row
        # verbatim; plateaus are already removed by the frequency gate).
        cand_idx = {R["row"] for R in rows}

        def _same_band(ra, rb):
            lo, hi = (ra, rb) if ra < rb else (rb, ra)
            return all(k in cand_idx for k in range(lo + 1, hi))

        # Row pairs pass 1 has already spoken for. Pass 1 picks ONE relation per pair via
        # the arm preference below, and pass 2 must not add a second: it can reach an
        # adjacent pair that pass 1 reported through the identical arm (which `_same_band`
        # does not suppress) and report a scaled run over different columns of the same two
        # rows. Both would be `high`, carry the same block_a/block_b, and each consume a
        # slot of the finding cap.
        #
        # Keyed on the PAIR, not on a row: a row already named in one finding may still
        # anchor a different relation with a different partner, which pass 1 reports too.
        # Note the asymmetry with the arm preference below, which prefers `identical` only
        # when its run is at least as long: across passes, pass 1's arm wins regardless of
        # length. Comparing lengths across passes would mean holding pass 1's emission back
        # until pass 2 had run, and the pair surfaces at `high` at the right location
        # either way, so it is not worth that restructuring.
        reported_pairs = set()

        def _add_finding(a_label, b_label, a_row, b_row, kind, k, run_len, x_run):
            reported_pairs.add((min(a_row, b_row), max(a_row, b_row)))
            # k is dividend/divisor (offset likewise), so the dividend row b = a <op> k. State
            # the relation in that direction so the printed equation is numerically true.
            if kind == "identical_row_reuse":
                rel = "row '{}' == row '{}'".format(a_label, b_label)
            elif kind == "offset_row_reuse":
                rel = "row '{}' = row '{}' + {:.6g}".format(b_label, a_label, k)
            else:
                rel = "row '{}' = row '{}' * {:.6g}".format(b_label, a_label, k)
            findings.append(dict(
                kind=kind, short_run=True,
                # The same kinds detect_scaled_row_reuse emits, so they carry the
                # same fold fields. A short-run match is one row pair by nature,
                # and a consumer reading a missing key as "unnamed" or "all the
                # same name" would grant an excuse this finding never earned.
                rows_matched=1, distinct_rows_matched=1,
                all_rows_unnamed=not (_norm_label(a_label) or _norm_label(b_label)),
                all_rows_same_named=bool(
                    _norm_label(a_label)
                    and _norm_label(a_label) == _norm_label(b_label)),
                file=fname, file_a=fname, file_b=fname,
                same_file=True, same_sheet=True,
                sheet_a=sname, sheet_b=sname,
                row_a=a_label, row_b=b_label,
                # Where, not only what it is called. Rows in a matrix export are
                # routinely unnamed, and a finding that can only be addressed by label
                # cannot be placed by anything downstream -- not a location matcher, not
                # a reviewer opening the workbook. The index is in hand here already.
                row_a_idx=a_row, row_b_idx=b_row,
                size_a=run_len, size_b=run_len, same_position_count=run_len,
                fraction_of_smaller=1.0, run_length=run_len,
                ratio=(k if kind == "scaled_row_reuse" else None),
                offset=(k if kind == "offset_row_reuse" else None),
                figure_a=fig, figure_b=fig, same_figure=fig is not None,
                delta={"pattern": {"identical_row_reuse": "identical_row",
                                   "offset_row_reuse": "offset_row",
                                   "scaled_row_reuse": "scaled_row"}[kind]},
                block_a=f"row {a_row + 1}", block_b=f"row {b_row + 1}",
                examples=[{"row": a_label, "col": None, "value": float(v)}
                          for v in x_run[:5]],
                severity="high",
                rule=(f"{rel} over a short run of {run_len} "
                      f"high-precision columns in {sname}")))

        for i in range(len(rows)):
            A = rows[i]
            for j in range(i + 1, len(rows)):
                B = rows[j]
                a, b = A["a"], B["a"]
                m = min(len(a), len(b))
                budget -= m
                if budget <= 0:
                    break
                ident = _longest_hp_identical_run(a[:m], b[:m])
                ratio = _longest_hp_ratio_run(a[:m], b[:m])
                offset = _longest_hp_offset_run(a[:m], b[:m])
                # Trimmed to its rare stretch rather than rejected whole. The UPPER
                # bound stays on the full run: a run of >=_ROW_REL_MIN_COLS columns is
                # the row-relation detector's subject, and letting a trim bring a long
                # run back under that bound would report it in both places.
                # Trimmed to the rare stretch -- and the trimmed stretch is then put
                # back through the same scan that accepted the run, rather than
                # inheriting that run's verdict.
                #
                # Both run helpers anchor on their FIRST cell: the offset scan holds a
                # per-cell tolerance and a non-triviality floor against the magnitude
                # there, and the ratio scan holds every cell within `_SHORT_ROW_RTOL` of
                # the ratio there. Trimming moves the slice off that anchor, so the
                # slice keeps neither guarantee. Recomputing the constant over the
                # trimmed cells is not enough on its own: the mean of the shown cells
                # always describes the shown cells, which is why "the constant matches
                # what is shown" was too weak a test. Differences of +12.5, +50, -40,
                # +60 with the first cell trimmed away leave three cells whose mean is
                # +23.3333 and whose actual differences are none of those -- a slice the
                # scan refuses outright when it is handed it on its own.
                #
                # Re-scanning also re-applies the guards that read the constant: the
                # ratio arm's "a ratio of 1 is not a scaling" and its power-of-ten
                # check were reading the full run's k while the finding reported the
                # trimmed one, so a relation could be reported whose own stated ratio
                # the detector defines as not a scaling.
                def _trim_and_revalidate(values, partner, rescan):
                    start, length = _rare_span(values)
                    if length < _SHORT_ROW_MIN_COLS:
                        return (), None
                    a_trim = np.asarray(values[start:start + length], dtype=float)
                    b_trim = np.asarray(partner[start:start + length], dtype=float)
                    again = rescan(a_trim, b_trim)
                    # The whole slice has to survive on its own terms, not a piece of it:
                    # a shorter accepted run inside it is a different finding, and the
                    # cells this one would show are the slice.
                    if again is None or again[1] != length:
                        return (), None
                    return a_trim, again[0]

                ident_run = _rare_span_slice(ident[1]) if ident is not None else ()
                ratio_run, ratio_k = (
                    _trim_and_revalidate(ratio[2], ratio[3], _longest_hp_ratio_run)
                    if ratio is not None else ((), None))
                offset_run, offset_c = (
                    _trim_and_revalidate(offset[2], offset[3], _longest_hp_offset_run)
                    if offset is not None else ((), None))
                ident_ok = (ident is not None
                            and ident[0] < _ROW_REL_MIN_COLS
                            and len(ident_run) >= _SHORT_ROW_MIN_COLS
                            and len(np.unique(ident_run)) >= 3)
                ratio_ok = (ratio is not None
                            and ratio[1] < _ROW_REL_MIN_COLS
                            and len(ratio_run) >= _SHORT_ROW_MIN_COLS
                            and len(np.unique(ratio_run)) >= 3
                            and not _same_band(A["row"], B["row"])
                            and not _near_power_of_ten(ratio[0]))
                # Constant additive offset (B = A + c) — the row twin of constant_offset. Like
                # the scaled case, an adjacent same-band offset is a smooth-curve step (a linear
                # stretch of a curve), so it is suppressed.
                offset_ok = (offset is not None
                             and offset[1] < _ROW_REL_MIN_COLS
                             and len(offset_run) >= _SHORT_ROW_MIN_COLS
                             and len(np.unique(offset_run)) >= 3
                             and not _same_band(A["row"], B["row"]))
                # Prefer identical; among the two one-parameter relations pick the longer run.
                # Compared on the trimmed lengths, which are what is actually reported.
                if ident_ok and len(ident_run) >= max(len(ratio_run) if ratio_ok else 0,
                                                      len(offset_run) if offset_ok else 0):
                    kind, k, run_len, x_run = ("identical_row_reuse", 1.0,
                                               len(ident_run), ident_run)
                elif offset_ok and (not ratio_ok or len(offset_run) >= len(ratio_run)):
                    kind, k, run_len, x_run = ("offset_row_reuse", offset_c,
                                               len(offset_run), offset_run)
                elif ratio_ok:
                    kind, k, run_len, x_run = ("scaled_row_reuse", ratio_k,
                                               len(ratio_run), ratio_run)
                else:
                    continue
                _add_finding(A["label"], B["label"], A["row"], B["row"],
                             kind, k, run_len, x_run)
                if len(findings) >= max_findings:
                    _capped = True
                    break
            if budget <= 0 or len(findings) >= max_findings:
                # This `if` fires on either arm; only the result-cap arm is a
                # finding limit, since a spent compute budget is reported separately
                # and may have found nothing. Belt-and-braces: the inner break
                # already sets _capped on the result-cap path, so this re-assert is
                # a no-op today. It is kept so a future append path that forgets the
                # inner flag still attributes correctly rather than silently.
                _capped = _capped or len(findings) >= max_findings
                break

        # Second pass — isolated low-precision divisor case: B = k * A over a PARTIAL run where
        # the divisor row A is an IMMEDIATE neighbor that is a fractional data row but not a
        # high-precision candidate (Group A at 2 decimals, Group B at 6). Bounded to
        # O(candidates) and RATIO-only; it reads no shared state (candidate pool, cand_idx,
        # freq, cap all unchanged) so identical/offset/scaled detection is untouched. Charges
        # the SAME budget as pass 1 so total work stays bounded.
        if len(findings) < max_findings and budget > 0:
            sheet = grid_sheets[(fname, sname)]
            for B in rows:                                     # hp candidates only
                if budget <= 0:
                    break
                bvals = B["a"]
                for nbr in (B["row"] - 1, B["row"] + 1):       # immediate neighbors only
                    if nbr < 0 or nbr >= sheet.nrows:
                        continue
                    if (min(nbr, B["row"]), max(nbr, B["row"])) in reported_pairs:
                        continue                       # pass 1 already spoke for this pair
                    avals = sheet.numeric[nbr, :]
                    m = min(len(avals), len(bvals))
                    budget -= m
                    if budget <= 0:
                        break
                    # This pass owns the pair when the DIVISOR cannot pin the ratio by itself
                    # and the DIVIDEND can — its whole premise, and the thing that keeps it
                    # narrow. A pair that could be judged from either side belongs to pass 1
                    # and its curve-step guard; admitting those is what floods (measured: the
                    # local corpus goes from 312 findings to 460 that way).
                    #
                    # Ownership is asked in `_can_pin_a_ratio`'s RELATIVE units, NOT with
                    # `_is_short_hp`. Tying it to the run gate is what let a change to run
                    # membership silently move pairs between passes and flip their verdict.
                    # Requiring the dividend to pin also fixes the direction, so an adjacent
                    # pair is examined once and cannot be reported as both k and 1/k.
                    if _row_can_pin_a_ratio(avals) or not _row_can_pin_a_ratio(bvals):
                        continue
                    frac = [v for v in avals if not math.isnan(v) and v != math.floor(v)]
                    if len(frac) < _SHORT_ROW_MIN_COLS or len(set(round(v, 9) for v in frac)) < 3:
                        continue                               # not a real fractional data row
                    if _vector_is_patterned(frac):
                        continue
                    nlbl = _row_label(sheet, nbr, 1)
                    if _AXIS_CONTEXT_LABEL_RE.search(nlbl):
                        continue
                    run = _longest_lowdiv_ratio_run(avals[:m], bvals[:m])
                    if run is None:
                        continue
                    k, run_len, dv_run, yv_run = run
                    # FP control (no sheet-wide scan): the tight 1e-4 tolerance makes a >=3-column
                    # exact ratio ~(1e-4)^2 by chance even with a low-precision divisor; the
                    # dividend `_rare` gate rejects a plateau/quantized DIVIDEND (and a divisor
                    # grid scaled by k lands on a dividend grid, so it is caught there too);
                    # `_vector_is_patterned` already dropped a progression divisor row above.
                    # RESIDUAL (accepted): a smooth curve whose adjacent rows hold a near-constant
                    # ratio over only a sub-range (not ~whole row) can still surface — rare under
                    # the 1e-4 tolerance and empirically absent on the validation corpus.
                    if (not _SHORT_ROW_MIN_COLS <= run_len < _ROW_REL_MIN_COLS  # SHORT runs only
                            or len(np.unique(dv_run)) < 3
                            or _near_power_of_ten(k)
                            or not _rare(yv_run)):              # dividend (hp) not a plateau
                        continue
                    # partial run only: an adjacent WHOLE-row ratio is a smooth-curve step / global
                    # rescale. "Whole-row" is judged by how many ELIGIBLE columns (both finite,
                    # divisor non-integer) match the run's k — NOT by the longest contiguous run —
                    # so integer gaps that merely split a whole-row scale into pieces still read as
                    # whole-row, and a genuine copied SUB-range (some eligible columns not matching)
                    # still reads as partial. Tolerance is 2x RTOL: run cells are anchored to the
                    # run-START ratio (up to RTOL from the reported MEAN k), so a whole-row rescale
                    # with ~RTOL per-column spread must not be undercounted into a false "partial".
                    # Eligibility mirrors `_longest_lowdiv_ratio_run`'s accept predicate EXACTLY
                    # (dividend hp, divisor finite non-integer non-zero) — a column the run scanner
                    # could never include must not count against the whole-row fraction.
                    elig_total = elig_match = 0
                    for c in range(m):
                        av, bv = avals[c], bvals[c]
                        if (math.isnan(av) or math.isnan(bv) or abs(av) <= 1e-12
                                or not _lowdiv_accept(av, bv)):
                            continue
                        elig_total += 1
                        if abs(bv / av - k) <= 2 * _SHORT_ROW_RTOL * max(abs(k), 1e-300):
                            elig_match += 1
                    if elig_match >= _SHORT_ROW_WHOLE_FRAC * elig_total:
                        continue
                    _add_finding(nlbl, B["label"], nbr, B["row"],
                                 "scaled_row_reuse", k, run_len, dv_run)
                    if len(findings) >= max_findings:
                        _capped = True
                        break
                if len(findings) >= max_findings:
                    _capped = True
                    break

        if budget <= 0 or len(findings) >= max_findings:
            # This `if` fires on either arm; only the result-cap arm is a
            # finding limit, since a spent compute budget is reported separately
            # and may have found nothing. Belt-and-braces: the inner break
            # already sets _capped on the result-cap path, so this re-assert is
            # a no-op today. It is kept so a future append path that forgets the
            # inner flag still attributes correctly rather than silently.
            _capped = _capped or len(findings) >= max_findings
            break
    if budget <= 0:
        print("[paperconan] detect_short_row_reuse: coverage bounded (budget exhausted)",
              file=sys.stderr)
        _note_detector_cap(coverage, "detect_short_row_reuse",
                           "detector_compute_budget_limit")
    if _capped:
        _note_detector_cap(coverage, "detect_short_row_reuse", "detector_finding_limit",
                           limit=max_findings)
    apply_profile_to_findings(findings, profile)
    return findings


# Within-row shared-fraction: a fractional tail this long, shared by two cells whose integer
# parts differ, is ~1e-6 by chance per pair — low enough that a single pair is worth a look
# and a multi-pair segment (a copied row-slice with integers rewritten) is near-certain.
_WITHIN_ROW_FRAC_MIN_DIGITS = int(os.environ.get("PAPERCONAN_WITHIN_ROW_FRAC_MIN_DIGITS", "6"))
# Row-PAIR shared fraction: a RUN of aligned columns corroborates the match, so each cell's
# tail can be shorter (>=4 digits) than the single-cell within-row bar (>=6) — a >=3 column
# run of distinct shared tails is ~(1e-4)^3 by chance.
_ROW_PAIR_FRAC_MIN_DIGITS = int(os.environ.get("PAPERCONAN_ROW_PAIR_FRAC_MIN_DIGITS", "4"))
_ROW_PAIR_MIN_RUN = int(os.environ.get("PAPERCONAN_ROW_PAIR_MIN_RUN", "3"))
# Per-sheet candidate-row cap bounds the O(rows^2) pair loop so one huge sheet cannot
# starve the rest (the budget is also reset per sheet, so sheet order never matters).
_ROW_PAIR_MAX_ROWS_PER_SHEET = int(os.environ.get("PAPERCONAN_ROW_PAIR_MAX_ROWS", "400"))


# --- shared-fraction primitives -------------------------------------------------------
# "Same high-precision decimal tail, different integer part" (copy-then-integer-shift) is
# one fingerprint that shows up in several orientations: two COLUMNS
# (integer_diff_shared_fraction / round_shift_shared_fraction), two BLOCKS
# (within_table_fraction_reuse), one ROW's cells (within_row_shared_fraction), and a ROW
# PAIR (detect_row_pair_shared_fraction). These two helpers are the shared substrate — a
# magnitude-safe tail extractor and the small-denominator/quantization gate — so the tail
# semantics and the false-positive gate are defined once.

def _reliable_frac_tail(av):
    """Fractional-digit string of |av| at a precision the magnitude can actually carry.
    float64 holds ~15 significant figures, so formatting the WHOLE value at a fixed 10
    decimals when the integer part is large prints representation NOISE as real tail digits
    (5000000.137 -> '1370000001'). Cap decimals at 15 - integer-digits so a short real tail
    stays short. Returns '' for an integer / no fractional part / non-finite input."""
    av = abs(float(av))
    if not math.isfinite(av):
        return ""
    prec = min(10, max(0, 15 - len(str(int(av)))))
    s = f"{av:.{prec}f}".rstrip("0")
    return s.split(".")[1] if "." in s else ""


def detect_within_row_shared_fraction(grid_sheets, profile="review", max_findings=60,
                                      coverage=None):
    """Two cells of ONE row that share a long high-precision fractional tail while their
    integer parts differ (e.g. 20.316768 and 102.316768) — a copy-then-shift: a value or a
    whole row-slice reused with the integer part rewritten but the decimals left intact.
    `integer_diff_shared_fraction` / `round_shift_shared_fraction` only compare two COLUMNS
    and `within_table_fraction_reuse` only compares two BLOCKS, so a segment copied across
    the columns of a single row has no other detector. A shared >=6-digit tail across
    different integers is ~1e-6 by chance, so requiring that tail length is the FP control.
    Signal, not verdict — confirm against the legend/Methods before drawing a conclusion."""
    findings = []
    _capped = False   # set only where a loop is actually abandoned
    budget = _WITHIN_ROW_FRAC_BUDGET
    for (fname, sname), sheet in grid_sheets.items():
        fig = figure_key(sname)
        for r in range(sheet.nrows):
            row = sheet.numeric[r, :]
            budget -= sheet.ncols
            if budget <= 0:
                break
            by_frac = {}
            for c in range(sheet.ncols):
                v = row[c]
                if math.isnan(v):
                    continue
                av = abs(float(v))
                if av >= 1e7:                         # read-precision noise reaches the tail
                    continue
                frac = _reliable_frac_tail(av)
                if len(frac) < _WITHIN_ROW_FRAC_MIN_DIGITS:
                    continue
                by_frac.setdefault(frac, []).append((c, float(v), int(av)))
            groups = [(frac, cells) for frac, cells in by_frac.items()
                      if len(cells) >= 2 and len({ip for _, _, ip in cells}) >= 2
                      and not _shared_frac_is_small_denominator(frac)]
            if not groups:
                continue
            groups.sort(key=lambda g: g[1][0][0])     # deterministic: by first column
            label = _row_label(sheet, r, 1)
            examples = []
            for frac, cells in groups[:5]:
                vs = [v for _, v, _ in cells[:3]]
                examples.append({"row": label, "col": None, "tail": frac,
                                 "values": [float(x) for x in vs]})
            sample = " / ".join(f"{v:.10g}" for _, v, _ in groups[0][1][:2])
            findings.append(dict(
                kind="within_row_shared_fraction",
                file=fname, file_a=fname, file_b=fname,
                same_file=True, same_sheet=True,
                sheet_a=sname, sheet_b=sname,
                row=label, row_a=label, row_b=label,
                n_groups=len(groups),
                # NOTE: size_a / same_position_count = number of shared-tail FAMILIES in the
                # row (what _distill_cross_sheet reads as `n`), not a count of shared cells.
                size_a=len(groups), same_position_count=len(groups),
                fraction_of_smaller=1.0,
                figure_a=fig, figure_b=fig, same_figure=fig is not None,
                delta={"pattern": "shared_fraction"},
                block_a=f"row {r + 1}", block_b=f"row {r + 1}",
                examples=examples,
                severity="high",
                rule=(f"row '{label}': {len(groups)} value pair(s) in the same row share a "
                      f">={_WITHIN_ROW_FRAC_MIN_DIGITS}-digit fractional tail but differ in "
                      f"the integer part (e.g. {sample}) — a copy-then-integer-shift pattern "
                      f"in {sname}")))
            if len(findings) >= max_findings:
                _capped = True
                break
        if budget <= 0 or len(findings) >= max_findings:
            # This `if` fires on either arm; only the result-cap arm is a
            # finding limit, since a spent compute budget is reported separately
            # and may have found nothing. Belt-and-braces: the inner break
            # already sets _capped on the result-cap path, so this re-assert is
            # a no-op today. It is kept so a future append path that forgets the
            # inner flag still attributes correctly rather than silently.
            _capped = _capped or len(findings) >= max_findings
            break
    if budget <= 0:
        print("[paperconan] detect_within_row_shared_fraction: coverage bounded "
              "(budget exhausted)", file=sys.stderr)
        _note_detector_cap(coverage, "detect_within_row_shared_fraction",
                           "detector_compute_budget_limit")
    if _capped:
        _note_detector_cap(coverage, "detect_within_row_shared_fraction", "detector_finding_limit",
                           limit=max_findings)
    apply_profile_to_findings(findings, profile)
    return findings


def detect_row_pair_shared_fraction(grid_sheets, profile="review", max_findings=60,
                                    coverage=None):
    """Two ROWS that share the same high-precision decimal fraction at a contiguous run of
    aligned columns while their integer parts differ — the row-oriented twin of
    `integer_diff_shared_fraction` (which only compares two COLUMNS). A concentration row
    reused at another concentration with the integer parts rewritten (JCI201090 C4-2: 20 nM
    and 100 nM share .27037/.85351/.86076 over 3 columns, integers 95/85, 90/88, 91/87) has
    no other detector. The run corroborates each cell match, so a >=3 column run of >=3
    DISTINCT non-small-denominator shared tails is near-zero chance. Signal, not verdict."""
    by_sheet = {}
    for (fname, sname), sheet in grid_sheets.items():
        rows = []
        for r in range(sheet.nrows):
            a = sheet.numeric[r, :]
            cells, hp = [], 0
            for c in range(sheet.ncols):
                v = a[c]
                av = abs(float(v)) if not math.isnan(v) else float("nan")
                if math.isnan(av) or av >= 1e7:
                    cells.append(None)
                    continue
                tail = _reliable_frac_tail(av)
                if len(tail) < _ROW_PAIR_FRAC_MIN_DIGITS:
                    cells.append(None)
                    continue
                cells.append((tail, int(av), float(v)))
                hp += 1
            if hp >= _ROW_PAIR_MIN_RUN:
                rows.append((r, _row_label(sheet, r, 1), cells))
                if len(rows) >= _ROW_PAIR_MAX_ROWS_PER_SHEET:
                    print(f"[paperconan] detect_row_pair_shared_fraction: {sname} candidate "
                          f"rows capped at {_ROW_PAIR_MAX_ROWS_PER_SHEET} — later rows not "
                          "compared", file=sys.stderr)
                    _note_detector_cap(coverage, "detect_row_pair_shared_fraction",
                                       "detector_candidate_pool_limit",
                                       limit=_ROW_PAIR_MAX_ROWS_PER_SHEET)
                    break
        if len(rows) >= 2:
            by_sheet[(fname, sname)] = rows
    findings = []
    _capped = False   # set only where a loop is actually abandoned
    budget = _ROW_PAIR_FRAC_BUDGET
    for (fname, sname), rows in by_sheet.items():
        fig = figure_key(sname)
        for i in range(len(rows)):
            ri, la, ca = rows[i]
            for j in range(i + 1, len(rows)):
                rj, lb, cb = rows[j]
                m = min(len(ca), len(cb))
                budget -= m
                if budget <= 0:
                    break
                # ALL maximal contiguous runs of columns sharing a tail with different
                # integers (evaluating only the longest would let a benign long run mask a
                # genuine shorter one).
                runs, cur = [], []
                for c in range(m):
                    A, B = ca[c], cb[c]
                    if A is not None and B is not None and A[0] == B[0] and A[1] != B[1]:
                        cur.append((c, A[0], A[2], B[2]))
                    else:
                        if len(cur) >= _ROW_PAIR_MIN_RUN:
                            runs.append(cur)
                        cur = []
                if len(cur) >= _ROW_PAIR_MIN_RUN:
                    runs.append(cur)
                # keep the longest run that PASSES the gate: >=3 distinct non-small-
                # denominator shared tails AND >=2 distinct integer differences (the latter
                # matches the column twin integer_diff_shared_fraction so a pure constant
                # offset B = A + k stays with constant_offset, not a copy-shift).
                best = None
                for run in sorted(runs, key=len, reverse=True):
                    distinct_nonsd = {t for _, t, _, _ in run
                                      if not _shared_frac_is_small_denominator(t)}
                    int_diffs = {int(round(vb - va)) for _, _, va, vb in run}
                    if len(distinct_nonsd) >= 3 and len(int_diffs) >= 2:
                        best = run
                        break
                if best is None:
                    continue
                sample = ", ".join(f"{va:.10g}/{vb:.10g}" for _, _, va, vb in best[:3])
                findings.append(dict(
                    kind="shared_fraction_row_pair",
                    file=fname, file_a=fname, file_b=fname,
                    same_file=True, same_sheet=True,
                    sheet_a=sname, sheet_b=sname,
                    row_a=la, row_b=lb,
                    run_length=len(best),
                    size_a=len(best), same_position_count=len(best),
                    fraction_of_smaller=1.0,
                    figure_a=fig, figure_b=fig, same_figure=fig is not None,
                    delta={"pattern": "shared_fraction"},
                    block_a=f"row {ri + 1}", block_b=f"row {rj + 1}",
                    examples=[{"row": f"{la} / {lb}", "col": None, "tail": t,
                               "values": [float(va), float(vb)]}
                              for _, t, va, vb in best[:5]],
                    severity="high",
                    rule=(f"rows '{la}' and '{lb}' share the same decimal fraction at "
                          f"{len(best)} aligned columns while the integer part differs "
                          f"(e.g. {sample}) — a copy-then-integer-shift across two rows "
                          f"in {sname}")))
                if len(findings) >= max_findings:
                    _capped = True
                    break
            if budget <= 0 or len(findings) >= max_findings:
                # This `if` fires on either arm; only the result-cap arm is a
                # finding limit, since a spent compute budget is reported separately
                # and may have found nothing. Belt-and-braces: the inner break
                # already sets _capped on the result-cap path, so this re-assert is
                # a no-op today. It is kept so a future append path that forgets the
                # inner flag still attributes correctly rather than silently.
                _capped = _capped or len(findings) >= max_findings
                break
        if budget <= 0 or len(findings) >= max_findings:
            # This `if` fires on either arm; only the result-cap arm is a
            # finding limit, since a spent compute budget is reported separately
            # and may have found nothing. Belt-and-braces: the inner break
            # already sets _capped on the result-cap path, so this re-assert is
            # a no-op today. It is kept so a future append path that forgets the
            # inner flag still attributes correctly rather than silently.
            _capped = _capped or len(findings) >= max_findings
            break
    if budget <= 0:
        print("[paperconan] detect_row_pair_shared_fraction: coverage bounded "
              "(global budget exhausted)", file=sys.stderr)
        _note_detector_cap(coverage, "detect_row_pair_shared_fraction",
                           "detector_compute_budget_limit")
    if _capped:
        _note_detector_cap(coverage, "detect_row_pair_shared_fraction", "detector_finding_limit",
                           limit=max_findings)
    apply_profile_to_findings(findings, profile)
    return findings
