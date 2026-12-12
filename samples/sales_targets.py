"""Sales_Targets.twbx: a packaged workbook with two CSV sources and the constructs Tableau writes for
everyday analysis that the other samples do not cover.

* data blending (Targets blended into Sales on Category, Segment and YEAR(Order Date)), calculations
  that reference the secondary source ([federated...].[Target])
* quick table calculations on pills (Percent of Total, Rank) and the record count of a logical table
  ([__tableau_internal_object_id__].[cnt:Orders_<id>:qk])
* a forecast pill (fVal:) with the generated [Forecast Indicator], generated Latitude / Longitude
* a parameter on the Detail shelf, a row-level calculation driven by a parameter (aggregated: must follow
  the slicer), an open-ended range parameter (no maximum)
* a dot plot (circle per Region along Category x Segment), a quick filter on a measure
* the same field name in both sources ([Sales]), so each source needs its own base measure
* text files written in en_US with grouped numbers ("1,234.50") and m/d/yy dates, logical table captions
  that differ from the file name (object 'Orders' over 'orders.csv')
"""
from __future__ import annotations

import csv
import io
import random
import zipfile
from datetime import date, timedelta
from html import escape

S = "federated.st01salescsv"
T = "federated.st02targetscsv"
OBJ = "orders.csv_0A1B2C3D4E5F60718293A4B5C6D7E8F9"
TOBJ = "targets.csv_F9E8D7C6B5A4039281706F5E4D3C2B1A"
REGIONS = ["Central", "East", "South", "West"]
CATEGORIES = ["Furniture", "Office Supplies", "Technology"]
SEGMENTS = ["Consumer", "Corporate", "Home Office"]


def a(s):
    return escape(str(s), quote=True)


def data(seed=7):
    rnd = random.Random(seed)
    orders = []
    d0 = date(2024, 1, 1)
    for i in range(360):
        d = d0 + timedelta(days=rnd.randrange(730))
        sales = round(rnd.uniform(20, 2500), 2)
        orders.append({"Order Date": f"{d.month}/{d.day}/{d.year % 100:02d} 0:00", "Region": rnd.choice(REGIONS),
                       "Category": rnd.choice(CATEGORIES), "Segment": rnd.choice(SEGMENTS),
                       "Sales": f"{sales:,.2f}", "Profit": f"{round(sales * rnd.uniform(-0.2, 0.35), 2):,.2f}"})
    targets = []
    for c in CATEGORIES:       # 2024 targets only: 2025 marks have no linked target (NULL in Tableau)
        for s in SEGMENTS:
            targets.append({"Order Date": "1/1/24 0:00", "Category": c, "Segment": s,
                            "Target": f"{rnd.randrange(8, 40) * 1000:,}",
                            "Sales": f"{rnd.randrange(5, 30) * 1000:,}"})      # plan: same name as Sales[Sales]
    return orders, targets


def _csv(rows):
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0]), lineterminator="\r\n")
    w.writeheader()
    w.writerows(rows)
    return ("﻿" + buf.getvalue()).encode("utf-8")


def _meta(remote, ltype, rtype, agg, parent, obj):
    return (f"<metadata-record class='column'><remote-name>{a(remote)}</remote-name><remote-type>{rtype}</remote-type>"
            f"<local-name>[{a(remote)}]</local-name><parent-name>[{a(parent)}]</parent-name>"
            f"<remote-alias>{a(remote)}</remote-alias><local-type>{ltype}</local-type><aggregation>{agg}</aggregation>"
            f"<contains-null>true</contains-null><object-id>[{obj}]</object-id></metadata-record>")


def _calc(name, caption, formula, datatype="real", role="measure", typ="quantitative"):
    return (f"<column caption='{a(caption)}' datatype='{datatype}' name='[{name}]' role='{role}' type='{typ}'>"
            f"<calculation class='tableau' formula='{a(formula)}' /></column>")


def _source(name, caption, file, obj, obj_caption, cols, extra=""):
    md = "".join(_meta(c, t, rt, agg, file, obj) for c, t, rt, agg in cols)
    rel = (f"<relation connection='textscan.{name[-6:]}' name='{file}' table='[{file.replace('.', '#')}]' type='table'>"
           f"<columns character-set='UTF-8' header='yes' locale='en_US' separator=','>"
           + "".join(f"<column datatype='{t}' name='{a(c)}' ordinal='{i}' />" for i, (c, t, _, _) in enumerate(cols))
           + "</columns></relation>")
    return f"""
    <datasource caption='{caption}' inline='true' name='{name}' version='18.1'>
      <connection class='federated'>
        <named-connections>
          <named-connection caption='{caption}' name='textscan.{name[-6:]}'>
            <connection class='textscan' directory='Data/Sales' filename='{file}' password='' server='' />
          </named-connection>
        </named-connections>
        {rel}
        <metadata-records>{md}</metadata-records>
      </connection>
      <column caption='{obj_caption}' datatype='table' name='[__tableau_internal_object_id__].[{obj}]' role='measure' type='quantitative' />
      {extra}
      <object-graph><objects><object caption='{obj_caption}' id='{obj}'><properties context=''>{rel}</properties></object></objects></object-graph>
    </datasource>"""


def _ws(name, rows, cols, mark="Automatic", enc="", deps="", filters="", sources=(S,)):
    dss = "".join(f"<datasource name='{d}' />" for d in sources)
    return f"""
    <worksheet name='{a(name)}'>
      <table>
        <view>
          <datasources>{dss}</datasources>
          {deps}
          {filters}
          <aggregation value='true' />
        </view>
        <panes><pane><view><breakdown value='auto' /></view><mark class='{mark}' /><encodings>{enc}</encodings></pane></panes>
        <rows>{a(rows)}</rows>
        <cols>{a(cols)}</cols>
      </table>
    </worksheet>"""


def r(inst, ds=S):
    return f"[{ds}].[{inst}]"


def twb():
    params = """
    <datasource hasconnection='false' inline='true' name='Parameters' version='18.1'>
      <column caption='Bonus Rate' datatype='real' name='[Parameter 1]' param-domain-type='range' role='measure' type='quantitative' value='5.0'>
        <calculation class='tableau' formula='5.0' /><range granularity='1.0' max='20.0' min='0.0' />
      </column>
      <column caption='Quota' datatype='integer' name='[Parameter 2]' param-domain-type='range' role='measure' type='quantitative' value='50000'>
        <calculation class='tableau' formula='50000' /><range granularity='5000' min='10000' />
      </column>
    </datasource>"""
    calcs = "".join([
        _calc("Calculation_B01", "Bonus", "[Sales] * [Parameters].[Parameter 1] / 100"),
        _calc("Calculation_B02", "Gap to Target", f"SUM([Sales]) - SUM([{T}].[Target])"),
        _calc("Calculation_B03", "Target Status", f"IF SUM([Sales]) >= SUM([{T}].[Target]) THEN 'On target' ELSE 'Below target' END",
              "string", "measure", "nominal"),
        _calc("Calculation_B04", "Quota Attainment", "SUM([Sales]) / [Parameters].[Parameter 2]"),
        _calc("Calculation_B05", "Profit Ratio", "SUM([Profit]) / SUM([Sales])"),
        "<column datatype='string' name='[:Measure Names]' role='dimension' type='nominal' />",
    ])
    sales = _source(S, "Sales", "orders.csv", OBJ, "Orders",
                    [("Order Date", "datetime", 135, "Year"), ("Region", "string", 129, "Count"),
                     ("Category", "string", 129, "Count"), ("Segment", "string", 129, "Count"),
                     ("Sales", "real", 5, "Sum"), ("Profit", "real", 5, "Sum")], calcs)
    targets = _source(T, "Targets", "targets.csv", TOBJ, "Targets",
                      [("Order Date", "datetime", 135, "Year"), ("Category", "string", 129, "Count"),
                       ("Segment", "string", 129, "Count"), ("Target", "integer", 20, "Sum"),
                       ("Sales", "integer", 20, "Sum")])
    def quick(ordering):    # 'Rows' = Table (across), 'Columns' = Table (down) in Tableau's XML
        return (f"<datasource-dependencies datasource='{S}'>"
                "<column-instance column='[Sales]' derivation='Sum' name='[pcto:sum:Sales:qk]' pivot='key' "
                f"type='quantitative'><table-calc ordering-type='{ordering}' type='PctTotal' /></column-instance>"
                "<column-instance column='[Sales]' derivation='Sum' name='[rank:sum:Sales:qk]' pivot='key' "
                f"type='quantitative'><table-calc ordering-type='{ordering}' rank-options='Competition,Descending' "
                "type='Rank' /></column-instance></datasource-dependencies>")
    forecast = (f"<datasource-dependencies datasource='{S}'>"
                "<column-instance column='[Sales]' derivation='Sum' forecast-column-base='[sum:Sales:qk]' "
                "forecast-column-type='forecast-value' name='[fVal:sum:Sales:qk]' pivot='key' type='quantitative' />"
                "<column-instance column='[Forecast Indicator]' derivation='None' forecast-column-base='[Forecast Indicator]' "
                "forecast-column-type='forecast-indicator' name='[none:Forecast Indicator:nk]' pivot='key' type='nominal' />"
                "</datasource-dependencies>")
    pr_filter = (f"<filter class='quantitative' column='{r('usr:Calculation_B05:qk')}' included-values='in-range'>"
                 "<min>-1.0</min><max>1.0</max></filter>")
    sheets = "".join([
        _ws("Target Blend", f"{r('none:Category:nk')} / {r('none:Segment:nk')}",
            f"{r('yr:Order Date:ok')} / {r('sum:Sales:qk')}", "Bar",
            f"<color column='{r('usr:Calculation_B03:nk')}' /><lod column='{r('sum:Target:qk', T)}' />"
            f"<lod column='{r('usr:Calculation_B02:qk')}' />", sources=(S, T)),
        _ws("Share and Rank", r("none:Region:nk"), f"({r('pcto:sum:Sales:qk')} + {r('rank:sum:Sales:qk')})", "Text",
            f"<text column='{r('pcto:sum:Sales:qk')}' />", quick("Rows")),        # one cell per partition
        _ws("Region Share", r("none:Region:nk"), f"({r('pcto:sum:Sales:qk')} + {r('rank:sum:Sales:qk')})", "Text",
            f"<text column='{r('pcto:sum:Sales:qk')}' />", quick("Columns")),     # down the regions
        _ws("Records", r("none:Region:nk"), f"[{S}].[__tableau_internal_object_id__].[cnt:{OBJ}:qk]", "Bar"),
        _ws("Bonus", r("none:Segment:nk"), f"({r('sum:Calculation_B01:qk')} + {r('usr:Calculation_B04:qk')})", "Bar",
            "<lod column='[Parameters].[Parameter 2]' />", sources=(S, "Parameters")),
        _ws("Forecast", r("fVal:sum:Sales:qk"), f"({r('tmn:Order Date:ok')})", "Line",
            f"<color column='{r('none:Forecast Indicator:nk')}' />", forecast),
        _ws("Plan", r("none:Category:nk", T), r("sum:Sales:qk", T), "Bar", sources=(T,)),
        _ws("Map", r("Latitude (generated)"), r("Longitude (generated)"), "Circle",
            f"<lod column='{r('none:Region:nk')}' /><size column='{r('sum:Sales:qk')}' />"),
        _ws("Dot Plot", r("none:Category:nk"), f"{r('none:Segment:nk')} / {r('sum:Sales:qk')}", "Circle",
            f"<lod column='{r('none:Region:nk')}' /><color column='{r('usr:Calculation_B05:qk')}' />",
            filters=pr_filter),
    ])
    zones = "".join([
        f"<zone h='50000' id='2' name='Target Blend' w='70000' x='0' y='0' />",
        f"<zone h='50000' id='3' name='Dot Plot' w='70000' x='0' y='50000' />",
        f"<zone h='50000' id='4' name='Bonus' w='30000' x='70000' y='0' />",
        f"<zone h='10000' id='5' param='{r('none:Region:nk')}' type-v2='filter' w='30000' x='70000' y='50000' />",
        f"<zone h='10000' id='6' param='{r('usr:Calculation_B05:qk')}' type-v2='filter' w='30000' x='70000' y='60000' />",
        "<zone h='10000' id='7' param='[Parameters].[Parameter 1]' type-v2='paramctrl' w='30000' x='70000' y='70000' />",
    ])
    dash = (f"<dashboards><dashboard name='Targets Overview'><size maxheight='800' maxwidth='1200' minheight='800' "
            f"minwidth='1200' /><zones><zone h='100000' id='1' type-v2='layout-basic' w='100000' x='0' y='0'>{zones}"
            f"</zone></zones></dashboard></dashboards>")
    return ("<?xml version='1.0' encoding='utf-8' ?>\n<workbook original-version='18.1' version='18.1' "
            "xmlns:user='http://www.tableausoftware.com/xml/user'>\n"
            f"<datasources>{params}{sales}{targets}</datasources><worksheets>{sheets}</worksheets>{dash}</workbook>\n")


def build() -> bytes:
    orders, targets = data()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, body in (("Sales_Targets.twb", twb().encode("utf-8")), ("Data/Sales/orders.csv", _csv(orders)),
                           ("Data/Sales/targets.csv", _csv(targets))):
            info = zipfile.ZipInfo(name, date_time=(2025, 1, 1, 0, 0, 0))     # deterministic bytes
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, body)
    return buf.getvalue()
