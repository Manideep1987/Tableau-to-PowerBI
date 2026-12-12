"""Command line interface.

    python -m tableau2pbi convert  workbook.twbx -o out/ [--sqlite data.db]   # PBIP + reports
    python -m tableau2pbi validate workbook.twbx --sqlite data.db             # number validation
    python -m tableau2pbi assess   folder_or_files... -o assessment/ [--rate 85]  # portability, hours, sprints
    python -m tableau2pbi translate "{FIXED [Region] : SUM([Sales])}"
    python -m tableau2pbi compare tableau.csv powerbi.csv
    python -m tableau2pbi serve --port 8000                                    # web UI
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date

import pandas as pd


def _today(args):
    return date.fromisoformat(args.as_of) if getattr(args, "as_of", None) else None


def _profile(wb, args):
    """With source data available, correct 'contains-null' metadata before converting."""
    from .validation.runner import DataBinding, apply_keys, apply_nullability, key_findings, nullability_findings
    if not (getattr(args, "sqlite", None) or getattr(args, "csv_dir", None) or wb.packaged_files):
        return None
    binding = DataBinding(args.sqlite, args.csv_dir, packaged=wb.packaged_files)
    found = nullability_findings(wb, binding)
    if apply_nullability(wb, found):
        print("Data profiling: treating as nullable (metadata said NOT NULL): " +
              ", ".join(f"{f['column']} ({f['nulls']} NULLs)" for f in found))
    mm = apply_keys(wb, key_findings(wb, binding))
    if mm:
        print("Data profiling: many-to-many relationships (key not unique on either side): " + ", ".join(mm))
    return binding                      # reused, so the source files are read once


def _convert(args):
    from .converter import convert
    from .parser import read_workbook
    from .pbip.writer import write_pbip
    from .report import conversion_json, dax_mapping_csv, migration_report_html, validation_report_html
    from .validation.runner import DataBinding, validate
    wb = read_workbook(args.workbook)
    binding = _profile(wb, args)
    res = convert(wb, args.joins)
    os.makedirs(args.out, exist_ok=True)
    write_pbip(res, args.out)
    rep = None
    if args.sqlite or args.csv_dir or args.validate:
        rep = validate(res, binding or DataBinding(args.sqlite, args.csv_dir, packaged=wb.packaged_files),
                       today=_today(args)).to_dict()
    from .ir import build_ir, lineage_csv
    from .validation.gates import results_csv, verdict
    if rep:
        rep["verdict"] = verdict(rep["gates"])
    files = {"MIGRATION_REPORT.html": migration_report_html(res, rep), "DAX_MAPPING.csv": dax_mapping_csv(res),
             "migration_report.json": json.dumps({**conversion_json(res), "validation": rep}, indent=2, default=str),
             "lineage.csv": lineage_csv(res, rep), "ir.json": json.dumps(build_ir(res, rep), indent=2, default=str),
             ".gitignore": "*.pbix\n.pbi/localSettings.json\n.pbi/cache.abf\n"}
    from .assessment import (EstimateSettings, assess, assessment_csv, assessment_html, deployment_checklist,
                             remediation_csv, remediation_rows)
    try:
        a = assess(res, _settings(args))
    except ValueError as e:
        a = None
        print(f"Assessment skipped: {e}", file=sys.stderr)
    if a:
        files.update({"ASSESSMENT.html": assessment_html(a), "assessment.json": json.dumps(a, indent=2, default=str),
                      "assessment.csv": assessment_csv(a),
                      "remediation_worklist.csv": remediation_csv(remediation_rows(res, a, rep)),
                      "DEPLOYMENT_CHECKLIST.md": deployment_checklist(res, rep)})
    if rep:
        files["VALIDATION_REPORT.html"] = validation_report_html(rep)
        files["validation.json"] = json.dumps(rep, indent=2, default=str)
        files["validation_results.csv"] = results_csv(rep)
    for name, text in files.items():
        with open(os.path.join(args.out, name), "w", encoding="utf-8", newline="") as f:
            f.write(text)
    st = res.stats
    print(f"Converted {wb.name}: {st['tables']} tables, {st['measures']} measures, {st['calc_columns']} calculated "
          f"columns, {st['pages']} pages, {st['visuals']} visuals -> {args.out}")
    if rep:
        print("Validation:", rep["summary"])
        print("Gates:", ", ".join(f"{g['gate']} {g['name']}={g['status']}" for g in rep["gates"]))
        print("Verdict:", rep["verdict"])
        return 0 if rep["summary"]["overall"] != "FAIL" else 2
    return 0


def _settings(args):
    from .assessment import EstimateSettings
    s = EstimateSettings()
    for k in ("validation_overhead", "pm_overhead", "sprint_weeks", "capacity_per_sprint", "hourly_rate", "currency"):
        v = getattr(args, k, None)
        if v is not None:
            setattr(s, k, v)
    return s


def _workbook_paths(paths):
    out = []
    for p in paths:
        if os.path.isdir(p):
            for root, _, names in os.walk(p):
                out += [os.path.join(root, n) for n in sorted(names) if n.lower().endswith((".twb", ".twbx"))]
        else:
            out.append(p)
    return sorted(dict.fromkeys(out))


def _assess(args):
    """Portability assessment of one or many workbooks, without writing a PBIP."""
    from .assessment import assess, assessment_csv, assessment_html, portfolio, portfolio_csv, portfolio_html
    from .converter import convert
    from .parser import read_workbook
    st = _settings(args)
    os.makedirs(args.out, exist_ok=True)
    results, failed = [], []
    for path in _workbook_paths(args.workbooks):
        try:
            a = assess(convert(read_workbook(path)), st)
        except Exception as e:  # one unreadable workbook must not stop a portfolio run
            failed.append((path, str(e)))
            print(f"FAILED {path}: {e}", file=sys.stderr)
            continue
        results.append(a)
        base = os.path.join(args.out, a["workbook"])
        for ext, text in (("html", assessment_html(a)), ("json", json.dumps(a, indent=2, default=str)),
                          ("csv", assessment_csv(a))):
            with open(f"{base}.assessment.{ext}", "w", encoding="utf-8", newline="") as f:
                f.write(text)
        print(f"{a['workbook']}: {a['counts']['Direct']} direct / {a['counts']['Partial']} partial / "
              f"{a['counts']['Redesign']} redesign, {a['complexity']}, {a['hours']['total']:g} h"
              + (f", {st.currency} {a['cost']:,.0f}" if "cost" in a else ""))
    if not results:
        return 1
    pf = portfolio(results, st)
    pf["failed"] = [{"file": p, "error": e} for p, e in failed]
    for name, text in (("PORTFOLIO.html", portfolio_html(pf)), ("portfolio.csv", portfolio_csv(pf)),
                       ("portfolio.json", json.dumps(pf, indent=2, default=str))):
        with open(os.path.join(args.out, name), "w", encoding="utf-8", newline="") as f:
            f.write(text)
    print(f"Portfolio: {pf['workbooks']} workbook(s), {pf['hours']:g} h, {pf['sprints']} sprint(s) of "
          f"{st.sprint_weeks} weeks" + (f", {st.currency} {pf['cost']:,.0f}" if "cost" in pf else "") + f" -> {args.out}")
    return 0 if not failed else 3


def _estimate_args(p):
    g = p.add_argument_group("estimates")
    g.add_argument("--rate", dest="hourly_rate", type=float, help="hourly rate; adds a cost estimate")
    g.add_argument("--currency", help="currency label for the cost (default USD)")
    g.add_argument("--capacity", dest="capacity_per_sprint", type=float, help="team hours per sprint (default 60)")
    g.add_argument("--sprint-weeks", type=int, help="weeks per sprint (default 2)")
    g.add_argument("--validation-overhead", type=float, help="share of build hours for validation/UAT (default 0.2)")
    g.add_argument("--pm-overhead", type=float, help="share for project management (default 0.1)")


def _validate(args):
    from .converter import convert
    from .parser import read_workbook
    from .report import validation_report_html
    from .validation.runner import DataBinding, validate
    wb = read_workbook(args.workbook)
    binding = _profile(wb, args)
    res = convert(wb, args.joins)
    rep = validate(res, binding or DataBinding(args.sqlite, args.csv_dir, packaged=wb.packaged_files),
                   today=_today(args),
                   abs_tol=args.abs_tol, rel_tol=args.rel_tol).to_dict()
    for c in rep["checks"]:
        print(f"{c['status']:5} {c['layer']:12} {c['name']} | {c['detail']}")
    print(rep["summary"])
    if args.html:
        with open(args.html, "w", encoding="utf-8") as f:
            f.write(validation_report_html(rep))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(rep, f, indent=2, default=str)
    return 0 if rep["summary"]["overall"] != "FAIL" else 2


def translate_formula(formula: str):
    from .catalog import DemoResolver
    from .formula.ast import LOD, TABLE_CALCS, is_aggregate
    from .formula.dax import DaxTranslator
    from .formula.parser import parse_formula
    ast = parse_formula(formula)
    r = DemoResolver()
    tr = DaxTranslator(r)
    if isinstance(ast, LOD) and ast.kind in ("INCLUDE", "EXCLUDE"):
        return tr.lod_measure(ast, "sum")
    agg = is_aggregate(ast, r.calc) or any(getattr(n, "name", "") in TABLE_CALCS for n in ast.walk())
    return tr.translate(ast, "agg" if agg else "row", addressing=[("Products", "Category")])


def _translate(args):
    res = translate_formula(args.formula)
    print(res.expression)
    for w in res.warnings:
        print("  note:", w, file=sys.stderr)
    return 0


def _compare(args):
    from .validation.compare import compare_exports
    t = pd.read_csv(args.tableau, dtype=str, keep_default_na=False)
    p = pd.read_csv(args.powerbi, dtype=str, keep_default_na=False)
    out = compare_exports(t, p, args.keys.split(",") if args.keys else None, None, args.abs_tol)
    print(json.dumps(out["summary"], indent=2))
    print("Status:", out["status"])
    return 0 if out["status"] != "FAIL" else 2


def _live(args):
    """Compare the published Tableau views with the published Power BI dataset (read-only)."""
    from .converter import convert
    from .parser import read_workbook
    from .validation.live import PowerBIClient, TableauServerClient, live_validate
    secret = os.environ.get(args.pat_secret_env)
    token = os.environ.get(args.pbi_token_env)
    if not secret or not token:
        print(f"Set the environment variables {args.pat_secret_env} (Tableau PAT secret) and "
              f"{args.pbi_token_env} (Azure AD access token for the Power BI REST API).", file=sys.stderr)
        return 2
    res = convert(read_workbook(args.workbook))
    tab = TableauServerClient(args.tableau_server, args.site, args.pat_name, secret, args.api_version).sign_in()
    try:
        out = live_validate(res, tab, PowerBIClient(token), args.dataset, args.workspace, abs_tol=args.abs_tol)
    finally:
        tab.sign_out()
    for r in out:
        s = r.get("summary", {})
        print(f"{r['status']:5} {r['worksheet']} | {s.get('matched_cells', '-')}/{s.get('total_cells', '-')} cells "
              f"{r.get('detail', '')}")
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2, default=str)
    return 0 if all(r["status"] == "PASS" for r in out) else 2


def _serve(args):
    from .web.app import main as serve
    serve(args.host, args.port)
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="tableau2pbi", description="Tableau to Power BI migration toolkit")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("convert", help="convert a .twb/.twbx into a PBIP project")
    c.add_argument("workbook")
    c.add_argument("-o", "--out", default="out")
    c.add_argument("--joins", choices=["flatten", "star"], default="flatten")
    c.add_argument("--sqlite")
    c.add_argument("--csv-dir")
    c.add_argument("--validate", action="store_true", help="validate using data packaged in the .twbx")
    c.add_argument("--as-of", help="'today' for relative date filters (YYYY-MM-DD)")
    _estimate_args(c)
    c.set_defaults(fn=_convert)
    a = sub.add_parser("assess", help="portability assessment, effort, timeline and sprint plan (no PBIP)")
    a.add_argument("workbooks", nargs="+", help=".twb/.twbx files or folders")
    a.add_argument("-o", "--out", default="assessment")
    _estimate_args(a)
    a.set_defaults(fn=_assess)
    v = sub.add_parser("validate", help="validate numbers between Tableau and the converted model")
    v.add_argument("workbook")
    v.add_argument("--sqlite")
    v.add_argument("--csv-dir")
    v.add_argument("--joins", choices=["flatten", "star"], default="flatten")
    v.add_argument("--as-of")
    v.add_argument("--abs-tol", type=float, default=0.01)
    v.add_argument("--rel-tol", type=float, default=1e-6)
    v.add_argument("--html")
    v.add_argument("--json")
    v.set_defaults(fn=_validate)
    t = sub.add_parser("translate", help="translate a Tableau formula to DAX")
    t.add_argument("formula")
    t.set_defaults(fn=_translate)
    k = sub.add_parser("compare", help="compare a Tableau export with a Power BI export")
    k.add_argument("tableau")
    k.add_argument("powerbi")
    k.add_argument("--keys")
    k.add_argument("--abs-tol", type=float, default=0.01)
    k.set_defaults(fn=_compare)
    lv = sub.add_parser("live", help="compare published Tableau views with the published Power BI dataset")
    lv.add_argument("workbook")
    lv.add_argument("--tableau-server", required=True, help="e.g. https://tableau.contoso.com")
    lv.add_argument("--site", default="", help="Tableau site content URL ('' for Default)")
    lv.add_argument("--pat-name", required=True, help="Tableau personal access token name")
    lv.add_argument("--pat-secret-env", default="TABLEAU_PAT_SECRET", help="env var holding the PAT secret")
    lv.add_argument("--pbi-token-env", default="POWERBI_TOKEN", help="env var holding the Power BI access token")
    lv.add_argument("--dataset", required=True, help="Power BI dataset (semantic model) id")
    lv.add_argument("--workspace", help="Power BI workspace (group) id")
    lv.add_argument("--api-version", default="3.22")
    lv.add_argument("--abs-tol", type=float, default=0.01)
    lv.add_argument("--json")
    lv.set_defaults(fn=_live)
    s = sub.add_parser("serve", help="start the web UI")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8000)
    s.set_defaults(fn=_serve)
    args = ap.parse_args(argv)
    return args.fn(args)
