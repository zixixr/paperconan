"""A frozen behaviour bench for local pair runs (docs/superpowers/specs/2026-10-15-local-pair-runs-design.md).

The two existing benches call their own detectors and never this one, so they cannot hold it.
This one runs THIS detector on THEIR benign data -- the curve families of
test_curve_bench_baseline.py and the column families of test_column_pair_bench_baseline.py,
imported rather than copied so the three benches stay about the same data -- plus:

  KNOWN_COST   part of a column computed from another (one stretch normalised). It has the
               shape this detector looks for and numbers cannot tell it apart. Header routing
               lowers its severity but not its place on the overview (spec section 9), and the
               headers here are neutral, so routing plays no part: FROZEN AS A COST, not as a
               target to silence.
  MONOTONE     two lines drawn independently, each sorted (side-by-side ranked lists) or
               each a smooth curve with noise. Each moves little from one cell to the next,
               so a constant fits a few neighbouring cells by coincidence; scored against the
               whole line's range such a stretch once read as significant.
  DOSE         two dilution series with different top concentrations, one ending in its
               vehicle at 0 where the other has one dilution more: a whole-line ratio whose
               last cell departs. Listed once per dose, once per replicate, or twice over.
               The 2-fold series are kept out by each line reading as a grid. In the 3-fold
               series the departing cell departs too little to pass the locality gate, so those
               strata would stay silent if the grid reading regressed.
  PARALLEL     two straight trends running parallel and then diverging. At the cell level
               this is a stretch of one line shifted onto the other. With noise of about a
               rounding step it is frozen as measured, a recorded cost rather than a target.
               With noise well under a rounding step each line reads as a grid (the difference
               reading of `_line_is_grid`) and the stratum is silent: the benefit that reading
               buys, whose cost PLANTED_STRAIGHT records.
  MIXED        a line recorded in whole numbers that turns to three decimals partway, against
               another doing the same, the decimal part a benign shift plus noise. Silent:
               frozen as the realistic layout, which does not reach the overcredit below.
  SANDWICH     three-decimal cells between whole-number ones, B shifted from A by an amount
               between 11 and 12 that the whole-number cells record as 11 or 12. The coarse
               cells make the group interval wide, the fine cells meet it, and the pair is
               reported: the mixed-precision overcredit of spec section 9, FROZEN AS A COST.
  DECAY        two proportional decays with a near-zero tail: a whole-line relation that
               locality should refuse, but the tail makes the line's median |b| -- the scale
               the ratio arm reads departures against -- small. Frozen as measured.
  PLANTED      one stretch (4 or 6 cells) copied from a line, then scaled or shifted, in
               columns and in rows; found when one segment covers the whole stretch. A bench of
               things that must not fire is passed perfectly by a detector that never fires;
               this is the side that gives it teeth.
  PLANTED_MONOTONE  a 6-cell stretch copied into one of two MONOTONE lines: the cost side of
               scoring by segment, since within a sorted or smooth line a segment's spread is
               local and a copied stretch there carries less than among unrelated values.
  PLANTED_STRAIGHT  8 cells of a straight line with noise under a rounding step, shifted onto
               another: the cost side of reading a line straight within rounding as a grid,
               which leaves it out of the comparison (only some draws come out that straight).
  COUNT_GRID   counts times a common step, with independent variation: a reciprocal or
               percentage denominator, a calibration factor, or a reference-weight conversion.
               Printed decimals are finer than the count lattice; row blocks and column pairs.
  SHIFTED_GRID row-centred two-decimal measurements printed at four decimals. A row's values
               share a fractional offset, with differences on the original measurement step.
  LOG_GRID     relative expression from Ct on a hundredth step, printed at seven decimals;
               genes as rows of replicates, and a pair of replicate columns across genes.
  COARSE_GRID  whole-number titres rounded to two significant figures. The detector reads
               their printed whole numbers more finely than the significant-figure step.
  PLANTED_GRID_OFFSET  lattice stretches shifted by whole steps: the honest recall cost of
               scoring lattice coincidences at their grid step, frozen as measured.
  PLANTED_GRID_RATIO  lattice stretches scaled by an arbitrary factor, rounded at the target
               precision. These target stretches leave the source count lattice.
  PLANTED_LOG_RATIO  a gene's replicate stretch scaled by a factor outside the Ct-step powers
               of two, then rounded at the expression precision.

  PLANTED_SHORT_MAJORITY  most of a short count-lattice column scaled into a continuous
               column; independent cells outside the stretch must protect its recall.

Verdicts, not counts (CLAUDE.md "Freeze a verdict, not a count"): each stratum is the band
of the column-pair bench's `_verdict` -- silent / partial / pervasive -- over its draws. A
stratum observed to change band at a neighbouring seed is frozen as either of the two bands it
straddles (NEAR_GATE below).

WHAT THIS BENCH CAN SEE is written at TEETH below, as measured; read it before arguing a
change to one of the detector's gates here.

Regenerate with `python -m tests.test_local_run_bench_baseline` from the repository root.
No real data. Values come from `random.Random` seeded from SEED below, except the curve tables,
which the curve bench seeds from its own CV.SEED: re-measuring across seeds means moving both.
"""
from __future__ import annotations

import functools
import math
import random

import pytest

from paperconan._audit import detect_local_pair_runs, find_numeric_blocks
from paperconan._sheet import Sheet
from tests import test_column_pair_bench_baseline as CP
from tests import test_curve_bench_baseline as CV

SEED = 20261015
REPEATS = CP.REPEATS
SEGMENTS = (4, 6)
# Sheets per planted-row stratum: as many as the other strata draw. With fewer, strata found on
# most but not all sheets changed band with the seed or with the number of sheets. Each sheet
# compares every row pair of a block, so these strata dominate the bench's running time.
ROW_SHEETS = REPEATS


def _local(sheet, skip_columns=False):
    """Every local-run finding the detector makes on a sheet, block by block. The pipeline also
    passes the pairs the whole-line detectors already hold, and on a whole-sheet extent leaves
    out the positions a panel holding both lines covers; on this bench's layouts, where every
    panel spans whole rows and together the panels cover every column, that makes this an upper
    bound on what the pipeline reports."""
    out = []
    for r0, r1, c0, c1 in find_numeric_blocks(sheet):
        header = [sheet.cell(r0 - 1, c) if r0 > 0 else None for c in range(c0, c1)]
        out += detect_local_pair_runs(sheet, r0, r1, c0, c1, header, skip_columns=skip_columns)
    return out


def _pair_sheet(col_a, col_b):
    return Sheet.from_rows([["Group A", "Group B"]] + [[a, b] for a, b in zip(col_a, col_b)])


# --- benign: the curve families, every row pair of every sheet ------------------------------

@functools.lru_cache(maxsize=None)
def _measure_curves(layout, decimals):
    return CP._verdict(_local(CV._as_sheet(CV._curve_block(decimals, s), layout == "panelled"))
                       for s in range(CV.SHEETS))


# --- benign: the column families --------------------------------------------------------------

@functools.lru_cache(maxsize=None)
def _measure_column_family(family, digits):
    rng = random.Random(CP._seed(family, digits) + SEED)
    return CP._verdict(_local(_pair_sheet(*CP.BENIGN[family](rng, 1.0, digits)))
                       for _ in range(REPEATS))


# --- benign: two independent monotone lines --------------------------------------------------

MONOTONE = (("sorted", 100, 2), ("sorted", 300, 2), ("sorted", 1000, 3), ("smooth", 100, 2), ("smooth", 100, 3))


def _monotone_pair(rng, shape, n, decimals):
    if shape == "sorted":
        return [sorted(round(rng.uniform(5.0, 20.0), decimals) for _ in range(n)) for _ in range(2)]

    def curve(top, base):
        mid = rng.uniform(0.3, 0.7)
        return [round(top / (1.0 + math.exp(-8.0 * (i / (n - 1) - mid))) + base + rng.gauss(0.0, 0.02), decimals)
                for i in range(n)]

    return [curve(10.0, 1.0), curve(12.0, 2.0)]


@functools.lru_cache(maxsize=None)
def _measure_monotone(shape, n, decimals):
    rng = random.Random(SEED * 19 + n * 109 + decimals * 7 + (shape == "smooth"))
    return CP._verdict(_local(_pair_sheet(*_monotone_pair(rng, shape, n, decimals)))
                       for _ in range(REPEATS))


# --- benign: two dilution series ---------------------------------------------------------------

# (fold, significant figures with 0 = as computed, layout)
DOSES = tuple((fold, figures, layout) for fold in (2, 3) for figures in (0, 3)
              for layout in ("once", "per_replicate", "twice"))


def _dose_pair(rng, fold, figures, layout):
    def series(top, n):
        values = [top / fold ** i for i in range(n)]
        return [float(f"{v:.{figures}g}") for v in values] if figures else values
    top = round(rng.uniform(5.0, 100.0), 1)
    a, b = series(top, 9), series(top * rng.choice((0.2, 0.25, 0.5, 2.0, 3.0, 4.0)), 8) + [0.0]
    if layout == "per_replicate":
        return [x for x in a for _ in range(3)], [x for x in b for _ in range(3)]
    return (a * 2, b * 2) if layout == "twice" else (a, b)


@functools.lru_cache(maxsize=None)
def _measure_doses(fold, figures, layout):
    rng = random.Random(SEED * 31 + fold * 131 + figures + ("once", "per_replicate", "twice").index(layout) * 17)
    return CP._verdict(_local(_pair_sheet(*_dose_pair(rng, fold, figures, layout))) for _ in range(REPEATS))


# --- benign: two straight trends, parallel and then diverging ----------------------------------

PARALLEL = ((1, 0.05), (0, 0.5), (0, 1.0), (0, 0.2))          # (decimals, noise sd)


def _straight(rng, slope, base, noise, decimals, length=12):
    return [round(base + slope * t + rng.gauss(0.0, noise), decimals) for t in range(length)]


@functools.lru_cache(maxsize=None)
def _measure_parallel(decimals, noise):
    rng = random.Random(SEED * 37 + decimals * 137 + int(noise * 100))
    draws = []
    for _ in range(REPEATS):
        slope = rng.uniform(0.3, 1.0) if decimals else rng.uniform(3.0, 15.0)
        base, shift = rng.uniform(10.0, 40.0), rng.uniform(2.0, 8.0) * (1 if decimals else 6)
        bend = rng.choice((-1, 1)) * slope * rng.uniform(0.5, 1.5)
        a = _straight(rng, slope, base, noise, decimals)
        b = [round(base + shift + slope * t + (bend * (t - 7) if t >= 8 else 0.0) + rng.gauss(0.0, noise), decimals)
             for t in range(12)]
        draws.append(_local(_pair_sheet(a, b)))
    return CP._verdict(draws)


# --- benign: a line whose precision changes partway -------------------------------------------

MIXED = ((20, 8), (40, 8), (60, 12))          # (whole-number cells, three-decimal cells)


@functools.lru_cache(maxsize=None)
def _measure_mixed(whole, fine):
    rng = random.Random(SEED * 43 + whole * 149 + fine)
    draws = []
    for _ in range(REPEATS):
        a = [float(rng.randint(0, 20)) for _ in range(whole)]
        b = [float(rng.randint(0, 20)) for _ in range(whole)]
        tail = [round(rng.uniform(10.0, 30.0), 3) for _ in range(fine)]
        draws.append(_local(_pair_sheet(a + tail, b + [round(x + 1.5 + rng.gauss(0.0, 0.25), 3) for x in tail])))
    return CP._verdict(draws)


SANDWICH = ((4,), (8,))          # (three-decimal cells between the whole-number ones,)


def _sandwich_pair(rng, fine):
    a = [float(rng.randint(0, 20)) for _ in range(10)]
    b = [float(rng.randint(0, 20)) for _ in range(10)]
    for part, n in (("whole", 4), ("fine", fine), ("whole", 4)):
        for _ in range(n):
            if part == "whole":
                x = float(rng.randint(0, 20))
                a.append(x)
                b.append(x + rng.choice((11.0, 12.0)))
            else:
                x = round(rng.uniform(10.0, 30.0), 3)
                a.append(x)
                b.append(round(x + rng.uniform(11.0, 12.0), 3))
    return a + [float(rng.randint(0, 20)) for _ in range(4)], b + [float(rng.randint(0, 20)) for _ in range(4)]


@functools.lru_cache(maxsize=None)
def _measure_sandwich(fine):
    rng = random.Random(SEED * 47 + fine)
    return CP._verdict(_local(_pair_sheet(*_sandwich_pair(rng, fine))) for _ in range(REPEATS))


# --- benign: two proportional decays with a near-zero tail ------------------------------------

DECAYS = ((24, 2.0, 0.02, 2), (30, 3.0, 0.002, 3))


def _decay_pair(rng, n, rate, noise, decimals):
    k = rng.uniform(1.2, 2.0)
    base = [10.0 * math.exp(-t / rate) for t in range(n)]
    return ([round(v + rng.gauss(0.0, noise), decimals) for v in base],
            [round(k * v + rng.gauss(0.0, noise), decimals) for v in base])


@functools.lru_cache(maxsize=None)
def _measure_decays(n, rate, noise, decimals):
    rng = random.Random(SEED * 23 + n * 113 + decimals)
    return CP._verdict(_local(_pair_sheet(*_decay_pair(rng, n, rate, noise, decimals)))
                       for _ in range(REPEATS))


# --- known cost: one stretch of a column computed from another --------------------------------

def _partial_computed(rng, digits, segment):
    a, b = CP._base(rng, 1.0, digits), CP._base(rng, 1.0, digits)
    start = rng.randrange(0, CP.ROWS - segment + 1)
    control = CP._sig(4.73, digits)
    for i in range(start, start + segment):
        b[i] = CP._sig(a[i] / control, digits)
    return a, b


@functools.lru_cache(maxsize=None)
def _measure_known_cost(digits, segment):
    rng = random.Random(SEED * 11 + digits * 101 + segment)
    return CP._verdict(_local(_pair_sheet(*_partial_computed(rng, digits, segment)))
                       for _ in range(REPEATS))


# --- planted: one stretch copied then scaled or shifted ---------------------------------------

def _planted_columns(rng, digits, segment, relation):
    a, b = CP._base(rng, 1.0, digits), CP._base(rng, 1.0, digits)
    start = rng.randrange(0, CP.ROWS - segment + 1)
    k = rng.uniform(1.05, 3.0) if relation == "ratio" else CP._sig(rng.uniform(0.5, 3.0), digits)
    for i in range(start, start + segment):
        b[i] = CP._sig(a[i] * k if relation == "ratio" else a[i] + k, digits)
    return a, b, start


def _found(findings, kind, first, last):
    """The findings of `kind` with one segment covering the whole planted stretch, sheet
    positions `first`..`last` (1-based)."""
    return [f for f in findings
            if f["kind"] == kind and any(s <= first and last <= e for s, e in f["segments"])]


@functools.lru_cache(maxsize=None)
def _measure_planted_columns(relation, digits, segment):
    rng = random.Random(SEED * 13 + digits * 103 + segment * 7 + (relation == "offset"))
    kind = "local_ratio_run" if relation == "ratio" else "local_offset_run"
    draws = []
    for _ in range(REPEATS):
        a, b, start = _planted_columns(rng, digits, segment, relation)
        draws.append(_found(_local(_pair_sheet(a, b)), kind, start + 2, start + segment + 1))   # header row
    return CP._verdict(draws)


PLANTED_MONOTONE = tuple((shape, decimals, relation)
                         for shape, decimals in (("sorted", 2), ("smooth", 2), ("smooth", 3))
                         for relation in ("ratio", "offset"))


@functools.lru_cache(maxsize=None)
def _measure_planted_monotone(shape, decimals, relation):
    rng = random.Random(SEED * 29 + decimals * 127 + (shape == "smooth") * 3 + (relation == "offset"))
    kind = "local_ratio_run" if relation == "ratio" else "local_offset_run"
    draws = []
    for _ in range(REPEATS):
        a, b = _monotone_pair(rng, shape, 100, decimals)
        start = rng.randrange(10, 100 - 16)
        k = rng.uniform(1.2, 2.4) if relation == "ratio" else round(rng.uniform(0.5, 3.0), decimals)
        for i in range(start, start + 6):
            b[i] = round(a[i] * k if relation == "ratio" else a[i] + k, decimals)
        draws.append(_found(_local(_pair_sheet(a, b)), kind, start + 2, start + 7))    # header row
    return CP._verdict(draws)


PLANTED_STRAIGHT = ((1, 0.05), (0, 0.5))          # (decimals, noise sd)


@functools.lru_cache(maxsize=None)
def _measure_planted_straight(decimals, noise):
    rng = random.Random(SEED * 41 + decimals * 139 + int(noise * 100))
    draws = []
    for _ in range(REPEATS):
        slope = rng.uniform(0.3, 1.0) if decimals else rng.uniform(3.0, 15.0)
        a = _straight(rng, slope, rng.uniform(10.0, 40.0), noise, decimals)
        shift = round(rng.uniform(2.0, 8.0) * (1 if decimals else 6), decimals)
        b = [round(x + shift, decimals) for x in a[:8]] + [round(rng.uniform(10.0, 60.0), decimals) for _ in range(4)]
        draws.append(_found(_local(_pair_sheet(a, b)), "local_offset_run", 2, 9))   # rows 1-8 under the header
    return CP._verdict(draws)


def _planted_rows(decimals, sheet, segment, relation):
    block = CV._curve_block(decimals, sheet)
    # one stream per (decimals, segment, relation, sheet): a sheet index added to a small
    # stride let one stratum's sheet s share its stream with another's sheet s - 1
    rng = random.Random(((SEED * 17 + decimals * 107 + segment) * 2 + (relation == "offset")) * 1009 + sheet)
    src, dst = rng.sample(range(CV.ROWS), 2)
    start = rng.randrange(0, CV.COLS - segment + 1)
    k = rng.uniform(1.15, 2.4) if relation == "ratio" else round(rng.uniform(0.5, 3.0), decimals)
    for j in range(start, start + segment):
        v = block[src][j]
        block[dst][j] = round(v * k if relation == "ratio" else v + k, decimals)
    return block, src, dst, start


@functools.lru_cache(maxsize=None)
def _measure_planted_rows(relation, decimals, segment):
    kind = "local_ratio_run" if relation == "ratio" else "local_offset_run"
    draws = []
    # Row findings only, so the column arm is skipped.
    for s in range(ROW_SHEETS):
        block, src, dst, start = _planted_rows(decimals, s, segment, relation)
        sheet = CV._as_sheet(block, False)
        rows = {src + 1, dst + 1}                                # sheet rows of the pair, 0-based
        hits = [f for f in _found(_local(sheet, skip_columns=True), kind, start + 2, start + segment + 1)
                if f["orientation"] == "rows" and {f["row_a_idx"], f["row_b_idx"]} == rows]   # label column
        draws.append(hits)
    return CP._verdict(draws)


# --- grids: printed precision finer than the generating step ---------------------------------

COUNT_GRID = tuple((shape, orientation)
                   for shape in ("fraction", "percent", "calibrated", "reference_weight")
                   for orientation in ("rows", "cols"))
SHIFTED_GRID = (("shifted", "rows"),)
LOG_GRID = (("log", "rows"), ("log", "cols"))
COARSE_GRID = (("coarse", "rows"), ("coarse", "cols"))
PLANTED_GRID_OFFSET = tuple((orientation, segment) for orientation in ("rows", "cols") for segment in (6, 10))
PLANTED_GRID_RATIO = tuple((orientation, segment) for orientation in ("rows", "cols") for segment in (4, 6))
PLANTED_LOG_RATIO = ((4,), (6,))
GRID_ROWS, GRID_COLS, GRID_PAIR_ROWS = 24, 12, 24


def _grid_block(rng, shape, rows, cols):
    """Return a synthetic block and its additive step (None for the log lattice)."""
    if shape == "log":
        block = []
        for _ in range(rows):
            base = rng.randint(-200, 200)
            # Across genes, baselines use hundredths; replicate deviations use tenths in the
            # column view, so the outside of a chance ratio can pass the locality gate.
            deviations = [10 * rng.randint(0, 4) if cols == 2 else rng.randint(0, 9) for _ in range(cols)]
            block.append([round(2 ** (-(base + v) / 100), 7) for v in deviations])
        return block, None
    if shape == "shifted":
        block = []
        base = [rng.randint(0, 200) for _ in range(cols)]
        for _ in range(rows):
            values = [(v + rng.randint(-2, 2)) / 100 for v in base]
            mean = sum(values) / cols
            block.append([round(v - mean, 4) for v in values])
        return block, 0.01
    denominator = rng.randint(151, 299)
    step = {"fraction": 1 / denominator, "percent": 100 / denominator,
            "calibrated": 1.03, "reference_weight": 100 / 19, "coarse": 1000000.0}[shape]
    low, high = (40, 49) if shape == "coarse" else (1, 12)
    if cols == 2:
        # Replicate counts share a sample's level, with independent counting variation.
        levels = [rng.randint(40, 49) if shape == "coarse" else rng.randint(50, 200) for _ in range(rows)]
        return [[round((level + rng.randint(-2, 2)) * step, 6) for _ in range(cols)] for level in levels], step
    if shape == "calibrated":
        # Calibrated depths share a time course, with independent depth variation per line.
        levels = [rng.randint(50, 200) for _ in range(cols)]
        return [[round((v + rng.randint(-2, 2)) * step, 6) for v in levels] for _ in range(rows)], step
    return [[round(rng.randint(low, high) * step, 6) for _ in range(cols)] for _ in range(rows)], step


def _grid_sheet(block):
    return Sheet.from_rows([["", *[f"c{j}" for j in range(len(block[0]))]]]
                           + [[f"row {i + 1}", *row] for i, row in enumerate(block)])


@functools.lru_cache(maxsize=None)
def _measure_grid(shape, orientation):
    # Delimited stratum names seed separate streams, without adding a sheet index to a stride.
    rng = random.Random(f"{SEED}:benign_grid:{shape}:{orientation}")
    draws = []
    for _ in range(REPEATS if orientation == "cols" else CV.SHEETS):
        block, _ = _grid_block(rng, shape, GRID_PAIR_ROWS if orientation == "cols" else GRID_ROWS,
                               2 if orientation == "cols" else GRID_COLS)
        sheet = _pair_sheet(*zip(*block)) if orientation == "cols" else _grid_sheet(block)
        draws.append(_local(sheet, skip_columns=orientation == "rows"))
    return CP._verdict(draws)


def _planted_grid(rng, shape, orientation, segment, relation):
    block, step = _grid_block(rng, shape, GRID_PAIR_ROWS if orientation == "cols" else GRID_ROWS,
                              2 if orientation == "cols" else GRID_COLS)
    src, dst = (0, 1) if orientation == "cols" else sorted(rng.sample(range(GRID_ROWS), 2))
    length = len(block) if orientation == "cols" else len(block[0])
    start = rng.randrange(length - segment + 1)
    decimals = 7 if shape == "log" else 6
    source = [block[i][src] if orientation == "cols" else block[src][i]
              for i in range(start, start + segment)]
    if relation == "offset":
        k = rng.randint(3, 8) * step
    else:
        while True:
            k = rng.uniform(1.15, 2.4)
            if shape == "log":
                exponent = math.log2(k) * 100
                off_grid = abs(exponent - round(exponent)) > 0.1
            else:
                targets = [round(v * k, decimals) / step for v in source]
                off_grid = all(abs(v - round(v)) > 0.001 for v in targets)
            if off_grid:
                break
    for i in range(start, start + segment):
        value = block[i][src] if orientation == "cols" else block[src][i]
        value = round(value + k if relation == "offset" else value * k, decimals)
        if orientation == "cols":
            block[i][dst] = value
        else:
            block[dst][i] = value
    return block, src, dst, start


@functools.lru_cache(maxsize=None)
def _measure_planted_grid(relation, orientation, segment, shape="fraction"):
    rng = random.Random(f"{SEED}:planted_grid:{shape}:{relation}:{orientation}:{segment}")
    kind = "local_offset_run" if relation == "offset" else "local_ratio_run"
    draws = []
    for _ in range(REPEATS if orientation == "cols" else ROW_SHEETS):
        block, src, dst, start = _planted_grid(rng, shape, orientation, segment, relation)
        sheet = _pair_sheet(*zip(*block)) if orientation == "cols" else _grid_sheet(block)
        hits = _found(_local(sheet, skip_columns=orientation == "rows"), kind,
                      start + 2, start + segment + 1)             # header row or label column
        if orientation == "rows":
            hits = [f for f in hits if f["orientation"] == "rows"
                    and {f["row_a_idx"], f["row_b_idx"]} == {src + 1, dst + 1}]
        draws.append(hits)
    return CP._verdict(draws)


@functools.lru_cache(maxsize=None)
def _measure_grid_offset(orientation, segment):
    return _measure_planted_grid("offset", orientation, segment)


@functools.lru_cache(maxsize=None)
def _measure_grid_ratio(orientation, segment):
    return _measure_planted_grid("ratio", orientation, segment)


@functools.lru_cache(maxsize=None)
def _measure_log_ratio(segment):
    return _measure_planted_grid("ratio", "rows", segment, "log")


PLANTED_SHORT_MAJORITY = ((5, 4), (8, 6), (12, 9))


def _short_majority(rng, length, segment):
    denominator = rng.randint(151, 299)
    a = [round(rng.randint(1, 200) / denominator, 8) for _ in range(length)]
    b = [round(rng.uniform(0, 20), 8) for _ in range(length)]
    start = rng.randrange(length - segment + 1)
    k = rng.uniform(1.15, 2.4)
    b[start:start + segment] = [round(v * k, 8) for v in a[start:start + segment]]
    return a, b, start


@functools.lru_cache(maxsize=None)
def _measure_short_majority(length, segment):
    rng = random.Random(f"{SEED}:short_majority:{length}:{segment}")
    draws = []
    for _ in range(REPEATS):
        a, b, start = _short_majority(rng, length, segment)
        draws.append(_found(_local(_pair_sheet(a, b)), "local_ratio_run",
                            start + 2, start + segment + 1))
    return CP._verdict(draws)


# --- TEETH: what this bench can see, as measured at the committed seed --------------------------
# The gate changes below were measured before the grid extension. Re-measure the grid strata
# before attributing these outcomes to them.
# One change to the detector per line, and what it moved. A gate whose change moves nothing here
# cannot be argued on this bench; the unit tests in tests/test_local_pair_runs.py hold it.
#   locality gate loosened (_LOCAL_RUN_OUT_DEV = 0)   benign curve and column strata louder, and
#                                                     three planted-row strata found more often
#   information gate raised (_LOCAL_RUN_MIN_BITS)     every stratum not already silent goes silent
#   information gate lowered (to 10)                  planted strata found more often; no benign
#                                                     or cost stratum moves
#   no grid reading of a line                         the 2-fold dose strata and PARALLEL (0, 0.2)
#                                                     louder, PLANTED_STRAIGHT found more often
#   no difference reading in the grid test            PARALLEL (0, 0.2) louder and PLANTED_STRAIGHT
#                                                     (0, 0.5) found more often: both sides of it
#   every line read at fixed decimals                 planted columns found less often, two 3-fold
#                                                     dose strata louder
#   edge gate at 1, contiguity share at 0, identity   nothing moves
#   steps at 0, two distinct source values, or only
#   1 refused among the powers of ten
#   edge gate at 0                                    one curve stratum at this seed, not at most
#                                                     neighbouring ones: a coincidence, not a guard
#   identity steps raised (to 30)                     SANDWICH, PARALLEL (0, 1.0) and the planted-row
#                                                     ('offset', 1, 6) silent: a fix for the overcredit
#                                                     (spec section 9) shows on SANDWICH, and what it
#                                                     costs shows on the planted side

# Grid-scoring ablations, measured on the grid-extension tables at SEED (one change per line):
#   no grid scoring: restores the pre-scoring bands of the moved COUNT, SHIFTED rows, LOG rows, COARSE and planted row offset strata.
#   one-sided coarsening: calibrated rows partial; LOG cols, planted offset rows/6 and grid ratio rows/4, rows/6 silent; grid ratio cols/4 and planted log ratio/6 partial.
#   no holdout (no exclusion in L1/L2/L3): calibrated rows, LOG cols and planted offset rows/6 silent; grid ratio rows/4 and short-majority (5, 4) partial.
#   L2 disabled: LOG rows partial.
#   L3 disabled: COUNT fraction/percent/reference-weight rows and COARSE rows partial; SHIFTED rows and planted offset rows/10 pervasive.
#   whole-line own search (no holdout search; fixed-parameter holdout kept): LOG cols silent; planted grid ratio rows/4 partial.

# --- frozen tables ----------------------------------------------------------------------------
# RECORDED, NOT ENDORSED. Regenerate with `python -m tests.test_local_run_bench_baseline` and
# paste; never hand-edit a band. KNOWN_COST and SANDWICH are frozen as measured costs, not as
# targets. PLANTED_ROWS silent strata are a recorded gap -- four coarse cells do not carry the
# information a stretch needs (the information gate refuses them) -- not a target.
CURVE_BASELINE = {
    ('contiguous', 1): ('silent', {}),
    ('contiguous', 2): ('silent', {}),
    ('contiguous', 3): ('silent', {}),
    ('panelled', 1): ('silent', {}),
    ('panelled', 2): ('silent', {}),
    ('panelled', 3): ('silent', {}),
}
COLUMN_BASELINE = {
    ('baseline_subtracted', 4): ('silent', {}),
    ('baseline_subtracted', 6): ('silent', {}),
    ('baseline_subtracted', 7): ('silent', {}),
    ('baseline_subtracted', 8): ('silent', {}),
    ('baseline_subtracted', 9): ('silent', {}),
    ('baseline_subtracted', 10): ('silent', {}),
    ('complementary_percentages', 4): ('silent', {}),
    ('complementary_percentages', 6): ('silent', {}),
    ('complementary_percentages', 7): ('silent', {}),
    ('complementary_percentages', 8): ('silent', {}),
    ('complementary_percentages', 9): ('silent', {}),
    ('complementary_percentages', 10): ('silent', {}),
    ('control_normalised', 4): ('silent', {}),
    ('control_normalised', 6): ('silent', {}),
    ('control_normalised', 7): ('silent', {}),
    ('control_normalised', 8): ('silent', {}),
    ('control_normalised', 9): ('silent', {}),
    ('control_normalised', 10): ('silent', {}),
    ('duplicated_measurement', 4): ('silent', {}),
    ('duplicated_measurement', 6): ('silent', {}),
    ('duplicated_measurement', 7): ('silent', {}),
    ('duplicated_measurement', 8): ('silent', {}),
    ('duplicated_measurement', 9): ('silent', {}),
    ('duplicated_measurement', 10): ('silent', {}),
    ('null_independent', 4): ('silent', {}),
    ('null_independent', 6): ('silent', {}),
    ('null_independent', 7): ('silent', {}),
    ('null_independent', 8): ('silent', {}),
    ('null_independent', 9): ('silent', {}),
    ('null_independent', 10): ('silent', {}),
    ('percent_of_total', 4): ('silent', {}),
    ('percent_of_total', 6): ('silent', {}),
    ('percent_of_total', 7): ('silent', {}),
    ('percent_of_total', 8): ('silent', {}),
    ('percent_of_total', 9): ('silent', {}),
    ('percent_of_total', 10): ('silent', {}),
    ('rate_per_thousand', 4): ('silent', {}),
    ('rate_per_thousand', 6): ('silent', {}),
    ('rate_per_thousand', 7): ('silent', {}),
    ('rate_per_thousand', 8): ('silent', {}),
    ('rate_per_thousand', 9): ('silent', {}),
    ('rate_per_thousand', 10): ('silent', {}),
    ('sd_sem', 4): ('silent', {}),
    ('sd_sem', 6): ('silent', {}),
    ('sd_sem', 7): ('silent', {}),
    ('sd_sem', 8): ('silent', {}),
    ('sd_sem', 9): ('silent', {}),
    ('sd_sem', 10): ('silent', {}),
    ('sparse_shared_support', 4): ('silent', {}),
    ('sparse_shared_support', 6): ('silent', {}),
    ('sparse_shared_support', 7): ('silent', {}),
    ('sparse_shared_support', 8): ('silent', {}),
    ('sparse_shared_support', 9): ('silent', {}),
    ('sparse_shared_support', 10): ('silent', {}),
    ('two_level_coded', 4): ('silent', {}),
    ('two_level_coded', 6): ('silent', {}),
    ('two_level_coded', 7): ('silent', {}),
    ('two_level_coded', 8): ('silent', {}),
    ('two_level_coded', 9): ('silent', {}),
    ('two_level_coded', 10): ('silent', {}),
    ('unit_decadic', 4): ('silent', {}),
    ('unit_decadic', 6): ('silent', {}),
    ('unit_decadic', 7): ('silent', {}),
    ('unit_decadic', 8): ('silent', {}),
    ('unit_decadic', 9): ('silent', {}),
    ('unit_decadic', 10): ('silent', {}),
    ('unit_non_decadic', 4): ('silent', {}),
    ('unit_non_decadic', 6): ('silent', {}),
    ('unit_non_decadic', 7): ('silent', {}),
    ('unit_non_decadic', 8): ('silent', {}),
    ('unit_non_decadic', 9): ('silent', {}),
    ('unit_non_decadic', 10): ('silent', {}),
    ('varying_fold_change', 4): ('silent', {}),
    ('varying_fold_change', 6): ('silent', {}),
    ('varying_fold_change', 7): ('silent', {}),
    ('varying_fold_change', 8): ('silent', {}),
    ('varying_fold_change', 9): ('silent', {}),
    ('varying_fold_change', 10): ('silent', {}),
}
MONOTONE_BASELINE = {
    ('sorted', 100, 2): ('silent', {}),
    ('sorted', 300, 2): ('silent', {}),
    ('sorted', 1000, 3): ('silent', {}),
    ('smooth', 100, 2): ('silent', {}),
    ('smooth', 100, 3): ('silent', {}),
}

DOSE_BASELINE = {
    (2, 0, 'once'): ('silent', {}),
    (2, 0, 'per_replicate'): ('silent', {}),
    (2, 0, 'twice'): ('silent', {}),
    (2, 3, 'once'): ('silent', {}),
    (2, 3, 'per_replicate'): ('silent', {}),
    (2, 3, 'twice'): ('silent', {}),
    (3, 0, 'once'): ('silent', {}),
    (3, 0, 'per_replicate'): ('silent', {}),
    (3, 0, 'twice'): ('silent', {}),
    (3, 3, 'once'): ('silent', {}),
    (3, 3, 'per_replicate'): ('silent', {}),
    (3, 3, 'twice'): ('silent', {}),
}

PARALLEL_BASELINE = {
    (1, 0.05): ('partial', {'local_offset_run': 'partial'}),
    (0, 0.5): ('partial', {'local_offset_run': 'partial'}),
    (0, 1.0): ('partial', {'local_offset_run': 'partial'}),
    (0, 0.2): ('silent', {}),
}

PLANTED_STRAIGHT_BASELINE = {
    (1, 0.05): ('partial', {'local_offset_run': 'partial'}),
    (0, 0.5): ('partial', {'local_offset_run': 'partial'}),
}

MIXED_BASELINE = {
    (20, 8): ('silent', {}),
    (40, 8): ('silent', {}),
    (60, 12): ('silent', {}),
}

SANDWICH_BASELINE = {
    (4,): ('partial', {'local_offset_run': 'partial'}),
    (8,): ('partial', {'local_offset_run': 'partial'}),
}

DECAY_BASELINE = {
    (24, 2.0, 0.02, 2): ('silent', {}),
    (30, 3.0, 0.002, 3): ('silent', {}),
}

PLANTED_MONOTONE_BASELINE = {
    ('sorted', 2, 'ratio'): ('partial', {'local_ratio_run': 'partial'}),
    ('sorted', 2, 'offset'): ('partial', {'local_offset_run': 'partial'}),
    ('smooth', 2, 'ratio'): ('partial', {'local_ratio_run': 'partial'}),
    ('smooth', 2, 'offset'): ('partial', {'local_offset_run': 'partial'}),
    ('smooth', 3, 'ratio'): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('smooth', 3, 'offset'): ('pervasive', {'local_offset_run': 'pervasive'}),
}

KNOWN_COST_BASELINE = {
    (4, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (4, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (6, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (6, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (7, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (7, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (8, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (8, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (9, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (9, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (10, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (10, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
}
PLANTED_COLUMNS_BASELINE = {
    ('ratio', 4, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('ratio', 4, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('ratio', 6, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('ratio', 6, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('ratio', 7, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('ratio', 7, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('ratio', 8, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('ratio', 8, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('ratio', 9, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('ratio', 9, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('ratio', 10, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('ratio', 10, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('offset', 4, 4): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 4, 6): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 6, 4): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 6, 6): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 7, 4): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 7, 6): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 8, 4): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 8, 6): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 9, 4): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 9, 6): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 10, 4): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 10, 6): ('pervasive', {'local_offset_run': 'pervasive'}),
}
PLANTED_ROWS_BASELINE = {
    ('ratio', 1, 4): ('silent', {}),
    ('ratio', 1, 6): ('partial', {'local_ratio_run': 'partial'}),
    ('ratio', 2, 4): ('silent', {}),
    ('ratio', 2, 6): ('partial', {'local_ratio_run': 'partial'}),
    ('ratio', 3, 4): ('partial', {'local_ratio_run': 'partial'}),
    ('ratio', 3, 6): ('partial', {'local_ratio_run': 'partial'}),
    ('offset', 1, 4): ('silent', {}),
    ('offset', 1, 6): ('partial', {'local_offset_run': 'partial'}),
    ('offset', 2, 4): ('silent', {}),
    ('offset', 2, 6): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('offset', 3, 4): ('partial', {'local_offset_run': 'partial'}),
    ('offset', 3, 6): ('pervasive', {'local_offset_run': 'pervasive'}),
}

COUNT_GRID_BASELINE = {
    ('fraction', 'rows'): ('silent', {}),
    ('fraction', 'cols'): ('silent', {}),
    ('percent', 'rows'): ('silent', {}),
    ('percent', 'cols'): ('silent', {}),
    ('calibrated', 'rows'): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('calibrated', 'cols'): ('silent', {}),
    ('reference_weight', 'rows'): ('silent', {}),
    ('reference_weight', 'cols'): ('silent', {}),
}
SHIFTED_GRID_BASELINE = {
    ('shifted', 'rows'): ('partial', {'local_offset_run': 'partial'}),
}
LOG_GRID_BASELINE = {
    ('log', 'rows'): ('silent', {}),
    ('log', 'cols'): ('partial', {'local_ratio_run': 'partial'}),
}
COARSE_GRID_BASELINE = {
    ('coarse', 'rows'): ('silent', {}),
    ('coarse', 'cols'): ('silent', {}),
}
PLANTED_GRID_OFFSET_BASELINE = {
    ('rows', 6): ('partial', {'local_offset_run': 'partial'}),
    ('rows', 10): ('partial', {'local_offset_run': 'partial'}),
    ('cols', 6): ('pervasive', {'local_offset_run': 'pervasive'}),
    ('cols', 10): ('pervasive', {'local_offset_run': 'pervasive'}),
}
PLANTED_GRID_RATIO_BASELINE = {
    ('rows', 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('rows', 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('cols', 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    ('cols', 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
}
PLANTED_LOG_RATIO_BASELINE = {
    (4,): ('partial', {'local_ratio_run': 'partial'}),
    (6,): ('pervasive', {'local_ratio_run': 'pervasive'}),
}


PLANTED_SHORT_MAJORITY_BASELINE = {
    (5, 4): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (8, 6): ('pervasive', {'local_ratio_run': 'pervasive'}),
    (12, 9): ('pervasive', {'local_ratio_run': 'pervasive'}),
}


def _tables():
    return {
        "PLANTED_SHORT_MAJORITY_BASELINE": {g: _measure_short_majority(*g) for g in PLANTED_SHORT_MAJORITY},
        "CURVE_BASELINE": {(lay, d): _measure_curves(lay, d) for lay, d in CV._STRATA},
        "COLUMN_BASELINE": {(f, d): _measure_column_family(f, d) for f in sorted(CP.BENIGN) for d in CP.SIG_FIGURES},
        "MONOTONE_BASELINE": {m: _measure_monotone(*m) for m in MONOTONE},
        "DOSE_BASELINE": {d: _measure_doses(*d) for d in DOSES},
        "PARALLEL_BASELINE": {p: _measure_parallel(*p) for p in PARALLEL},
        "MIXED_BASELINE": {m: _measure_mixed(*m) for m in MIXED},
        "SANDWICH_BASELINE": {s: _measure_sandwich(*s) for s in SANDWICH},
        "DECAY_BASELINE": {d: _measure_decays(*d) for d in DECAYS},
        "KNOWN_COST_BASELINE": {(d, s): _measure_known_cost(d, s) for d in CP.SIG_FIGURES for s in SEGMENTS},
        "PLANTED_COLUMNS_BASELINE": {(r, d, s): _measure_planted_columns(r, d, s)
                                     for r in ("ratio", "offset") for d in CP.SIG_FIGURES for s in SEGMENTS},
        "PLANTED_ROWS_BASELINE": {(r, d, s): _measure_planted_rows(r, d, s)
                                  for r in ("ratio", "offset") for d in CV._DECIMALS for s in SEGMENTS},
        "PLANTED_MONOTONE_BASELINE": {m: _measure_planted_monotone(*m) for m in PLANTED_MONOTONE},
        "PLANTED_STRAIGHT_BASELINE": {p: _measure_planted_straight(*p) for p in PLANTED_STRAIGHT},
        "COUNT_GRID_BASELINE": {g: _measure_grid(*g) for g in COUNT_GRID},
        "SHIFTED_GRID_BASELINE": {g: _measure_grid(*g) for g in SHIFTED_GRID},
        "LOG_GRID_BASELINE": {g: _measure_grid(*g) for g in LOG_GRID},
        "COARSE_GRID_BASELINE": {g: _measure_grid(*g) for g in COARSE_GRID},
        "PLANTED_GRID_OFFSET_BASELINE": {g: _measure_grid_offset(*g) for g in PLANTED_GRID_OFFSET},
        "PLANTED_GRID_RATIO_BASELINE": {g: _measure_grid_ratio(*g) for g in PLANTED_GRID_RATIO},
        "PLANTED_LOG_RATIO_BASELINE": {g: _measure_log_ratio(*g) for g in PLANTED_LOG_RATIO},
    }


# Strata observed to change band at a neighbouring seed (SEED and CV.SEED moved together over
# -5..+5), each with the two bands it straddles. The grid revision rechecked moved strata;
# the pre-grid entries retain their earlier measurement. Its rate
# lies close to a band edge, so a flip between those two is a coin toss rather than a movement;
# more draws would narrow it, at a running time not worth paying. Falling outside them still
# fails. A named kind edge permits that kind to appear from silence without admitting another
# kind. Among the pre-grid strata, the planted-row one's misses are the information gate
# refusing four cells, most at a flat end of a curve; the planted-column ones are offsets found
# on all but a few draws.
# Other strata lie close to an edge too without having changed band there. Re-measure over the
# neighbourhood before adding or removing one.
NEAR_GATE = {
    "PLANTED_ROWS_BASELINE": {("offset", 3, 4): ("partial", "pervasive")},
    "PLANTED_COLUMNS_BASELINE": {("offset", 4, 4): ("partial", "pervasive"),
                                 ("offset", 9, 4): ("partial", "pervasive"),
                                 ("offset", 10, 6): ("partial", "pervasive")},
    "SHIFTED_GRID_BASELINE": {("shifted", "rows"): ("partial", "pervasive")},
    "COUNT_GRID_BASELINE": {("reference_weight", "cols"): {
        "total": ("silent", "partial"), "kinds": {"local_offset_run": ("silent", "partial")}}},
    "LOG_GRID_BASELINE": {("log", "cols"): {
        "total": ("silent", "partial"), "kinds": {"local_ratio_run": ("silent", "partial")}}},
    "PLANTED_GRID_RATIO_BASELINE": {("rows", 4): ("partial", "pervasive")},
    "PLANTED_LOG_RATIO_BASELINE": {(6,): ("partial", "pervasive")},
}


def _same(observed, expected, bands):
    """A NEAR_GATE band may cross its recorded edge; bands outside that edge must stay equal.
    A kind absent from the frozen verdict needs its own explicitly named edge."""
    if bands is None:
        return observed == expected

    def same_band(now, was, allowed):
        return now == was or (now in allowed and was in allowed)

    if isinstance(bands, dict):
        kinds = bands["kinds"]
        return (same_band(observed[0], expected[0], bands["total"])
                and set(observed[1]) <= set(expected[1]) | set(kinds)
                and all(same_band(observed[1].get(kind, "silent"), expected[1].get(kind, "silent"),
                                  kinds.get(kind, ())) for kind in set(expected[1]) | set(kinds)))

    return (same_band(observed[0], expected[0], bands) and set(observed[1]) <= set(expected[1])
            and all(same_band(observed[1].get(kind, "silent"), b, bands) for kind, b in expected[1].items()))


@pytest.mark.parametrize("observed, accepted", [
    (("pervasive", {"local_offset_run": "pervasive"}), True),
    (("partial", {"local_offset_run": "pervasive"}), False),
    (("pervasive", {"local_offset_run": "pervasive", "local_ratio_run": "pervasive"}), False),
    (("pervasive", {"local_offset_run": "partial", "local_ratio_run": "partial"}), False),
    (("pervasive", {"local_ratio_run": "partial"}), False),
])
def test_kind_edge_does_not_release_the_stable_bands(observed, accepted):
    expected = ("pervasive", {"local_offset_run": "pervasive", "local_ratio_run": "partial"})
    assert _same(observed, expected, ("silent", "partial")) == accepted


@pytest.mark.parametrize("observed, accepted", [
    (("silent", {}), True),
    (("partial", {"local_ratio_run": "partial"}), True),
    (("partial", {"local_offset_run": "partial"}), False),
    (("pervasive", {"local_ratio_run": "pervasive"}), False),
    (("pervasive", {"local_ratio_run": "partial"}), False),
    (("partial", {"local_ratio_run": "pervasive"}), False),
])
def test_named_kind_edge_can_cross_from_silence(observed, accepted):
    edge = {"total": ("silent", "partial"),
            "kinds": {"local_ratio_run": ("silent", "partial")}}
    assert _same(observed, ("silent", {}), edge) == accepted


def _check(table, measure, stratum, what, near_gate=None):
    observed, expected = measure(*stratum), table[stratum]
    assert _same(observed, expected, (near_gate or {}).get(stratum)), (
        f"{what} moved on {stratum}: expected {expected}, got {observed} "
        f"({CP._direction(expected, observed)}). Regenerate the tables only as a deliberate "
        "decision, saying in the commit which way it moved and why.")


@pytest.mark.parametrize("stratum", sorted(CURVE_BASELINE), ids=str)
def test_curve_families_hold_their_frozen_verdict(stratum):
    _check(CURVE_BASELINE, _measure_curves, stratum, "local runs on curve data")


@pytest.mark.parametrize("stratum", sorted(COLUMN_BASELINE), ids=str)
def test_column_families_hold_their_frozen_verdict(stratum):
    _check(COLUMN_BASELINE, _measure_column_family, stratum, "local runs on a benign column family")


@pytest.mark.parametrize("stratum", sorted(MONOTONE_BASELINE), ids=str)
def test_independent_monotone_lines_hold_their_frozen_verdict(stratum):
    _check(MONOTONE_BASELINE, _measure_monotone, stratum, "local runs on two independent monotone lines")


@pytest.mark.parametrize("stratum", sorted(DOSE_BASELINE), ids=str)
def test_dilution_series_hold_their_frozen_verdict(stratum):
    _check(DOSE_BASELINE, _measure_doses, stratum, "local runs on two dilution series")


@pytest.mark.parametrize("stratum", sorted(PARALLEL_BASELINE), ids=str)
def test_parallel_then_diverging_trends_hold_their_frozen_verdict(stratum):
    _check(PARALLEL_BASELINE, _measure_parallel, stratum, "local runs on parallel, then diverging, trends")


@pytest.mark.parametrize("stratum", sorted(PLANTED_STRAIGHT_BASELINE), ids=str)
def test_stretches_planted_in_straight_lines_are_found_as_often_as_recorded(stratum):
    _check(PLANTED_STRAIGHT_BASELINE, _measure_planted_straight, stratum, "recall of a stretch planted in a straight line")


@pytest.mark.parametrize("stratum", sorted(MIXED_BASELINE), ids=str)
def test_lines_changing_precision_hold_their_frozen_verdict(stratum):
    _check(MIXED_BASELINE, _measure_mixed, stratum, "local runs on lines that change precision partway")


@pytest.mark.parametrize("stratum", sorted(DECAY_BASELINE), ids=str)
def test_proportional_decays_hold_their_frozen_verdict(stratum):
    _check(DECAY_BASELINE, _measure_decays, stratum, "local runs on two proportional decays")


@pytest.mark.parametrize("stratum", sorted(PLANTED_MONOTONE_BASELINE), ids=str)
def test_stretches_planted_in_monotone_lines_are_found_as_often_as_recorded(stratum):
    _check(PLANTED_MONOTONE_BASELINE, _measure_planted_monotone, stratum, "recall of a stretch planted in a monotone line")


@pytest.mark.parametrize("stratum", sorted(KNOWN_COST_BASELINE), ids=str)
def test_the_known_cost_holds_its_frozen_verdict(stratum):
    _check(KNOWN_COST_BASELINE, _measure_known_cost, stratum, "the partial-normalisation cost")


@pytest.mark.parametrize("stratum", sorted(PLANTED_COLUMNS_BASELINE), ids=str)
def test_planted_column_stretches_are_found_as_often_as_recorded(stratum):
    _check(PLANTED_COLUMNS_BASELINE, _measure_planted_columns, stratum, "recall of a planted column stretch",
           NEAR_GATE["PLANTED_COLUMNS_BASELINE"])


@pytest.mark.parametrize("stratum", sorted(PLANTED_ROWS_BASELINE), ids=str)
def test_planted_row_stretches_are_found_as_often_as_recorded(stratum):
    _check(PLANTED_ROWS_BASELINE, _measure_planted_rows, stratum, "recall of a planted row stretch",
           NEAR_GATE["PLANTED_ROWS_BASELINE"])


@pytest.mark.parametrize("stratum", sorted(SANDWICH_BASELINE), ids=str)
def test_the_mixed_precision_cost_holds_its_frozen_verdict(stratum):
    _check(SANDWICH_BASELINE, _measure_sandwich, stratum, "the mixed-precision overcredit")


@pytest.mark.parametrize("stratum", sorted(COUNT_GRID_BASELINE), ids=str)
def test_count_grids_hold_their_frozen_verdict(stratum):
    _check(COUNT_GRID_BASELINE, _measure_grid, stratum, "local runs on count grids",
           NEAR_GATE.get("COUNT_GRID_BASELINE"))


@pytest.mark.parametrize("stratum", sorted(SHIFTED_GRID_BASELINE), ids=str)
def test_shifted_grids_hold_their_frozen_verdict(stratum):
    _check(SHIFTED_GRID_BASELINE, _measure_grid, stratum, "local runs on centred rows",
           NEAR_GATE.get("SHIFTED_GRID_BASELINE"))


@pytest.mark.parametrize("stratum", sorted(LOG_GRID_BASELINE), ids=str)
def test_log_grids_hold_their_frozen_verdict(stratum):
    _check(LOG_GRID_BASELINE, _measure_grid, stratum, "local runs on Ct-step expression",
           NEAR_GATE.get("LOG_GRID_BASELINE"))


@pytest.mark.parametrize("stratum", sorted(COARSE_GRID_BASELINE), ids=str)
def test_coarse_figure_grids_hold_their_frozen_verdict(stratum):
    _check(COARSE_GRID_BASELINE, _measure_grid, stratum, "local runs on coarse figures",
           NEAR_GATE.get("COARSE_GRID_BASELINE"))


@pytest.mark.parametrize("stratum", sorted(PLANTED_GRID_OFFSET_BASELINE), ids=str)
def test_grid_offsets_are_found_as_often_as_recorded(stratum):
    _check(PLANTED_GRID_OFFSET_BASELINE, _measure_grid_offset, stratum, "recall of a lattice offset",
           NEAR_GATE.get("PLANTED_GRID_OFFSET_BASELINE"))


@pytest.mark.parametrize("stratum", sorted(PLANTED_GRID_RATIO_BASELINE), ids=str)
def test_off_grid_ratios_are_found_as_often_as_recorded(stratum):
    _check(PLANTED_GRID_RATIO_BASELINE, _measure_grid_ratio, stratum, "recall of an off-lattice ratio",
           NEAR_GATE.get("PLANTED_GRID_RATIO_BASELINE"))


@pytest.mark.parametrize("stratum", sorted(PLANTED_LOG_RATIO_BASELINE), ids=str)
def test_off_grid_log_ratios_are_found_as_often_as_recorded(stratum):
    _check(PLANTED_LOG_RATIO_BASELINE, _measure_log_ratio, stratum, "recall of an off-Ct-step ratio",
           NEAR_GATE.get("PLANTED_LOG_RATIO_BASELINE"))


@pytest.mark.parametrize("stratum", PLANTED_SHORT_MAJORITY, ids=str)
def test_short_majority_stretches_keep_their_recall(stratum):
    _check(PLANTED_SHORT_MAJORITY_BASELINE, _measure_short_majority, stratum, "short majority recall")


def test_every_stratum_the_generators_define_is_frozen():
    """A stratum added to a generator and not to a table would never be checked."""
    assert set(PLANTED_SHORT_MAJORITY_BASELINE) == set(PLANTED_SHORT_MAJORITY)
    assert set(CURVE_BASELINE) == set(CV._STRATA)
    assert set(COLUMN_BASELINE) == {(f, d) for f in CP.BENIGN for d in CP.SIG_FIGURES}
    assert set(MONOTONE_BASELINE) == set(MONOTONE)
    assert set(DOSE_BASELINE) == set(DOSES)
    assert set(PARALLEL_BASELINE) == set(PARALLEL)
    assert set(PLANTED_STRAIGHT_BASELINE) == set(PLANTED_STRAIGHT)
    assert set(MIXED_BASELINE) == set(MIXED)
    assert set(SANDWICH_BASELINE) == set(SANDWICH)
    assert set(COUNT_GRID_BASELINE) == set(COUNT_GRID)
    assert set(SHIFTED_GRID_BASELINE) == set(SHIFTED_GRID)
    assert set(LOG_GRID_BASELINE) == set(LOG_GRID)
    assert set(COARSE_GRID_BASELINE) == set(COARSE_GRID)
    assert set(PLANTED_GRID_OFFSET_BASELINE) == set(PLANTED_GRID_OFFSET)
    assert set(PLANTED_GRID_RATIO_BASELINE) == set(PLANTED_GRID_RATIO)
    assert set(PLANTED_LOG_RATIO_BASELINE) == set(PLANTED_LOG_RATIO)
    assert set(NEAR_GATE) == {"PLANTED_ROWS_BASELINE", "PLANTED_COLUMNS_BASELINE", "SHIFTED_GRID_BASELINE",
                              "LOG_GRID_BASELINE", "COUNT_GRID_BASELINE", "PLANTED_GRID_RATIO_BASELINE",
                              "PLANTED_LOG_RATIO_BASELINE"}
    assert set(NEAR_GATE["PLANTED_ROWS_BASELINE"]) <= set(PLANTED_ROWS_BASELINE)
    assert set(NEAR_GATE["PLANTED_COLUMNS_BASELINE"]) <= set(PLANTED_COLUMNS_BASELINE)
    assert set(NEAR_GATE["SHIFTED_GRID_BASELINE"]) <= set(SHIFTED_GRID_BASELINE)
    assert set(NEAR_GATE["LOG_GRID_BASELINE"]) <= set(LOG_GRID_BASELINE)
    assert set(NEAR_GATE["COUNT_GRID_BASELINE"]) <= set(COUNT_GRID_BASELINE)
    assert set(NEAR_GATE["PLANTED_GRID_RATIO_BASELINE"]) <= set(PLANTED_GRID_RATIO_BASELINE)
    assert set(NEAR_GATE["PLANTED_LOG_RATIO_BASELINE"]) <= set(PLANTED_LOG_RATIO_BASELINE)
    assert set(DECAY_BASELINE) == set(DECAYS)
    assert set(PLANTED_MONOTONE_BASELINE) == set(PLANTED_MONOTONE)
    assert set(KNOWN_COST_BASELINE) == {(d, s) for d in CP.SIG_FIGURES for s in SEGMENTS}
    assert set(PLANTED_COLUMNS_BASELINE) == {(r, d, s) for r in ("ratio", "offset")
                                             for d in CP.SIG_FIGURES for s in SEGMENTS}
    assert set(PLANTED_ROWS_BASELINE) == {(r, d, s) for r in ("ratio", "offset")
                                          for d in CV._DECIMALS for s in SEGMENTS}


def test_the_frozen_tables_still_have_teeth():
    """A bench of things that must not fire is passed perfectly by a detector that never fires.
    This reads the frozen tables only, so what it guards is a regeneration: tables pasted from a
    detector that has gone quiet. Every planted column stratum, and every planted row stratum
    outside the recorded gap (four cells at one or two decimals), must stay found, and the far
    negative control must stay silent. What the measurements themselves can see is TEETH."""
    assert all(v[0] != "silent" for v in PLANTED_COLUMNS_BASELINE.values())
    assert all(v[0] != "silent" for (r, d, s), v in PLANTED_ROWS_BASELINE.items() if s == 6 or d == 3)
    assert all(COLUMN_BASELINE[("null_independent", d)][0] == "silent" for d in CP.SIG_FIGURES)
    # Guard regeneration of the off-grid count and expression targets. Check table presence
    # too: an empty table must fail rather than pass an empty all(...).
    for table in (PLANTED_GRID_RATIO_BASELINE, PLANTED_LOG_RATIO_BASELINE, PLANTED_SHORT_MAJORITY_BASELINE):
        assert table and all(v[0] != "silent" for v in table.values())


if __name__ == "__main__":
    for name, table in _tables().items():
        print(f"{name} = {{")
        for key, verdict in table.items():
            print(f"    {key!r}: {verdict!r},")
        print("}")
