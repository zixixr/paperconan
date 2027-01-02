# src/paperconan/fetch/_cli.py
"""`paperconan fetch` subcommand: search repositories for a paper's data and
optionally download a chosen candidate's tabular files."""
from __future__ import annotations
import argparse
import json
import sys

from . import search_all
from . import _resolve
from ._download import download_candidate


def _print_table(cands):
    if not cands:
        print("no candidate datasets found in Zenodo / Figshare / Dryad / Europe PMC.")
        print("the data may be in journal supplementary (paywalled) or not deposited.")
        return
    for c in cands:
        sig = c.get("match_signals") or {}
        flags = []
        if sig.get("doi_in_related"):
            flags.append("DOI-match")
        if sig.get("title_overlap"):
            flags.append(f"title~{sig['title_overlap']}")
        if not _resolve.is_confident_match(c):
            flags.append("⚠ no DOI/title match")
        ntab = len(c.get("tabular_files", []))
        print(f"[{c['cand_id']}] {c['source']:8} tabular={ntab}/{c.get('all_files_count','?')} "
              f"{' '.join(flags):20} {c.get('title','')[:60]}")
        if ntab == 0:
            print("    (no .xlsx/.xls/.xlsm/.xlsb/.csv/.tsv files in this dataset)")


def fetch_main(argv):
    ap = argparse.ArgumentParser(prog="paperconan fetch",
                                 description="Find/download a paper's tabular source data")
    ap.add_argument("query", help="paper DOI or title")
    ap.add_argument("--json", action="store_true", help="print candidates as JSON (listing mode)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--download", metavar="CAND_ID", help="download this candidate's files")
    mode.add_argument("--auto", action="store_true", help="download the top-ranked candidate")
    ap.add_argument("--out", default=None, help="output dir for downloads (--download/--auto only)")
    ap.add_argument("--force", action="store_true",
                    help="download even a candidate with no DOI/title match (--download)")
    ap.add_argument("--all", action="store_true", help="download non-tabular files too")
    ap.add_argument(
        "--images",
        action="store_true",
        help="also download public image files and PDFs for image review",
    )
    ap.add_argument("--per-source", type=int, default=5, help="max results per repository (default: 5)")
    args = ap.parse_args(argv)

    cands, resolution = search_all(args.query, per_source=args.per_source,
                                   with_resolution=True)

    # `search_all` may have followed a retraction or correction to the article it concerns.
    # Every path below that points the user somewhere must point at THAT, not at the notice
    # they typed -- guidance sending them back to a one-page notice is guidance to nowhere.
    # The resolution comes back beside the list, not on its members: a notice DOI usually
    # finds NOTHING, and that empty search is the case this whole feature exists for.
    q = _resolve.normalize_query(args.query)
    resolved_doi = resolution.get("resolved_doi") or q.get("doi")
    guidance_paper = {"doi": resolved_doi, "title": q.get("title")}
    # STDERR, in both modes. `--json` promises parseable stdout, so the first attempt held
    # these back whenever it was set -- which put the silence straight back for the case
    # that matters most: a notice DOI usually finds nothing, and a bare `[]` on stdout is
    # indistinguishable from "this paper published no source data", the exact ambiguity
    # this feature exists to remove. Diagnostics about the QUERY are not results; stdout
    # keeps its shape and stderr carries why it looks like that.
    if resolution.get("followed_a_notice"):
        print(f"{q['doi']} names a retraction or correction; searching the article it "
              f"concerns instead: {resolved_doi}\n", file=sys.stderr)
    several = resolution.get("notice_names_several_articles") or []
    if several:
        # The DOI that names several may be an intermediate notice reached by a hop,
        # not the one typed.
        named_by = resolution.get("ambiguous_notice_doi") or q.get("doi")
        print(f"{named_by} is a notice naming {len(several)} articles, so none was "
              f"followed -- fetch whichever you mean by its own DOI:", file=sys.stderr)
        for one in several:
            print(f"    {one}", file=sys.stderr)
        print(file=sys.stderr)

    target = None
    if args.download:
        target = next((c for c in cands if c["cand_id"] == args.download), None)
        if target is None:
            print(f"candidate {args.download!r} not in results "
                  f"(check the cand_id from a list run, or increase --per-source)",
                  file=sys.stderr)
            return 2
        # Guard: a repo search can return unrelated deposits. Refuse to download a
        # candidate that doesn't match the paper unless the user insists with --force.
        if not _resolve.is_confident_match(target) and not args.force:
            print(f"candidate {args.download!r} has no DOI/title match to this paper "
                  f"(title: {target.get('title','')[:60]!r}); it is probably NOT this "
                  f"paper's data. Re-run with --force if you are sure.", file=sys.stderr)
            return 2
    elif args.auto:
        if not cands:
            print("--auto: no candidate datasets found; cannot select automatically",
                  file=sys.stderr)
            return 1
        # Only auto-pick a candidate we are confident is the paper's own dataset;
        # otherwise fall through to journal guidance rather than fetch a stranger's data.
        if _resolve.is_confident_match(cands[0]):
            target = cands[0]
        else:
            print("--auto: no candidate confidently matches this paper "
                  "(no DOI match, weak title overlap), so nothing was downloaded.\n")
            print(_resolve.journal_guidance(guidance_paper))
            return 1

    if target is None:
        if args.json:
            print(json.dumps(cands, indent=2, default=str))
        else:
            _print_table(cands)
            # No usable tabular dataset in the open repos: point the user at where the
            # source data most likely lives (the journal article page).
            if not any(c.get("tabular_files") for c in cands):
                print()
                print(_resolve.journal_guidance(guidance_paper))
        return 0

    out_dir = args.out or "paperconan_data"
    summary = download_candidate(
        target,
        out_dir,
        tabular_only=not args.all,
        include_images=args.images,
    )
    print(f"downloaded {len(summary['downloaded'])} file(s) from {target['cand_id']} -> {out_dir}")
    for p in summary["downloaded"]:
        print(f"  {p}")
    for s in summary["skipped"]:
        print(f"  skipped {s['name']}: {s['reason']}")
    if summary["downloaded"]:
        command = f"paperconan {out_dir}"
        if args.images:
            command += " --images"
        print(f"\n  → now run: {command}")
    return 0
