"""Table readers and numeric block segmentation."""
from __future__ import annotations

import csv as _csv
import datetime
import os

import numpy as np
import openpyxl

from ._sheet import Sheet, _coerce_cell, _large_integer, is_num, to_float

__all__ = [
    "_coerce_cell",
    "col_array",
    "find_numeric_blocks",
    "header_for",
    "is_num",
    "load_csv_rows",
    "load_table",
    "load_workbook_rows",
    "to_float",
]


# Precise memory guard: the columnar substrate stores numeric cells in a dense float64
# array (~8 bytes/cell) instead of ~100-200 bytes/cell as Python objects, so a given cell
# budget now bounds far less RAM. Skip a sheet whose cell count exceeds this, checked from
# the sheet dimensions BEFORE materializing. Default 10M cells ≈ an 80MB numeric array.
_MAX_CELLS = int(os.environ.get("PAPERCONAN_MAX_CELLS", "10000000"))

# ---------- sheet I/O ----------

def _fill_sheet_from_rows(rows_iter, mr, mc, loaded):
    """Stream rows of openpyxl-shaped cell values (int/float/str/datetime/bool/None)
    into a Sheet, honouring the cumulative `_MAX_CELLS` budget that `loaded` cells
    have already consumed across this file.

    Returns (sheet_or_None, cells): None means the per-file cumulative budget was
    exceeded mid-stream (oversized). Both readers (openpyxl, calamine) funnel through
    this so they produce a byte-identical Sheet; the calamine path normalizes its
    typed values to openpyxl's shape BEFORE calling here.

    The produced Sheet matches Sheet.from_rows of the same rows: nrows == rows
    consumed, ncols == max row width seen (trailing all-empty rows/cols are kept as
    NaN padding, not trimmed). `mr`/`mc` are only the pre-allocation hint; the array
    grows on demand if a reader under-declares dimensions."""
    limit = _MAX_CELLS - loaded
    if mr * mc > limit:
        return None, mr * mc
    numeric = np.full((mr, mc), np.nan)
    ints = np.zeros(numeric.shape, dtype=bool)
    text = {}
    r = max_w = cells = 0
    for row in rows_iter:
        width = len(row)
        max_w = max(max_w, width)
        cells = (r + 1) * max_w
        if cells > limit:
            return None, cells
        height, cols = numeric.shape
        if r >= height or width > cols:
            new_cols = max(cols, width)
            new_rows = max(height, min(max(2 * height, r + 1), limit // max(1, new_cols)))
            if new_rows * new_cols > limit:
                new_rows, new_cols = r + 1, max_w
            shape = (new_rows, new_cols)
            grown = np.full(shape, np.nan)
            flags = np.zeros(shape, dtype=bool)
            grown[:r, :min(cols, max_w)] = numeric[:r, :max_w]
            flags[:r, :min(cols, max_w)] = ints[:r, :max_w]
            numeric, ints = grown, flags
        for c, v in enumerate(row):
            if isinstance(v, str):
                # A workbook cell can hold a numeral as text. The CSV and PDF/DOCX
                # paths have always parsed those; this path did not, so the same
                # table was analysable as .csv and invisible as .xlsx. `_coerce_cell`
                # is the same parser those paths use, so all three now agree.
                v = _coerce_cell(v)
            if isinstance(v, int) and abs(v) >= 2**53:
                v = _large_integer(v)
            if is_num(v):
                numeric[r, c] = float(v)
                if isinstance(v, int) and not isinstance(v, bool):
                    ints[r, c] = True
            elif v is not None:
                text[(r, c)] = v
        r += 1
    return Sheet(r, max_w, numeric[:r, :max_w], text, ints[:r, :max_w]), cells


def _load_workbook_openpyxl(path):
    """Return dict of sheet_name -> Sheet via openpyxl (the reference reader). A sheet
    over _MAX_CELLS (on its own, or once this file's cumulative cell budget is spent)
    is returned as None (oversized), preserving the legacy memory guard. Rows stream
    directly into the Sheet's columnar arrays — the full list-of-lists is never
    materialized."""
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    out = {}
    loaded = 0                                       # cumulative cells across this file's sheets
    for s in wb.sheetnames:
        ws = wb[s]
        mr, mc = ws.max_row or 0, ws.max_column or 0
        # Skip a sheet that is too big on its own, OR once this file's cumulative cell budget is
        # spent (a many-sheet workbook materialized at once OOMs even if each sheet is under cap).
        if loaded >= _MAX_CELLS or (mr and mc and mr * mc > _MAX_CELLS - loaded):
            out[s] = None
            continue
        sheet, cells = _fill_sheet_from_rows(ws.iter_rows(values_only=True), mr, mc, loaded)
        out[s] = sheet
        if sheet is not None:
            loaded += cells
    wb.close()
    return out


def _calamine_cell(v):
    """Normalize one python_calamine typed value to the shape openpyxl's read_only
    reader produces, so a Sheet built from calamine rows is byte-identical:
      - "" (calamine's empty cell) -> None (openpyxl yields None for empty cells)
      - integral floats in the safe integer range -> int
      - datetime.date -> datetime.datetime at midnight (openpyxl never yields bare date)
    bool / str / datetime / non-integral float pass through unchanged."""
    if isinstance(v, bool):
        return v
    if v == "":
        return None
    if isinstance(v, float):
        if abs(v) < 2**53 and v.is_integer():
            return int(v)
        return v
    if isinstance(v, datetime.datetime):
        return v
    if isinstance(v, datetime.date):
        return datetime.datetime(v.year, v.month, v.day)
    return v


def _load_workbook_calamine(path):
    """Return dict of sheet_name -> Sheet via python-calamine (a fast Rust reader),
    producing a Sheet byte-identical to _load_workbook_openpyxl. Same _MAX_CELLS
    per-sheet + cumulative guard, same oversized->None, same trim-to-max-width."""
    import python_calamine
    wb = python_calamine.CalamineWorkbook.from_path(path)
    out = {}
    loaded = 0                                       # cumulative cells across this file's sheets
    for name in wb.sheet_names:
        sh = wb.get_sheet_by_name(name)
        # Reject from the cheap DECLARED dimensions BEFORE to_python materializes the
        # full bounding box: a sheet that declares e.g. C1000000 would otherwise
        # allocate millions of cells just to be discarded — that materialization is
        # what OOMs in prod. `height` × `width` matches to_python(skip_empty_area=False).
        h, w = sh.height, sh.width
        if loaded >= _MAX_CELLS or (h and w and h * w > _MAX_CELLS - loaded):
            out[name] = None
            continue
        rows = sh.to_python(skip_empty_area=False)
        mr = len(rows)
        mc = max((len(row) for row in rows), default=0)
        if loaded >= _MAX_CELLS or (mr and mc and mr * mc > _MAX_CELLS - loaded):
            out[name] = None
            continue
        norm = ([_calamine_cell(v) for v in row] for row in rows)
        sheet, cells = _fill_sheet_from_rows(norm, mr, mc, loaded)
        out[name] = sheet
        if sheet is not None:
            loaded += cells
    return out


def load_workbook_rows(path):
    """Return dict of sheet_name -> Sheet. Uses python-calamine (a fast Rust xlsx
    reader) when installed, falling back to the openpyxl reference path otherwise or
    on any reader quirk. Both paths produce a byte-identical Sheet."""
    try:
        import python_calamine  # noqa: F401
    except Exception:
        return _load_workbook_openpyxl(path)
    try:
        return _load_workbook_calamine(path)
    except Exception:
        return _load_workbook_openpyxl(path)  # any reader quirk → reference path


def load_csv_rows(path, delimiter):
    """Load a delimited text file as {sheet_name: Sheet|None}, mirroring load_workbook_rows.
    A flat file has no sheets, so it becomes a single sheet named after the file stem.
    Oversized (> _MAX_CELLS) -> {stem: None}; otherwise the rows are wrapped in a Sheet."""
    stem = os.path.splitext(os.path.basename(path))[0]
    rows = []
    oversized = False
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            rows = []
            cells = 0
            with open(path, newline="", encoding=enc) as fh:
                for r in _csv.reader(fh, delimiter=delimiter):
                    rows.append([_coerce_cell(c) for c in r])
                    cells += len(r)
                    if cells > _MAX_CELLS:           # oversized: stop before exhausting memory
                        oversized = True
                        break
            break
        except UnicodeDecodeError:
            continue
    if oversized:
        return {stem: None}
    maxc = max((len(r) for r in rows), default=0)
    if len(rows) * maxc > _MAX_CELLS:
        return {stem: None}
    for r in rows:
        if len(r) < maxc:
            r.extend([None] * (maxc - len(r)))
    return {stem: Sheet.from_rows(rows)}


def load_table(path):
    """Dispatch by extension to a {sheet_name: Sheet|None} loader."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".tsv":
        return load_csv_rows(path, delimiter="\t")
    if ext == ".csv":
        return load_csv_rows(path, delimiter=",")
    if ext == ".pdf":
        from ._extract import load_pdf_tables
        return {k: (None if v is None else Sheet.from_rows(v)) for k, v in load_pdf_tables(path).items()}
    if ext == ".docx":
        from ._extract import load_docx_tables
        return {k: (None if v is None else Sheet.from_rows(v)) for k, v in load_docx_tables(path).items()}
    return load_workbook_rows(path)


# A figure's sub-panels are usually laid out with a blank row or column between
# them, which `find_numeric_blocks` cuts at -- so two panels of one figure were
# never compared against each other. Analysing the sheet a second time as a single
# block finds those, and the size limits keep that affordable: measured over the
# local corpus, every confirmed problem sat within 285 rows x 86 columns, while the
# few sheets that would be expensive to compare whole are far larger than that.
# Set either to 0 to switch the second pass off.
_WHOLE_SHEET_MAX_ROWS = int(os.environ.get("PAPERCONAN_WHOLE_SHEET_MAX_ROWS", "300"))
_WHOLE_SHEET_MAX_COLS = int(os.environ.get("PAPERCONAN_WHOLE_SHEET_MAX_COLS", "100"))


def find_numeric_blocks(sheet, min_rows=3, min_cols=1):
    R, C = sheet.nrows, sheet.ncols
    if R == 0 or C == 0:
        return []
    num = ~np.isnan(sheet.numeric)
    blocks = []
    visited = np.zeros_like(num)
    for j in range(C):
        i = 0
        while i < R:
            if num[i, j] and not visited[i, j]:
                i0 = i
                while i < R and num[i, j]:
                    i += 1
                i1 = i
                j1 = j + 1
                while j1 < C:
                    col_density = num[i0:i1, j1].mean() if i1 > i0 else 0
                    if col_density >= 0.7:
                        j1 += 1
                    else:
                        break
                visited[i0:i1, j:j1] = True
                if (i1 - i0) >= min_rows and (j1 - j) >= min_cols:
                    blocks.append((i0, i1, j, j1))
            else:
                i += 1
    # Also offer the whole numeric extent as one block, so sub-panels a blank row
    # or column separates are compared against each other. Blank rows inside are
    # NaN, which every detector already masks per pair, so coordinates keep
    # pointing at real cells.
    #
    # The sub-blocks stay. Replacing them with this one was measured and rejected:
    # widening every column pair over the other panels' rows dilutes relations that
    # hold inside one panel, losing 43% of them corpus-wide. The duplicate that a
    # relation visible both ways produces is removed downstream, not here -- this
    # function only decides extents.
    if len(blocks) > 1:
        whole_extent = _whole_sheet_extent(sheet)
        if whole_extent is not None and whole_extent not in blocks:
            blocks.append(whole_extent)
    return blocks


def _whole_sheet_extent(sheet):
    """The sheet's whole numeric extent, or None if it is not to be analysed whole.

    One definition, used both where the extent is appended and where the reader
    decides whether a block IS that extent. Re-deriving it from the shape of the
    last block instead was wrong: `find_numeric_blocks` can emit an ordinary block
    that happens to span every row, and treating that as the appended extent
    deleted real findings on sheets this pass never even ran on.
    """
    if not (_WHOLE_SHEET_MAX_ROWS > 0 and _WHOLE_SHEET_MAX_COLS > 0):
        return None
    num = ~np.isnan(sheet.numeric)
    rows_used, cols_used = num.any(axis=1), num.any(axis=0)
    if not rows_used.any() or not cols_used.any():
        return None
    if int(rows_used.sum()) > _WHOLE_SHEET_MAX_ROWS or int(cols_used.sum()) > _WHOLE_SHEET_MAX_COLS:
        return None
    fr, fc = np.flatnonzero(rows_used), np.flatnonzero(cols_used)
    return (int(fr[0]), int(fr[-1]) + 1, int(fc[0]), int(fc[-1]) + 1)


def header_for(sheet, r0, c0, c1):
    for r in range(r0 - 1, max(-1, r0 - 5), -1):
        if r < 0:
            continue
        line = [sheet.cell(r, c) for c in range(c0, c1)]
        texty = [x for x in line if x is not None and not is_num(x)]
        if texty:
            return [str(sheet.cell(r, c)).strip() if sheet.cell(r, c) is not None else ""
                    for c in range(c0, c1)]
    return [""] * (c1 - c0)


def col_array(sheet, r0, r1, c):
    return sheet.numeric[r0:r1, c].copy()
