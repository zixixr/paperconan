"""Scan orchestration, evidence windows and Markdown reports."""
from __future__ import annotations

import datetime
import glob
import json
import math
import os
import sys
import time
from collections import defaultdict

from . import _detector_common, _local_runs, _precision, collisions, detectors, io
from ._coverage import ScanCoverage
from ._detector_common import _LOCAL_RUN_KINDS, _attach_benign
from ._finding_groups import BLOCK_FINDING_GROUPS
from ._formula_cache import OoxmlFormulaInspectionLimit, inspect_ooxml_formula_cache
from ._local_runs import detect_local_pair_runs
from ._profiles import apply_profile_to_findings, normalize_profile
from ._sheet import Sheet, _coerce_cell as _coerce_cell, is_num as is_num, to_float as to_float
from .collisions import (
    _grid_from_rows,
    detect_collisions,
    detect_cross_sheet_column_duplicates,
    detect_recurring_row_vectors,
    detect_row_pair_shared_fraction,
    detect_scaled_row_reuse,
    detect_short_row_reuse,
    detect_within_row_shared_fraction,
    detect_within_sheet_fraction_reuse,
)
from .detectors import (
    _dedup_overlapping_blocks,
    _demote_dense_sheets,
    _demote_reused_progressions,
    benjamini_hochberg,
    detect_arithmetic_progression,
    detect_block_value_duplication,
    detect_decimal_tail_clustering,
    detect_dispersed_repeats,
    detect_equal_pairs,
    detect_grim_grimmer,
    detect_identical_after_rounding,
    detect_last_digit,
    detect_relations,
    detect_repeated_decimals,
    detect_row_pair_digit_coupling,
    detect_row_relations,
    detect_within_column_patterns,
)
from .io import _whole_sheet_extent, find_numeric_blocks, header_for, load_table
from .schema import PaperconanInputError

_EXPERIMENT_NAMES = frozenset({
    "_as_rectangular",
    "_classify_ratio_blocks",
    "_classify_ratio_structure",
    "_classify_ratio_table_context",
    "_common_interval_groups",
    "_directed_ratio_interval",
    "_has_consecutive_ratio_chain",
    "_invert_ratio_interval",
    "_quantized_grid_key",
    "_rank1_relative_residual",
    "_ratio_block_grid_frequencies",
    "_ratio_context_key",
    "_ratio_edge_components",
    "_ratio_peer_comparison",
    "_ratio_peer_excess",
    "_ratio_relation_columns",
    "_ratio_table_evidence",
    "_relation_common_pool_columns",
    "_row_profile_step_p90",
    "_same_ratio_column_domain",
    "_scan_quantized_ratio_runs",
    "_second_endpoint_peer_miss",
    "_spans_blocks",
    "_symmetric_ratio_miss",
})


def __getattr__(name):
    """Support historical imports without loading offline experiments on a scan."""
    if name in _EXPERIMENT_NAMES:
        from . import _ratio_experiments
        return getattr(_ratio_experiments, name)
    for module in (detectors, collisions, io, _local_runs, _precision, _detector_common):
        if name in vars(module) and not name.startswith("__"):
            return vars(module)[name]
    raise AttributeError(name)


def _version():
    """paperconan version, resolved lazily to avoid an import cycle with __init__."""
    try:
        from . import __version__
        return __version__
    except Exception:
        return "unknown"


# ---------- evidence helpers ----------

def _cell_value(v):
    """JSON-serializable cell value: keep numbers as-is, stringify dates/objects, None stays None."""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
            return None
        return v
    return str(v)


def _block_evidence(sheet, r0, r1, c0, c1, header, highlight_cols, highlight_rows=None,
                    max_rows=None, max_cols=None, trimmed_by="scan"):
    """Slice a numeric block (with 1 row of context above/below if available) into a
    JSON-friendly evidence dict that the HTML renderer can show as a table.

    max_rows/max_cols override the stored bounds for one call. They are
    parameters rather than a save-and-restore of the module globals because
    `explain --full` needs a wider window than the scan stores, and this module
    is imported by a library API another thread may be scanning through -- a
    global raised for the duration of one call would widen every window written
    in that window of time, which is the OOM the caps exist to prevent.

    The emitted snippet is bounded to a contiguous max_rows × max_cols
    sub-rectangle inside the block, always covering the highlighted columns (and rows
    when given). This stops a dense block from being copied whole into every finding
    (which balloons the scan dict / scan.json to GBs). Small blocks are emitted whole
    and stay byte-identical (no `truncated` key)."""
    truncated = False
    max_rows = _MAX_EV_ROWS if max_rows is None else max_rows
    max_cols = _MAX_EV_COLS if max_cols is None else max_cols

    # --- column window -------------------------------------------------------
    ec0, ec1 = c0, c1
    if (c1 - c0) > max_cols:
        truncated = True
        if highlight_cols:
            lo = min(highlight_cols)
            hi = max(highlight_cols)
        else:
            lo = hi = c0
        if hi - lo + 1 > max_cols:
            ec0 = lo
            ec1 = lo + max_cols
        else:
            # Center a max_cols-wide window on [lo, hi], then clamp into [c0, c1).
            pad = (max_cols - (hi - lo + 1)) // 2
            ec0 = lo - pad
            ec1 = ec0 + max_cols
            if ec0 < c0:
                ec0, ec1 = c0, c0 + max_cols
            if ec1 > c1:
                ec1 = c1
                ec0 = ec1 - max_cols
            if ec0 < c0:
                ec0 = c0

    # --- row window ----------------------------------------------------------
    # Captured before windowing: a reader who is shown 12 of 5000 rows and a
    # reader shown 12 of 13 are in very different positions, and a bare
    # `truncated: True` cannot tell them apart.
    full_rows = min(sheet.nrows, r1 + 1) - max(0, r0 - 1)
    full_cols = c1 - c0

    r_start = max(0, r0 - 1)
    r_end = min(sheet.nrows, r1 + 1)
    if (r_end - r_start) > max_rows:
        truncated = True
        if highlight_rows:
            # highlight_rows are 1-based row numbers; center the window on them.
            rlo = min(highlight_rows) - 1
            rhi = max(highlight_rows) - 1
            if rhi - rlo + 1 >= max_rows:
                wr0 = rlo
            else:
                pad = (max_rows - (rhi - rlo + 1)) // 2
                wr0 = rlo - pad
        else:
            wr0 = r_start
        if wr0 < r_start:
            wr0 = r_start
        wr1 = wr0 + max_rows
        if wr1 > r_end:
            wr1 = r_end
            wr0 = max(r_start, wr1 - max_rows)
        r_start, r_end = wr0, wr1

    data_rows = []
    for r in range(r_start, r_end):
        vals = [_cell_value(sheet.cell(r, c)) for c in range(ec0, ec1)]
        data_rows.append({
            "row_idx": r + 1,
            "is_context": r < r0 or r >= r1,
            "values": vals,
        })
    out = {
        "headers": list(header[ec0 - c0:ec1 - c0]),
        "col_offset": ec0,
        "highlight_cols": list(highlight_cols),
        "highlight_rows": list(highlight_rows) if highlight_rows else [],
        "rows": data_rows,
    }
    if truncated:
        # Dict rather than True: still truthy for the `if ev.get("truncated")`
        # consumers, and it says how much of the block the window covers. An
        # evidence table that does not state its own scale is the same defect as
        # a scan that reports itself complete after stopping early.
        out["truncated"] = {
            # Both row figures include the +-1 context rows, so the ratio is
            # self-consistent. `by` names who trimmed it: a window the scan
            # bounded and one `--full` bounded to its cell budget need different
            # remedies, and telling a --full reader to run --full is a loop.
            "by": trimmed_by,
            "rows_shown": len(data_rows), "rows_total": full_rows,
            "cols_shown": ec1 - ec0, "cols_total": full_cols,
        }
    return out


def _attach_evidence(findings, sheet, r0, r1, c0, c1, header):
    """Mutate each finding in-place to add an `evidence` field, derived from the same
    block coordinates the detector was scanning. Highlight columns come from the
    finding's own col_*_idx / col_idx fields."""
    for f in findings:
        hi_cols = []
        for k in ("col_a_idx", "col_b_idx", "col_idx"):
            if k in f and isinstance(f[k], int):
                hi_cols.append(f[k])
        hi_rows = []
        for k in ("row_a_idx", "row_b_idx", "row_idx"):
            if k in f and isinstance(f[k], int):
                hi_rows.append(f[k] + 1)
        # identical_after_rounding / within_col_dispersed_repeats list specific
        # (row, col) example cells (1-based).
        for ex in f.get("example_cells", []) or []:
            try:
                hi_rows.append(int(ex[0]))
                hi_cols.append(int(ex[1]) - 1)
            except (TypeError, ValueError, IndexError):
                pass
        # De-duplicate (order-preserving): a column/row referenced by both an *_idx
        # field and one or more example_cells should highlight once, not N times.
        hi_cols = list(dict.fromkeys(hi_cols))
        hi_rows = list(dict.fromkeys(hi_rows))
        f["evidence"] = _block_evidence(sheet, r0, r1, c0, c1, header,
                                        highlight_cols=hi_cols,
                                        highlight_rows=hi_rows)
    return findings


def _load_provenance(in_dir, paper):
    """Resolve scan provenance: an explicit `paper` override wins; otherwise read a
    paperconan_source.json sidecar left by `fetch`; otherwise None."""
    if paper:
        return paper
    sidecar = os.path.join(in_dir, "paperconan_source.json")
    if os.path.isfile(sidecar):
        try:
            with open(sidecar, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None
    return None


# Per-file memory guard: workbooks above this size expand to many GB of Python objects
# when fully materialized, so they are skipped (recorded as oversized) before loading.
# Coarse byte backstop (generous — the precise guard is the cell-count cap below).
_MAX_FILE_MB = float(os.environ.get("PAPERCONAN_MAX_FILE_MB", "200"))
_MAX_FILE_BYTES = int(_MAX_FILE_MB * 1024 * 1024)
# Inspect .xlsx/.xlsm formula caches for computed cells that carry no cached value
# (calamine reads cached values, so those cells are silently under-read). Recorded
# as coverage limitations, never as findings. Set PAPERCONAN_OOXML_FORMULA_INSPECT=0
# to skip the extra per-workbook XML pass on throughput-sensitive corpora.
_OOXML_FORMULA_INSPECT = os.environ.get(
    "PAPERCONAN_OOXML_FORMULA_INSPECT", "1") not in ("0", "false", "False", "")
# Wide blocks (dense correlation matrices) blow up the O(col²) relation and equal-pair
# detectors in both compute time and output size (scan.json / report.html);
# row-pair-digit-coupling is only linear in columns but is skipped with them because its
# per-row digit work is still wasted on a correlation matrix. Skip those three when
# a block is wider than this; the cheap column-wise detectors still run. 0 disables the skip.
_MAX_BLOCK_COLS = int(os.environ.get("PAPERCONAN_MAX_BLOCK_COLS", "120"))
# Output cap: each finding embeds a table-snippet as evidence, so a paper with thousands of
# findings balloons scan.json to many GB. Stop collecting blocks once this many have findings.
_MAX_REPORT_BLOCKS = int(os.environ.get("PAPERCONAN_MAX_REPORT_BLOCKS", "2000"))
# Per-finding evidence cap: each finding embeds a sub-rectangle of its block as evidence.
# On a dense matrix a single block can be hundreds of rows × cols, and that copy is duplicated
# across thousands of findings — ballooning the scan dict / scan.json to many GB and OOMing the
# worker. Bound each evidence snippet to a contiguous window of this many rows × cols (always
# including the highlighted cells). Small blocks are emitted whole and stay byte-identical.
# 20, not 50, and tied to _drill_render's _EVIDENCE_ROW_LIMIT: the layered views
# never display more than that, so storing more is bytes no reader sees. Measured
# over ten real supplementary sets the evidence windows were the bulk of a 36 MB
# scan corpus -- one finding reached 18 KB, 96% of it the window -- and this
# takes the largest of them from 37 MB to 18 MB with no change in what is found.
#
# 12 would save another 6 MB there, and was rejected: it trims blocks barely over
# the bound (the demo has a 13-row one) so a reader gets a truncation notice
# where nothing worth reading was dropped, which teaches them to discount the
# notice everywhere. What the window is for is the shape of the anomaly and rows
# to check against the paper; the rest is re-derivable, and `explain --full`
# re-reads it. The window always covers the highlighted cells.
_MAX_EV_ROWS = int(os.environ.get("PAPERCONAN_MAX_EVIDENCE_ROWS", "20"))
_MAX_EV_COLS = int(os.environ.get("PAPERCONAN_MAX_EVIDENCE_COLS", "30"))
# Ceiling on a single `explain --full` window. --full lifts the stored
# bound, not to remove it: a genomics block is millions of cells and CLAUDE.md
# requires new code paths to respect the memory caps. Generous enough that an
# ordinary panel comes back whole, finite enough that a pathological one does
# not materialise as JSON.
_FULL_EV_CELLS = int(os.environ.get("PAPERCONAN_MAX_FULL_EVIDENCE_CELLS", "200000"))
# Per-block finding cap: the pairwise detectors are O(col²), so a single dense, highly
# correlated block (a correlation matrix, an expression panel with many proportional columns)
# can emit thousands of findings. Each carries its own embedded evidence snippet, so the count —
# not just the per-snippet size — is what balloons scan.json / report.html past 1 GB (GH #15).
# Keep at most this many findings per block, retaining the highest-severity ones, and record how
# many were dropped in the block's `findings_omitted` field (never a silent truncation). 0 disables.
_MAX_FINDINGS_PER_BLOCK = int(os.environ.get("PAPERCONAN_MAX_FINDINGS_PER_BLOCK", "150"))
# Global backstop across all blocks: MAX_REPORT_BLOCKS × MAX_FINDINGS_PER_BLOCK could still be
# large on a pathological corpus, so stop retaining findings once this many have been kept.
_MAX_TOTAL_FINDINGS = int(os.environ.get("PAPERCONAN_MAX_TOTAL_FINDINGS", "5000"))

# Severity rank for deterministic, highest-first truncation when a block is over budget.
_SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}


def _cap_block_findings(groups, cap):
    """Trim a block's findings to at most `cap`, keeping the highest-severity ones.

    `groups` maps a BLOCK_FINDING_GROUPS key to its list of findings; each list is
    trimmed IN PLACE. Selection is by severity (high > medium > low); within a severity the
    local-run kinds go last, and ties otherwise keep the original detector/emission order,
    so output stays deterministic. Returns the number
    of findings dropped. `cap is None` means unlimited (no trimming); `cap == 0` drops all."""
    if cap is None:
        return 0
    cap = max(0, cap)
    total = sum(len(v) for v in groups.values())
    if total <= cap:
        return 0
    flat = [(name, idx, f)
            for name, lst in groups.items()
            for idx, f in enumerate(lst)]
    # Stable sort by severity keeps original order within a severity band; within a band the
    # local-run kinds go last, so they take only what the block's other findings of their
    # severity leave.
    flat.sort(key=lambda t: (_SEVERITY_RANK.get((t[2].get("severity") or "low").lower(), 3),
                             t[2].get("kind") in _LOCAL_RUN_KINDS))
    keep = {(name, idx) for name, idx, _ in flat[:cap]}
    omitted = 0
    for name, lst in groups.items():
        kept = [f for i, f in enumerate(lst) if (name, i) in keep]
        omitted += len(lst) - len(kept)
        lst[:] = kept
    return omitted


def _optional_image_error(prefix, exc):
    detail = " ".join((str(exc) or exc.__class__.__name__).split())
    if len(detail) > 500:
        detail = detail[:497] + "..."
    return {"error": f"{prefix}: {detail}"}


def _elapsed_ms(start):
    """Milliseconds since ``start``, or ``None`` when timing is not recorded.

    ``start`` is ``None`` unless runtime metadata is requested, which keeps the
    wall clock out of the default (byte-reproducible) scan output.
    """
    if start is None:
        return None
    return round((time.perf_counter() - start) * 1000, 3)


def _record_formula_cache_gaps(coverage, path, accepted_sheets):
    """Best-effort: note formula cells with no cached value as coverage limits.

    Inspection failure never fails a scan — a malformed package degrades to a
    single ``file``-scoped limitation instead of raising.
    """
    if not _OOXML_FORMULA_INSPECT or not accepted_sheets:
        return
    if not str(path).lower().endswith((".xlsx", ".xlsm")):
        return
    basename = os.path.basename(path)
    try:
        gaps = inspect_ooxml_formula_cache(path, accepted_sheets=accepted_sheets)
    except OoxmlFormulaInspectionLimit as exc:
        coverage.add_limitation("file", exc.reason, file=basename)
        return
    except Exception:
        coverage.add_limitation("file", "formula_cache_unreadable", file=basename)
        return
    for sheet in sorted(gaps):
        gap = gaps[sheet]
        coverage.add_limitation(
            "sheet", "formula_cache_missing",
            file=basename, sheet=sheet,
            count=gap["count"], cells=gap["cells"],
        )


# The block-finding groups scan_dir actually produces. Checked against the
# canonical registry at import: a detector group nobody registered (or a
# registered group that lost its producer) would vanish from every report
# silently — the failure that hid block_dups. Catching it here rather than
# mid-scan means the drift can never reach a user's run.
_PRODUCED_BLOCK_GROUPS = {
    "relations", "progressions", "equal_pairs", "row_pairs", "row_relations",
    "within_col", "identical_after_rounding", "grim", "block_dups",
}
if _PRODUCED_BLOCK_GROUPS != set(BLOCK_FINDING_GROUPS):
    raise RuntimeError(
        "detector output does not match the canonical finding-group registry: "
        f"produced {sorted(_PRODUCED_BLOCK_GROUPS)}, "
        f"registered {sorted(BLOCK_FINDING_GROUPS)}"
    )

TABLE_PATTERNS = (
    "*.xlsx", "*.xls", "*.xlsm", "*.xlsb",
    "*.csv", "*.tsv", "*.pdf", "*.docx",
)


def find_table_files(in_dir: str) -> list[str]:
    """Tabular source files `scan_dir` will read. Non-recursive, sorted."""
    return sorted({
        p for pattern in TABLE_PATTERNS
        for p in glob.glob(os.path.join(in_dir, pattern))
    })


def find_local_images(in_dir: str) -> list[str]:
    """Image files `scan_dir` will inventory when `images=True`."""
    from .fetch._files import is_image
    return sorted(
        (
            path for path in glob.glob(os.path.join(in_dir, "*"))
            if os.path.isfile(path) and is_image(os.path.basename(path))
        ),
        key=lambda path: (os.path.basename(path).casefold(), os.path.basename(path)),
    )


def scan_dir(in_dir, out_dir, *, write_md=False, write_html=True, paper=None,
             profile="review", write_json=True, evidence=True, images=False,
             image_diagnostics=False, runtime_metadata=False):
    profile = normalize_profile(profile)
    # The HTML report renders the evidence snippets, so it requires them.
    if write_html:
        evidence = True
    table_files = find_table_files(in_dir)
    local_images = find_local_images(in_dir)
    if not table_files and not (images and local_images):
        supported = ".xlsx / .xls / .xlsm / .xlsb / .csv / .tsv / .pdf / .docx"
        if images:
            supported += " / .png / .jpg / .jpeg / .tif / .tiff / .webp"
        raise PaperconanInputError(
            f"no {supported} files in {in_dir}"
        )

    report_blocks = []
    findings_omitted_total = 0   # findings dropped by the per-block / global finding caps
    findings_kept_total = 0      # findings retained across all blocks (for the global backstop)
    per_sheet_numbers = {}
    grids = {}  # (file, sheet) -> decimal grid, for the unified collision pass
    grid_sheets = {}  # (file, sheet) -> Sheet, for local cross-sheet label context
    scan_errors = []
    scan_stats = {"files": [], "sheets": []}
    coverage = ScanCoverage(files_discovered=len(table_files))
    scan_start = time.perf_counter() if runtime_metadata else None

    for f in table_files:
        file_start = time.perf_counter() if runtime_metadata else None
        file_stat = {"file": os.path.basename(f), "path": f}
        # Identity of the input as scanned. `explain --full` re-reads these files
        # to widen an evidence window, and without something to compare against
        # it cannot tell the file it opens from the file that was scanned -- so a
        # source edited afterwards comes back as this finding's block. Size and
        # mtime are a few bytes each. They compare size, not content, so an
        # edit that preserves both the byte count and the timestamp is not
        # detectable this way. SKILL.md states that limit; the extent checks
        # below are the backstop for a scan that carries no identity at all.
        try:
            st = os.stat(f)
            file_stat["size"] = st.st_size
            file_stat["mtime_ns"] = st.st_mtime_ns
        except OSError:
            pass
        # Memory guard: a large workbook expands to many GB of Python objects when fully
        # loaded, so cap file size BEFORE loading. Oversized files are recorded (never
        # silently treated as clean) and skipped. Raise PAPERCONAN_MAX_FILE_MB on big-RAM hosts.
        try:
            fsize = os.path.getsize(f)
        except OSError:
            fsize = 0
        if fsize > _MAX_FILE_BYTES:
            msg = (f"oversized: {fsize / 1048576:.1f}MB exceeds {_MAX_FILE_MB:.0f}MB cap "
                   f"(set PAPERCONAN_MAX_FILE_MB to raise) — skipped to bound memory")
            print(f"  skipping {os.path.basename(f)}: {msg}", file=sys.stderr)
            scan_errors.append({"file": os.path.basename(f), "error": msg})
            file_stat["error"] = msg
            file_stat["oversized"] = True
            file_stat["elapsed_ms"] = _elapsed_ms(file_start)
            scan_stats["files"].append(file_stat)
            coverage.mark_file_failed(os.path.basename(f), "file_too_large")
            continue
        try:
            sheets = load_table(f)
        except Exception as e:
            print(f"  failed to read {os.path.basename(f)}: {e}", file=sys.stderr)
            scan_errors.append({"file": os.path.basename(f), "error": str(e)})
            file_stat["error"] = str(e)
            file_stat["elapsed_ms"] = _elapsed_ms(file_start)
            scan_stats["files"].append(file_stat)
            coverage.mark_file_failed(os.path.basename(f), "unreadable")
            continue
        file_stat["n_sheets"] = len(sheets)
        file_stat["elapsed_ms"] = _elapsed_ms(file_start)
        scan_stats["files"].append(file_stat)
        coverage.mark_file_succeeded()
        _record_formula_cache_gaps(
            coverage, f,
            {sn for sn, rows in sheets.items() if rows is not None},
        )
        for sn, rows in sheets.items():
            sheet_start = time.perf_counter() if runtime_metadata else None
            if rows is None:        # oversized sheet (>_MAX_CELLS): recorded, never audited
                msg = (f"oversized sheet exceeds {io._MAX_CELLS} cells "
                       f"(set PAPERCONAN_MAX_CELLS to raise) — skipped to bound memory")
                scan_errors.append({"file": os.path.basename(f), "sheet": sn, "error": msg})
                scan_stats["sheets"].append({
                    "file": os.path.basename(f), "sheet": sn, "oversized": True,
                    "elapsed_ms": _elapsed_ms(sheet_start)})
                coverage.mark_sheet_skipped(
                    os.path.basename(f), sn, "sheet_too_large")
                continue
            sheet = rows if isinstance(rows, Sheet) else Sheet.from_rows(rows)
            grids[(os.path.basename(f), sn)] = _grid_from_rows(sheet)
            grid_sheets[(os.path.basename(f), sn)] = sheet
            sheet_nums = sheet.numeric_values()
            per_sheet_numbers[(os.path.basename(f), sn)] = sheet_nums
            blocks = find_numeric_blocks(sheet)
            max_cols = sheet.ncols
            scan_stats["sheets"].append({
                "file": os.path.basename(f),
                "sheet": sn,
                "n_rows": sheet.nrows,
                "n_cols": max_cols,
                "numeric_cells": len(sheet_nums),
                "n_blocks": len(blocks),
                "elapsed_ms": _elapsed_ms(sheet_start),
            })
            blocks_analyzed_here = 0
            sheet_first_index = len(report_blocks)
            # the whole-sheet extent `find_numeric_blocks` appended, if any; its panels are the rest
            extent = _whole_sheet_extent(sheet) if len(blocks) > 1 else None
            for (r0, r1, c0, c1) in blocks:
                if len(report_blocks) >= _MAX_REPORT_BLOCKS:   # output budget reached; stop collecting
                    break
                if _MAX_TOTAL_FINDINGS > 0 and findings_kept_total >= _MAX_TOTAL_FINDINGS:
                    break   # global finding budget spent; stop collecting (subsequent sheets short-circuit here too)
                blocks_analyzed_here += 1
                header = header_for(sheet, r0, c0, c1)
                # On very wide blocks (dense correlation matrices) the O(col²) relation and
                # equal-pair detectors explode in compute + output, so skip those three
                # (relations, equal_pairs, row_pair_digit_coupling); the column-wise
                # detectors below still run. (_MAX_BLOCK_COLS=0 disables the skip.)
                # Unreported: this is one of the whole-detector skips the workflow's
                # over-broad "too wide or too tall" caveat stands in for.
                wide = _MAX_BLOCK_COLS and (c1 - c0) > _MAX_BLOCK_COLS
                rel = [] if wide else detect_relations(sheet, r0, r1, c0, c1, header)
                ap = detect_arithmetic_progression(sheet, r0, r1, c0, c1, header)
                eq = [] if wide else detect_equal_pairs(sheet, r0, r1, c0, c1, header)
                rp = [] if wide else detect_row_pair_digit_coupling(sheet, r0, r1, c0, c1, header,
                                                                   coverage=coverage)
                # Runs UNCONDITIONALLY (not gated by `wide`): row-oriented condition/measurement
                # layouts are exactly the wide blocks the column detectors skip, and this is
                # where a "row B = row A * k" relationship lives. Self-gates on rows/cols.
                rr = detect_row_relations(sheet, r0, r1, c0, c1, header, coverage=coverage)
                # Pairs related on one stretch only. A pair `detect_relations` or
                # `detect_row_relations` already reported, under any kind, is passed in and
                # skipped. On the whole-sheet extent the other blocks are its panels: a pair lying
                # together inside one of them was compared there. Column pairs follow `wide` like
                # the column detectors; row pairs do not, and `detect_local_pair_runs` skips them
                # instead on a block taller than `_LOCAL_RUN_MAX_ROWS`.
                already = {("cols", f.get("col_a_idx"), f.get("col_b_idx")) for f in rel}
                already |= {("rows", f.get("row_a_idx"), f.get("row_b_idx")) for f in rr}
                panels = [b for b in blocks if b != (r0, r1, c0, c1)] if (r0, r1, c0, c1) == extent else []
                local = detect_local_pair_runs(sheet, r0, r1, c0, c1, header, already=already,
                                               coverage=coverage, skip_columns=bool(wide), panels=panels)
                rel = rel + [f for f in local if f["orientation"] == "cols"]
                rr = rr + [f for f in local if f["orientation"] == "rows"]
                wc = detect_within_column_patterns(sheet, r0, r1, c0, c1, header)
                wc = wc + detect_dispersed_repeats(sheet, r0, r1, c0, c1, header)
                # Block-scoped (not column-scoped): its own group so the packet
                # distiller's HIGH-block path sees it and the within_col flood cap
                # doesn't demote it.
                bd = detect_block_value_duplication(sheet, r0, r1, c0, c1, header)
                iar = detect_identical_after_rounding(sheet, r0, r1, c0, c1, header)
                # A combined extent can span panels with different units and sample sizes.
                gg = [] if panels else detect_grim_grimmer(sheet, r0, r1, c0, c1, header)
                if rel or ap or eq or rp or rr or wc or bd or iar or gg:
                    sheet_context = " ".join([os.path.basename(f), sn, *[str(h) for h in header]])
                    # Bound this block's finding count BEFORE attaching evidence, so trimmed
                    # findings never pay the (large) embedded-snippet cost. The per-block cap is
                    # further clamped by the remaining global budget; keep highest severity first.
                    # NOTE: this precedes the count-based demotion passes below
                    # (_demote_reused_progressions / _demote_dense_relations / _demote_within_col_flood),
                    # which judge floods by cross-block counts. Trimming can lower those counts, so a
                    # benign finding may keep an elevated severity that demotion would have lowered —
                    # an over-report only (never drops a genuine high; keeping highest-severity first
                    # protects exactly the findings demotion targets). Capping after demotion would
                    # require attaching evidence to every finding first, re-introducing the GH#15 OOM.
                    groups = {"relations": rel, "progressions": ap, "equal_pairs": eq,
                              "row_pairs": rp, "row_relations": rr, "within_col": wc,
                              "identical_after_rounding": iar, "grim": gg,
                              "block_dups": bd}
                    assert set(groups) == _PRODUCED_BLOCK_GROUPS  # keyed by the literal above
                    # Effective cap = the tighter of the per-block limit and the remaining global
                    # budget; None means unlimited (both caps disabled). A spent global budget
                    # yields 0, which drops the whole block (recorded via `omitted`).
                    per_block = _MAX_FINDINGS_PER_BLOCK if _MAX_FINDINGS_PER_BLOCK > 0 else None
                    if _MAX_TOTAL_FINDINGS > 0:
                        remaining = max(0, _MAX_TOTAL_FINDINGS - findings_kept_total)
                        block_cap = remaining if per_block is None else min(per_block, remaining)
                    else:
                        block_cap = per_block
                    if panels:
                        combined = dict(block=dict(rows=f"{r0+1}-{r1}", cols=f"{c0+1}-{c1}"), **groups)
                        _dedup_overlapping_blocks(report_blocks[sheet_first_index:] + [combined], 0, extent)
                        groups = {name: combined[name] for name in groups}
                        if not any(groups.values()):
                            continue
                    omitted = _cap_block_findings(groups, block_cap)
                    findings_omitted_total += omitted
                    findings_kept_total += sum(len(v) for v in groups.values())
                    for group in groups.values():
                        if evidence:
                            _attach_evidence(group, sheet, r0, r1, c0, c1, header)
                        _attach_benign(group)
                        apply_profile_to_findings(group, profile,
                                                  sheet_context=sheet_context)
                    # Emitted from the canonical registry, not a second literal:
                    # a newly registered group reaches scan.json automatically,
                    # and a producer/consumer mismatch is impossible by construction.
                    report_blocks.append(dict(
                        file=os.path.basename(f), sheet=sn,
                        block=dict(rows=f"{r0+1}-{r1}", cols=f"{c0+1}-{c1}", header=header),
                        findings_omitted=omitted,
                        **{group: groups[group] for group in BLOCK_FINDING_GROUPS},
                    ))
            coverage.mark_sheet_succeeded()
            coverage.mark_block_analyzed(blocks_analyzed_here)
            if blocks_analyzed_here < len(blocks):
                # An output/finding budget stopped block collection for this sheet;
                # record the shortfall so a truncated scan is not read as complete.
                coverage.mark_blocks_skipped(
                    len(blocks) - blocks_analyzed_here,
                    scope="sheet", reason="report_block_limit",
                    file=os.path.basename(f), sheet=sn,
                )

    # Down-weight dense/correlated sheets: judged by per-sheet relation totals, so a
    # wide matrix's expected identical/linear columns don't flood high-severity output.
    _demote_dense_sheets(report_blocks)
    _demote_reused_progressions(report_blocks)   # reused perfect progression = re-plotted axis

    # Unified collision pass: every (file, sheet) grid against every other —
    # covers both intra-workbook sheet pairs and cross-file duplicates.
    cross_sheet_findings = detect_collisions(grids, profile=profile, sheets=grid_sheets)
    # B1: full-column duplication across panels, incl. the integer / 1-decimal columns the
    # >=3-decimal collision grids miss.
    cross_sheet_findings += detect_cross_sheet_column_duplicates(grid_sheets, profile=profile)
    # B3: matrix-to-matrix decimal-fraction reuse between two blocks of the same sheet.
    cross_sheet_findings += detect_within_sheet_fraction_reuse(grid_sheets, profile=profile)
    # B2: a fixed high-information row-vector recurring across >=2 figures.
    cross_sheet_findings += detect_recurring_row_vectors(grid_sheets, profile=profile, coverage=coverage)
    # B6: a condition ROW that is an exact scalar multiple of a row in another block /
    # sheet (cross-block sibling of detect_row_relations; the Extended Data Fig. 5B case).
    cross_sheet_findings += detect_scaled_row_reuse(grid_sheets, profile=profile, coverage=coverage)
    # B6b: the SHORT high-precision variant — a 3-11 column identical/scaled run between two
    # rows (incl. isolated single-row panels) that the >=12 column detectors above miss. No
    # dedup against the long-run detector is needed: it only emits runs >=12 columns and this
    # one only runs <12, so the two never report the same relation on the same pair.
    cross_sheet_findings += detect_short_row_reuse(grid_sheets, profile=profile, coverage=coverage)
    # B6c: copy-then-integer-shift WITHIN a row — two cells sharing a long fractional tail
    # with different integer parts (the column- and block-pair shared-fraction detectors
    # never look across the columns of a single row).
    cross_sheet_findings += detect_within_row_shared_fraction(grid_sheets, profile=profile, coverage=coverage)
    # B6d: the row-PAIR twin of integer_diff_shared_fraction — two rows sharing a decimal
    # fraction at aligned columns with different integer parts (copy-then-shift across rows).
    cross_sheet_findings += detect_row_pair_shared_fraction(grid_sheets, profile=profile, coverage=coverage)
    _attach_benign(cross_sheet_findings)

    digit_reports, decimal_reports, tail_cluster_reports = [], [], []
    for key, nums in per_sheet_numbers.items():
        d = detect_last_digit(nums, label=f"{key[0]}::{key[1]}")
        if d:
            digit_reports.append(d)
        dec = detect_repeated_decimals(nums, label=f"{key[0]}::{key[1]}")
        if dec:
            decimal_reports.append(dec)
        tc = detect_decimal_tail_clustering(nums, label=f"{key[0]}::{key[1]}")
        if tc:
            tail_cluster_reports.append(tc)

    # Multiple-testing control: dozens of per-sheet χ² tests run at once, so a raw
    # p-threshold over-reports. Attach a BH-adjusted q-value + significance flag.
    if digit_reports:
        adj, sig = benjamini_hochberg([d["p"] for d in digit_reports], alpha=0.05)
        for d, a, s in zip(digit_reports, adj, sig):
            d["p_adj"] = a
            d["fdr_significant"] = bool(s)

    image_assets = []
    image_findings = []
    if images:
        from .image import ImageDependencyError
        from .image._assets import prepare_image_assets
        from .image._budget import ImageArtifactBudget
        try:
            image_budget = ImageArtifactBudget.from_environment()
        except ValueError as exc:
            scan_errors.append({"error": str(exc)})
        else:
            inventory_ready = False
            try:
                from .image._dependencies import preflight_image_dependencies
                preflight_image_dependencies(
                    render_pdf=False,
                    diagnostics=False,
                )
                image_assets, image_errors = prepare_image_assets(
                    in_dir,
                    out_dir,
                    artifact_budget=image_budget,
                )
                scan_errors.extend(image_errors)
                inventory_ready = True
            except ImageDependencyError as exc:
                scan_errors.append(_optional_image_error(
                    "optional image inventory unavailable",
                    exc,
                ))
            except Exception as exc:
                scan_errors.append(_optional_image_error(
                    "optional image inventory unavailable",
                    exc,
                ))
            if image_diagnostics and inventory_ready:
                try:
                    preflight_image_dependencies(
                        render_pdf=False,
                        diagnostics=True,
                    )
                    from .image._diagnostics import diagnose_image_assets
                    image_findings, diagnostic_errors = diagnose_image_assets(
                        image_assets,
                        out_dir,
                        artifact_budget=image_budget,
                    )
                    scan_errors.extend(diagnostic_errors)
                except ImageDependencyError as exc:
                    scan_errors.append(_optional_image_error(
                        "optional image diagnostics unavailable",
                        exc,
                    ))
                except Exception as exc:
                    scan_errors.append(_optional_image_error(
                        "optional image diagnostics unavailable",
                        exc,
                    ))

    out = dict(tool="paperconan",
               tool_version=_version(),
               schema_version=2,
               scan_status=coverage.status,
               coverage=coverage.to_dict(),
               scanned_at=(
                   datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
                   if runtime_metadata else None),
               profile=profile,
               # Absolute: a relative input_dir resolves against whatever tree
               # the reader happens to be in, so `explain --full` would read a
               # different file of the same name and present it as this block.
               input_dir=os.path.abspath(in_dir),
               paper=_load_provenance(in_dir, paper),
               n_files=len(table_files),
               n_image_source_files=len(local_images),
               n_image_assets=len(image_assets),
               n_blocks_with_findings=len(report_blocks),
               findings_omitted=findings_omitted_total,
               scan_errors=scan_errors,
               scan_stats={**scan_stats,
                           "elapsed_ms": _elapsed_ms(scan_start)},
               relations_blocks=report_blocks,
               digit_distribution=digit_reports,
               decimal_endings=decimal_reports,
               decimal_tail_clusters=tail_cluster_reports,
               cross_sheet_findings=cross_sheet_findings,
               image_assets=image_assets,
               image_findings=image_findings)
    os.makedirs(out_dir, exist_ok=True)
    if write_json:
        with open(os.path.join(out_dir, "scan.json"), "w") as fh:
            json.dump(out, fh, indent=2, default=str)
    if write_md:
        write_markdown_report(out, os.path.join(out_dir, "REPORT.md"))
    if write_html:
        from ._html import write_html_report
        write_html_report(out, os.path.join(out_dir, "report.html"))
    return out


def write_markdown_report(out, path):
    lines = ["# Paper data audit report\n",
             f"- Input: `{out['input_dir']}`",
             f"- Files scanned: {out['n_files']}",
             f"- Blocks with findings: {out['n_blocks_with_findings']}\n"]

    high = []
    medium = []
    lower = defaultdict(list)
    def push(b, r):
        if r.get("profile_action") == "hidden":
            return
        sev = r.get("severity", "low")
        row = dict(file=b["file"], sheet=b["sheet"], block_rows=b["block"]["rows"],
                   kind=r["kind"], rule=r.get("rule", ""), n=r.get("n", r.get("n_cells", "?")))
        (high if sev == "high" else medium if sev == "medium" else lower[sev]).append(row)

    # Driven by the canonical registry rather than a literal list. The literal that
    # stood here had gone stale: `row_relations` -- every "row B = row A * k" signal --
    # was absent, so `--md` reported none of them while scan.json and the HTML report
    # both carried them. This is the failure the registry's docstring describes, and a
    # second hand-maintained list is how it recurs.
    for b in out["relations_blocks"]:
        for group in BLOCK_FINDING_GROUPS:
            for r in b.get(group, []) or []:
                push(b, r)

    csf = [f for f in out.get("cross_sheet_findings", []) if f.get("profile_action") != "hidden"]
    if csf:
        lines.append(f"## Cross-sheet signals ({len(csf)})\n")
        for cf in csf:
            sev = cf.get("severity", "?")
            lines.append(f"- **[{cf['kind']}]** ({sev}) `{cf['file']}` — {cf['rule']}")
            for ex in cf.get("examples", [])[:3]:
                if isinstance(ex, dict):
                    lines.append("    example: " + json.dumps(ex, ensure_ascii=False, default=str))
                else:
                    lines.append(f"    shared value: {ex}")
        lines.append("")

    lines.append(f"## High-severity findings ({len(high)})\n")
    for r in high[:40]:
        lines.append(f"- **[{r['kind']}]** `{r['file']}::{r['sheet']}` rows {r['block_rows']}, n={r['n']}  \n  → `{r['rule']}`")
    if len(high) > 40:
        lines.append(f"- … and {len(high) - 40} more (see scan.json)")
    lines.append("")

    lines.append(f"## Medium-severity findings ({len(medium)})\n")
    for r in medium[:30]:
        lines.append(f"- [{r['kind']}] `{r['file']}::{r['sheet']}` rows {r['block_rows']}, n={r['n']} → `{r['rule']}`")
    if len(medium) > 30:
        lines.append(f"- … and {len(medium) - 30} more (see scan.json)")
    lines.append("")

    for severity, records in sorted(lower.items()):
        lines.append(f"## {severity.title()}-severity findings ({len(records)})\n")
        for r in records[:30]:
            lines.append(f"- [{r['kind']}] `{r['file']}::{r['sheet']}` rows {r['block_rows']} → `{r['rule']}`")
        lines.append("")

    # last-digit chi-square (BH-FDR-significant, falling back to raw p for old scans)
    def _digit_sig(d):
        return d["fdr_significant"] if "fdr_significant" in d else d["p"] < 1e-6
    sig_digits = sorted([d for d in out["digit_distribution"] if _digit_sig(d)],
                        key=lambda d: d.get("p_adj", d["p"]))
    lines.append(f"## Last-digit χ² anomalies ({len(sig_digits)} sheets, BH-FDR q ≤ 0.05)\n")
    for d in sig_digits[:20]:
        top = ", ".join([f"{k}×{v}" for k, v in d["top"]])
        qv = f" q={d['p_adj']:.1e}" if "p_adj" in d else ""
        lines.append(f"- `{d['label']}` n={d['n']} χ²={d['chi2']:.1f} p={d['p']:.1e}{qv} top: {top}")
    lines.append("")

    # decimal endings
    sig_dec = [d for d in out["decimal_endings"] if d["top"]]
    lines.append(f"## Over-represented two-decimal endings ({len(sig_dec)} sheets)\n")
    for d in sig_dec[:20]:
        top = ", ".join([f".{e}×{c}" for e, c in d["top"][:5]])
        lines.append(f"- `{d['label']}` n={d['n']}, unique={d['n_unique']}, top: {top}")
    lines.append("")

    with open(path, "w") as fh:
        fh.write("\n".join(lines))

from ._cli import SUBCOMMANDS, main  # noqa: E402,F401

if __name__ == "__main__":
    main()
