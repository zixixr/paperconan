"""paperconan — 论文数据 sanity check.

Run on a directory of supplementary source-data xlsx files and surface
numeric patterns that warrant a closer look (identical columns, byte-identical
replicates, fixed arithmetic grids, last-digit anomalies, …).

The output is a *signal*, not a verdict — final adjudication belongs to
journal editors and the original authors. See README for full usage.
"""
from importlib import import_module

from ._finding_groups import BLOCK_FINDING_GROUPS
from .schema import PaperconanInputError

__version__ = "0.10.0"

_EXPORTS = {
    "scan_dir": ("._audit", "scan_dir"),
    "audit_dir": ("._audit", "scan_dir"),
    "main": ("._cli", "main"),
    "write_adjudicated_report": ("._adjudicated_html", "write_adjudicated_report"),
    "write_html_report": ("._html", "write_html_report"),
    "distill_findings_for_review": (".packet", "distill_findings_for_review"),
}
__all__ = [*_EXPORTS, "BLOCK_FINDING_GROUPS", "PaperconanInputError"]


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError(name)
    module, attr = _EXPORTS[name]
    value = getattr(import_module(module, __name__), attr)
    globals()[name] = value
    return value
