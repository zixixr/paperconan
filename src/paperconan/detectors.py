"""Numeric detectors for individual columns, pairs and blocks."""
from __future__ import annotations

import math
import os
import re
import sys
from collections import Counter, defaultdict

import numpy as np
from scipy import stats

from ._detector_common import (
    _AXIS_CONTEXT_LABEL_RE,
    _LOCAL_RUN_KINDS,
    _ROW_REL_MAX_ROWS,
    _ROW_REL_MIN_COLS,
    _longest_constant_ratio_run,
    _note_detector_cap,
    _row_label,
    _sample,
    _shared_frac_is_small_denominator,
    _sig_frac_digits,
    benign_reason,
)
from ._finding_groups import BLOCK_FINDING_GROUPS
from ._local_runs import detect_local_pair_runs
from ._prefilter import make_finding as prefilter_relation_finding
from ._sheet import is_num
from .collisions import detect_scaled_row_reuse
from .io import col_array

__all__ = [
    "RELATION_FLOOD_CAP",
    "benign_reason",
    "benjamini_hochberg",
    "detect_arithmetic_progression",
    "detect_block_value_duplication",
    "detect_decimal_tail_clustering",
    "detect_dispersed_repeats",
    "detect_equal_pairs",
    "detect_grim_grimmer",
    "detect_identical_after_rounding",
    "detect_last_digit",
    "detect_local_pair_runs",
    "detect_relations",
    "detect_repeated_decimals",
    "detect_row_pair_digit_coupling",
    "detect_row_relations",
    "detect_scaled_row_reuse",
    "detect_within_column_patterns",
    "grim_consistent",
    "grimmer_consistent",
    "prefilter_relation_finding",
]


def last_significant_digit(x):
    if x is None or x == 0:
        return None
    s = f"{x:.10g}".partition("e")[0]
    digits = [c for c in s if c.isdigit()]
    return digits[-1] if digits else None


def trailing_decimal_digits(x, k=2):
    if x is None:
        return None
    try:
        s = repr(float(x))
    except (TypeError, ValueError):
        return None
    if "e" in s or "E" in s or "." not in s:
        return None
    frac = s.split(".", 1)[1]
    return frac[-k:] if len(frac) >= k else None


def _decimals_of(x, cap=6):
    """Number of significant decimal places in x's shortest float repr, capped.

    Cells are coerced to float on load, so displayed trailing zeros are lost.
    Recovering decimals from the float repr therefore UNDER-counts precision for
    values like 2.50 -> 2.5. That is conservatively safe for GRIM: fewer decimals
    means a coarser grid and fewer flags, never a false flag."""
    s = repr(float(x))
    if "e" in s or "E" in s:
        return cap  # scientific notation: assume high precision (conservative)
    if "." not in s:
        return 0
    frac = s.split(".", 1)[1].rstrip("0")
    return min(len(frac), cap)


def grim_consistent(mean, n, decimals):
    """True if `mean`, reported to `decimals` places, is achievable as an integer
    total divided by `n`. Conservative: any bracketing integer total that rounds
    back to the reported mean counts as consistent (tolerant of the rounding
    convention used by the authors)."""
    if n <= 0:
        return True
    scale = 10 ** decimals
    target = round(mean * scale)
    base = mean * n
    for t in (math.floor(base), math.ceil(base), round(base)):
        if round((t / n) * scale) == target:
            return True
    return False


def grimmer_consistent(mean, sd, n, mean_decimals, sd_decimals):
    """True if a sample of `n` integers can have both the reported `mean` and the
    reported `sd` (to their stated decimals). Implements the GRIMMER test: for the
    integer total T fixed by the mean, search the integer sum-of-squares values
    whose implied sd rounds to the reported sd, and require one with the correct
    parity (since sum(x^2) == sum(x) mod 2 for integers). Accepts either sample
    (n-1) or population (n) SD convention so an unknown convention never
    false-positives."""
    if n <= 1 or sd < 0:
        return True
    T = round(mean * n)
    half = 0.5 / (10 ** sd_decimals)
    lo_sd = max(0.0, sd - half)
    hi_sd = sd + half
    for ddof in (1, 0):
        denom = n - ddof
        if denom <= 0:
            continue
        corr = (T * T) / n
        ss_lo = lo_sd * lo_sd * denom + corr
        ss_hi = hi_sd * hi_sd * denom + corr
        for ss in range(math.ceil(ss_lo - 1e-9), math.floor(ss_hi + 1e-9) + 1):
            if ss < 0:
                continue
            if (ss % 2) != (T % 2):       # integer parity test
                continue
            if ss + 1e-9 >= corr:          # variance >= 0
                return True
    return False


# ---------- detectors ----------

def _isclose_rowwise(actual, expected, rtol=1e-9):
    """Return row-wise closeness at each row's own numeric scale.

    A single coordinate/metadata row can be orders of magnitude larger than
    the measurement rows. A block-wide absolute tolerance lets those small
    measurement rows drift substantially while still passing a relation check.
    """
    actual = np.asarray(actual, dtype=float)
    expected = np.asarray(expected, dtype=float)
    row_scale = np.maximum.reduce([
        np.abs(actual),
        np.abs(expected),
        np.full_like(actual, 1e-300, dtype=float),
    ])
    typical_scale = max(float(np.median(row_scale)), 1e-300)
    tol = rtol * row_scale + (np.finfo(float).eps * typical_scale * 64)
    return np.abs(actual - expected) <= tol


def _allclose_rowwise(actual, expected, rtol=1e-9):
    return bool(np.all(_isclose_rowwise(actual, expected, rtol=rtol)))


_GRIM_MEAN_RE = re.compile(r"\b(mean|average|avg)\b|均值|平均", re.I)
_GRIM_SD_RE = re.compile(r"\b(s\.?d\.?|std)\b|标准差", re.I)
_GRIM_N_RE = re.compile(r"\bn\b|sample.?size|样本量|例数", re.I)
_GRIM_INT_RE = re.compile(
    r"count|number|cells|foci|colon|nuclei|score|rating|likert"
    r"|个数|数目|计数|数量|评分|#", re.I)
_GRIM_RATIO_RE = re.compile(
    r"%|percent|percentage|\bratio\b|\brate\b|\bindex\b|proportion|fraction"
    r"|百分|比例|比率|占比|指数", re.I)


def detect_relations(sheet, r0, r1, c0, c1, header):
    findings = []
    cols = [(c, col_array(sheet, r0, r1, c)) for c in range(c0, c1)]
    for i in range(len(cols)):
        for j in range(i + 1, len(cols)):
            ci, ai = cols[i]
            cj, aj = cols[j]
            mask = ~np.isnan(ai) & ~np.isnan(aj)
            n = int(mask.sum())
            # The lower of the two, so an equality can be reached; each branch then answers
            # to its OWN floor. Entering on `min` alone let the equality floor lower the bar
            # and never raise it -- set above the ordinary one it changed nothing at all,
            # while being documented as a knob whose cost could be swept.
            if n < min(_COLUMN_PAIR_MIN_ROWS, _COLUMN_PAIR_EXACT_MIN_ROWS):
                continue
            fits_a_parameter = n < _COLUMN_PAIR_MIN_ROWS
            x, y = ai[mask], aj[mask]
            # Compact value peek for downstream LLM triage (bounded <=8 each, ~tiny).
            sa, sb = _sample(x), _sample(y)
            # Scale-relative tolerance. A fixed absolute atol (1e-9) misfires on tiny-magnitude
            # data: e.g. MEG fields ~1e-14 T are all within 1e-9 of each other, so every column
            # pair falsely reads as identical/linear. Tie the tolerance to the data magnitude so
            # these are tests of RELATIVE precision at any scale (and large-magnitude columns
            # aren't held to an unreasonably tight absolute bound either).
            tol = 1e-9 * max(float(np.max(np.abs(x))), float(np.max(np.abs(y))), 1e-300)
            # identical
            if _allclose_rowwise(x, y) and n < _COLUMN_PAIR_EXACT_MIN_ROWS:
                # An equality, below the floor set for equalities. Stop here rather than
                # falling through: the fitted branches all decline an identity -- a slope
                # of one with a zero intercept is this same relationship restated worse,
                # and each suppresses it separately -- so the pair goes silent either way
                # today. That silence would be accidental, resting on every one of those
                # suppressions staying in place, and relaxing any of them would surface an
                # equality its own floor had just excluded, dressed as a line. Only
                # reachable when this floor is set ABOVE the ordinary one; the shipped
                # default is below it, where `fits_a_parameter` has already stopped the
                # pair.
                continue
            if _allclose_rowwise(x, y):
                findings.append(dict(kind="identical_column", col_a=header[ci - c0], col_b=header[cj - c0],
                                     col_a_idx=ci, col_b_idx=cj, n=n, severity="high",
                                     col_a_sample=sa, col_b_sample=sb,
                                     rule=f"col[{cj}] == col[{ci}]"))
                continue
            if fits_a_parameter:
                # Below the ordinary floor and not an equality. Every branch past this point
                # estimates a constant, a ratio or a line from the same points it then
                # checks, which is what the ordinary floor is for; several ask for more
                # still. They are not reached rather than each declining separately.
                continue
            # constant offset
            diff = y - x
            mean_diff = float(np.mean(diff))
            if abs(mean_diff) > tol and _allclose_rowwise(y, x + mean_diff):
                findings.append(dict(kind="constant_offset", col_a=header[ci - c0], col_b=header[cj - c0],
                                     col_a_idx=ci, col_b_idx=cj, n=n, offset=mean_diff,
                                     severity="high",
                                     col_a_sample=sa, col_b_sample=sb,
                                     rule=f"col[{cj}] = col[{ci}] + {mean_diff:.6g}"))
                continue
            # constant ratio
            ratio_emitted = False
            if np.all(np.abs(x) > 1e-12):
                ratio = y / x
                mean_ratio = float(np.mean(ratio))
                ratio_tol = 1e-9 * max(abs(mean_ratio), 1e-300)
                if (
                    np.std(ratio) < ratio_tol
                    and abs(mean_ratio - 1) > 1e-9
                    and abs(mean_ratio) > 1e-9
                    and _allclose_rowwise(y, mean_ratio * x)
                ):
                    findings.append(dict(kind="constant_ratio", col_a=header[ci - c0], col_b=header[cj - c0],
                                         col_a_idx=ci, col_b_idx=cj, n=n, ratio=mean_ratio,
                                         severity="high",
                                         col_a_sample=sa, col_b_sample=sb,
                                         rule=f"col[{cj}] = col[{ci}] * {mean_ratio:.6g}"))
                    ratio_emitted = True
            # mirror: x + y == constant
            csum = x + y
            if n >= 5:
                K = float(np.mean(csum))
                if abs(K) > tol and _allclose_rowwise(csum, np.full_like(csum, K)):
                    findings.append(dict(kind="sum_constant", col_a=header[ci - c0], col_b=header[cj - c0],
                                         col_a_idx=ci, col_b_idx=cj, n=n, sum=K,
                                         severity="high",
                                         col_a_sample=sa, col_b_sample=sb,
                                         rule=f"col[{ci}] + col[{cj}] = {K:.6g}"))
            # exact linear (non-identical)
            if n >= 5 and np.ptp(x) > 1e-12:
                try:
                    slope, intercept, r, _p, _se = stats.linregress(x, y)
                except ValueError:
                    continue
                fitted = slope * x + intercept
                if np.std(y) > 0 and _allclose_rowwise(y, fitted, rtol=1e-7) and abs(r) > 0.99:
                    # A scale-relatively zero intercept means the fit is y = slope*x: the
                    # identity (slope~=1, caught by identical_column) or a pure scaling. When a
                    # constant_ratio already captured that scaling, a second exact_linear finding
                    # is redundant (same relationship, b==0 to round-off) and only inflates the
                    # count — suppress it. exact_linear is reserved for a genuine non-zero
                    # intercept (an affine offset constant_ratio cannot express), and still fires
                    # when no constant_ratio covered the pair (e.g. a zero in x skips its guard).
                    intercept_is_zero = abs(intercept) < tol
                    is_identity = abs(slope - 1) < 1e-9 and intercept_is_zero
                    redundant_scaling = intercept_is_zero and ratio_emitted
                    if not (is_identity or redundant_scaling):
                        findings.append(dict(kind="exact_linear", col_a=header[ci - c0], col_b=header[cj - c0],
                                             col_a_idx=ci, col_b_idx=cj, n=n,
                                             slope=float(slope), intercept=float(intercept),
                                             severity="high",
                                             col_a_sample=sa, col_b_sample=sb,
                                             rule=f"col[{cj}] = {slope:.4g} * col[{ci}] + {intercept:.4g}"))
            # B4: partial constant offset — a long CONSECUTIVE run where y = x + k for a fixed
            # non-zero k, while the rest of the column diverges (the whole-column case is
            # constant_offset above). A contiguous block shifted by a fixed amount is a
            # copy-then-shift fingerprint; two independent columns do not hold a fixed offset
            # over a long contiguous run. Guarded to non-trivial offsets and long runs only.
            if n >= 24:
                # Anchor each run at its first offset so small adjacent changes
                # cannot accumulate. A remote row cannot set this run's tolerance.
                best_start = start = 0
                best_len = 1
                row_tol = 1e-9 * np.maximum(np.maximum(np.abs(x), np.abs(y)), 1e-300)
                for t in range(1, n):
                    if abs(diff[t] - diff[start]) > min(row_tol[t], row_tol[start]):
                        start = t
                    if t - start + 1 > best_len:
                        best_start, best_len = start, t - start + 1
                run_floor = max(20, int(round(0.5 * n)))
                best_val = float(diff[best_start])
                run_tol = row_tol[best_start]
                whole = abs(best_val - round(best_val)) < run_tol and abs(round(best_val)) >= 1
                if (run_floor <= best_len < n and abs(best_val) > run_tol
                        and (not whole or sum(_sig_frac_digits(v) >= 2 for v in x) >= 0.6 * n)):
                    findings.append(dict(kind="partial_constant_offset",
                                         col_a=header[ci - c0], col_b=header[cj - c0],
                                         col_a_idx=ci, col_b_idx=cj, n=n,
                                         run_length=int(best_len), offset=float(best_val),
                                         severity="high",
                                         col_a_sample=sa, col_b_sample=sb,
                                         rule=(f"col[{cj}] = col[{ci}] + {best_val:.6g} over a run of "
                                               f"{int(best_len)}/{n} consecutive rows")))
                    continue
            # integer difference with shared decimal fractions (B5), else small discrete diff set
            # B5: y and x reproduce each other's HIGH-PRECISION decimal fractions row-wise while
            # differing only by whole numbers that VARY across rows (a constant integer offset is
            # already caught above as constant_offset). Independent measurements do not reproduce
            # another column's 4+-decimal fractions on several rows — a copy-then-shift fingerprint
            # (e.g. 178.7615 vs 112.7615, 169.8687 vs 115.8687). The precision requirement lets this
            # fire from n>=5 without the false positives a bare small-diff-set floor would admit.
            if n >= 5:
                # Per-row tolerance for the integer-difference test: representation noise at each
                # row's OWN magnitude, not the column-wide max. A single extreme value (an inf /
                # placeholder like a 1e99 fold-change for a zero-denominator row) must not inflate
                # the tolerance so that every row's diff reads as a whole number — that produced
                # spurious whole-sheet integer_diff_shared_fraction findings (M2-1).
                diff_tol = 1e-9 * np.maximum(np.maximum(np.abs(x), np.abs(y)), 1e-300)
                diff_is_int = np.abs(diff - np.round(diff)) < diff_tol
                frac_x = x - np.round(x)                       # signed distance to nearest integer
                hp_rows = diff_is_int & (np.abs(frac_x) > 1e-6)
                hp_fracs = [float(v) for v in frac_x[hp_rows] if _sig_frac_digits(v) >= 4]
                # Exclude shared fractions that are a small-denominator residue (k/13, k/19,
                # …): those recur across integers as a quantization artifact, not a copy. The
                # distinct-count then reflects only arbitrary high-entropy fractions. (Shared
                # helper with the row-oriented shared-fraction detectors.)
                distinct_hp = len({round(v, 6) for v in hp_fracs
                                   if not _shared_frac_is_small_denominator(v)})
                int_diffs = np.unique(np.round(diff[diff_is_int]))
                n_real_frac = int(hp_rows.sum())        # rows sharing a genuine (non-.0) fraction
                if (int(diff_is_int.sum()) >= max(5, int(round(0.8 * n)))
                        and distinct_hp >= 3
                        and len(int_diffs) >= 2):
                    findings.append(dict(kind="integer_diff_shared_fraction",
                                         col_a=header[ci - c0], col_b=header[cj - c0],
                                         col_a_idx=ci, col_b_idx=cj, n=n,
                                         n_shared_fraction=n_real_frac,
                                         n_high_precision=distinct_hp,
                                         severity="high",
                                         col_a_sample=sa, col_b_sample=sb,
                                         rule=(f"col[{cj}] and col[{ci}] share the same decimal fraction on "
                                               f"{n_real_frac}/{n} rows ({distinct_hp} distinct high-precision "
                                               f"fractions) but differ by whole numbers")))
                    continue
                # B5b: the same shared-fraction + integer-difference signal that B5 above
                # requires >=4 fraction digits for, admitted at lower precision ONLY when
                # every non-zero integer difference is a multiple of 10. Shifting a value
                # by a round number while keeping its decimals has no benign additive
                # transform, so that constraint compensates for a less-distinctive 2-digit
                # fraction. The evidence floor counts rows that are BOTH a round-shift AND
                # carry a genuine (non-.0) fraction — so a mostly-integer column with a few
                # stray decimals cannot satisfy it on thin fractional evidence.
                nz = diff_is_int & (np.abs(np.round(diff)) >= 1)
                round10 = nz & (np.abs(np.round(diff) - np.round(diff / 10.0) * 10.0) < 0.5)
                shared_frac = diff_is_int & (np.abs(frac_x) > 1e-6)
                rs_frac = round10 & shared_frac
                distinct_frac = len({round(float(v), 6) for v in frac_x[rs_frac]})
                if (int(rs_frac.sum()) >= max(5, int(round(0.7 * n)))
                        and int(round10.sum()) == int(nz.sum())
                        and distinct_frac >= 3):
                    findings.append(dict(kind="round_shift_shared_fraction",
                                         col_a=header[ci - c0], col_b=header[cj - c0],
                                         col_a_idx=ci, col_b_idx=cj, n=n,
                                         n_shared_fraction=int(rs_frac.sum()),
                                         severity="high",
                                         col_a_sample=sa, col_b_sample=sb,
                                         rule=(f"col[{cj}] and col[{ci}] share the same decimal fraction on "
                                               f"{int(rs_frac.sum())}/{n} rows and differ only by non-zero "
                                               f"integer multiples of 10")))
                    continue
            # small discrete diff set
            if n >= 8:
                diff_rounded = np.round(diff, 4)
                uniq = np.unique(diff_rounded)
                if 2 <= len(uniq) <= min(6, n // 3):
                    findings.append(dict(kind="small_diff_set", col_a=header[ci - c0], col_b=header[cj - c0],
                                         col_a_idx=ci, col_b_idx=cj, n=n,
                                         unique_diffs=[float(x) for x in uniq],
                                         severity="medium",
                                         col_a_sample=sa, col_b_sample=sb,
                                         rule=f"col[{cj}] - col[{ci}] only takes {len(uniq)} discrete values"))
    return findings


_ROW_PAIR_MAX_ROWS = 80
_ROW_PAIR_MAX_COLS = 200
_ROW_PAIR_MAX_FINDINGS_PER_BLOCK = 25

# How many rows two columns must share before their relation is worth stating. A
# floor rather than a significance test: with three points almost any pair fits
# something. Named and overridable like its siblings so its cost can be swept on the
# false-positive bench -- as a bare literal it never was.
#
# "Almost any pair fits something" is true of the relations that FIT A PARAMETER --
# `exact_linear` estimates two from the data, so three points leave it one degree of
# freedom and it will find a line. It is not true of equality, which estimates nothing:
# three rows agreeing to the last recorded digit is three independent agreements, not a
# curve drawn through three points. One floor for both grades the evidence by the weakest
# member, and the review corpus put three-replicate panels under it -- a repeated column in
# a three-mouse group is exactly the shape a reader wants flagged.
#
# So equality enters at its own floor. This one still governs entry for everything else --
# and several branches ask for more on top of it: an offset takes this floor, a line and a
# constant sum take five. Those differ from each other for the same reason, so what this
# adds is a rung at the bottom of a ladder the engine already had, not a new principle.
_COLUMN_PAIR_MIN_ROWS = int(os.environ.get("PAPERCONAN_COLUMN_PAIR_MIN_ROWS", "4"))
# The floor for a relation with no fitted parameter. Nothing below three: two points agree
# by coincidence far too readily. Lowering it further is PERMISSIVE, not inert -- `n` counts
# the rows the two columns SHARE, and a block only has to be three rows tall while a column
# only has to be 70% dense to join one, so a taller block can hold a pair whose gaps fall in
# different rows and whose overlap is two. Review found that by construction; the guess that
# the block floor made a lower value unreachable was wrong.
_COLUMN_PAIR_EXACT_MIN_ROWS = int(
    os.environ.get("PAPERCONAN_COLUMN_PAIR_EXACT_MIN_ROWS", "3"))
# Per-call column-op budget for detect_row_relations. rows are capped, but each row
# pair runs a pure-Python O(cols) scan, so a very wide block (e.g. 60x160000, still
# under _MAX_CELLS) would otherwise cost ~minutes. Bound total pair*cols work; a
# starved run stops early (stderr note) rather than hanging.
# Bounds one block's pair loop, unlike _SCALED_ROW_BUDGET below, which
# accumulates candidates across every sheet. That difference matters to anyone
# raising _ROW_REL_MAX_ROWS: measured, the pooled budget is the one that has to
# move with it, and moving the ceiling without it took one paper from 21
# findings to 1. Neither is raised here.
_ROW_REL_BUDGET = int(os.environ.get("PAPERCONAN_ROW_REL_BUDGET", "6000000"))
def _has_fractional_part(v):
    fv = float(v)
    return abs(fv - round(fv)) > 1e-9


def _ones_digit(v):
    return int(math.floor(abs(float(v)) + 1e-9)) % 10


def _decimal_digit(v, place=1):
    scale = 10 ** place
    return int(math.floor(abs(float(v)) * scale + 1e-8)) % 10


def _is_multiple_of_ten_diff(d):
    if abs(d) < 10 - 1e-8:
        return False
    nearest = round(d / 10.0) * 10.0
    return abs(d - nearest) <= 1e-7


def _row_pair_low_cardinality_integer_like(x, y):
    combined = np.concatenate([x, y])
    finite = combined[np.isfinite(combined)]
    if len(finite) == 0:
        return True
    near_integer = np.mean(np.abs(finite - np.round(finite)) < 1e-9)
    distinct = len(set(np.round(finite, 4).tolist()))
    max_abs = float(np.max(np.abs(finite)))
    return bool(near_integer >= 0.9 and max_abs <= 20 and distinct <= max(5, len(finite) // 4))


def detect_row_pair_digit_coupling(sheet, r0, r1, c0, c1, header, min_n=10,
                                   coverage=None):
    """Detect suspicious paired rows that preserve low-order digits across many cells.

    This targets source-data layouts where replicate/condition rows are aligned by
    measurement column. A concerning pattern is: row B differs from row A in value,
    but the first decimal digit and often the ones digit are preserved across many
    paired cells, with differences frequently landing on coarse multiples of 10.
    """
    findings = []
    n_rows = r1 - r0
    n_cols = c1 - c0
    if n_rows < 2 or n_cols < min_n:
        return findings
    if n_rows > _ROW_PAIR_MAX_ROWS or n_cols > _ROW_PAIR_MAX_COLS:
        return findings

    labels = {r: _row_label(sheet, r, c0) for r in range(r0, r1)}
    for i, ra in enumerate(range(r0, r1)):
        label_a = labels[ra]
        if _AXIS_CONTEXT_LABEL_RE.search(label_a):
            continue
        a = sheet.numeric[ra, c0:c1]
        for rb in range(r0 + i + 1, r1):
            label_b = labels[rb]
            if _AXIS_CONTEXT_LABEL_RE.search(label_b):
                continue
            b = sheet.numeric[rb, c0:c1]
            mask = ~np.isnan(a) & ~np.isnan(b)
            n = int(mask.sum())
            if n < min_n:
                continue
            x = a[mask].astype(float)
            y = b[mask].astype(float)
            cols = [c for c, keep in zip(range(c0, c1), mask.tolist()) if keep]

            if _row_pair_low_cardinality_integer_like(x, y):
                continue

            non_integer_pairs = sum(
                1 for xv, yv in zip(x, y)
                if _has_fractional_part(xv) or _has_fractional_part(yv)
            )
            if non_integer_pairs < max(4, math.ceil(0.25 * n)):
                continue

            changed_mask = ~_isclose_rowwise(x, y, rtol=1e-9)
            changed = int(changed_mask.sum())
            if changed / n < 0.5:
                continue

            same_decimal1 = 0
            same_ones = 0
            same_ones_decimal1 = 0
            coarse_10_diff = 0
            examples = []
            diffs = []
            for col, xv, yv, is_changed in zip(cols, x, y, changed_mask.tolist()):
                dec_same = _decimal_digit(xv, 1) == _decimal_digit(yv, 1)
                ones_same = _ones_digit(xv) == _ones_digit(yv)
                if dec_same:
                    same_decimal1 += 1
                if ones_same:
                    same_ones += 1
                if dec_same and ones_same:
                    same_ones_decimal1 += 1
                diff = float(yv - xv)
                diffs.append(round(diff, 6))
                if is_changed and _is_multiple_of_ten_diff(diff):
                    coarse_10_diff += 1
                if len(examples) < 8 and dec_same and is_changed:
                    examples.append({
                        "col": col + 1,
                        "header": header[col - c0] if 0 <= col - c0 < len(header) else "",
                        "a": float(xv),
                        "b": float(yv),
                        "diff": diff,
                    })

            frac_decimal1 = same_decimal1 / n
            frac_ones_decimal1 = same_ones_decimal1 / n
            frac_coarse_10 = coarse_10_diff / n
            severity = None
            if (
                n >= 12
                and frac_decimal1 >= 0.90
                and frac_ones_decimal1 >= 0.50
                and changed / n >= 0.50
                and frac_coarse_10 >= 0.50
            ):
                severity = "high"
            elif (
                n >= 12
                and frac_decimal1 >= 0.85
                and changed / n >= 0.50
                and (frac_ones_decimal1 >= 0.45 or frac_coarse_10 >= 0.45)
            ):
                severity = "medium"
            if not severity:
                continue

            top_diffs = Counter(diffs).most_common(6)
            findings.append(dict(
                kind="row_pair_digit_coupling",
                row_a=label_a,
                row_b=label_b,
                row_a_idx=ra,
                row_b_idx=rb,
                n=n,
                changed=changed,
                same_decimal1=same_decimal1,
                same_decimal1_frac=frac_decimal1,
                same_ones=same_ones,
                same_ones_decimal1=same_ones_decimal1,
                same_ones_decimal1_frac=frac_ones_decimal1,
                coarse_10_diff=coarse_10_diff,
                coarse_10_diff_frac=frac_coarse_10,
                top_diffs=[{"diff": float(d), "count": int(c)} for d, c in top_diffs],
                examples=examples,
                example_cells=[(ra + 1, ex["col"]) for ex in examples[:4]]
                              + [(rb + 1, ex["col"]) for ex in examples[:4]],
                severity=severity,
                rule=(f"rows {ra + 1} and {rb + 1}: first decimal digit matches "
                      f"{same_decimal1}/{n}; ones+decimal matches "
                      f"{same_ones_decimal1}/{n}; coarse 10-step differences "
                      f"{coarse_10_diff}/{n}"),
            ))

    findings.sort(key=lambda f: (
        0 if f["severity"] == "high" else 1,
        -f["same_decimal1_frac"],
        -f["same_ones_decimal1_frac"],
        -f["coarse_10_diff_frac"],
        -f["n"],
    ))
    if len(findings) > _ROW_PAIR_MAX_FINDINGS_PER_BLOCK:
        # A result cap like any other, and it truncates before _cap_block_findings
        # runs, so without this the drop reaches neither findings_omitted nor
        # scan_status.
        #
        # No per-block count: this goes through _note_detector_cap, so the record
        # carries no file or sheet and the dedup key collapses every overflowing
        # block in the scan into one entry. A `found` here would be the first
        # such block's count while reading as the total — the same trap that cost
        # detect_row_relations its rows/cols. The limit alone is honest; the
        # stderr line below stays per-block.
        print(f"[paperconan] detect_row_pair_digit_coupling: {len(findings)} findings "
              f"capped at {_ROW_PAIR_MAX_FINDINGS_PER_BLOCK} in one block", file=sys.stderr)
        _note_detector_cap(coverage, "detect_row_pair_digit_coupling",
                           "detector_finding_limit",
                           limit=_ROW_PAIR_MAX_FINDINGS_PER_BLOCK)
    return findings[:_ROW_PAIR_MAX_FINDINGS_PER_BLOCK]


# Above this many pairwise column relations in ONE block, the sheet is a dense /
# correlated matrix (correlation tables, normalized replicate panels) where identical or
# linear columns are expected by construction — not a duplication red flag. One real
# proteomics sheet produced ~20,000 such 'high' relations, drowning the genuine signal.
RELATION_FLOOD_CAP = 40

# Above this many within-column findings on ONE (file, sheet), the sheet is a large
# data table whose columns are repetitive by construction (categorical codes, dose
# grids, few-value panels). Genuine within-col signals live in low-count sheets
# (offline corpus: genuine-signal sheets held <=2 within_col each), so a sheet-wide
# flood is noise — demote it wholesale instead of flooding the judge.
WITHIN_COL_SHEET_CAP = 25


def _demote_within_col_flood(within_col, cap=WITHIN_COL_SHEET_CAP):
    """Demote a per-sheet flood of within-column findings to low severity, dropping them
    from the packet (prefilter='drop'). Kept in scan.json (reversible via forensic).
    Mutates + returns the same list."""
    if len(within_col) <= cap:
        return within_col
    for f in within_col:
        f["severity"] = "low"
        f["prefilter"] = "drop"
        f["prefilter_reason"] = "within_col_sheet_flood"
        f["within_col_flood_sheet"] = True
    return within_col


def _relation_meets_ordinary_floor(r) -> bool:
    """Could this relation have reached the pool before equality got its own floor?"""
    n = r.get("n")
    if n is None:            # `is None`, not falsy: a zero is a count, and `or` would read
        return True          # it as "unknown" and put it in the wrong class
    try:
        return int(n) >= _COLUMN_PAIR_MIN_ROWS
    except (TypeError, ValueError):
        return True


def _demote_dense_relations(relations, cap=RELATION_FLOOD_CAP):
    """Demote a flood of pairwise column relations to low severity (tagging them
    ``dense_block``) so a dense matrix stops dominating high-severity output. Findings
    are kept, not dropped — just down-weighted. Returns the same list.

    The two admission classes are weighed differently, and asymmetrically on purpose.
    Whether the sheet is a dense matrix is decided on what could always reach this pool, so
    that verdict is exactly the one it was before equality got a lower floor -- letting the
    new short equalities vote turned a sheet dense on their evidence and demoted an
    unrelated finding that had nothing to do with them, measured as a genuine four-row
    offset dropping to low beside a block of forty-five three-row equalities.

    But they are not exempt from the crowding they cause. Judging each class against the
    full cap on its own left a sheet able to carry nearly twice it with nothing demoted at
    all, which is the flood this cap exists for arriving by a side door. So the short ones
    go low once they and the ordinary ones together pass the cap, while the ordinary ones
    answer only to their own count. The newcomers carry what they add.

    The local-run kinds (`_LOCAL_RUN_KINDS`) arrived later still, whatever their length, and
    the same rule extends to them as a third class: each class answers to its own count plus
    the older classes', never a newer one's. Letting them vote turned a sheet holding one local
    run beside a cap's worth of exact column relations dense, and demoted every one of those
    relations to low; counting them into the short ones' crowding demoted short equalities
    for runs that had nothing to do with them."""
    def arrival(r):                      # 0 ordinary, 1 short, 2 local run
        if r.get("kind") in _LOCAL_RUN_KINDS:
            return 2
        return 0 if _relation_meets_ordinary_floor(r) else 1
    classes = [[r for r in relations if arrival(r) == c] for c in range(3)]
    counted = 0
    for c, members in enumerate(classes):
        counted += len(members)
        if counted > cap:                # this class is crowded: it and every newer one go low
            for later in classes[c:]:
                for r in later:
                    r["severity"] = "low"
                    r["dense_block"] = True
            break
    return relations


def _block_rows(block):
    """The (start, end) row extent of a report block, or None if unparseable."""
    rows = ((block.get("block") or {}).get("rows") or "")
    try:
        a, b = rows.split("-")
        return int(a), int(b)
    except (ValueError, AttributeError):
        return None


def _dedup_overlapping_blocks(report_blocks, start, extent):
    """Drop what the whole-sheet block re-reports from its sub-blocks, in place.

    A sheet analysed both per sub-block and as a whole reports one relation twice,
    and the reader gets two ranked rows for one fact. Returns how many were removed,
    so the caller can give their budget back.

    `extent` is the whole-sheet extent `find_numeric_blocks` appended, or None if it
    appended none -- the same value from the same function, never re-derived here.
    Two earlier versions inferred the container from the blocks themselves and both
    deleted real findings: keying on `(kind, rule)` alone collides because for every
    column-pair kind the rule names only columns, so two disjoint row-groups
    relating the same pair look identical; and taking the last block as the
    container collides because `find_numeric_blocks` can emit an ordinary block
    spanning every row, which made this run on sheets the whole-sheet pass had
    skipped for size. `identical_after_rounding` makes either one bite: its rule
    ("N cells share rounded value V") carries no location at all.

    The sub-block's copy is the one kept: its extent is the more precise description
    of where to look, and it is what `explain` reports.
    """
    if extent is None:
        return 0                             # this sheet was not analysed whole
    want_rows = "%d-%d" % (extent[0] + 1, extent[1])
    blocks = report_blocks[start:]
    whole = next((b for b in blocks
                  if ((b.get("block") or {}).get("rows")) == want_rows
                  and ((b.get("block") or {}).get("cols")) == "%d-%d" % (extent[2] + 1, extent[3])),
                 None)
    if whole is None:
        return 0                             # the extent produced no findings
    inner_keys = set()
    for narrower in blocks:
        if narrower is whole:
            continue
        for group in BLOCK_FINDING_GROUPS:
            for f in narrower.get(group) or []:
                if f.get("rule") is not None:
                    inner_keys.add((f.get("kind"), f.get("rule")))
    if not inner_keys:
        return 0
    removed = 0
    for group in BLOCK_FINDING_GROUPS:
        if group not in whole:
            continue
        before = len(whole[group])
        whole[group] = [f for f in whole[group]
                        if f.get("rule") is None
                        or (f.get("kind"), f.get("rule")) not in inner_keys]
        removed += before - len(whole[group])
    return removed


def _demote_dense_sheets(report_blocks, cap=RELATION_FLOOD_CAP):
    """Apply the dense-flood demotion per (file, sheet), not per block: a dense matrix
    is split into many numeric blocks, each holding only part of the column relations,
    so the flood must be judged by the SHEET total. Mutates findings in place."""
    by_sheet = {}
    for b in report_blocks:
        key = (b["file"], b["sheet"])
        agg = by_sheet.setdefault(key, {"relations": [], "equal_pairs": [], "within_col": []})
        agg["relations"].extend(b.get("relations", []))
        agg["equal_pairs"].extend(b.get("equal_pairs", []))
        agg["within_col"].extend(b.get("within_col", []))
    for agg in by_sheet.values():
        _demote_dense_relations(agg["relations"], cap)   # same dict objects as in blocks
        _demote_dense_relations(agg["equal_pairs"], cap)
        _demote_within_col_flood(agg["within_col"])      # per-sheet within-col flood gate
    return report_blocks


def _demote_reused_progressions(report_blocks):
    """A perfect arithmetic progression that is REUSED — the identical (step, n, first)
    appears in >=2 numeric blocks/sheets — is an independent-variable axis re-plotted across
    panels (magnetic-field / 2-theta / time / dose / wavelength sweep), not a data inconsistency.
    Real measured data is never a perfect progression; a reused perfect progression is an axis.
    Demote these out of the high/medium review priority (kept in scan.json, reversible via
    forensic). A ONE-OFF perfect progression keeps its severity — that is the genuinely
    suspicious linear-fill case (and matches the golden fixture's single ap_col). Mutates in
    place and returns report_blocks."""
    sig_count = {}
    progs = []
    for b in report_blocks:
        for f in b.get("progressions", []):
            if f.get("kind") != "arithmetic_progression":
                continue
            sig = (round(float(f.get("step", 0.0)), 9), f.get("n"),
                   round(float(f.get("first", 0.0)), 9))
            sig_count[sig] = sig_count.get(sig, 0) + 1
            progs.append((sig, f))
    for sig, f in progs:
        if sig_count.get(sig, 0) >= 2:
            f["severity"] = "low"
            f["reused_progression"] = True
            f["prefilter"] = "drop"
            f["prefilter_reason"] = "reused_progression_axis"
            note = benign_reason(f)               # runs AFTER _attach_benign, so set it here
            if note:
                f["likely_benign"] = note
    return report_blocks


def detect_row_relations(sheet, r0, r1, c0, c1, header, coverage=None):
    """Row-oriented mirror of `detect_relations`: flag two ROWS that hold an exact
    relationship across many columns.

    Source data with experimental CONDITIONS in rows and per-cell MEASUREMENTS in
    columns hides "row B == row A" and "row B == row A * k" relationships from the
    column-pair detector entirely (they never touch a single column pair). Two
    DIFFERENT conditions that are bit-identical, or an exact constant multiple of
    each other cell-for-cell across dozens of columns, is a data-inconsistency
    signal worth an author's explanation — not a verdict.

    Called on every block and SELF-GATES on row/col counts (not the `wide` flag), so
    it covers precisely the wide blocks the column detectors skip. The row-count cap
    plus a per-call column-op budget keep the O(rows^2 * cols) pure-Python scan bounded
    even on genome-scale wide blocks.
    """
    findings = []
    n_rows = r1 - r0
    n_cols = c1 - c0
    # Two different bounds share this line. The column floor is scope: with
    # fewer than _ROW_REL_MIN_COLS columns a "relation between rows" is not
    # evidence of anything. The row ceiling is a cost cap on the O(rows^2) pair
    # loop, and it truncates -- at 60 an exact ratio between two rows of a 61-row
    # block is lost while scan_status stays "complete". Raising it is a
    # detection change under separate evaluation, and it cannot be raised alone
    # -- see the note above _ROW_REL_BUDGET on which budget has to move with it.
    #
    # A ceiling still exists, so a tall enough block still loses relations and
    # still says nothing about it. That residue is covered by the workflow's
    # over-broad "too wide or too tall" caveat, and
    # test_skips_block_with_too_many_rows pins where the skip begins.
    if n_rows < 2 or n_cols < _ROW_REL_MIN_COLS or n_rows > _ROW_REL_MAX_ROWS:
        return findings

    budget = _ROW_REL_BUDGET
    labels = {r: _row_label(sheet, r, c0) for r in range(r0, r1)}
    for i, ra in enumerate(range(r0, r1)):
        label_a = labels[ra]
        if _AXIS_CONTEXT_LABEL_RE.search(label_a):
            continue
        a = sheet.numeric[ra, c0:c1]
        for rb in range(ra + 1, r1):
            budget -= n_cols
            if budget <= 0:
                print(f"[paperconan] detect_row_relations: column-op budget exhausted on a "
                      f"{n_rows}x{n_cols} block — coverage bounded", file=sys.stderr)
                # No rows/cols here on purpose: the dedup key is
                # (scope, reason, file, sheet, detector) and this record carries
                # no file or sheet, so every block that exhausts the budget
                # collapses into one entry. Naming the first block's shape would
                # let one record speak for blocks the reader never hears about.
                # The stderr line above stays per-occurrence.
                _note_detector_cap(
                    coverage, "detect_row_relations", "detector_compute_budget_limit",
                )
                return findings
            label_b = labels[rb]
            if _AXIS_CONTEXT_LABEL_RE.search(label_b):
                continue
            b = sheet.numeric[rb, c0:c1]
            mask = ~np.isnan(a) & ~np.isnan(b)
            n = int(mask.sum())
            if n < _ROW_REL_MIN_COLS:
                continue
            xm = a[mask].astype(float)
            # Too few DISTINCT values and a "constant ratio" is unremarkable
            # (e.g. two low-cardinality integer score rows). Require real spread.
            if np.ptp(xm) <= 0 or len(np.unique(xm)) < 6:
                continue
            sa, sb = _sample(xm), _sample(b[mask].astype(float))

            # identical rows (a bit-identical data group under two different labels)
            if _allclose_rowwise(xm, b[mask].astype(float)):
                findings.append(dict(kind="identical_row",
                                     row_a=label_a, row_b=label_b,
                                     row_a_idx=ra, row_b_idx=rb, n=n, severity="high",
                                     row_a_sample=sa, row_b_sample=sb,
                                     rule=f"row[{rb + 1}] == row[{ra + 1}] over {n} columns"))
                continue

            # constant ratio over the longest CONTIGUOUS run of columns where
            # row B == row A * k (k != 1). The real fingerprint scales only PART of a
            # row (a copy-then-scale of a column range), so requiring the whole row
            # would miss it — mirror the column detector's partial_constant_offset run.
            run = _longest_constant_ratio_run(a, b, c0, c1)
            if run is not None:
                k, run_len, x_run = run
                if run_len >= _ROW_REL_MIN_COLS and len(np.unique(x_run)) >= 6:
                    findings.append(dict(kind="constant_ratio_row",
                                         row_a=label_a, row_b=label_b,
                                         row_a_idx=ra, row_b_idx=rb, n=int(run_len),
                                         ratio=k, run_length=int(run_len), severity="high",
                                         row_a_sample=sa, row_b_sample=sb,
                                         rule=f"row[{rb + 1}] = row[{ra + 1}] * {k:.6g} over a run of "
                                              f"{int(run_len)}/{n} columns"))
    return findings


def detect_arithmetic_progression(sheet, r0, r1, c0, c1, header):
    findings = []
    for c in range(c0, c1):
        a = col_array(sheet, r0, r1, c)
        a = a[~np.isnan(a)]
        if len(a) < 5:
            continue
        diffs = np.diff(a)
        tol = 1e-9 * max(float(np.max(np.abs(a))), 1e-300)   # scale-relative (see detect_relations)
        if np.allclose(diffs, diffs[0], atol=tol, rtol=1e-9) and abs(diffs[0]) > tol:
            sev = "medium" if abs(diffs[0] - round(diffs[0])) < 1e-9 else "high"
            findings.append(dict(kind="arithmetic_progression", col=header[c - c0], col_idx=c,
                                 block_c0=c0,
                                 n=int(len(a)), step=float(diffs[0]), first=float(a[0]),
                                 severity=sev,
                                 rule=f"col[{c}] = arithmetic progression, step={diffs[0]:.6g}"))
    return findings


def _duplicate_values(values):
    # Preserve distinct measurements below the fixed rounding resolution.
    return np.where(np.abs(values) < 1e-4, values, np.round(values, 4))


def detect_within_column_patterns(sheet, r0, r1, c0, c1, header, min_n=6):
    """Detect within-column anomalies:
       - many identical values in one column (Su Jiacao: '13 中 8 个相同')
       - many values sharing same last-2 decimals (Su Jiacao: '13 中 11 个末两位相同')
       - too many .0 / .5 endings (Su Jiacao: '71 个中 51 个末位 0 或 5')
       - missing last digits (Su Jiacao: '70 个数据中末位完全没有 3 或 7')
    """
    findings = []
    for c in range(c0, c1):
        a = col_array(sheet, r0, r1, c)
        a_clean = a[~np.isnan(a)]
        n = len(a_clean)
        if n < min_n:
            continue
        col_name = header[c - c0] if c - c0 < len(header) else f"col{c}"

        # Cheap column descriptors shared by the within-col detectors below, so a
        # downstream prefilter can decide precisely (categorical/integer column,
        # low-cardinality, value peek) instead of guessing from the column name alone.
        vals_rounded = _duplicate_values(a_clean)
        counts = Counter(vals_rounded.tolist())
        n_distinct = int(len(counts))
        all_integer = bool(np.all(np.abs(a_clean - np.round(a_clean)) < 1e-9))
        value_sample = [float(v) for v, _ in counts.most_common(8)]
        enrich = dict(n_distinct=n_distinct, all_integer=all_integer, value_sample=value_sample)

        # 1) duplicate values within the column
        top_val, top_count = counts.most_common(1)[0]
        if top_count >= max(4, n // 2) and n - top_count >= 1:
            findings.append(dict(kind="within_col_value_duplication",
                                 col=col_name, col_idx=c, n=n,
                                 dup_value=float(top_val), dup_count=int(top_count),
                                 frac_repeat=top_count / n, **enrich,
                                 severity="high",
                                 rule=f"col[{c}] has value {top_val} repeated {top_count}/{n} times"))

        # 2) last-2-decimal repetition within column
        endings = [trailing_decimal_digits(v, 2) for v in a_clean]
        endings = [e for e in endings if e is not None]
        if len(endings) >= max(min_n, 8):
            ec = Counter(endings)
            top_end, top_end_count = ec.most_common(1)[0]
            if top_end_count >= max(5, 2 * len(endings) // 3):
                findings.append(dict(kind="within_col_decimal_repetition",
                                     col=col_name, col_idx=c, n=len(endings),
                                     ending=top_end, count=int(top_end_count),
                                     frac_repeat=top_end_count / len(endings), **enrich,
                                     severity="high",
                                     rule=f"col[{c}]: {top_end_count}/{len(endings)} values share last-2 decimals '.{top_end}'"))

        # 3) too many .0 / .5 last decimal (rounded to half/int)
        last1 = [last_significant_digit(v) for v in a_clean]
        last1 = [d for d in last1 if d is not None]
        if len(last1) >= max(min_n, 10):
            zeros_fives = sum(1 for d in last1 if d in ("0", "5"))
            if zeros_fives >= max(7, 0.7 * len(last1)):
                findings.append(dict(kind="rounded_to_half_or_int",
                                     col=col_name, col_idx=c, n=len(last1),
                                     count_05=int(zeros_fives),
                                     severity="medium",
                                     rule=f"col[{c}]: {zeros_fives}/{len(last1)} values end in 0 or 5"))

        # 4) missing last-digit (3 or 7 completely absent in a large column)
        if len(last1) >= 20:
            present = set(last1)
            missing = [d for d in "123456789" if d not in present]
            if missing and len(present) <= 6:
                findings.append(dict(kind="missing_last_digits",
                                     col=col_name, col_idx=c, n=len(last1),
                                     missing=missing,
                                     severity="medium",
                                     rule=f"col[{c}]: last digits {missing} never appear in {len(last1)} values"))
    return findings


def _decimal_places(v):
    """Number of significant decimal places of a float (trailing zeros stripped)."""
    s = f"{v:.10f}".rstrip("0")
    return len(s.split(".")[1]) if "." in s else 0


def _birthday_grid(range_vals, precision_vals=None):
    """Birthday model for exact-collision surprise, shared by the dispersed/block
    duplication detectors.

    Returns (n_eff, med_dp): the number of resolvable grid points
    `n_eff = (max-min) * 10^med_dp` and the median decimal count. `range_vals`
    sets the value span; `precision_vals` (default `range_vals`) sets the decimal
    resolution — the block detector passes the DUPLICATED values there so a
    minority of high-precision copies inside a mostly-coarse block is scored at
    its own (fine) grid rather than the block-wide median.
    """
    pv = precision_vals if precision_vals is not None else range_vals
    dps = sorted(_decimal_places(v) for v in pv)
    med_dp = dps[len(dps) // 2] if dps else 0
    n_eff = (max(range_vals) - min(range_vals)) * (10 ** med_dp)
    return n_eff, med_dp


def _poisson_sf(k, lam):
    """Upper-tail P(Poisson(lam) >= k) for integer k, numerically stable across the
    whole range this codebase hits.

    Exact CDF-complement for small k / moderate lam (bounded loop, no exp(-lam)
    underflow). For very large k (a value pasted into tens of thousands of cells ->
    k = C(count,2) can be ~1e8) or large lam (> ~700, where exp(-lam) underflows to
    0.0 and the naive loop would return 1.0 for everything), fall back to the normal
    approximation with a continuity correction — O(1) and correct deep in the tail,
    which is the only regime that matters for a p < alpha decision.
    """
    if k <= 0:
        return 1.0
    if lam <= 0:
        return 0.0
    if k <= 20000 and lam < 700:
        cdf = 0.0
        term = math.exp(-lam)          # P(X=0)
        for i in range(0, k):
            cdf += term
            term *= lam / (i + 1)
        return max(0.0, 1.0 - cdf)
    z = (k - 0.5 - lam) / math.sqrt(lam)   # continuity-corrected normal approximation
    return 0.5 * math.erfc(z / math.sqrt(2))


def detect_dispersed_repeats(sheet, r0, r1, c0, c1, header, min_n=30):
    """Many DISTINCT high-precision values each repeated across DISPERSED rows.

    Complements within_col_value_duplication (single dominant value). Targets a
    continuous, high-precision column whose exact-duplicate mass far exceeds the
    near-zero birthday expectation, where repeats are scattered across the table
    (not adjacent fill-down / technical replicates). Thresholds are conservative
    defaults pinned by tests; not env-tunable.
    """
    findings = []
    _dec_places = _decimal_places

    for c in range(c0, c1):
        rows_vals = []
        for r in range(r0, r1):
            v = sheet.cell(r, c)
            if is_num(v) and not (isinstance(v, float) and np.isnan(v)):
                rows_vals.append((r, float(v)))
        n = len(rows_vals)
        if n < min_n:
            continue
        vals = [v for _, v in rows_vals]

        # quick reject: pure-integer columns (counts / codes)
        if all(abs(v - round(v)) < 1e-9 for v in vals):
            continue

        # Strip a dominant boundary/censor value FIRST (e.g. 600s ceiling), so it
        # neither drags down the precision fraction nor counts as a "repeat".
        cnt_all = Counter(round(v, 6) for v in vals)
        top_v, top_c = cnt_all.most_common(1)[0]
        boundary = top_v if top_c > 0.25 * n else None
        core = [(r, v) for (r, v) in rows_vals
                if boundary is None or round(v, 6) != boundary]
        m = len(core)
        if m < min_n:
            continue
        core_vals = [v for _, v in core]

        # Gate 1 — continuity / high precision (computed on core)
        frac_hi_prec = sum(1 for v in core_vals if _dec_places(v) >= 2) / m
        if frac_hi_prec < 0.6:
            continue
        distinct = len({round(v, 6) for v in core_vals})
        if distinct < 50 or distinct / m < 0.3:
            continue

        # Gate 1b — birthday / effective-support gate: the recording precision must
        # be fine ENOUGH relative to the value range that exact collisions are
        # near-zero-expected. A coarse column (e.g. 2 decimals over [0,1] -> only
        # ~100 possible values) collides naturally and must NOT fire.
        support, _ = _birthday_grid(core_vals)
        if support < 20 * m:
            continue

        # Gate 2 + 3 — dispersed exact-duplicate groups
        positions = defaultdict(list)
        for r, v in core:
            positions[round(v, 6)].append(r)
        block_h = r1 - r0
        dispersed = []
        dup_cells = 0
        for val, rs in positions.items():
            if len(rs) < 2:
                continue
            rs_sorted = sorted(rs)
            span = rs_sorted[-1] - rs_sorted[0]
            non_adjacent = any(b - a > 1 for a, b in zip(rs_sorted, rs_sorted[1:]))
            if span >= 0.5 * block_h and non_adjacent:
                dispersed.append((val, rs_sorted))
                dup_cells += len(rs_sorted)

        if len(dispersed) >= 10 and dup_cells >= 0.15 * m:
            dispersed.sort(key=lambda kv: -len(kv[1]))
            example_cells = []
            for _, rs in dispersed[:3]:
                for rr in rs[:8]:
                    example_cells.append((rr + 1, c + 1))
            col_name = header[c - c0] if c - c0 < len(header) else f"col{c}"
            core_arr = _duplicate_values(np.array([v for _, v in core]))
            counts = Counter(core_arr.tolist())
            findings.append(dict(
                kind="within_col_dispersed_repeats",
                col=col_name, col_idx=c, n=m,
                n_repeat_groups=len(dispersed), dup_cells=dup_cells,
                frac_repeat=dup_cells / m,
                n_distinct=int(len(counts)), all_integer=False,
                value_sample=[float(v) for v, _ in counts.most_common(8)],
                example_cells=example_cells,
                severity="medium",
                rule=(f"col[{c}]: {len(dispersed)} distinct high-precision values "
                      f"each recur across dispersed rows ({dup_cells}/{m} cells)")))
    return findings


# Block-level "copy fingerprint" thresholds. These are validity gates, NOT
# sample-size floors: the Poisson birthday test adapts to block size and
# precision, so a small high-precision panel and a big table with only a few
# copied values are both judged on the same footing (see
# docs/superpowers/specs/2026-07-19-block-value-duplication-detector-design.md).
BLOCK_DUP_MIN_DECIMALS = 2       # a value counts as "high precision" at >=2 decimals
BLOCK_DUP_QUANT_DECIMALS = 6     # exact-equality quantization (absorbs xlsx float noise)
BLOCK_DUP_MIN_HP_CELLS = 12      # need at least this many high-precision cells to judge
BLOCK_DUP_MIN_PAIRS = 2          # a single coincidental pair (a replicate?) never fires alone
BLOCK_DUP_ALPHA = 1e-4           # Poisson upper-tail significance (Monte-Carlo FP 0/600)
BLOCK_DUP_SUPPORT_K = 20         # N_eff >= K*m: birthday model is only trustworthy when the
                                 # value grid is fine enough vs cell count. Coarse, narrow-range,
                                 # CLUSTERED data (e.g. 2-decimal tumor volumes over [0,2]) collide
                                 # more than the uniform model predicts; reject rather than
                                 # false-positive (mirrors detect_dispersed_repeats' support gate).
BLOCK_DUP_MAX_CELLS = 500_000    # skip pathologically large blocks (genomics matrices): the
                                 # per-cell aggregation would materialize O(cells) memory. Real
                                 # figure panels are far smaller; mirrors the `wide`-block skip.


def detect_block_value_duplication(sheet, r0, r1, c0, c1, header,
                                   min_hp=BLOCK_DUP_MIN_HP_CELLS,
                                   alpha=BLOCK_DUP_ALPHA):
    """Block-level DISTRIBUTED exact-repeat fingerprint of high-precision values.

    Complements the column-scoped detectors (`detect_within_column_patterns`,
    `detect_dispersed_repeats`): it aggregates ALL cells in the block, so it sees
    a copy fingerprint that is spread across different rows AND columns — the
    signal those column detectors are structurally blind to (e.g. a 5x10 replicate
    panel where each row's 10 "independent replicates" are 5 distinct values each
    repeated twice; no single column repeats).

    FP is controlled by a Poisson birthday-significance test, not a hard
    sample-size floor: under independence the expected number of coincidental
    exact-collision pairs is lam = C(m,2)/N_eff, where N_eff = value-range x
    10^median_decimals is the count of resolvable grid points. A block fires only
    when the observed collision-pair count is Poisson-unlikely (p < alpha). This
    catches both a whole-panel permuted copy and a big block where only a few
    high-precision values were pasted in, while random continuous blocks stay
    quiet. Emits a 统计信号 / data inconsistency, never a verdict.
    """
    # Skip pathologically large blocks (genomics matrices): per-cell aggregation
    # would materialize O(cells) memory, and such matrices are the FP-prone case
    # this detector is not aimed at (mirrors the O(col^2) detectors' `wide` skip).
    if (r1 - r0) * (c1 - c0) > BLOCK_DUP_MAX_CELLS:
        return []

    # Structural-duplicate guard: a column that is a wholesale copy of an earlier
    # column is the territory of detect_relations' `identical_column`, not a
    # DISTRIBUTED fingerprint — scoring its structural pairs here would double-report
    # every copied-column panel. Drop such columns before scoring (keep the first).
    # (One cell() read per cell; the signature doubles as this column's cell cache.)
    col_cells = {}
    structural_cols = set()
    seen_sig = {}
    for c in range(c0, c1):
        column = []
        sig = []
        for r in range(r0, r1):
            v = sheet.cell(r, c)
            column.append(v)
            if is_num(v) and not isinstance(v, bool):
                sig.append(round(v, BLOCK_DUP_QUANT_DECIMALS))
            else:
                sig.append(None)
        col_cells[c] = column
        sig = tuple(sig)
        if all(x is None for x in sig):
            continue
        if sig in seen_sig:
            structural_cols.add(c)
        else:
            seen_sig[sig] = c

    # 1) high-precision cells (drop integers / x.0 / 1-decimal: indices, ages,
    #    counts, 1dp percentages, dose ladders, normalized-to-1.0 controls).
    hp = []
    for c in range(c0, c1):
        if c in structural_cols:
            continue
        column = col_cells[c]
        for i, v in enumerate(column):
            if is_num(v) and not isinstance(v, bool):
                fv = float(v)
                if not (math.isnan(fv) or math.isinf(fv)) and _decimal_places(fv) >= BLOCK_DUP_MIN_DECIMALS:
                    hp.append((r0 + i, c, fv))
    m = len(hp)
    if m < min_hp:
        return []

    # Strip a dominant boundary/censor value (e.g. a detection-limit floor repeated
    # across many wells): a single dominant repeat is within_col_value_duplication's
    # job, not a DISTRIBUTED fingerprint, and would otherwise read as a benign FP
    # (mirrors detect_dispersed_repeats' boundary strip).
    cnt_all = Counter(round(v, BLOCK_DUP_QUANT_DECIMALS) for _, _, v in hp)
    top_v, top_c = cnt_all.most_common(1)[0]
    if top_c > 0.25 * m:
        hp = [(r, c, v) for (r, c, v) in hp if round(v, BLOCK_DUP_QUANT_DECIMALS) != top_v]
        m = len(hp)
        if m < min_hp:
            return []

    vals = [v for _, _, v in hp]
    vmin, vmax = min(vals), max(vals)
    if vmax == vmin:
        return []

    # 2) observed exact-duplicate groups and collision-pair count.
    positions = defaultdict(list)
    for r, c, v in hp:
        positions[round(v, BLOCK_DUP_QUANT_DECIMALS)].append((r, c))
    dup = {k: ps for k, ps in positions.items() if len(ps) >= 2}
    # A DISTRIBUTED fingerprint needs >=2 distinct values recurring. One value
    # repeated (a detection-limit floor, a fill-down) is within_col_value_duplication's
    # job — this is a definitional gate, not a sample-size floor.
    if len(dup) < 2:
        return []
    pairs = sum(len(ps) * (len(ps) - 1) // 2 for ps in dup.values())
    if pairs < BLOCK_DUP_MIN_PAIRS:
        return []

    # 3) birthday model: grid resolution comes from the DUPLICATED values (a minority
    # of high-precision copies inside a mostly-coarse block is scored at its own fine
    # grid, not washed out by the block-wide median), the range from all values.
    dup_vals = [k for k, ps in dup.items() for _ in ps]
    n_eff, _ = _birthday_grid(vals, precision_vals=dup_vals)
    if n_eff <= 0:
        return []
    # Validity gate: only trust the uniform birthday model when the value grid is
    # fine enough relative to the cell count. Coarse/narrow-range/clustered blocks
    # collide more than uniform predicts and cannot be distinguished from copying.
    if n_eff < BLOCK_DUP_SUPPORT_K * m:
        return []
    lam = m * (m - 1) / 2.0 / n_eff

    # 4) significance gate (adaptive; no hard sample-size floor).
    p_value = _poisson_sf(pairs, lam)
    if p_value >= alpha:
        return []

    dup_cells = sum(len(ps) for ps in dup.values())
    excess = sum(len(ps) - 1 for ps in dup.values())
    dup_fraction = dup_cells / m
    severity = ("high" if dup_fraction >= 0.50
                else "medium" if dup_fraction >= 0.20
                else "low")

    # 5) evidence + summary fields, all derived from `positions` (no second pass).
    ordered = sorted(dup.items(), key=lambda kv: -len(kv[1]))
    example_cells = []
    for _, ps in ordered[:6]:
        for (r, c) in ps[:8]:
            example_cells.append((r + 1, c + 1))
    return [dict(
        kind="block_value_duplication",
        scope="block",
        n=m,
        n_repeated_values=len(dup),
        pairs=int(pairs),
        excess_copies=int(excess),
        lambda_=round(lam, 4),
        p_value=p_value,
        dup_fraction=round(dup_fraction, 3),
        n_distinct=int(len(positions)), all_integer=False,
        value_sample=[float(k) for k, _ in ordered[:8]],
        repeated_values_sample=[[float(k), len(ps)] for k, ps in ordered[:8]],
        example_cells=example_cells,
        severity=severity,
        rule=(f"block has {len(dup)} distinct high-precision values each recurring "
              f">=2x ({pairs} exact-collision pairs vs Poisson expectation "
              f"lambda={lam:.3g}, p={p_value:.1e}) — far above the near-zero "
              f"birthday expectation for independent continuous measurements"))]


def detect_identical_after_rounding(sheet, r0, r1, c0, c1, header):
    """Detect pairs/groups of cells that differ at higher precision but match at lower (e.g.
       4.2735 vs 4.2812 — both round to 4.3). Kang Tiebang ED6h/6j signal."""
    findings = []
    cells = []
    for r in range(r0, r1):
        for c in range(c0, c1):
            v = sheet.cell(r, c)
            if is_num(v) and abs(v) > 1e-9:
                cells.append((r, c, float(v)))
    if len(cells) < 20:
        return findings
    # Bucket cells by 1-decimal rounded value
    from collections import defaultdict
    buckets = defaultdict(list)
    for r, c, v in cells:
        if abs(v) < 100:  # only meaningful for measurement-scale numbers
            buckets[round(v, 1)].append((r, c, v))
    # Find buckets where multiple DIFFERENT (>1e-4 apart) values map to the same rounded value
    suspicious = []
    for k, lst in buckets.items():
        if len(lst) >= 4:
            uniq = set(round(v, 4) for _, _, v in lst)
            if len(uniq) >= 3:
                suspicious.append((k, lst))
    suspicious.sort(key=lambda kv: -len(kv[1]))
    if suspicious:
        top = suspicious[:5]
        for k, lst in top:
            uniq = sorted(set(round(v, 4) for _, _, v in lst))
            findings.append(dict(kind="identical_after_rounding",
                                 rounded_to=float(k), n_cells=len(lst), n_unique=len(uniq),
                                 example_values=uniq[:6],
                                 example_cells=[(r + 1, c + 1) for r, c, _ in lst[:6]],
                                 severity="medium",
                                 rule=f"{len(lst)} cells share rounded value {k} but have {len(uniq)} distinct precise values"))
    return findings


def detect_grim_grimmer(sheet, r0, r1, c0, c1, header):
    """GRIM/GRIMMER: flag reported means (and SDs) impossible for integer-valued
    data at the stated n. Strictly gated — needs a header-located mean+n triple
    AND a count/score keyword in the MEAN column header signalling integer items —
    to stay false-positive-safe on continuous measurements where GRIM does not apply.
    GRIMMER runs only on a true SD column (SEM/SE columns are deliberately ignored,
    since GRIMMER is undefined for a standard error)."""
    findings = []

    def _find(rx, taken):
        for idx, h in enumerate(header):
            if idx not in taken and rx.search(str(h or "")):
                return idx
        return None

    taken = set()
    mean_i = _find(_GRIM_MEAN_RE, taken)
    if mean_i is not None:
        taken.add(mean_i)
    n_i = _find(_GRIM_N_RE, taken)
    if n_i is not None:
        taken.add(n_i)
    sd_i = _find(_GRIM_SD_RE, taken)
    if mean_i is None or n_i is None:
        return findings
    # Integer-data gate: the count/score keyword must be in the MEAN column header
    # itself, not anywhere in the row — otherwise a bookkeeping column such as
    # "number of replicates" would license GRIM on a continuous measurement.
    if not _GRIM_INT_RE.search(str(header[mean_i] or "")):
        return findings
    # Negative gate: a continuous ratio / percentage / index mean is not integer
    # data even when its header also contains a count word (e.g. "% positive cells").
    # NB: deliberately excludes "score"/"count" — GRIM's original domain is integer
    # composite/Likert scores, which must still be checked.
    if _GRIM_RATIO_RE.search(str(header[mean_i] or "")):
        return findings

    mean_c, n_c = c0 + mean_i, c0 + n_i
    sd_c = c0 + sd_i if sd_i is not None else None
    grim_fail, grimmer_fail = [], []
    checked = grimmer_checked = 0
    for r in range(r0, r1):
        mv = sheet.cell(r, mean_c)
        nv = sheet.cell(r, n_c)
        if not (is_num(mv) and is_num(nv)):
            continue
        n = int(round(float(nv)))
        if n < 2:
            continue
        mean = float(mv)
        d = _decimals_of(mean)
        if n >= 10 ** d:                 # power gate: no discriminating power
            continue
        checked += 1
        if not grim_consistent(mean, n, d):
            grim_fail.append((r, mean, n, d))
            continue                     # GRIM-failing rows are not re-reported
        if sd_c is not None:
            sv = sheet.cell(r, sd_c)
            if is_num(sv):
                sd = float(sv)
                ds = _decimals_of(sd)
                grimmer_checked += 1
                if not grimmer_consistent(mean, sd, n, d, ds):
                    grimmer_fail.append((r, mean, sd, n, ds))

    mean_name = str(header[mean_i] or f"col{mean_c}")
    n_name = str(header[n_i] or f"col{n_c}")
    sd_name = str(header[sd_i] or f"col{sd_c}") if sd_i is not None else None

    if grim_fail:
        f = dict(kind="grim_inconsistent", severity="high",
                 mean_col=mean_name, n_col=n_name, sd_col=sd_name,
                 col_a_idx=mean_c,
                 n=checked, n_rows_checked=checked, n_failed=len(grim_fail),
                 failed_rows=[dict(row=r + 1, mean=m, n=nn, decimals=dd,
                                   nearest_consistent=round(round(m * nn) / nn, dd))
                              for (r, m, nn, dd) in grim_fail[:8]],
                 example_cells=[[r + 1, mean_c + 1] for (r, *_rest) in grim_fail[:8]],
                 rule=(f"{len(grim_fail)}/{checked} rows report a mean impossible for "
                       f"integer data at the stated n (GRIM): col '{mean_name}'"))
        if sd_c is not None:
            f["col_b_idx"] = sd_c
        findings.append(f)
    if grimmer_fail:
        findings.append(dict(
            kind="grimmer_inconsistent", severity="high",
            mean_col=mean_name, n_col=n_name, sd_col=sd_name,
            col_a_idx=mean_c, col_b_idx=sd_c,
            n=grimmer_checked, n_rows_checked=grimmer_checked, n_failed=len(grimmer_fail),
            failed_rows=[dict(row=r + 1, mean=m, sd=s, n=nn, sd_decimals=ds)
                         for (r, m, s, nn, ds) in grimmer_fail[:8]],
            example_cells=[[r + 1, sd_c + 1] for (r, *_rest) in grimmer_fail[:8]],
            rule=(f"{len(grimmer_fail)}/{grimmer_checked} rows report an SD impossible for "
                  f"integer data at the stated mean & n (GRIMMER): col '{sd_name}'")))
    return findings


def detect_last_digit(values, label):
    digits = [int(d) for d in (last_significant_digit(v) for v in values) if d is not None and d != "0"]
    if len(digits) < 40:
        return None
    counts = Counter(digits)
    obs = np.array([counts.get(d, 0) for d in range(1, 10)], dtype=float)
    expected = np.full(9, obs.sum() / 9.0)
    chi2 = ((obs - expected) ** 2 / expected).sum()
    p = float(1 - stats.chi2.cdf(chi2, df=8))
    most_common = counts.most_common(3)
    return dict(label=label, n=int(obs.sum()), chi2=float(chi2), p=p,
                counts={str(d): int(counts.get(d, 0)) for d in range(0, 10)},
                top=[[str(d), c] for d, c in most_common])


def detect_repeated_decimals(values, label):
    endings = [trailing_decimal_digits(v, 2) for v in values]
    endings = [e for e in endings if e is not None]
    if len(endings) < 60:
        return None
    counts = Counter(endings)
    n = len(endings)
    flags = [(e, c) for e, c in counts.most_common(15) if c >= max(5, 5 * n / 100)]
    return dict(label=label, n=n, n_unique=len(counts), top=flags)


# Validity floor: fewer than this and there is nothing to be concentrated. Not a
# statistical-power floor — tail collision is an exact-coincidence test, so the
# evidence comes from the collisions, not from the number of values.
_TAIL_CLUSTER_MIN_VALUES = int(os.environ.get("PAPERCONAN_TAIL_CLUSTER_MIN_VALUES", "12"))
_TAIL_CLUSTER_SHARE = float(os.environ.get("PAPERCONAN_TAIL_CLUSTER_SHARE", "0.40"))
# Reachable 3-digit tails. The last digit cannot be 0 (see the collision gate).
_TAIL_SPACE = 900
# Poisson upper-tail cut for observed vs expected tail-collision pairs.
_TAIL_CLUSTER_ALPHA = float(os.environ.get("PAPERCONAN_TAIL_CLUSTER_ALPHA", "1e-6"))


def detect_decimal_tail_clustering(values, label, top_k=6):
    """A few multi-digit fractional TAILS recurring far above chance across many
    INDEPENDENT high-precision values — a fingerprint of numbers drawn from a small set
    of fractional parts (copied/derived) rather than independently measured.

    Distinct from detect_last_digit (a single last digit), detect_repeated_decimals
    (2-digit endings, no concentration test) and within_col_value_duplication (repeated
    whole VALUES, not shared tails). Gated hard: only values with >=3 fractional digits
    (at read precision) count; needs >=_TAIL_CLUSTER_MIN_VALUES of them; the top-`top_k`
    3-digit tails must cover >=_TAIL_CLUSTER_SHARE of them; AND the full fractional parts
    must be MOSTLY DISTINCT — otherwise a quantized / common-denominator column (values
    like k/7 or eighths) trivially shares tails and would false-positive. Large-magnitude
    values (>=1e7) are skipped: read-precision noise there reaches the captured digits."""
    tails, full, hp_vals = [], [], []
    for v in values:
        av = abs(float(v))
        if av >= 1e7:
            continue
        s = f"{av:.10f}".rstrip("0")
        if "." not in s:
            continue
        frac = s.split(".")[1]
        if len(frac) >= 3:
            tails.append(frac[-3:])
            full.append(frac)
            hp_vals.append(av)
    n = len(tails)
    # Validity floor, not a sample-size floor: below a handful of values there is
    # no concentration to measure. The old count floor of 100 was the latter, and
    # it made an 87%-concentrated panel of 99 values invisible while the same
    # concentration at 120 read as high — the evidence never came from the count.
    if n < _TAIL_CLUSTER_MIN_VALUES:
        return None
    # Quantized / common-denominator data (few distinct fractions) shares tails
    # trivially. The genuine fingerprint is independent values that nonetheless
    # collide on a few tails, so require the full fractional parts to be mostly
    # distinct. Scaled to n: a fixed floor of 50 was itself unreachable below 50
    # values, a third hidden count gate.
    # Ratio stays n//2. Lowering the floor was the point; raising the ratio to
    # 2n/3 rode along unannounced and is stricter above n=75 -- a panel of 200
    # with 131 distinct fractions fired before this branch and would not after,
    # which is the loss the branch exists to stop.
    if len(set(full)) < max(_TAIL_CLUSTER_MIN_VALUES, n // 2):
        return None
    counts = Counter(tails)
    top = counts.most_common(top_k)
    top_sum = sum(c for _, c in top)
    share = top_sum / n

    # Concentration still has to be high, and removing it alongside the count
    # floor was a mistake -- but not for the reason first given here. Measured:
    # a fine instrument step (14-16 bit) gives top-6 shares of 4-8%, and this
    # gate holds it. A coarse one (10 bit) reaches 62%, and division by a small
    # constant reaches 100%. Which gate stops which shape depends on the mix:
    # division by a small constant is caught by the distinct-fraction test above
    # (seven distinct fractions), while a coarse instrument grid can clear every
    # gate here and be reported -- a pre-existing false positive this branch does
    # not fix. Earlier versions of this comment attributed the split with figures
    # that do not reproduce; no attribution is offered now.
    #
    # What this gate demonstrably does is suppress a concentration diluted across
    # a whole sheet: remove it and the only test that breaks is the one
    # documenting that miss. Not, as an earlier version of this comment said,
    # holding diffuse data quiet against a Poisson test gaining power -- with the
    # null corrected to 900 that test stays at p in [0.07, 0.75] out to n=200000
    # and never fires on diffuse data at all.
    if share < _TAIL_CLUSTER_SHARE:
        return None

    # And the concentration has to be improbable, not just high — the birthday
    # model the duplication detectors already use. This is what replaces the
    # count floor: the evidence comes from the collisions, so a small panel with
    # a strong pattern now clears the bar that 100 values used to guard.
    pairs_obs = sum(c * (c - 1) // 2 for c in counts.values())
    # 900, not 1000: the tail is read off a `rstrip("0")` string, so its last
    # digit can never be 0 and the space is 10 x 10 x 9. Assuming 1000 understates
    # the expectation by 1.111x, and since the Poisson test gains power with n
    # that fixed bias crosses p < 1e-6 on pure noise somewhere past n = 2000 —
    # exactly the size an ordinary supplement reaches.
    lam = (n * (n - 1) / 2) / _TAIL_SPACE
    p_value = _poisson_sf(pairs_obs, lam)
    if p_value > _TAIL_CLUSTER_ALPHA:
        return None
    top_tails = [t for t, _ in top]
    # Averaging artifact: a reported MEAN of d replicates is (sum of d limited-precision
    # readings) / d, so its fractional tail is mechanically pinned to the residues of 1/d
    # (division by 3 -> .333/.667, by 6 -> .167/.333/.667/.833, ...). That concentration is
    # a benign consequence of averaging, not a copied-fraction fingerprint. If the values
    # carrying the dominant tails are almost all d-fold "terminating" for one small d — i.e.
    # value*d lands back on a short (<=4 dp) decimal — the cluster is an averaging artifact.
    # (Real JCI panels JCI195538 Fig1D/4A and JCI200564 Fig.2 false-positive exactly here.)
    carriers = [av for av, t in zip(hp_vals, tails) if t in set(top_tails)]
    if carriers:
        for d in range(2, 13):
            # Tolerance scales with d because the error does: a d-fold mean of
            # values recorded at a few decimals, stored at 6dp, carries up to
            # d * 5e-7 of rounding error, so av*d misses a short decimal by that
            # much. The fixed 1e-6 only ever covered d=2, which is why ordinary
            # replicate means at d>=3 were not recognised as averaging artifacts
            # -- invisible while a count floor of 100 hid them, and severity=high
            # on a 30-row panel once that floor came off.
            hits = [av for av in carriers
                    if abs(av * d - round(av * d, 4)) < d * 5e-7 + 1e-9]
            if len(hits) < 0.9 * len(carriers):
                continue
            # The tolerance alone is too generous to stand on. Acceptance depends
            # only on the 3-digit tail (d*F mod 100 == d*T mod 100), so widening
            # it from 1e-6 took the unconditionally-explainable tails from 20 of
            # 900 to 400 of 900 -- any panel dominated by one of those went
            # silent however improbable its concentration, a 43% loss on partial
            # single-tail reuse.
            #
            # So require the hypothesis to be consistent, not just arithmetically
            # possible: if these values are means of d readings, the implied sums
            # are readings added together, and readings are recorded to about
            # three decimals. A sum off that grid means the coincidence is with
            # the tail, not with an averaging process.
            #
            # Three decimals, deliberately, and it has a cost. Readings at four
            # decimals give sums that `round(av*d, 4)` puts on the 1e-4 grid by
            # construction, so admitting that grid too makes this clause nearly
            # vacuous: measured, false positives go 2 -> 0 out of 88 while
            # single-tail recall collapses 285 -> 150 out of 300. For a tool
            # whose finding a human adjudicates, a false positive costs minutes
            # and a miss costs the case, so the grid stays coarse. The residue
            # is real and documented rather than hidden: means of 4dp readings
            # on small panels can still be reported, and the skill tells an
            # adjudicating agent to check for exactly that.
            sums = [round(av * d, 4) for av in hits]
            on_grid = sum(1 for x in sums
                          if abs(x * 1000 - round(x * 1000)) < 1e-6)
            if on_grid >= 0.9 * len(sums):
                return None
    # complementary pairs (t + t' = 1000) among the dominant tails — a stronger sub-signal
    comp = sum(1 for t in top_tails if int(t) < 500 and f"{1000 - int(t):03d}" in top_tails)
    return dict(label=label, n=n, n_unique=len(counts), n_distinct_fraction=len(set(full)),
                top=[[t, c] for t, c in top], top_share=round(share, 4),
                # Below about twenty values the top-k share is arithmetically
                # forced -- six tails out of at most nineteen distinct ones are
                # always most of them -- so the share carries no information and
                # the Poisson result is the entire case. A reader who cannot see
                # it cannot weigh the finding.
                collision_pairs=pairs_obs, expected_pairs=round(lam, 3),
                p_value=float(f"{p_value:.3g}"),
                complementary_pairs=comp, severity="high",
                rule=(f"the {top_k} most common 3-digit fractional tails cover "
                      f"{top_sum}/{n} ({share:.0%}) of the high-precision values "
                      f"(uniform expectation ~{100 * top_k / _TAIL_SPACE:.1f}%), which have "
                      f"{len(set(full))} distinct fractional parts"))


def benjamini_hochberg(pvals, alpha=0.05):
    """Benjamini-Hochberg step-up FDR. Returns (adjusted_pvals, significant_flags),
    both in the original order. Adjusted p (q-value) is the BH-corrected p; a sheet
    is significant when its q-value <= alpha. Controls false positives when dozens of
    per-sheet last-digit tests run at once."""
    m = len(pvals)
    if m == 0:
        return [], []
    order = sorted(range(m), key=lambda i: pvals[i])
    adj = [1.0] * m
    running_min = 1.0
    for rank in range(m, 0, -1):          # largest p (rank m) down to smallest (rank 1)
        i = order[rank - 1]
        running_min = min(running_min, pvals[i] * m / rank)
        adj[i] = min(running_min, 1.0)
    sig = [adj[i] <= alpha for i in range(m)]
    return adj, sig


def detect_equal_pairs(sheet, r0, r1, c0, c1, header):
    """Detect column pairs where many rows have identical values
    (e.g. tumor length == tumor width)."""
    findings = []
    A = sheet.block(r0, r1, c0, c1)
    for i in range(c1 - c0):
        for j in range(i + 1, c1 - c0):
            a, b = A[:, i], A[:, j]
            mask = ~np.isnan(a) & ~np.isnan(b)
            n = int(mask.sum())
            if n < 6:
                continue
            am, bm = a[mask], b[mask]
            # scale-relative tolerances, applied per row so one large metadata
            # coordinate does not make small measurement rows look equal.
            eq = int(_isclose_rowwise(am, bm, rtol=1e-6).sum())
            if eq >= max(6, n // 2) and eq / n >= 0.5 and not _allclose_rowwise(am, bm, rtol=1e-9):
                findings.append(dict(kind="many_equal_pairs", col_a=header[i], col_b=header[j],
                                     col_a_idx=c0 + i, col_b_idx=c0 + j, n=n, equal=eq,
                                     severity="medium" if eq < n else "high",
                                     col_a_sample=_sample(am), col_b_sample=_sample(bm),
                                     rule=f"col[{c0+i}] == col[{c0+j}] in {eq}/{n} rows"))
    return findings
