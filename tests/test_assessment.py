"""Portability assessment, estimates, sprint plan, remediation worklist, Copilot readiness, deployment checklist."""
import csv
import io
import json
import os

import pytest
from fastapi.testclient import TestClient

from conftest import DB, SAMPLES
from tableau2pbi.assessment import (DEFAULT_EFFORT, EstimateSettings, Item, assess, deployment_checklist, estimate,
                                    portfolio, remediation_csv, remediation_rows, sprint_plan)
from tableau2pbi.cli import main
from tableau2pbi.converter import convert
from tableau2pbi.model import Action, DashboardZone
from tableau2pbi.parser import read_workbook
from tableau2pbi.pbip.writer import build_files
from tableau2pbi.web.app import app


def _res(name):
    return convert(read_workbook(os.path.join(SAMPLES, name)))


@pytest.fixture(scope="module")
def superstore():
    return _res("Superstore_Sales.twb")


def test_every_calculation_and_sheet_is_assessed(superstore):
    a = assess(superstore)
    names = {(d["category"], d["name"]) for d in a["detail"]}
    for ws in superstore.workbook.worksheets:
        assert ("Visuals", ws.name) in names
    calcs = [m for m in superstore.calc_mappings if m.kind not in ("base-measure", "date-part")
             and " (compute using " not in m.tableau_name]
    assert sum(1 for d in a["detail"] if d["category"] in (
        "Row-level calculations", "Aggregate calculations", "LOD expressions", "Table calculations",
        "Groups, bins and sets", "Parameters", "Security (RLS)")) >= len(calcs)
    assert a["counts"]["Direct"] + a["counts"]["Partial"] + a["counts"]["Redesign"] == a["items"]


def test_readiness_follows_the_classification(superstore):
    a = assess(superstore)
    by_name = {d["name"]: d for d in a["detail"]}
    for m in superstore.calc_mappings:
        if m.tableau_name in by_name and m.kind not in ("base-measure", "date-part", "rls-role"):
            want = {"PASS": "Direct", "REVIEW": "Partial", "UNSUPPORTED": "Redesign"}[m.classification]
            assert by_name[m.tableau_name]["readiness"] == want, m.tableau_name
    assert by_name["Percent of Total Sales"]["category"] == "Table calculations"


def test_redesign_items_are_detected():
    wb = read_workbook(os.path.join(SAMPLES, "Superstore_Sales.twb"))
    wb.worksheets[0].mark = "Gantt Bar"
    wb.dashboards[0].zones.append(DashboardZone(id="99", type="web", name="Intranet"))
    wb.actions.append(Action(name="Highlight segment set", type="set"))
    a = assess(convert(wb))
    red = {(d["category"], d["name"]): d for d in a["detail"] if d["readiness"] == "Redesign"}
    assert ("Visuals", wb.worksheets[0].name) in red
    assert "Gantt" in red[("Visuals", wb.worksheets[0].name)]["action"]
    assert ("Dashboards", wb.dashboards[0].name) in red
    assert ("Actions", "Highlight segment set") in red
    assert a["approach"].startswith("Convert and redesign")


def test_estimate_arithmetic_is_explicit():
    items = [Item("Visuals", "a", "Direct"), Item("Visuals", "b", "Partial"), Item("LOD expressions", "c", "Redesign")]
    s = EstimateSettings(validation_overhead=0.5, pm_overhead=0.1, capacity_per_sprint=2, hourly_rate=100)
    e = estimate(items, s)
    build = DEFAULT_EFFORT["Visuals"][0] + DEFAULT_EFFORT["Visuals"][1] + DEFAULT_EFFORT["LOD expressions"][2]
    total = build * 1.5 * 1.1
    assert e["hours"]["build"] == round(build, 1)
    assert e["hours"]["total"] == round(total, 1)
    assert e["cost"] == round(round(total, 1) * 100, 2)
    assert e["sprints"] == -(-total // 2)
    assert "cost" not in estimate(items, EstimateSettings())         # no rate, no invented cost


def test_sprint_plan_fills_capacity_quick_wins_first():
    def a(name, h):
        return {"workbook": name, "hours": {"total": h}}
    plan = sprint_plan([a("big", 50), a("small", 5), a("mid", 20)], EstimateSettings(capacity_per_sprint=30))
    assert [w["workbook"] for w in plan[0]["work"]] == ["small", "mid", "big"]
    assert all(sp["hours"] <= 30 for sp in plan)
    assert sum(sp["hours"] for sp in plan) == pytest.approx(75)
    assert sum(w["hours"] for sp in plan for w in sp["work"] if w["workbook"] == "big") == pytest.approx(50)
    assert plan[-1]["work"][-1]["part"] == "finish" and plan[0]["weeks"] == "1-2"


def test_portfolio_totals():
    s = EstimateSettings(hourly_rate=10)
    al = [assess(_res(n), s) for n in ("Invoice_Health.twb", "HR_Analytics.twbx")]
    pf = portfolio(al, s)
    assert pf["hours"] == pytest.approx(sum(a["hours"]["total"] for a in al), abs=0.11)
    assert pf["counts"]["Direct"] == sum(a["counts"]["Direct"] for a in al)
    assert pf["cost"] == pytest.approx(pf["hours"] * 10, abs=1.1)


def test_remediation_worklist(superstore):
    a = assess(superstore)
    rows = remediation_rows(superstore, a)
    assert rows and all(r["status"] == "OPEN" for r in rows)
    sev = [r["severity"] for r in rows]
    assert sev == sorted(sev, key=["high", "medium", "low"].index)
    assert {r["object"] for r in rows if r["source"] == "assessment"} == \
        {d["name"] for d in a["detail"] if d["readiness"] != "Direct"}
    parsed = list(csv.DictReader(io.StringIO(remediation_csv(rows))))
    assert parsed[0]["id"] == "R001" and len(parsed) == len(rows)


def test_measure_descriptions_for_copilot(superstore):
    a = assess(superstore)
    assert a["ai_readiness"]["measures_pct"] == 100
    tmdl = build_files(superstore)
    measures = next(v for k, v in tmdl.items() if k.endswith("_Measures.tmdl"))
    assert "/// From Tableau calculation 'Profit Ratio'" in measures


def test_deployment_checklist_never_contains_credentials():
    res = _res("Invoice_Health.twb")
    for ds in res.workbook.datasources:
        for c in ds.connections:
            c.username = "svc_secret_user"
    md = deployment_checklist(res)
    assert "svc_secret_user" not in md
    assert "does not publish" in md and "Manager Security" in md


def test_cli_assess_and_convert_outputs(tmp_path):
    out = tmp_path / "a"
    assert main(["assess", SAMPLES, "-o", str(out), "--rate", "50", "--capacity", "40"]) == 0
    pf = json.loads((out / "portfolio.json").read_text())
    assert pf["workbooks"] == 5 and pf["settings"]["capacity_per_sprint"] == 40 and "cost" in pf
    assert (out / "PORTFOLIO.html").exists() and (out / "Invoice_Health.assessment.html").exists()
    conv = tmp_path / "c"
    assert main(["convert", os.path.join(SAMPLES, "Invoice_Health.twb"), "-o", str(conv), "--sqlite", DB,
                 "--as-of", "2025-12-31"]) == 0
    for f in ("ASSESSMENT.html", "assessment.json", "remediation_worklist.csv", "DEPLOYMENT_CHECKLIST.md"):
        assert (conv / f).exists(), f
    wl = (conv / "remediation_worklist.csv").read_text()
    assert "Live identity test" in wl                         # PENDING human checks are listed, never passed


def test_api_assessment_and_portfolio():
    c = TestClient(app)
    job = c.post("/api/convert", data={"sample": "Invoice_Health.twb"}).json()
    assert job["assessment"]["items"] > 0
    a = c.get(f"/api/jobs/{job['job_id']}/assessment", params={"rate": 80, "capacity": 30}).json()
    assert a["settings"]["hourly_rate"] == 80 and a["cost"] == pytest.approx(a["hours"]["total"] * 80)
    assert c.get(f"/api/jobs/{job['job_id']}/assessment", params={"capacity": 0}).status_code == 400
    for name in ("ASSESSMENT.html", "remediation_worklist.csv", "DEPLOYMENT_CHECKLIST.md"):
        r = c.get(f"/api/jobs/{job['job_id']}/artifact/{name}")
        assert r.status_code == 200, name
    assert "80" in c.get(f"/api/jobs/{job['job_id']}/artifact/assessment.json").text
    with open(os.path.join(SAMPLES, "HR_Analytics.twbx"), "rb") as f:
        r = c.post("/api/assess", files=[("files", ("HR_Analytics.twbx", f.read())),
                                         ("files", ("broken.twb", b"<not xml"))], data={"all_samples": "true"})
    pf = r.json()
    assert r.status_code == 200 and pf["workbooks"] == 6 and pf["failed"][0]["file"] == "broken.twb"
    for name in ("PORTFOLIO.html", "portfolio.csv", "assessment_detail.csv"):
        assert c.get(f"/api/portfolio/{pf['portfolio_id']}/{name}").status_code == 200
    assert c.post("/api/assess", files=[("files", ("x.pdf", b"x"))]).status_code == 400


def _with_action_group(selection: bool) -> bytes:
    """Superstore sample plus the hidden group Tableau creates for a dashboard filter action."""
    with open(os.path.join(SAMPLES, "Superstore_Sales.twb"), encoding="utf-8") as f:
        xml = f.read()
    ds = "federated.1x2k9wq0ab3k7l1e8cm4h0qz5lzt"
    group = ("<group caption='Action (Region)' hidden='true' name='[Action (Region)]' name-style='unqualified' "
             "user:auto-column='sheet_link'><groupfilter function='crossjoin'>"
             "<groupfilter function='level-members' level='[Region]' /></groupfilter></group>\n      ")
    xml = xml.replace("<group caption='Key States'", group + "<group caption='Key States'", 1)
    inner = ("<groupfilter function='union'><groupfilter function='member' level='[Region]' member='&quot;East&quot;' />"
             "</groupfilter>" if selection else
             "<groupfilter function='level-members' level='[Region]' user:ui-action-filter='[Action1]' "
             "user:ui-enumeration='all' />")
    flt = f"<filter class='categorical' column='[{ds}].[Action (Region)]'>{inner}</filter>"
    head, rest = xml.split("<worksheet name='Sales by Region'>", 1)
    rest = rest.replace("</view>", flt + "</view>", 1)
    return (head + "<worksheet name='Sales by Region'>" + rest).encode("utf-8")


def test_filter_action_groups_are_not_sets():
    base = read_workbook(os.path.join(SAMPLES, "Superstore_Sales.twb"))
    wb = read_workbook(data=_with_action_group(False), filename="x.twb")
    ds = wb.datasources[-1]
    assert "Action (Region)" in ds.action_groups and "Action (Region)" not in ds.calculations
    ws, ws0 = wb.worksheet("Sales by Region"), base.worksheet("Sales by Region")
    assert len(ws.filters) == len(ws0.filters)                    # unclicked action: filters nothing
    a = assess(convert(wb))
    assert a["counts"] == assess(convert(base))["counts"]
    # a filter saved with a selection is kept, so a difference stays visible
    wb2 = read_workbook(data=_with_action_group(True), filename="x.twb")
    assert len(wb2.worksheet("Sales by Region").filters) == len(ws0.filters) + 1


def test_unknown_nodes_grouped_by_tag(superstore):
    wb = superstore.workbook
    saved = wb.unknown_nodes
    wb.unknown_nodes = [{"tag": "layout-cache", "path": f"/a/{i}"} for i in range(5)] + [{"tag": "map", "path": "/m"}]
    try:
        a = assess(superstore)
    finally:
        wb.unknown_nodes = saved
    names = [d["name"] for d in a["detail"] if d["category"] == "Unknown XML nodes"]
    assert names == ["<layout-cache> x5", "<map> x1"]
