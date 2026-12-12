"""Portability assessment, effort/timeline/cost estimates, sprint plans, remediation worklists,
AI (Copilot) readiness and a deployment checklist.

Everything is derived from the parsed workbook and the deterministic conversion. Nothing is guessed:

* every artefact gets a migration readiness: Direct (converted by a rule, PASS), Partial (converted
  but needs review, REVIEW) or Redesign (no faithful Power BI equivalent, UNSUPPORTED or no native visual);
* hours come from an explicit, editable effort model (hours per artefact per readiness level) plus
  overheads for validation/UAT and project management. The model is printed in every report, so the
  estimate can be challenged and re-run with other numbers;
* sprints are two-week (configurable) buckets filled to the team's capacity, easiest workbooks first.

No deployment is performed: the deployment checklist lists what a person must do to publish.
"""
from __future__ import annotations

import csv
import html
import io
import math
from dataclasses import asdict, dataclass, field

from .converter import ConversionResult
from .formula.ast import LOD, TABLE_CALCS, Func, contains
from .formula.parser import FormulaError, parse_formula
from .ir import SUPPORTED_CONNECTORS

LEVELS = ("Direct", "Partial", "Redesign")

# hours per artefact for (Direct, Partial, Redesign). Direct still costs review/validation time.
DEFAULT_EFFORT = {
    "Data sources": (1.0, 3.0, 8.0),
    "Tables": (0.25, 1.0, 3.0),
    "Relationships": (0.25, 1.0, 3.0),
    "Row-level calculations": (0.1, 0.75, 2.0),
    "Aggregate calculations": (0.1, 0.75, 2.0),
    "LOD expressions": (0.25, 1.5, 4.0),
    "Table calculations": (0.25, 1.5, 4.0),
    "Groups, bins and sets": (0.1, 0.5, 2.0),
    "Parameters": (0.25, 1.0, 2.0),
    "Filters": (0.05, 0.5, 1.5),
    "Visuals": (0.25, 1.0, 3.0),
    "Dashboards": (0.5, 2.0, 6.0),
    "Actions": (0.25, 1.0, 2.0),
    "Security (RLS)": (1.0, 2.0, 6.0),
    "Unknown XML nodes": (0.0, 0.5, 0.5),
}

# Tableau constructs with no native Power BI visual, with the AppSource visual usually used instead
CUSTOM_VISUALS = {
    "gantt bar": "Gantt (AppSource) or a deneb/Vega-Lite visual",
    "ganttbar": "Gantt (AppSource) or a deneb/Vega-Lite visual",
    "polygon": "Shape map / Azure Maps, or a deneb/Vega-Lite visual",
    "density": "Azure Maps heat map layer",
}


@dataclass
class EstimateSettings:
    effort: dict = field(default_factory=lambda: dict(DEFAULT_EFFORT))
    validation_overhead: float = 0.20      # number validation + UAT, share of build hours
    pm_overhead: float = 0.10              # project management / coordination
    sprint_weeks: int = 2
    capacity_per_sprint: float = 60.0      # productive hours per sprint for the team
    hourly_rate: float | None = None       # cost only when a rate is given
    currency: str = "USD"


@dataclass
class Item:
    category: str
    name: str
    readiness: str                          # Direct | Partial | Redesign
    reason: str = ""
    action: str = ""
    hours: float = 0.0


def _level(classification: str) -> str:
    return {"PASS": "Direct", "REVIEW": "Partial"}.get(classification, "Redesign")


def _calc_category(m) -> str:
    if m.kind in ("group", "bin", "set"):
        return "Groups, bins and sets"
    if m.kind == "parameter":
        return "Parameters"
    if m.kind == "rls-role":
        return "Security (RLS)"
    try:
        ast = parse_formula(m.tableau_formula) if m.tableau_formula else None
    except FormulaError:
        ast = None
    if ast is not None and contains(ast, lambda n: isinstance(n, LOD)):
        return "LOD expressions"
    if ast is not None and contains(ast, lambda n: isinstance(n, Func) and n.name in TABLE_CALCS):
        return "Table calculations"
    return "Row-level calculations" if m.kind == "column" else "Aggregate calculations"


def assess_items(res: ConversionResult) -> list:
    """One readiness item per migratable artefact of the workbook."""
    wb = res.workbook
    items: list[Item] = []
    add = lambda *a: items.append(Item(*a))  # noqa: E731
    ds_issue = {i["object"] for i in res.issues if i["severity"] in ("warning", "error") and i["area"] in
                ("Data source", "Power Query")}
    for ds in wb.datasources:
        name = ds.caption or ds.name
        unsupported = [c.cls for c in ds.connections if c.cls not in SUPPORTED_CONNECTORS
                       and c.cls not in ("hyper", "dataengine", "federated")]
        if unsupported:
            add("Data sources", name, "Redesign", f"connector {', '.join(sorted(set(unsupported)))} has no direct "
                "Power Query mapping (generic ODBC emitted)", "Rebuild the source query with the right connector")
        elif ds.is_extract or name in ds_issue or any(c.cls in ("excel-direct", "textscan") for c in ds.connections):
            add("Data sources", name, "Partial", "extract, file path or connection settings to confirm",
                "Point the Power Query parameters at the live source and set credentials")
        else:
            add("Data sources", name, "Direct", "connector mapped to Power Query")
        for t in ds.tables:
            if t.relation.type == "text" or t.relation.sql:
                add("Tables", t.name, "Partial", "custom SQL", "Review the native query and its folding")
            else:
                add("Tables", t.name, "Direct", "table import")
        if ds.model_style == "relationships":
            for r in ds.relationships:
                mm = r.left_unique is False and r.right_unique is False
                add("Relationships", f"{r.left_table} - {r.right_table}", "Partial" if mm else "Direct",
                    "many-to-many (key not unique on either side)" if mm else "single-key relationship",
                    "Confirm the bridge or filter direction" if mm else "")
    for m in res.calc_mappings:
        if m.kind in ("base-measure", "date-part") or " (compute using " in m.tableau_name:
            continue
        lvl = _level(m.classification)
        reason = "; ".join(m.warnings[:2]) or ("rule-based DAX" if lvl == "Direct" else m.status)
        action = {"Direct": "", "Partial": "Review the DAX and prove the numbers",
                  "Redesign": "Rewrite in DAX or remodel (AI suggestion available, reviewed)"}[lvl]
        if m.kind == "rls-role":
            action = "Assign role members and test with real identities"
        add(_calc_category(m), m.tableau_name, lvl, reason, action)
    for ws in wb.worksheets:
        v = res.worksheet_visuals.get(ws.name)
        mark = (ws.mark or "").lower()
        notes = v.notes if v else []
        if mark in CUSTOM_VISUALS:
            add("Visuals", ws.name, "Redesign", f"mark '{ws.mark}' has no native visual (shown as {v.visual_type if v else '?'})",
                f"Use {CUSTOM_VISUALS[mark]}")
        elif len({r.datasource for r in ws.all_fields()} - {"Parameters"}) > 1:
            add("Visuals", ws.name, "Redesign", "data blend across data sources", "Model the relationship in Power BI")
        elif notes:
            add("Visuals", ws.name, "Partial", "; ".join(notes), "Adjust formatting / axes in Power BI")
        else:
            add("Visuals", ws.name, "Direct", f"{ws.mark} -> {v.visual_type if v else '?'}")
        for f in ws.filters:
            label = f"{ws.name}: {f.field.field.strip('[]')} ({f.kind})"
            if f.is_context or f.kind in ("condition", "top", "topn"):
                lvl, why = "Partial", "context / condition / Top N filter semantics"
            else:
                lvl, why = "Direct", "visual filter"
            add("Filters", label, lvl, why, "" if lvl == "Direct" else "Check filter order of operations")
    for d in wb.dashboards:
        kinds = {z.type for z in d.zones}
        if kinds & {"web", "extension"}:
            add("Dashboards", d.name, "Redesign", "web page / extension zone", "Rebuild with a Power BI visual or link")
        elif kinds & {"bitmap", "image", "button"}:
            add("Dashboards", d.name, "Partial", "images / buttons to re-create", "Add images and navigation buttons")
        else:
            add("Dashboards", d.name, "Direct", "report page with the same layout")
    for a in wb.actions:
        if a.type in ("filter", "highlight"):
            add("Actions", a.name, "Direct", f"{a.type} action -> cross-filter/highlight")
        elif a.type == "set":
            add("Actions", a.name, "Redesign", "set action", "Use field parameters or bookmarks")
        else:
            add("Actions", a.name, "Partial", f"{a.type} action", "Use drillthrough, bookmarks or a URL column")
    roles = {m.tableau_name for m in res.calc_mappings if m.kind == "rls-role"}
    for f in wb.security_findings:
        nm = f.get("calculation") or "?"
        if nm not in roles:
            add("Security (RLS)", nm, "Partial", f"user function used as a {f.get('applied_as', 'calculation')}",
                "Confirm the RLS design (converted as a measure, not a role)")
    by_tag: dict = {}
    for u in wb.unknown_nodes:                  # one review item per kind of node, not per occurrence
        by_tag.setdefault(u.get("tag") or "?", []).append(u.get("path") or "")
    for tag, paths in sorted(by_tag.items()):
        add("Unknown XML nodes", f"<{tag}> x{len(paths)}", "Partial",
            f"XML node the parser does not model (preserved), e.g. {paths[0]}",
            "Check whether it affects the report")
    return items


def estimate(items: list, settings: EstimateSettings | None = None) -> dict:
    s = settings or EstimateSettings()
    cats: dict = {}
    for it in items:
        eff = s.effort.get(it.category, (0.25, 1.0, 3.0))
        it.hours = eff[LEVELS.index(it.readiness)]
        c = cats.setdefault(it.category, {"category": it.category, "Direct": 0, "Partial": 0, "Redesign": 0,
                                          "hours": 0.0})
        c[it.readiness] += 1
        c["hours"] += it.hours
    build = sum(c["hours"] for c in cats.values())
    validation = build * s.validation_overhead
    pm = (build + validation) * s.pm_overhead
    total = build + validation + pm
    n = len(items)
    counts = {lv: sum(1 for i in items if i.readiness == lv) for lv in LEVELS}
    portability = round(100 * (counts["Direct"] + 0.5 * counts["Partial"]) / n) if n else 100
    tier = "Low" if total < 16 else "Medium" if total < 40 else "High" if total < 100 else "Very high"
    if counts["Redesign"] == 0 and counts["Partial"] <= 0.2 * max(n, 1):
        approach = "Lift and shift: convert, validate the numbers, sign off"
    elif counts["Redesign"] == 0:
        approach = "Convert and review: automated build, then review the Partial items"
    else:
        approach = "Convert and redesign: automated build plus redesign of the listed items"
    sprints = max(1, math.ceil(total / s.capacity_per_sprint)) if total else 0
    out = {
        "items": len(items), "counts": counts, "portability_pct": portability, "complexity": tier,
        "approach": approach,
        "categories": [{**c, "hours": round(c["hours"], 2)} for c in
                       sorted(cats.values(), key=lambda c: list(DEFAULT_EFFORT).index(c["category"])
                              if c["category"] in DEFAULT_EFFORT else 99)],
        "hours": {"build": round(build, 1), "validation_uat": round(validation, 1),
                  "project_management": round(pm, 1), "total": round(total, 1)},
        "sprints": sprints, "weeks": sprints * s.sprint_weeks,
        "settings": {"validation_overhead": s.validation_overhead, "pm_overhead": s.pm_overhead,
                     "sprint_weeks": s.sprint_weeks, "capacity_per_sprint": s.capacity_per_sprint,
                     "hourly_rate": s.hourly_rate, "currency": s.currency,
                     "effort": {k: list(v) for k, v in s.effort.items()}},
    }
    if s.hourly_rate:
        out["cost"] = round(round(total, 1) * s.hourly_rate, 2)
    return out


def assess(res: ConversionResult, settings: EstimateSettings | None = None) -> dict:
    if not res.workbook.datasources and not res.workbook.worksheets:
        raise ValueError("not a Tableau workbook: no data sources or worksheets found")
    items = assess_items(res)
    est = estimate(items, settings)
    return {"workbook": res.workbook.name, **est, "detail": [asdict(i) for i in items],
            "ai_readiness": ai_readiness(res)}


# --------------------------------------------------------------- portfolio --
def sprint_plan(assessments: list, settings: EstimateSettings | None = None) -> list:
    """Fill sprints to capacity, quick wins first; a large workbook spans several sprints."""
    s = settings or EstimateSettings()
    cap = s.capacity_per_sprint
    sprints: list = []
    cur = {"sprint": 1, "hours": 0.0, "work": []}
    for a in sorted(assessments, key=lambda a: (a["hours"]["total"], a["workbook"])):
        left = a["hours"]["total"]
        while left > 1e-9:
            room = cap - cur["hours"]
            if room < 0.05:
                sprints.append(cur)
                cur = {"sprint": cur["sprint"] + 1, "hours": 0.0, "work": []}
                room = cap
            take = left if left - room < 0.05 else room
            whole = a["hours"]["total"]
            cur["work"].append({"workbook": a["workbook"], "hours": round(take, 1),
                                "part": "complete" if take == left == whole else
                                ("finish" if take == left else ("start" if left == whole else "continue"))})
            cur["hours"] += take
            left -= take
    if cur["work"]:
        sprints.append(cur)
    for sp in sprints:
        sp["hours"] = round(sp["hours"], 1)
        sp["weeks"] = f"{(sp['sprint'] - 1) * s.sprint_weeks + 1}-{sp['sprint'] * s.sprint_weeks}"
    return sprints


def portfolio(assessments: list, settings: EstimateSettings | None = None) -> dict:
    s = settings or EstimateSettings()
    total = sum(a["hours"]["total"] for a in assessments)
    counts = {lv: sum(a["counts"][lv] for a in assessments) for lv in LEVELS}
    out = {"workbooks": len(assessments), "counts": counts, "hours": round(total, 1),
           "complexity": {t: sum(1 for a in assessments if a["complexity"] == t)
                          for t in ("Low", "Medium", "High", "Very high")},
           "plan": sprint_plan(assessments, s), "settings": assessments[0]["settings"] if assessments else {},
           "rows": [{"workbook": a["workbook"], "items": a["items"], **a["counts"],
                     "portability_pct": a["portability_pct"], "complexity": a["complexity"],
                     "hours": a["hours"]["total"], "approach": a["approach"]} for a in assessments]}
    out["sprints"] = len(out["plan"])
    out["weeks"] = out["sprints"] * s.sprint_weeks
    if s.hourly_rate:
        out["cost"] = round(round(total, 1) * s.hourly_rate, 2)
    return out


# ----------------------------------------------------------- AI readiness --
def ai_readiness(res: ConversionResult) -> dict:
    """Description coverage of the semantic model (what Power BI Copilot / Q&A reads)."""
    tables = [t for t in res.model.tables if t.kind in ("fact", "dim", "single", "measures", "parameter")]
    cols = [(t.name, c) for t in tables for c in t.columns if not c.hidden]
    meas = [(t.name, m) for t in tables for m in t.measures]
    missing = [{"table": tn, "object": c.name, "type": "column"} for tn, c in cols if not c.description]
    missing += [{"table": tn, "object": m.name, "type": "measure"} for tn, m in meas if not m.description]

    def pct(lst):
        return round(100 * sum(1 for _, o in lst if o.description) / len(lst)) if lst else 100
    return {"columns_pct": pct(cols), "measures_pct": pct(meas),
            "overall_pct": pct(cols + meas), "missing": missing,
            "note": "Measure and calculated-column descriptions are generated from the Tableau formula; "
                    "add business descriptions for source columns before enabling Copilot."}


# ------------------------------------------------------ remediation list --
def remediation_rows(res: ConversionResult, assessment: dict, validation: dict | None = None) -> list:
    rows = []
    for d in assessment["detail"]:
        if d["readiness"] == "Direct":
            continue
        rows.append({"category": d["category"], "severity": "high" if d["readiness"] == "Redesign" else "medium",
                     "object": d["name"], "finding": d["reason"], "action": d["action"],
                     "estimated_hours": d["hours"], "source": "assessment"})
    for i in res.issues:
        if i["severity"] in ("error", "warning"):
            rows.append({"category": i["area"], "severity": "high" if i["severity"] == "error" else "medium",
                         "object": i["object"], "finding": i["message"], "action": "Resolve before sign-off",
                         "estimated_hours": "", "source": "conversion"})
    for c in (validation or {}).get("checks", []):
        if c["status"] in ("FAIL", "ERROR", "PENDING"):
            rows.append({"category": f"Validation: {c.get('layer', '')}",
                         "severity": "high" if c["status"] != "PENDING" else "low", "object": c["name"],
                         "finding": c.get("detail", c["status"]) if isinstance(c.get("detail"), str) else c["status"],
                         "action": "Human check" if c["status"] == "PENDING" else "Fix and re-validate",
                         "estimated_hours": "", "source": "validation"})
    order = {"high": 0, "medium": 1, "low": 2}
    rows.sort(key=lambda r: order[r["severity"]])
    for n, r in enumerate(rows, 1):
        r.update({"id": f"R{n:03d}", "workbook": res.workbook.name, "status": "OPEN", "owner": ""})
    return rows


WORKLIST_COLUMNS = ["id", "workbook", "severity", "category", "object", "finding", "action", "estimated_hours",
                    "source", "owner", "status"]


def _csv(rows, cols):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: r.get(k, "") for k in cols})
    return buf.getvalue()


def remediation_csv(rows: list) -> str:
    return _csv(rows, WORKLIST_COLUMNS)


def assessment_csv(assessment: dict) -> str:
    rows = [{"workbook": assessment["workbook"], **d} for d in assessment["detail"]]
    return _csv(rows, ["workbook", "category", "name", "readiness", "reason", "action", "hours"])


def portfolio_csv(pf: dict) -> str:
    return _csv(pf["rows"], ["workbook", "items", "Direct", "Partial", "Redesign", "portability_pct",
                             "complexity", "hours", "approach"])


# --------------------------------------------------- deployment checklist --
def deployment_checklist(res: ConversionResult, validation: dict | None = None) -> str:
    """Markdown checklist for the person who publishes. The tool itself never publishes."""
    wb = res.workbook
    L = [f"# Deployment checklist: {wb.name}", "",
         "This tool does not publish. A person publishes after the gates below pass.", "",
         "## 1. Before publishing"]
    gates = (validation or {}).get("gates") or []
    if gates:
        for g in gates:
            L.append(f"- [{'x' if g['status'] == 'PASS' else ' '}] Gate {g['gate']} {g['name']}: {g['status']}")
    else:
        L.append("- [ ] Run validation (`python -m tableau2pbi validate ...`): gates have not run")
    L += ["- [ ] Open the .pbip in Power BI Desktop, refresh, and check there are no load errors",
          "- [ ] Resolve the high-severity items in remediation_worklist.csv", "",
          "## 2. Data sources and credentials"]
    params = [n for n, _, _ in res.model.expressions]
    for p in params:
        L.append(f"- [ ] Set Power Query parameter `{p}` for the target environment")
    for ds in wb.datasources:
        for c in ds.connections:
            where = c.server or c.filename or c.dbname or ""
            onprem = c.cls in ("sqlserver", "oracle", "teradata", "postgres", "mysql", "excel-direct", "textscan")
            L.append(f"- [ ] {ds.caption or ds.name}: {c.cls} `{where}` set credentials in the service"
                     + ("; needs an on-premises data gateway if not reachable from the cloud" if onprem else ""))
    L += ["", "## 3. Publish (manual)",
          "- [ ] Power BI Desktop > Publish to the target workspace, or",
          "- [ ] commit the PBIP folder to the Git repository connected to the Fabric workspace and sync it",
          "- [ ] Configure the scheduled refresh (match the Tableau extract schedule if there was one)", "",
          "## 4. Security"]
    if res.model.roles:
        for r in res.model.roles:
            L.append(f"- [ ] Role `{r.name}`: add members/groups in the service and test with View as role "
                     "and real accounts")
    else:
        L.append("- [ ] No RLS roles: confirm the workspace and app audience")
    L += ["- [ ] Share through a Power BI app or workspace access (not 'Publish to web')", "",
          "## 5. After publishing",
          "- [ ] Compare the published numbers with Tableau (`python -m tableau2pbi live ...` is read-only)",
          "- [ ] Business owner sign-off (Gate 5)",
          "- [ ] Plan the Tableau workbook retirement with its owner", ""]
    return "\n".join(L)


# ------------------------------------------------------------------- HTML --
def _style():
    from .report import CSS
    return CSS + """
.Direct{background:var(--pass-bg);color:var(--pass)}.Partial{background:var(--warn-bg);color:var(--warn)}
.Redesign{background:var(--fail-bg);color:var(--fail)}.bar{display:flex;height:12px;border-radius:6px;overflow:hidden;
background:var(--line);margin:6px 0}.bar span{display:block}.bD{background:var(--pass)}.bP{background:var(--warn)}.bR{background:var(--fail)}
td.n{text-align:right;font-variant-numeric:tabular-nums}"""


def _bar(c):
    n = sum(c[lv] for lv in LEVELS) or 1
    return ("<div class='bar' role='img' aria-label='" + ", ".join(f"{c[lv]} {lv}" for lv in LEVELS) + "'>" +
            "".join(f"<span class='b{lv[0]}' style='width:{100 * c[lv] / n:.1f}%'></span>" for lv in LEVELS) + "</div>")


def _money(v, cur):
    return f"{cur} {v:,.0f}"


def _settings_html(st):
    e = html.escape
    rows = "".join(f"<tr><td>{e(k)}</td>" + "".join(f"<td class='n'>{h:g}</td>" for h in v) + "</tr>"
                   for k, v in st["effort"].items())
    return (f"<h2>Effort model</h2><p class='muted'>Hours per artefact. Overheads: validation and UAT "
            f"{st['validation_overhead']:.0%} of build, project management {st['pm_overhead']:.0%}. Sprint: "
            f"{st['sprint_weeks']} weeks, {st['capacity_per_sprint']:g} productive hours. Edit these with the CLI "
            f"options to re-estimate.</p><table><tr><th>Artefact</th><th>Direct</th><th>Partial</th><th>Redesign</th></tr>"
            f"{rows}</table>")


def assessment_html(a: dict) -> str:
    e = html.escape
    st = a["settings"]
    out = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,"
           f"initial-scale=1'><title>Migration assessment</title><style>{_style()}</style></head><body><main>",
           f"<h1>Migration assessment: {e(a['workbook'])}</h1>",
           f"<div class='muted'>{e(a['approach'])}</div><div class='cards'>"]
    cards = [("Artefacts", a["items"]), ("Direct", a["counts"]["Direct"]), ("Partial", a["counts"]["Partial"]),
             ("Redesign", a["counts"]["Redesign"]), ("Portability", f"{a['portability_pct']}%"),
             ("Complexity", a["complexity"]), ("Estimate", f"{a['hours']['total']:g} h"),
             ("Timeline", f"{a['sprints']} sprint(s) / {a['weeks']} wk")]
    if "cost" in a:
        cards.append(("Cost", _money(a["cost"], st["currency"])))
    out += [f"<div class='card'><span class='muted'>{k}</span><b>{e(str(v))}</b></div>" for k, v in cards]
    out.append("</div><h2>Migration readiness by artefact</h2><div class='wrap'><table><tr><th>Artefact</th>"
               "<th>Direct</th><th>Partial</th><th>Redesign</th><th>Mix</th><th>Hours</th></tr>")
    for c in a["categories"]:
        out.append(f"<tr><td>{e(c['category'])}</td><td class='n'>{c['Direct']}</td><td class='n'>{c['Partial']}</td>"
                   f"<td class='n'>{c['Redesign']}</td><td style='min-width:120px'>{_bar(c)}</td>"
                   f"<td class='n'>{c['hours']:g}</td></tr>")
    h = a["hours"]
    out.append(f"<tr><td colspan='5'>Build</td><td class='n'>{h['build']:g}</td></tr>"
               f"<tr><td colspan='5'>Validation and UAT</td><td class='n'>{h['validation_uat']:g}</td></tr>"
               f"<tr><td colspan='5'>Project management</td><td class='n'>{h['project_management']:g}</td></tr>"
               f"<tr><td colspan='5'><b>Total</b></td><td class='n'><b>{h['total']:g}</b></td></tr></table></div>")
    out.append("<h2>Items needing work</h2><div class='wrap'><table><tr><th>Artefact</th><th>Name</th><th>Readiness</th>"
               "<th>Why</th><th>Action</th><th>Hours</th></tr>")
    for d in a["detail"]:
        if d["readiness"] != "Direct":
            out.append(f"<tr><td>{e(d['category'])}</td><td>{e(d['name'])}</td><td><span class='pill {d['readiness']}'>"
                       f"{d['readiness']}</span></td><td>{e(d['reason'])}</td><td>{e(d['action'])}</td>"
                       f"<td class='n'>{d['hours']:g}</td></tr>")
    ai = a["ai_readiness"]
    out.append(f"</table></div><h2>Copilot readiness</h2><p>Description coverage: {ai['overall_pct']}% overall "
               f"(columns {ai['columns_pct']}%, measures {ai['measures_pct']}%). {e(ai['note'])}</p>")
    out.append(_settings_html(st))
    out.append("</main></body></html>")
    return "".join(out)


def portfolio_html(pf: dict) -> str:
    e = html.escape
    st = pf["settings"]
    out = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,"
           f"initial-scale=1'><title>Portfolio assessment</title><style>{_style()}</style></head><body><main>",
           f"<h1>Portfolio assessment: {pf['workbooks']} workbook(s)</h1><div class='cards'>"]
    cards = [("Workbooks", pf["workbooks"]), ("Direct", pf["counts"]["Direct"]), ("Partial", pf["counts"]["Partial"]),
             ("Redesign", pf["counts"]["Redesign"]), ("Estimate", f"{pf['hours']:g} h"),
             ("Timeline", f"{pf['sprints']} sprint(s) / {pf['weeks']} wk")]
    if "cost" in pf:
        cards.append(("Cost", _money(pf["cost"], st.get("currency", ""))))
    out += [f"<div class='card'><span class='muted'>{k}</span><b>{e(str(v))}</b></div>" for k, v in cards]
    out.append("</div><h2>Workbooks</h2><div class='wrap'><table><tr><th>Workbook</th><th>Direct</th><th>Partial</th>"
               "<th>Redesign</th><th>Mix</th><th>Portability</th><th>Complexity</th><th>Hours</th><th>Approach</th></tr>")
    for r in pf["rows"]:
        out.append(f"<tr><td>{e(r['workbook'])}</td><td class='n'>{r['Direct']}</td><td class='n'>{r['Partial']}</td>"
                   f"<td class='n'>{r['Redesign']}</td><td style='min-width:120px'>{_bar(r)}</td>"
                   f"<td class='n'>{r['portability_pct']}%</td><td>{e(r['complexity'])}</td><td class='n'>{r['hours']:g}</td>"
                   f"<td>{e(r['approach'])}</td></tr>")
    out.append("</table></div><h2>Sprint plan</h2><p class='muted'>Quick wins first; sprints filled to capacity.</p>"
               "<table><tr><th>Sprint</th><th>Weeks</th><th>Work</th><th>Hours</th></tr>")
    for sp in pf["plan"]:
        work = "<br>".join(f"{e(w['workbook'])} <span class='muted'>({w['hours']:g} h, {w['part']})</span>" for w in sp["work"])
        out.append(f"<tr><td>{sp['sprint']}</td><td>{sp['weeks']}</td><td>{work}</td><td class='n'>{sp['hours']:g}</td></tr>")
    out.append("</table>")
    if st:
        out.append(_settings_html(st))
    out.append("</main></body></html>")
    return "".join(out)
