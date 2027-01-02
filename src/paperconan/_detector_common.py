"""Shared numeric predicates, row labels and detector context."""
from __future__ import annotations

import math
import os
import re

import numpy as np
import openpyxl

from ._sheet import is_num


def _excel_column_ranges(columns):
    groups = []
    for column in columns:
        if groups and column == groups[-1][-1] + 1:
            groups[-1].append(column)
        else:
            groups.append([column])
    ranges = []
    for group in groups:
        start = openpyxl.utils.get_column_letter(group[0])
        end = openpyxl.utils.get_column_letter(group[-1])
        ranges.append(start if start == end else f"{start}:{end}")
    return ranges


def _sample(arr, k=8):
    """A tiny value peek for downstream LLM triage: the first <=k finite numeric
    values of `arr` as built-in floats rounded to 6 decimal places. Bounded to
    <=k elements so it CANNOT reintroduce the evidence-bloat OOM (~64 bytes here)."""
    out = []
    for v in arr[:k]:
        fv = float(v)
        if math.isnan(fv) or math.isinf(fv):
            continue
        out.append(round(fv, 6))
    return out


# A folded rectangle this tall across two panels of one figure reads as a
# replotted cohort rather than a copied row. Kept above a handful so a genuine
# two- or three-row reuse is not explained away.
_ROW_REUSE_BENIGN_ROWS = int(os.environ.get("PAPERCONAN_ROW_REUSE_BENIGN_ROWS", "8"))
def _norm_label(s):
    """Normalize a row label for equality: lowercased, whitespace-collapsed; '' for
    None or a synthetic 'row N' placeholder (two unlabeled rows are not 'same-named')."""
    if not s:
        return ""
    t = " ".join(str(s).split()).strip().lower()
    return "" if re.fullmatch(r"row \d+", t) else t


def _is_round_power_of_ten(ratio):
    """True if `ratio` is (approximately) 10**k for some non-zero integer k — the
    fingerprint of a unit conversion or a percent/fraction restatement (x10, x100,
    x0.01, ...). Arbitrary ratios (1.14, 1.042) are NOT, and stay unexplained."""
    r = abs(float(ratio))
    if r <= 0 or r == 1.0:
        return False
    exp = math.log10(r)
    return abs(exp - round(exp)) < 1e-9 and round(exp) != 0


def benign_reason(f):
    """Return a common innocent explanation for a finding kind, or None.

    Attached to findings as `likely_benign` so the agent always has the
    false-positive context in hand and the HTML report can show it inline.
    """
    kind = f.get("kind")
    if kind == "arithmetic_progression":
        if f.get("reused_progression"):
            return ("this exact progression is re-plotted across >=2 panels — an "
                    "independent-variable axis (field / angle / time / dose / wavelength "
                    "sweep), not measured data")
        step = f.get("step")
        if step is not None and abs(step - round(step)) < 1e-9:
            return ("an integer-step progression is usually an axis (day / dose / "
                    "timepoint), not measured data")
        return None
    if kind == "rounded_to_half_or_int":
        return ("values ending in .0/.5 are common for derived or instrument-rounded "
                "quantities (cell counts, scores, calibrated readouts)")
    if kind == "identical_after_rounding":
        return ("cells share a rounded value but differ at full precision — usually "
                "display rounding, not duplication")
    if kind in ("constant_ratio_row", "scaled_row_reuse", "identical_row_reuse"):
        # A same-named row reused across two PANELS of one figure (different sheet, same
        # figure number) is the classic shared control/baseline replot — benign. A
        # same-sheet cross-block pair (e.g. a DMSO vs MMS arm) or a DIFFERENT-named row
        # is NOT a shared control and stays unexplained.
        # Read off the fold, not off row_a/row_b -- those are the labels of
        # whichever pair built the rectangle first, so one same-named pair
        # excused eleven Vehicle-vs-Drug-treated pairs folded in behind it. A
        # finding that never folded carries all_rows_same_named from its only
        # pair, so this is the same test it always was for those.
        if (f.get("same_figure") and not f.get("same_sheet")
                and (f.get("all_rows_same_named")
                     if "all_rows_same_named" in f else
                     (_norm_label(f.get("row_a")) == _norm_label(f.get("row_b"))
                      and _norm_label(f.get("row_a"))))):
            return ("the same-named row reused across two panels of one figure is usually "
                    "a shared control/baseline replot — confirm the legend discloses the reuse")
        if kind != "identical_row_reuse":
            ratio = f.get("ratio")
            if ratio is not None and _is_round_power_of_ten(float(ratio)):
                return ("a whole power-of-ten ratio between two rows is usually a unit "
                        "conversion or percentage-vs-fraction restatement of the same row, "
                        "not two independent measurements")
            # Nothing below applies to a scaled reuse. An arbitrary constant
            # between two panels is this detector's strongest signal, not a
            # shared control: a replotted cohort is k == 1 by definition and a
            # shared axis cannot be rescaled.
            return None
        # The same explanation as the named-row branch above, reached without row
        # names. A whole block matching its counterpart down its height is a
        # replotted cohort, and the rows carrying it are positional ("row 13"),
        # which _norm_label deliberately treats as unnamed -- so that branch could
        # never fire for the shape it describes best. Measured: 117 aligned rows
        # across two panels of one figure, disclosed as a shared control in that
        # figure's own legend, reported high with no context while the column
        # detector had already called the same rectangle benign.
        #
        # Unnamed only. Rows that carry names state what they are, and two
        # differently-named arms copying each other is exactly what stays
        # unexplained -- the comment above and the shipped skill both say so.
        if (f.get("same_figure") and not f.get("same_sheet")
                and (f.get("distinct_rows_matched") or 1) >= _ROW_REUSE_BENIGN_ROWS
                and f.get("all_rows_unnamed")):
            return (f"{f.get('distinct_rows_matched')} unnamed rows of one block "
                    "matching another across two panels of one figure is usually a "
                    "shared control/baseline or a shared axis replotted — confirm "
                    "the legend discloses the reuse")
        return None
    if kind in ("cross_sheet_value_overlap", "cross_sheet_position_identical"):
        if f.get("same_figure"):
            return f.get("context")
        if f.get("same_file") is False:
            return ("a control/baseline cohort is often reused across a main figure and "
                    "its extended-data figure — confirm the legend discloses the reuse")
    if kind in ("grim_inconsistent", "grimmer_inconsistent"):
        return ("GRIM/GRIMMER assume the statistic is a mean of integer-valued "
                "items (counts/scores); verify the measure is integer-granular "
                "before acting")
    if kind in ("local_ratio_run", "local_offset_run"):
        return ("part of a line computed from another — a normalisation, a unit conversion or a "
                "shared control applied to some positions only — has this same shape; check whether "
                "the legend or Methods says so for these positions")
    return None


def _attach_benign(findings):
    """Mutate findings in-place to add a `likely_benign` note where one applies."""
    for f in findings:
        reason = benign_reason(f)
        if reason:
            f["likely_benign"] = reason
    return findings


# `detect_row_relations` gates: it compares every ROW PAIR across all columns, so it
# is bounded to few-rows/many-columns (condition-in-rows, measurement-in-columns)
# layouts — the ones the column-oriented `detect_relations` is blind to. Capping the
# row count keeps the O(rows^2) pair loop cheap on tall entity-in-rows tables (which
# are not this orientation anyway); the column floor keeps a proportional pair from
# firing on too few cells to be distinctive.
# A cost cap on the O(rows^2) pair loop, shared with _scaled_row_candidates.
# Raising it is a detection change and is being evaluated separately; folding
# applies at this ceiling too, where the row-per-line output was already the
# shape it is here, just smaller.
_ROW_REL_MAX_ROWS = int(os.environ.get("PAPERCONAN_ROW_REL_MAX_ROWS", "60"))
_ROW_REL_MIN_COLS = int(os.environ.get("PAPERCONAN_ROW_REL_MIN_COLS", "12"))
# Ratio-run membership tolerance (relative). A genuine exact scaling read back from
# stored source data wobbles by ~2x the per-cell rounding: ~1e-6 at 6 sig figs but
# ~1e-4 for the very common 2-3 sig-fig bench readouts (percent, viability, OD). 1e-3
# absorbs all of these while staying 2+ orders below the ~0.1-0.3 spread of ratios
# between genuinely independent rows — at >=12 consecutive columns, random-chance FP
# is still ~(1e-3/0.3)**11 ≈ 1e-27, so it cannot manufacture a run.
_ROW_REL_RTOL = float(os.environ.get("PAPERCONAN_ROW_REL_RTOL", "1e-3"))
def _note_detector_cap(coverage, detector: str, reason: str, **details) -> None:
    """Record that a detector stopped at one of its own limits.

    Known boundary: `detector_finding_limit` fires whenever a result cap was
    reached, including the case where the detector had nothing further to find
    anyway (natural output == the cap). That errs toward saying "there may be
    more" rather than toward a false all-clear, which is the safe direction for
    this tool; distinguishing the two needs per-break-site knowledge of what
    remained unexamined.

    These caps bound worst-case work on genome-scale supplements, which is
    correct — but a search that was cut short must not be reportable as a
    complete one. Routing them into ScanCoverage flips scan_status to "partial"
    and carries the reason to every consumer that renders coverage — the raw
    HTML report, the layered views, the workflow packet — instead of the stderr
    line (or, on several paths, the silence) they used to get. The adjudicated
    report renders no scan coverage at all, so a cap does not reach a reader
    there; `scan_status` is the signal to check before adjudicating.
    """
    if coverage is None:
        return
    coverage.add_limitation("detector", reason, detector=detector, **details)


def _row_label(sheet, r, c0):
    labels = []
    for c in range(max(0, c0 - 4), c0):
        v = sheet.cell(r, c)
        if v is not None and not is_num(v):
            s = str(v).strip()
            if s:
                labels.append(s)
    return " | ".join(labels) if labels else f"row {r + 1}"


def _sig_frac_digits(v):
    """Count significant fractional decimal digits of v's distance to the nearest integer.
    167.93 -> 2 (.07), 178.7615 -> 4 (.2385), 100.5 -> 1, an integer -> 0."""
    fv = abs(float(v) - round(float(v)))
    if fv < 1e-9:
        return 0
    return len(f"{fv:.9f}".split(".")[1].rstrip("0"))


def _longest_constant_ratio_run(a, b, c0, c1):
    """Longest contiguous column run where b[c] == k * a[c] for a fixed k != 1.

    `a`, `b` are the two full row slices (may contain NaN). A column breaks the run
    if either cell is NaN or a[c] is ~0. Membership is anchored to the run's first
    ratio within `_ROW_REL_RTOL` (rounding-tolerant); the returned k is the run MEAN
    for a clean reported value. Only NON-unity runs compete for the longest — a
    near-unity (identical) prefix must not win and mask a shorter genuine scaling
    suffix (that identical part is caught separately). Returns (k, run_length,
    x_values_in_run) for the longest qualifying scaling run, or None."""
    best_len, best_start = 0, 0
    cur_len, cur_k, cur_start = 0, None, 0
    for idx in range(c1 - c0):
        av, bv = a[idx], b[idx]
        if math.isnan(av) or math.isnan(bv) or abs(av) <= 1e-12:
            cur_len, cur_k = 0, None
            continue
        r = bv / av
        if cur_k is None or abs(r - cur_k) > _ROW_REL_RTOL * max(abs(cur_k), 1e-300):
            cur_k, cur_len, cur_start = r, 1, idx
        else:
            cur_len += 1
        # Only a genuinely-scaled run (ratio distinct from 1) may set the best; a long
        # identical run is not a scaling and must not shadow a real one elsewhere.
        if cur_len > best_len and abs(cur_k - 1.0) > _ROW_REL_RTOL:
            best_len, best_start = cur_len, cur_start
    if best_len == 0:
        return None
    x_run = a[best_start:best_start + best_len].astype(float)
    y_run = b[best_start:best_start + best_len].astype(float)
    k = float(np.mean(y_run / x_run))
    if abs(k - 1.0) <= _ROW_REL_RTOL or abs(k) <= 1e-9:
        return None
    return k, best_len, x_run


_AXIS_CONTEXT_LABEL_RE = re.compile(
    r"\b(?:time|day|dose|conc(?:entration)?|wavelength|m/z|mz|position|chr|"
    r"coordinate|coord|index|bin)\b|波长|时间|剂量",
    re.I,
)


# The kinds this pass emits. The pass adds to a block's findings, so the two output gates that
# count findings treat these as the later arrivals: `_cap_block_findings` drops them first among
# findings of one severity, and `_demote_dense_relations` does not let them vote a sheet dense.
_LOCAL_RUN_KINDS = frozenset({"local_ratio_run", "local_offset_run"})


def _shared_frac_is_small_denominator(frac, max_q=128):
    """True if the shared fractional VALUE is a simple fraction p/q for some small q. Any two
    values x + p/q and y + p/q (same residue, different integer) trivially share that tail —
    a small-denominator artifact (triplicate means .333/.667, k/13 .923076, k/19, dyadic
    1/128 …), NOT a copied fraction. A genuine copy-then-shift tail is an arbitrary
    high-entropy decimal with no small denominator. Guards the same trap as the tail-cluster
    and short-row detectors, per shared tail. `frac` may be the digit-string after the decimal
    point or the fractional value itself (any float; its |·| mod 1 is used)."""
    if isinstance(frac, str):
        f = float("0." + frac) if frac else 0.0
    else:
        f = abs(float(frac)) % 1.0
    if f == 0.0:
        return False
    for q in range(2, max_q + 1):
        if abs(f * q - round(f * q)) < 2e-6:
            return True
    return False
