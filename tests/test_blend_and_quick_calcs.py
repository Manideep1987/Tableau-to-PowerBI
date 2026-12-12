"""Data blending, quick table calculations, table record counts, forecast / generated fields, parameter
pills and parameter-driven calculations (samples/workbooks/Sales_Targets.twbx), proved with both engines."""
import os
from datetime import date

import pandas as pd
import pytest

from tableau2pbi.converter import convert
from tableau2pbi.mcode import table_query
from tableau2pbi.parser import read_workbook
from tableau2pbi.validation import dax_engine as de
from tableau2pbi.validation.dax_engine import ColF, DaxEngine
from tableau2pbi.validation.runner import DataBinding, _coerce, validate

from conftest import SAMPLES

PATH = os.path.join(SAMPLES, "Sales_Targets.twbx")
AS_OF = date(2025, 12, 31)


@pytest.fixture(scope="module")
def st():
    if not os.path.exists(PATH):
        import runpy
        runpy.run_path(os.path.join(os.path.dirname(SAMPLES), "generate_samples.py"), run_name="__main__")
    wb = read_workbook(PATH)
    res = convert(wb)
    rep = validate(res, DataBinding(packaged=wb.packaged_files), today=AS_OF)
    return wb, res, rep


def _check(rep, name):
    return next(c for c in rep.checks if c.name == name)


def test_every_numeric_check_passes(st):
    _, _, rep = st
    bad = [(c.name, c.status, c.detail) for c in rep.checks if c.status in ("FAIL", "ERROR", "WARN")]
    assert not bad
    sheets = [c for c in rep.checks if c.layer == "L3 Visual" and c.name.startswith("Worksheet")]
    assert len(sheets) == 9 and all(c.status == "PASS" for c in sheets)
    assert rep.summary["overall"] == "PASS"


def test_parser_reads_the_new_constructs(st):
    wb, _, _ = st
    sales = next(d for d in wb.datasources if d.caption == "Sales")
    # metadata parent-name is the file ('orders.csv'); the logical table is the object caption ('Orders')
    assert {c.table for c in sales.columns.values()} == {"Orders"}
    assert ":Measure Names" not in sales.columns                       # Tableau pseudo-field, not data
    assert sales.tables[0].relation.locale == "en_US"
    assert wb.worksheet("Records").cols[0].field == "Orders (Count)"
    assert sales.calculations["Orders (Count)"].formula == "TABLEROWS('Orders')"
    share = wb.worksheet("Region Share")
    assert [r.derivation for r in share.cols] == ["usr", "usr"]
    assert sales.calculations[share.cols[0].field].formula == "SUM([Sales]) / TOTAL(SUM([Sales]))"
    assert sales.calculations[share.cols[1].field].formula == "RANK(SUM([Sales]), 'desc')"
    fc = wb.worksheet("Forecast")
    assert fc.forecast and fc.rows[0].key == "sum:Sales:qk"
    assert not fc.encodings.get("color")                               # generated [Forecast Indicator] dropped
    m = wb.worksheet("Map")
    assert m.generated_geo and not m.rows and not m.cols
    assert wb.worksheet("Bonus").param_pills == ["Quota"]


def test_csv_numbers_follow_the_file_locale():
    s = pd.Series(["1,234.50", "12", "", "-7,000"])
    assert _coerce(s, "real").isna().sum() == 3                        # without a locale: grouped numbers fail
    assert _coerce(s, "real", "en_US").tolist()[:2] == [1234.5, 12.0]
    assert _coerce(pd.Series(["1.234,5"]), "real", "de_DE").tolist() == [1234.5]


def test_power_query_types_csv_with_its_culture(st):
    wb, res, _ = st
    t = res.model.table("Orders")
    sales = next(d for d in wb.datasources if d.caption == "Sales")
    m, _ = table_query(sales.connections[0], sales.tables[0].relation, t.source_spec)
    assert m.rstrip().splitlines()[-3].endswith('}, "en-US")')


def test_blend_is_a_treatas_virtual_relationship(st):
    _, res, rep = st
    bm = res.model.measure("Sum of Target (blended)")
    assert bm.expression.count("TREATAS(VALUES('Orders'[") == 3     # Category, Segment, YEAR(Order Date)
    assert "'Targets'[Order Date Year]" in bm.expression
    assert "[Sum of Target (blended)]" in res.model.measure("Gap to Target").expression
    assert res.blends == {"Target Blend": "federated.st01salescsv"}
    c = _check(rep, "Worksheet 'Target Blend'")
    vals = {tuple(r["key"]): {v["measure"]: v["tableau"] for v in r["values"]} for r in c.data["rows"]}
    # 2025 has no target rows: Tableau shows NULL for the target and the gap, Power BI BLANK (both engines agree)
    y25 = [v for k, v in vals.items() if k[2] == "2025"]
    assert y25 and all(v["sum:Target:qk"] is None and v["usr:Calculation_B02:qk"] is None for v in y25)
    assert any(v["sum:Target:qk"] for k, v in vals.items() if k[2] == "2024")
    v = res.worksheet_visuals["Target Blend"]
    assert v.roles["SmallMultiples"] == [("column", "Orders", "Order Date Year")]


def test_same_field_name_in_two_sources_gets_two_measures(st):
    _, res, rep = st
    assert res.model.measure("Sum of Sales").expression == "SUM('Orders'[Sales])"
    assert res.model.measure("Sum of Sales (Targets)").expression == "SUM('Targets'[Sales])"
    assert _check(rep, "Worksheet 'Plan'").status == "PASS"


def test_quick_calcs_single_cell_and_table_down(st):
    _, res, rep = st
    one = {tuple(r["key"]): [v["powerbi"] for v in r["values"]] for r in _check(rep, "Worksheet 'Share and Rank'").data["rows"]}
    assert all(v == [1.0, 1] or v == [1.0, 1.0] for v in one.values())   # Table (across), no column dims
    down = _check(rep, "Worksheet 'Region Share'").data["rows"]
    shares = [r["values"][0]["tableau"] for r in down]
    assert abs(sum(shares) - 1) < 1e-9 and sorted(r["values"][1]["tableau"] for r in down) == [1, 2, 3, 4]


def test_parameter_driven_row_calc_follows_the_slicer(st):
    _, res, rep = st
    assert res.model.measure("Sum of Bonus").expression.startswith("SUMX('Orders'")
    sc = _check(rep, "'Bonus' with Bonus Rate = 6.0")
    assert sc.status == "PASS"
    base = {tuple(r["key"]): r["values"][0]["tableau"] for r in _check(rep, "Worksheet 'Bonus'").data["rows"]}
    moved = {tuple(r["key"]): r["values"][0]["tableau"] for r in sc.data["rows"]}
    assert all(abs(moved[k] - base[k] * 6 / 5) < 1e-6 for k in base)   # the numbers really moved
    v = res.worksheet_visuals["Bonus"]
    assert ("measure", "Quota", "Quota Value") in v.roles["Tooltips"]     # the parameter pill
    assert any("Quota" in i["object"] and "no maximum" in i["message"] for i in res.issues)


def test_dot_plot_and_measure_quick_filter(st):
    _, res, rep = st
    v = res.worksheet_visuals["Dot Plot"]
    assert v.visual_type == "pivotTable" and ("column", "Orders", "Region") in v.roles["Rows"]
    assert any(f.kind == "measure-range" for f in v.filters)
    page = next(p for p in res.pages if p.display_name == "Targets Overview")
    assert page.measure_filters == [{"measure": "Profit Ratio", "sheets": ["Dot Plot"]}]
    assert _check(rep, "Quick filters and parameter controls -> slicers").status == "PASS"


def test_treatas_in_the_dax_engine():
    o = pd.DataFrame({"cat": ["A", "A", "B"], "v": [1.0, 2.0, 3.0]})
    t = pd.DataFrame({"cat": ["A", "B", "C"], "tgt": [10.0, 20.0, 40.0]})
    e = DaxEngine({"O": o, "T": t}, [], {"Tgt": "SUM('T'[tgt])",
                                         "Blend": "CALCULATE([Tgt], TREATAS(VALUES('O'[cat]), 'T'[cat]))"})
    assert e.evaluate_scalar("[Blend]") == 30.0                       # A + B, not C
    assert e.evaluate_scalar("[Blend]", (ColF("O[cat]", frozenset(["A"])),)) == 10.0
    assert e.evaluate_scalar("[Tgt]", (ColF("O[cat]", frozenset(["A"])),)) == 70.0   # no relationship


def test_memoized_calc_columns_and_eq_index_match_the_general_path(monkeypatch):
    rows = pd.DataFrame({"k": ["a", "b", "a", "c", None, "b"], "x": [1.0, 2.0, 3.0, None, 5.0, 6.0],
                         "d": pd.to_datetime(["2024-01-01", "2024-01-02", "2024-01-01", None, "2024-01-03", "2024-01-02"])})
    p = pd.DataFrame({"P": [2.0]})
    calc = {"R": [("Total k", "CALCULATE(SUM('R'[x]), REMOVEFILTERS(), 'R'[k] = EARLIER('R'[k]))"),
                  ("Scaled", "'R'[x] * [P Value]"),
                  ("Label", "IF('R'[x] > 2, \"big\", \"small\")")]}
    meas = {"P Value": "SELECTEDVALUE('P'[P], 2)"}

    def build():
        return DaxEngine({"R": rows, "P": p}, [], meas, calc)
    fast = build()
    monkeypatch.setattr(de, "_row_dependencies", lambda *a, **k: None)   # general path, row by row
    monkeypatch.setattr(DaxEngine, "_eq_fast", lambda *a, **k: None)
    slow = build()
    for c in ("Total k", "Scaled", "Label"):
        assert fast.base["R"][f"R[{c}]"].tolist() == slow.base["R"][f"R[{c}]"].tolist()
    for key, val in (("R[k]", "a"), ("R[d]", pd.Timestamp("2024-01-02")), ("R[x]", 3)):
        expr = f"CALCULATE(COUNTROWS('R'), 'R'[{key[2:-1]}] = {repr(val) if isinstance(val, str) else val})"
        if isinstance(val, pd.Timestamp):
            expr = "CALCULATE(COUNTROWS('R'), 'R'[d] = DATE(2024, 1, 2))"
        if isinstance(val, str):
            expr = "CALCULATE(COUNTROWS('R'), 'R'[k] = \"A\")"            # case-insensitive, like DAX
        assert fast.evaluate_scalar(expr) == slow.evaluate_scalar(expr)
