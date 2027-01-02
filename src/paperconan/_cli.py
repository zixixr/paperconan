"""Command dispatch without loading the numeric engine for stored scans."""
from __future__ import annotations

import argparse
import os
import sys

from . import __version__
from .schema import PaperconanInputError


# Every command lives in one subparser tree. Dispatch has a single rule: a first
# argument that is not one of these names is the scan target, which is what keeps
# `paperconan <dir>` working without giving any command its own argv branch.
SUBCOMMANDS = ("scan", "fetch", "report", "workflow", "sheets", "overview", "drill", "explain")


def _add_scan_arguments(ap: argparse.ArgumentParser) -> None:
    ap.add_argument("in_dir", help="Directory with the paper's source data (*.xlsx/*.xls/*.xlsm/*.xlsb/*.csv/*.tsv, or *.pdf/*.docx supplements)")
    ap.add_argument("--out", default=None, help="Output directory (default: <in_dir>/audit)")
    ap.add_argument("--md", action="store_true",
                    help="Also write REPORT.md (default: only scan.json + report.html)")
    ap.add_argument("--no-html", action="store_true",
                    help="Skip the HTML report (only scan.json, plus REPORT.md if --md)")
    ap.add_argument("--doi", default=None,
                    help="Record this paper DOI as scan.json provenance "
                         "(overrides any paperconan_source.json sidecar)")
    ap.add_argument("--title", default=None, help="Record this paper title as provenance")
    ap.add_argument("--profile", choices=("review", "forensic", "triage"),
                    default="review",
                    help="False-positive handling profile: review (default), forensic, or triage")
    ap.add_argument(
        "--images",
        action="store_true",
        help="inventory local/fetched images and render PDF pages into scan.json image_assets",
    )
    ap.add_argument(
        "--image-diagnostics",
        action="store_true",
        help="also run optional non-gating deterministic image similarity helpers",
    )
    ap.add_argument(
        "--runtime-metadata",
        action="store_true",
        help="record wall-clock scan timestamp and elapsed times "
             "(omitted by default so scan.json stays byte-reproducible)",
    )


def _run_scan(ap: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.image_diagnostics and not args.images:
        ap.error("--image-diagnostics requires --images")
    out_dir = args.out or os.path.join(args.in_dir, "audit")
    write_html = not args.no_html
    paper = None
    if args.doi or args.title:
        paper = {"doi": args.doi, "title": args.title}
    from ._audit import scan_dir
    from ._workflow import signal_count
    from .image import ImageDependencyError
    try:
        res = scan_dir(args.in_dir, out_dir, write_md=args.md, write_html=write_html,
                       paper=paper, profile=args.profile, images=args.images,
                       image_diagnostics=args.image_diagnostics,
                       runtime_metadata=args.runtime_metadata)
    except PaperconanInputError as e:
        sys.exit(str(e))
    except ImageDependencyError as e:
        sys.exit(str(e))
    outputs = [f"{out_dir}/scan.json"]
    if write_html:
        outputs.append(f"{out_dir}/report.html")
    if args.md:
        outputs.append(f"{out_dir}/REPORT.md")
    print("wrote " + ", ".join(outputs))
    print(f"  files: {res['n_files']}, blocks with findings: {res['n_blocks_with_findings']}")
    print(f"  digit anomaly sheets: {signal_count(res, 'digit_distribution')}, decimal anomaly sheets: {signal_count(res, 'decimal_endings')}")
    if write_html:
        print(f"\n  → open {out_dir}/report.html in a browser to review findings")


def _run_report(args: argparse.Namespace) -> None:
    import json
    from ._adjudicated_html import write_adjudicated_report

    try:
        with open(args.scan_json, encoding="utf-8") as fh:
            scan = json.load(fh)
        with open(args.verdict, encoding="utf-8") as fh:
            verdict = json.load(fh)
        write_adjudicated_report(
            scan,
            verdict,
            args.out,
            artifact_dir=os.path.dirname(os.path.abspath(args.scan_json)),
        )
    except ValueError as exc:
        sys.exit(str(exc))
    print(f"wrote {args.out}")


def _run_workflow(args: argparse.Namespace) -> None:
    from ._workflow import WorkflowError, start_workflow, workflow_status

    try:
        if args.workflow_cmd == "start":
            state = start_workflow(args.in_dir, args.out, profile=args.profile,
                                   force=args.force)
            print(f"wrote {args.out}/scan.json, {args.out}/states/s000.json, "
                  f"{args.out}/steps/t000/candidate_packet.json")
            print(f"  stage: {state['workflow_stage']} · "
                  f"next: {state['next_action']} → {state['next_artifact_path']}")
            print(f"  clusters routed: {state['coverage']['clusters_total'] - state['coverage']['clusters_omitted']}"
                  f" of {state['coverage']['clusters_total']}")
            for limitation in state["coverage"].get("limitations") or []:
                print(f"  coverage: {limitation}")
            return
        status = workflow_status(args.workflow_dir)
        print(f"stage: {status['workflow_stage']}")
        print(f"next: {status['next_action']} → {status['next_artifact_path']}")
        print(f"route_step: {status['route_step']}/{status['max_route_steps']} · "
              f"expansion_round: {status['expansion_round']}/{status['max_expansion_rounds']}")
        print(f"budget_remaining: {status['budget_remaining']}")
    except (WorkflowError, PaperconanInputError) as exc:
        sys.exit(str(exc))


def _scan_options_section(scan_p: argparse.ArgumentParser) -> str:
    """The scan parser's own options block, lifted verbatim.

    `paperconan <dir>` is the documented default invocation, so its flags have to
    stay discoverable from the bare `--help`. Deriving the text from the parser
    rather than restating it keeps the two from drifting apart.
    """
    help_text = scan_p.format_help()
    marker = "options:"
    idx = help_text.find(marker)
    if idx < 0:  # pragma: no cover - argparse always emits an options section
        return ""
    body = help_text[idx + len(marker):].rstrip()
    # -h is already documented on the top-level parser; don't list it twice.
    kept = [ln for ln in body.split("\n") if not ln.lstrip().startswith("-h, --help")]
    return "scan options (for `paperconan <in_dir>`):" + "\n".join(kept)


def _run_drill_command(args: argparse.Namespace) -> None:
    import json

    from ._drill import drill, explain, overview, sheets
    from ._drill_render import (render_drill, render_explain, render_overview,
                                render_sheets)

    try:
        with open(args.scan_json, encoding="utf-8") as fh:
            scan = json.load(fh)
    except OSError as exc:
        sys.exit(f"could not read {args.scan_json}: {exc}")
    except json.JSONDecodeError as exc:
        sys.exit(f"{args.scan_json} is not valid JSON: {exc}")

    # Valid JSON that is not a scan would otherwise surface as an AttributeError
    # traceback, or — worse — render as "0 signals", which reads as a clean paper.
    # `relations_blocks` is required rather than one-of: the workflow artifacts
    # that sit beside scan.json all carry schema_version, so a looser gate let
    # `overview states/s000.json` report a quiet paper for a file never scanned.
    if not isinstance(scan, dict) or not isinstance(scan.get("relations_blocks"), list):
        detail = ""
        if isinstance(scan, dict) and scan.get("artifact_type"):
            detail = f" (this is a workflow {scan['artifact_type']} artifact)"
        sys.exit(
            f"{args.scan_json} does not look like a paperconan scan.json"
            f"{detail}; point at the scan.json written by `paperconan <dir>`"
        )
    for key in ("cross_sheet_findings", "image_findings"):
        if key in scan and not isinstance(scan[key], list):
            sys.exit(f"{args.scan_json} is malformed: {key} is not a list")

    try:
        if args.cmd == "sheets":
            view = sheets(scan)
            text = render_sheets(view)
        elif args.cmd == "overview":
            view = overview(scan, max_locations=args.max_locations)
            text = render_overview(view)
        elif args.cmd == "drill":
            location = int(args.location) if args.location.isdigit() else args.location
            view = drill(scan, location, kind=args.kind, max_findings=args.max_findings)
            text = render_drill(view)
        else:
            view = explain(scan, args.finding_id, full=args.full)
            text = render_explain(view)
    except ValueError as exc:
        sys.exit(str(exc))

    print(json.dumps(view, ensure_ascii=False, indent=2) if args.json else text)


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="paperconan",
        description=(
            "Scan a paper's source data (xlsx/csv/tsv, or tables inside "
            "pdf/docx) for statistical signals and data inconsistencies"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--version", action="version", version=f"paperconan {__version__}")
    sub = ap.add_subparsers(dest="cmd")

    scan_p = sub.add_parser(
        "scan",
        help="scan a directory of source data (the default when no subcommand is given)",
        description="Scan a paper's source data for statistical signals and data inconsistencies",
    )
    _add_scan_arguments(scan_p)
    # Route usage errors back to the parser the flags actually belong to.
    scan_p.set_defaults(_parser=scan_p)

    sub.add_parser(
        "fetch",
        help="download a paper's supplementary source data",
        add_help=False,
    )

    report_p = sub.add_parser(
        "report",
        help="render an adjudicated HTML report from scan.json and verdict.json",
        description="Render an adjudicated HTML report from scan.json and verdict.json",
    )
    report_p.add_argument("scan_json", help="Path to paperconan scan.json")
    report_p.add_argument("--verdict", required=True, help="Path to verdict JSON")
    report_p.add_argument("--out", required=True, help="Output HTML path")

    wf = sub.add_parser(
        "workflow",
        help="deterministic Agent-workflow steps (opt-in; never calls a model)",
        description=(
            "Run the deterministic half of the Agent review workflow. These commands "
            "only produce and validate artifacts; model calls are the skill's job."
        ),
    )
    wf_sub = wf.add_subparsers(dest="workflow_cmd", required=True)

    wf_start = wf_sub.add_parser("start", help="scan and write the DISCOVER artifacts")
    wf_start.add_argument("in_dir", help="Directory with the paper's source data")
    wf_start.add_argument("--out", required=True, help="Workflow working directory")
    wf_start.add_argument("--profile", choices=("review", "forensic", "triage"),
                          default="review",
                          help="Display profile for scan.json; workflow seeds always "
                               "come from the raw pre-profile stream")
    wf_start.add_argument("--force", action="store_true",
                          help="Overwrite an existing workflow directory")

    wf_status = wf_sub.add_parser("status", help="print the current stage and budget")
    wf_status.add_argument("workflow_dir", help="Workflow working directory")

    # Layered read-only views: read a scan one screenful at a time instead of
    # loading all of it. See skills/paperconan/SKILL.md for the drill protocol.
    sh = sub.add_parser("sheets", help="list every sheet read, to find the one a figure's data sits in")
    sh.add_argument("scan_json", help="Path to paperconan scan.json")
    sh.add_argument("--json", action="store_true", help="print the structure instead of the text")

    ov = sub.add_parser("overview", help="list the locations carrying signal (start here)")
    ov.add_argument("scan_json", help="Path to paperconan scan.json")
    ov.add_argument("--max-locations", type=int, default=20,
                    help="Locations to list (default 20; the rest are reported in coverage)")

    dr = sub.add_parser("drill", help="open one location, or one kind within it")
    dr.add_argument("scan_json", help="Path to paperconan scan.json")
    dr.add_argument("location", help="Location number from `overview`, or a cluster id")
    dr.add_argument("--kind", default=None,
                    help="List the individual findings of this kind")
    dr.add_argument("--max-findings", type=int, default=50,
                    help="Findings to list (default 50; the rest are reported in coverage)")

    ex = sub.add_parser("explain", help="one finding in full, with its evidence table")
    ex.add_argument("scan_json", help="Path to paperconan scan.json")
    ex.add_argument("finding_id", help="Finding id from `drill --kind`")
    ex.add_argument("--full", action="store_true",
                    help="Re-read the evidence window from the source data "
                         "instead of the bounded copy stored in the scan")

    for parser in (ov, dr, ex):
        parser.add_argument("--json", action="store_true",
                            help="Emit the raw structure instead of formatted text")

    ap.epilog = (
        "default invocation:\n"
        "  paperconan <in_dir> [options]   equivalent to `paperconan scan <in_dir>`\n\n"
        + _scan_options_section(scan_p)
    )
    return ap


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)

    # `fetch` keeps its own parser: it owns a large flag surface of its own and
    # is dispatched straight through, so it is registered above for --help only.
    if argv and argv[0] == "fetch":
        from .fetch._cli import fetch_main
        sys.exit(fetch_main(argv[1:]))

    # The single dispatch rule: anything that is not a subcommand is a scan
    # target, so `paperconan <dir>` and `paperconan --no-html <dir>` still work.
    if not argv or argv[0] not in SUBCOMMANDS:
        if not (argv and argv[0] in ("-h", "--help", "--version")):
            argv.insert(0, "scan")

    ap = _build_parser()
    args = ap.parse_args(argv)
    if args.cmd == "report":
        _run_report(args)
        return
    if args.cmd == "workflow":
        _run_workflow(args)
        return
    if args.cmd in ("sheets", "overview", "drill", "explain"):
        _run_drill_command(args)
        return
    _run_scan(getattr(args, "_parser", ap), args)


if __name__ == "__main__":
    main()
