"""Tableau .twb / .twbx metadata reader.

Reads the complete workbook XML: connections, physical/logical tables, custom SQL,
joins and relationships, column metadata, calculated fields, groups, sets, bins,
parameters, hierarchies, folders, aliases, worksheets (shelves, marks, encodings,
filters, sorts), dashboards (zones, layout, quick filters, parameter controls)
and actions.
"""
from __future__ import annotations

import html
import io
import os
import re
import zipfile
from typing import Optional

from lxml import etree

from .model import (Action, Column, CalculatedField, Connection, Dashboard, DashboardZone,
                    Datasource, FieldRef, Filter, Hierarchy, LogicalTable, Parameter,
                    Relation, Relationship, Workbook, Worksheet)


class UnsafeWorkbookError(ValueError):
    """Raised for packages or XML that violate the safety limits."""


LIMITS = {"max_input_bytes": 500 * 2**20, "max_uncompressed_bytes": 2 * 2**30, "max_members": 20000,
          "max_ratio": 200}

# Elements the reader understands (or knowingly ignores as presentation-only). Anything
# else is preserved in ``Workbook.unknown_nodes`` with its XPath and flagged for review.
KNOWN_TAGS = set("""workbook document-format-change-manifest preferences preference repository-location datasources
datasource connection named-connections named-connection relation columns column clause expression metadata-records
metadata-record remote-name remote-type local-name parent-name remote-alias ordinal local-type aggregation
contains-null precision scale width collation attributes attribute padded-semantics cast-to-local-type approx-count
family object-id calculation bin value group groupfilter drill-paths drill-path field folder folder-item aliases
alias members member range desc extract object-graph objects object properties relationships relationship
first-end-point second-end-point layout semantic-values semantic-value date-options column-instance table-calc order
worksheets worksheet layout-options title table view datasource-dependencies filter slices sort computed-sort
natural-sort manual-sort shelf-sort-v2 encodings color size text label lod tooltip shape path wedge-size panes pane
mark rows cols dashboards dashboard zones zone actions action activation source command param refresh
breakdown mark-sizing aggregation simple-id customization customizations connection-customization vendor driver
style-rule format encoding style windows window cards card edge strip viewpoints viewpoint highlight thumbnails
thumbnail formatted-text run zone-style devicelayouts devicelayout selection-collection tuple-selector
tuple-reference field-reference map-options mapsources mapsource semantic-role-ref target-field show-full-range
reference-line reference-band trend-line annotation annotations point-selector point-zone area legend
min max _.fcp.ObjectModelEncapsulateLegacy.false...relation""".split())
PRESENTATION = {"style", "formatted-text", "thumbnails", "windows", "preferences", "devicelayouts", "layout-options",
                "zone-style", "document-format-change-manifest", "map-options", "mapsources", "annotations"}

# [ds].[field], or [ds].[__tableau_internal_object_id__].[cnt:Table_<id>:qk] for a table's record count
FIELD_REF_RE = re.compile(r"\[((?:[^\]]|\]\])+)\]\.(?:\[__tableau_internal_object_id__\]\.)?\[((?:[^\]]|\]\])+)\]")
TABLE_OBJECT_RE = re.compile(r"^(.*)_[0-9A-F]{32}$")
# Tableau quick table calculations, rewritten as the formula Tableau itself shows when the
# calculation is edited ("X" is the aggregate the quick calculation is applied to)
QUICK_CALC_LABEL = {"PctTotal": "% of Total", "Rank": "Rank of", "CumTotal": "Running Total of",
                    "RunningTotal": "Running Total of", "Difference": "Difference in",
                    "PctDiff": "% Difference in", "PctRank": "Percentile of"}
FORECAST_DERIVATIONS = {"fVal", "fLow", "fHigh", "fQual", "fEst"}
INNER_AGG = {"sum": "SUM", "avg": "AVG", "cnt": "COUNT", "count": "COUNT", "ctd": "COUNTD", "cntd": "COUNTD",
             "min": "MIN", "max": "MAX", "med": "MEDIAN", "attr": "ATTR", "stdev": "STDEV", "var": "VAR"}


def quick_calc_formula(qtype: str, x: str, tc: dict) -> Optional[str]:
    if qtype == "PctTotal":
        return f"{x} / TOTAL({x})"
    if qtype == "Rank":
        opts = [o.strip() for o in (tc.get("rank_options") or "Competition,Descending").split(",")]
        fn = {"Competition": "RANK", "Modified": "RANK_MODIFIED", "Dense": "RANK_DENSE",
              "Unique": "RANK_UNIQUE"}.get(opts[0], "RANK")
        return f"{fn}({x}, '{'asc' if 'Ascending' in opts else 'desc'}')"
    if qtype in ("CumTotal", "RunningTotal"):
        agg = (tc.get("aggregation") or "Sum").upper()
        fn = {"SUM": "RUNNING_SUM", "AVG": "RUNNING_AVG", "AVERAGE": "RUNNING_AVG", "MIN": "RUNNING_MIN",
              "MAX": "RUNNING_MAX"}.get(agg)
        return f"{fn}({x})" if fn else None
    if qtype == "Difference":
        return f"ZN({x}) - LOOKUP(ZN({x}), -1)"
    if qtype == "PctDiff":
        return f"(ZN({x}) - LOOKUP(ZN({x}), -1)) / ABS(LOOKUP(ZN({x}), -1))"
    if qtype == "PctRank":
        return f"RANK_PERCENTILE({x})"
    return None


# ---------------------------------------------------------------- helpers --
def _local(tag) -> str:
    """Strip namespaces and Tableau's ``_.fcp.Feature.true...`` prefixes from a tag."""
    if not isinstance(tag, str):
        return ""
    tag = tag.split("}")[-1]
    if "..." in tag:
        tag = tag.split("...")[-1]
    return tag


def _fcp_enabled(tag: str) -> Optional[bool]:
    """For feature-flag tags (``_.fcp.X.true...relation``) return the flag value."""
    if isinstance(tag, str) and tag.startswith("_.fcp.") and "..." in tag:
        flag = tag.split("...")[0].rsplit(".", 1)[-1]
        return flag == "true"
    return None


def _children(el, name):
    return [c for c in el if _local(c.tag) == name]


def _child(el, name):
    for c in el:
        if _local(c.tag) == name:
            return c
    return None


def _iter(el, name):
    for c in el.iter():
        if _local(c.tag) == name:
            yield c


def _attr(el, name, default=None):
    if el is None:
        return default
    for k, v in el.attrib.items():
        if _local(k) == name or k.split("}")[-1] == name:
            return v
    return default


def strip_brackets(s: Optional[str]) -> Optional[str]:
    if s is None:
        return None
    s = s.strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1]
    return s.replace("]]", "]")


def parse_member(raw: str):
    """Convert a Tableau member literal ('"East"', '2024', '#2024-01-01#') to python."""
    if raw is None:
        return None
    raw = html.unescape(raw)
    if raw == "%null%" or raw.lower() == "null":
        return None
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        return raw[1:-1].replace('""', '"')
    if len(raw) >= 2 and raw[0] == raw[-1] == "#":
        return raw[1:-1]
    if raw in ("true", "false"):
        return raw == "true"
    try:
        f = float(raw)
        return int(f) if f.is_integer() and "." not in raw else f
    except ValueError:
        return raw


def parse_field_ref(text: str) -> Optional[FieldRef]:
    m = FIELD_REF_RE.search(text or "")
    if not m:
        return None
    ds, inner = m.group(1), m.group(2)
    return parse_instance_name(ds, inner)


def parse_instance_name(ds: str, inner: str) -> Optional[FieldRef]:
    inner = inner.replace("]]", "]")
    if inner.startswith(":"):          # [:Measure Names], [:Measure Values]
        return FieldRef(ds, inner, "special", "nk")
    parts = inner.split(":")
    if len(parts) >= 3:
        if parts[-1].isdigit() and len(parts) >= 4:
            parts = parts[:-1]
        return FieldRef(ds, ":".join(parts[1:-1]), parts[0], parts[-1])
    return FieldRef(ds, inner, "none", "nk")


def parse_shelf(text: Optional[str]) -> list[FieldRef]:
    if not text:
        return []
    out = []
    for m in FIELD_REF_RE.finditer(text):
        ref = parse_instance_name(m.group(1), m.group(2))
        if ref and ref.derivation != "special" and ref.field != "Multiple Values":
            out.append(ref)
    return out


DATATYPE_FROM_REMOTE = {"3": "integer", "5": "real", "7": "date", "135": "datetime",
                        "11": "boolean", "129": "string", "130": "string", "20": "integer",
                        "131": "real"}


# ------------------------------------------------------------- the reader --
class TableauReader:
    def __init__(self, path: Optional[str] = None, data: Optional[bytes] = None,
                 filename: Optional[str] = None):
        self.path = path
        self.filename = filename or (os.path.basename(path) if path else "workbook.twb")
        self.data = data if data is not None else open(path, "rb").read()
        self.packaged: dict[str, bytes] = {}

    def _path(self, el):
        try:
            return self.tree.getpath(el)
        except Exception:
            return None

    def _inventory(self, root, wb: Workbook):
        """Count known vs unknown elements; preserve unknown nodes (path + tag) for review."""
        known = unknown = 0

        def walk(el):
            nonlocal known, unknown
            tag = _local(el.tag)
            if not tag:
                return
            if tag in PRESENTATION:
                known += 1
                return
            if tag in KNOWN_TAGS:
                known += 1
                for c in el:
                    walk(c)
            else:
                unknown += 1
                wb.unknown_nodes.append({"path": self._path(el), "tag": tag,
                                         "attributes": dict(list(el.attrib.items())[:6])})
        walk(root)
        wb.parse_stats = {"known_elements": known, "unknown_elements": unknown,
                          "completeness": round(100.0 * known / max(known + unknown, 1), 2)}

    def _load_xml(self) -> bytes:
        if len(self.data) > LIMITS["max_input_bytes"]:
            raise UnsafeWorkbookError(f"Workbook is larger than {LIMITS['max_input_bytes'] // 2**20} MB")
        if self.filename.lower().endswith(".twbx") or self.data[:2] == b"PK":
            try:
                z = zipfile.ZipFile(io.BytesIO(self.data))
            except zipfile.BadZipFile as e:
                raise ValueError(f"Not a valid .twbx package: {e}") from e
            with z:
                infos = z.infolist()
                if len(infos) > LIMITS["max_members"]:
                    raise UnsafeWorkbookError(f"Package has {len(infos)} files (limit {LIMITS['max_members']})")
                total = 0
                for info in infos:
                    n = info.filename
                    if n.startswith(("/", "\\")) or ".." in n.replace("\\", "/").split("/") or re.match(r"^[A-Za-z]:", n):
                        raise UnsafeWorkbookError(f"Unsafe path in package (path traversal): {n!r}")
                    if (info.external_attr >> 16) & 0o170000 == 0o120000:
                        raise UnsafeWorkbookError(f"Symbolic link in package: {n!r}")
                    total += info.file_size
                    if info.compress_size and info.file_size / max(info.compress_size, 1) > LIMITS["max_ratio"] \
                            and info.file_size > 10 * 2**20:
                        raise UnsafeWorkbookError(f"Suspicious compression ratio for {n!r} (zip bomb)")
                if total > LIMITS["max_uncompressed_bytes"]:
                    raise UnsafeWorkbookError(f"Package expands to {total // 2**20} MB "
                                              f"(limit {LIMITS['max_uncompressed_bytes'] // 2**20} MB)")
                names = z.namelist()
                twb_name = next((n for n in names if n.lower().endswith(".twb") and "/" not in n.strip("/")), None) \
                    or next((n for n in names if n.lower().endswith(".twb")), None)
                for n in names:
                    if n != twb_name and not n.endswith("/") and not n.lower().endswith(".twb"):
                        self.packaged[n] = z.read(n)
                if not twb_name:
                    raise ValueError("No .twb file found inside the .twbx package")
                return z.read(twb_name)
        return self.data

    def read(self) -> Workbook:
        xml = self._load_xml()
        if b"<!ENTITY" in xml[:20000]:
            raise UnsafeWorkbookError("XML entity declarations are not allowed (XXE / entity expansion)")
        # secure parser settings: no DTD, no entity resolution, no network, bounded tree
        parser = etree.XMLParser(recover=True, huge_tree=False, remove_comments=True, resolve_entities=False,
                                 no_network=True, load_dtd=False, dtd_validation=False)
        root = etree.fromstring(xml, parser)
        if root is None:
            raise ValueError("The workbook XML could not be parsed")
        self.tree = root.getroottree()
        name = os.path.splitext(self.filename)[0]
        wb = Workbook(name=name, version=root.get("version"),
                      source_build=root.get("source-build"))
        wb.packaged_files = self.packaged
        if len(parser.error_log):
            wb.warnings.append(f"XML had {len(parser.error_log)} syntax problem(s); recovered: "
                               f"{parser.error_log[0].message}")
        self._inventory(root, wb)

        ds_root = _child(root, "datasources")
        if ds_root is not None:
            for ds_el in _children(ds_root, "datasource"):
                if ds_el.get("name") == "Parameters":
                    self._read_parameters(ds_el, wb)
                else:
                    wb.datasources.append(self._read_datasource(ds_el, wb))

        ws_root = _child(root, "worksheets")
        if ws_root is not None:
            for ws_el in _children(ws_root, "worksheet"):
                wb.worksheets.append(self._read_worksheet(ws_el, wb))

        db_root = _child(root, "dashboards")
        if db_root is not None:
            for db_el in _children(db_root, "dashboard"):
                if db_el.get("type") == "storyboard":
                    wb.warnings.append(f"Story '{db_el.get('name')}' is converted as a dashboard page.")
                wb.dashboards.append(self._read_dashboard(db_el))

        act_root = _child(root, "actions")
        if act_root is not None:
            for a in _children(act_root, "action"):
                wb.actions.append(self._read_action(a))
        _analyse(wb)
        return wb

    # ------------------------------------------------------------ params --
    def _read_parameters(self, ds_el, wb: Workbook):
        for col in _children(ds_el, "column"):
            internal = strip_brackets(col.get("name"))
            dt = col.get("datatype", "string")
            calc = _child(col, "calculation")
            formula = calc.get("formula") if calc is not None else None
            value = parse_member(col.get("value")) if col.get("value") is not None else (
                parse_member(formula) if formula else None)
            p = Parameter(internal_name=internal, caption=col.get("caption") or internal,
                          datatype=dt, current_value=_coerce(value, dt),
                          domain_type=col.get("param-domain-type", "any"), formula=formula,
                          xml_path=self._path(col))
            rng = _child(col, "range")
            if rng is not None:
                p.min = _coerce(parse_member(rng.get("min")), dt) if rng.get("min") else None
                p.max = _coerce(parse_member(rng.get("max")), dt) if rng.get("max") else None
                p.step = _coerce(parse_member(rng.get("granularity")), dt) if rng.get("granularity") else None
            members = _child(col, "members")
            aliases = {}
            al = _child(col, "aliases")
            if al is not None:
                for a in _children(al, "alias"):
                    aliases[parse_member(a.get("key"))] = a.get("value")
            if members is not None:
                for m in _children(members, "member"):
                    v = _coerce(parse_member(m.get("value")), dt)
                    p.members.append((v, m.get("alias") or aliases.get(v)))
            wb.parameters[internal] = p

    # -------------------------------------------------------- datasource --
    def _read_datasource(self, ds_el, wb: Workbook) -> Datasource:
        ds = Datasource(name=ds_el.get("name"), caption=ds_el.get("caption") or ds_el.get("name"),
                        xml_path=self._path(ds_el))
        conn_el = _child(ds_el, "connection")
        named = {}
        if conn_el is not None:
            if conn_el.get("class") == "federated":
                nc_root = _child(conn_el, "named-connections")
                if nc_root is not None:
                    for nc in _children(nc_root, "named-connection"):
                        inner = _child(nc, "connection")
                        if inner is not None:
                            c = self._read_connection(nc.get("name"), inner)
                            ds.connections.append(c)
                            named[c.name] = c
            else:
                c = self._read_connection(conn_el.get("class"), conn_el)
                ds.connections.append(c)
                named[c.name] = c

            # Physical / logical structure. Prefer the object-graph (2020.2+ relationships).
            graph = None
            for el in conn_el.iter():
                if _local(el.tag) == "object-graph":
                    graph = el
                    break
            if graph is None:
                for el in ds_el:
                    if _local(el.tag) == "object-graph":
                        graph = el
            if graph is not None and len(list(_iter(graph, "object"))) > 0:
                self._read_object_graph(graph, ds)
            else:
                rel_el = self._top_relation(conn_el)
                if rel_el is not None:
                    self._read_legacy_relation(rel_el, ds)

            # metadata records -> physical columns
            obj_ids = {}
            for rec in _iter(conn_el, "metadata-record"):
                if rec.get("class") != "column":
                    continue
                local = strip_brackets(_text(rec, "local-name"))
                if not local:
                    continue
                parent = strip_brackets(_text(rec, "parent-name"))
                remote_type = _text(rec, "remote-type")
                dt = _text(rec, "local-type") or DATATYPE_FROM_REMOTE.get(remote_type or "", "string")
                agg = _text(rec, "aggregation")
                col = Column(name=local, table=parent, remote_name=_text(rec, "remote-name"),
                             datatype=dt, aggregation=agg,
                             contains_null=(_text(rec, "contains-null") or "").lower() == "true")
                col.role = "measure" if dt in ("integer", "real") and agg not in (None, "Count", "Year") \
                    and not local.lower().endswith("id") else "dimension"
                col.type = "quantitative" if col.role == "measure" else "nominal"
                obj_ids[local] = strip_brackets(_text(rec, "object-id") or "")
                ds.columns[local] = col
            # parent-name names the physical relation; the logical table is the object caption
            names = {t.name for t in ds.tables if t.relation is not None and t.relation.type == "table"}
            by_rel = {t.relation.name: t.name for t in ds.tables if t.relation is not None}
            for local, oid in obj_ids.items():
                col = ds.columns[local]
                if col.table in names:
                    continue
                target = ds.object_tables.get(oid) or by_rel.get(col.table)
                if target in names:
                    col.table = target
            if any(True for _ in _iter(ds_el, "extract")):
                ex = next(_iter(ds_el, "extract"))
                ds.is_extract = ex.get("enabled", "true") == "true"

        # <column> definitions (captions, roles, calcs, groups, bins)
        for col_el in ds_el:
            if _local(col_el.tag) != "column":
                continue
            self._read_column(col_el, ds)
        for grp in _children(ds_el, "group"):
            self._read_group(grp, ds)
        dp_root = _child(ds_el, "drill-paths")
        if dp_root is not None:
            for dp in _children(dp_root, "drill-path"):
                levels = [strip_brackets(f.text) for f in _children(dp, "field")]
                ds.hierarchies.append(Hierarchy(dp.get("name"), levels))
        for folder in _iter(ds_el, "folder"):
            fname = folder.get("name")
            for item in _children(folder, "folder-item"):
                fld = strip_brackets(item.get("name"))
                if fld in ds.columns:
                    ds.columns[fld].folder = fname
                if fld in ds.calculations:
                    ds.calculations[fld].folder = fname
        for f in _children(ds_el, "filter"):
            flt = self._read_filter(f, ds.name)
            if flt:
                ds.datasource_filters.append(flt)
        return ds

    def _top_relation(self, conn_el):
        cands = [c for c in conn_el if _local(c.tag) == "relation"]
        if not cands:
            return None
        # Tableau writes both a legacy-encapsulated and a plain relation; prefer the
        # variant whose feature flag is false (the physical join tree).
        for c in cands:
            if _fcp_enabled(c.tag) is False:
                return c
        return cands[0]

    def _read_connection(self, name, el) -> Connection:
        cls = el.get("class", "unknown")
        c = Connection(name=name or cls, cls=cls, server=el.get("server"),
                       dbname=el.get("dbname"), schema=el.get("schema"),
                       username=el.get("username"), port=el.get("port"),
                       filename=el.get("filename") or el.get("directory"),
                       warehouse=el.get("warehouse"))
        if cls == "textscan" and el.get("directory") and el.get("filename"):
            c.filename = el.get("directory").rstrip("/") + "/" + el.get("filename")
        for k in ("authentication", "service", "project", "catalog", "http-path", "odbc-connect-string-extras",
                  "role", "dataset", "sslmode"):
            if el.get(k):
                c.extra[k] = el.get(k)
        return c

    def _relation_from_el(self, el) -> Relation:
        rtype = el.get("type", "table")
        rel = Relation(name=el.get("name") or "Table", type=rtype, connection=el.get("connection"),
                       table=el.get("table"))
        if rtype == "text":
            rel.sql = html.unescape("".join(el.itertext())).strip()
        cols = _child(el, "columns")
        if cols is not None and cols.get("locale"):
            rel.locale = cols.get("locale")
        return rel

    def _read_object_graph(self, graph, ds: Datasource):
        ds.model_style = "relationships"
        id_to_name = {}
        objs = next(_iter(graph, "objects"), None)
        for obj in (_children(objs, "object") if objs is not None else []):
            caption = obj.get("caption") or obj.get("id")
            id_to_name[obj.get("id")] = caption
            props = _child(obj, "properties")
            rel_el = None
            if props is not None:
                rel_el = next((c for c in props if _local(c.tag) == "relation"), None)
            rel = self._relation_from_el(rel_el) if rel_el is not None else Relation(caption, "table")
            if rel.type == "join":
                # a logical table built from a physical join: keep join tree
                rel = self._legacy_tree(rel_el)
            ds.tables.append(LogicalTable(caption, rel))
        ds.object_tables = dict(id_to_name)
        rels = next(_iter(graph, "relationships"), None)
        for r in (_children(rels, "relationship") if rels is not None else []):
            first = _child(r, "first-end-point")
            second = _child(r, "second-end-point")
            expr = _child(r, "expression")
            pairs = _expr_pairs(expr)
            for lf, rf in pairs:
                ds.relationships.append(Relationship(
                    left_table=id_to_name.get(first.get("object-id"), first.get("object-id")),
                    left_column=strip_brackets(lf),
                    right_table=id_to_name.get(second.get("object-id"), second.get("object-id")),
                    right_column=strip_brackets(rf), join_type="relationship"))

    def _legacy_tree(self, el) -> Relation:
        rel = self._relation_from_el(el)
        if rel.type == "join":
            rel.join_type = el.get("join", "inner")
            clause = _child(el, "clause")
            if clause is not None:
                rel.clauses = _expr_pairs(_child(clause, "expression"))
            rel.children = [self._legacy_tree(c) for c in el if _local(c.tag) == "relation"]
        elif rel.type == "union":
            rel.children = [self._legacy_tree(c) for c in el if _local(c.tag) == "relation"]
        return rel

    def _read_legacy_relation(self, el, ds: Datasource):
        tree = self._legacy_tree(el)
        if tree.type in ("join",):
            ds.model_style = "joins"
            leaves = []

            def walk(r: Relation):
                if r.type == "join":
                    for ch in r.children:
                        walk(ch)
                    for lf, rf in r.clauses:
                        lt, lc = _split_qualified(lf)
                        rt, rc = _split_qualified(rf)
                        ds.relationships.append(Relationship(lt, lc, rt, rc, join_type=r.join_type))
                else:
                    leaves.append(r)
            walk(tree)
            for leaf in leaves:
                ds.tables.append(LogicalTable(leaf.name, leaf))
        else:
            ds.model_style = "single"
            ds.tables.append(LogicalTable(tree.name, tree))

    def _read_column(self, col_el, ds: Datasource):
        name = strip_brackets(col_el.get("name"))
        if not name or col_el.get("datatype") == "table" or name.startswith("__tableau_internal_object_id__"):
            return
        if name in (":Measure Names", ":Measure Values") and _child(col_el, "calculation") is None:
            return          # Tableau pseudo-fields, not data
        calc = _child(col_el, "calculation")
        desc = None
        d = _child(col_el, "desc")
        if d is not None:
            desc = " ".join(t.strip() for t in d.itertext() if t.strip())
        caption = col_el.get("caption")
        common = dict(datatype=col_el.get("datatype", "string"), role=col_el.get("role", "dimension"),
                      type=col_el.get("type", "nominal"))
        aliases_el = _child(col_el, "aliases")
        if aliases_el is not None:
            ds.aliases[name] = {parse_member(a.get("key")): a.get("value") for a in _children(aliases_el, "alias")}
        if calc is not None:
            cls = calc.get("class", "tableau")
            cf = CalculatedField(internal_name=name, caption=caption or name,
                                 formula=calc.get("formula") or "", hidden=col_el.get("hidden") == "true",
                                 description=desc, default_format=col_el.get("default-format"),
                                 xml_path=self._path(col_el), **common)
            if cls == "categorical-bin":
                cf.kind = "group"
                cf.extra["source"] = strip_brackets(calc.get("column"))
                bins = []
                for b in _children(calc, "bin"):
                    label = parse_member(b.get("value"))
                    vals = [parse_member(v.text) for v in _children(b, "value")]
                    bins.append({"label": label, "values": vals})
                cf.extra["bins"] = bins
                cf.extra["other"] = calc.get("other")   # None => keep ungrouped values
            elif cls == "bin":
                cf.kind = "bin"
                cf.extra.update(source=strip_brackets(calc.get("formula")),
                                size=calc.get("size"), peg=calc.get("peg", "0"))
            elif not cf.formula and cls != "tableau":
                return
            ds.calculations[name] = cf
            return
        col = ds.columns.get(name)
        if col is None:
            col = Column(name=name, table=None, remote_name=None)
            ds.columns[name] = col
        col.caption = caption or col.caption
        col.datatype = common["datatype"] or col.datatype
        col.role = common["role"] or col.role
        col.type = common["type"] or col.type
        col.hidden = col_el.get("hidden") == "true"
        col.description = desc
        col.default_format = col_el.get("default-format")
        col.semantic_role = col_el.get("semantic-role")
        col.xml_path = self._path(col_el)
        if col_el.get("aggregation"):
            col.aggregation = col_el.get("aggregation")

    def _read_group(self, grp, ds: Datasource):
        name = strip_brackets(grp.get("name"))
        caption = grp.get("caption") or name
        gf = _child(grp, "groupfilter")
        if _attr(grp, "auto-column") == "sheet_link":
            # created by Tableau for a dashboard filter action ("selected fields"), not by the author;
            # Power BI cross-filtering does the same job, so it is not converted as a set
            ds.action_groups[name] = [strip_brackets(g.get("level")) for g in (gf.iter() if gf is not None else [])
                                      if _local(g.tag) == "groupfilter" and g.get("level")]
            return
        cf = CalculatedField(internal_name=name, caption=caption, formula="", datatype="boolean",
                             role="dimension", type="nominal", kind="set", xml_path=self._path(grp))
        if gf is None:
            return
        func = gf.get("function")
        level = None
        members = []
        for g in gf.iter():
            if _local(g.tag) != "groupfilter":
                continue
            if g.get("level"):
                level = level or g.get("level")
            if g.get("function") == "member":
                members.append(parse_member(g.get("member")))
        ref = parse_instance_name(ds.name, strip_brackets(level)) if level else None
        cf.extra["source"] = ref.field if ref else None
        if func in ("union", "member"):
            cf.extra["set_type"] = "members"
            cf.extra["members"] = members
        elif func == "end":
            order = next((g for g in gf.iter() if _local(g.tag) == "groupfilter" and g.get("function") == "order"), None)
            cf.extra.update(set_type="top", count=gf.get("count"), end=gf.get("end", "top"),
                            expression=order.get("expression") if order is not None else None,
                            direction=order.get("direction", "DESC") if order is not None else "DESC")
        elif func == "filter":
            cf.extra.update(set_type="condition", expression=gf.get("expression"))
        else:
            cf.extra["set_type"] = func
            cf.extra["members"] = members
        ds.calculations[name] = cf

    # --------------------------------------------------------- worksheet --
    def _read_worksheet(self, ws_el, wb: Workbook) -> Worksheet:
        ws = Worksheet(name=ws_el.get("name"), xml_path=self._path(ws_el))
        table = _child(ws_el, "table")
        if table is None:
            return ws
        view = _child(table, "view")
        tc_by_instance = {}
        if view is not None:
            dss = _child(view, "datasources")
            if dss is not None:
                ws.datasources = [d.get("name") for d in _children(dss, "datasource")]
            for dep in _children(view, "datasource-dependencies"):
                dsx = wb.datasource(dep.get("datasource"))
                for col_el in _children(dep, "column"):
                    # ad-hoc calculations typed on a shelf live only in the worksheet
                    nm = strip_brackets(col_el.get("name") or "")
                    if dsx is not None and _child(col_el, "calculation") is not None and nm \
                            and nm not in dsx.calculations:
                        self._read_column(col_el, dsx)
                        cf = dsx.calculations.get(nm)
                        if cf is not None:
                            cf.extra["adhoc"] = ws.name
                            n_adhoc = sum(1 for c in dsx.calculations.values()
                                          if c.extra.get("adhoc") and not c.extra.get("generated"))
                            cf.caption = f"Ad-hoc {n_adhoc} ({ws.name})"
                for ci in _children(dep, "column-instance"):
                    tc = _child(ci, "table-calc")
                    if tc is not None:
                        order_fields = [strip_brackets(o.get("field")) for o in _children(tc, "order")]
                        if tc.get("ordering-field"):            # Compute using a specific dimension
                            order_fields.append(strip_brackets(tc.get("ordering-field")))
                        inst = strip_brackets(ci.get("name"))
                        if re.search(r":\d+$", inst) and inst.count(":") >= 3:
                            inst = inst.rsplit(":", 1)[0]          # [usr:Calc:qk:1] -> usr:Calc:qk
                        tc_by_instance[(dep.get("datasource"), inst)] = {
                            "ordering_type": tc.get("ordering-type", "Rows"),
                            "ordering_fields": order_fields, "type": tc.get("type"),
                            "rank_options": tc.get("rank-options"), "aggregation": tc.get("aggregation")}
            for f in _children(view, "filter"):
                flt = self._read_filter(f, None)
                if flt and self._unset_action_filter(f, flt, wb):
                    continue
                if flt:
                    ws.filters.append(flt)
            sort_tags = ("sort", "computed-sort", "natural-sort", "manual-sort", "shelf-sort-v2")
            for s in (el for el in view.iter() if _local(el.tag) in sort_tags):
                ref = parse_field_ref(s.get("column", ""))
                using = parse_field_ref(s.get("using", "")) if s.get("using") else None
                if ref and ref.derivation != "special":     # a Measure Names sort = measure column order
                    ws.sorts.append({"field": ref, "direction": s.get("direction", "ASC"),
                                     "using": using, "class": s.get("class")})
        ws.rows = parse_shelf(_text(table, "rows"))
        ws.cols = parse_shelf(_text(table, "cols"))
        for ref in ws.rows + ws.cols:
            tc = tc_by_instance.get((ref.datasource, f"{ref.derivation}:{ref.field}:{ref.pill_type}"))
            if tc:
                ref.table_calc = tc
        panes = _child(table, "panes")
        if panes is not None:
            for pane in _children(panes, "pane"):
                mark = _child(pane, "mark")
                if mark is not None and mark.get("class"):
                    if ws.mark == "Automatic" or pane.get("id") in (None, "0"):
                        ws.mark = mark.get("class")
                enc = _child(pane, "encodings")
                if enc is not None:
                    for e in enc:
                        refs = parse_shelf(e.get("column", ""))
                        if refs:
                            ws.encodings.setdefault(_local(e.tag), []).extend(refs)
                if pane.get("y-axis-name") or pane.get("x-axis-name"):
                    pass
            if len(_children(panes, "pane")) > 2:
                ws.dual_axis = True
        self._measure_values(ws, table)
        for ref in ws.all_fields():
            tc = tc_by_instance.get((ref.datasource, f"{ref.derivation}:{ref.field}:{ref.pill_type}"))
            if tc and not ref.table_calc:
                ref.table_calc = tc
        self._rewrite_special_refs(ws, wb)
        title = None
        for t in _iter(ws_el, "title"):
            title = " ".join(x.strip() for x in t.itertext() if x.strip())
            break
        ws.title = title
        return ws

    # ------------------------------------------- table counts / quick calcs --
    @staticmethod
    def _table_of_object(ds, oid: str) -> Optional[str]:
        if oid in ds.object_tables:
            return ds.object_tables[oid]
        m = TABLE_OBJECT_RE.match(oid or "")
        if not m:
            return None
        if any(t.name == m.group(1) for t in ds.tables):
            return m.group(1)
        return ds.tables[0].name if len(ds.tables) == 1 else None

    def _synth_calc(self, ds, internal, caption, formula, ws_name, **extra):
        if internal not in ds.calculations:
            taken = {c.caption for c in ds.calculations.values()} | {c.caption for c in ds.columns.values() if c.caption}
            cap, n = caption, 2
            while cap in taken:
                cap, n = f"{caption} ({n})", n + 1
            ds.calculations[internal] = CalculatedField(internal_name=internal, caption=cap, formula=formula,
                                                        datatype="real", role="measure", type="quantitative",
                                                        extra={"adhoc": ws_name, "generated": True, **extra})
        return ds.calculations[internal]

    def _inner_aggregate(self, ds, der, field, ws_name):
        """Aggregate a quick table calculation is applied to, as Tableau formula text + caption."""
        if der in ("cnt", "count"):
            t = self._table_of_object(ds, field)
            if t is not None:
                return self._table_count(ds, field, t, ws_name)
        fname = field.replace("]", "]]")
        cap = (ds.columns[field].caption if field in ds.columns and ds.columns[field].caption else
               ds.calculations[field].caption if field in ds.calculations else field)
        if der == "usr":
            return f"[{fname}]", cap
        fn = INNER_AGG.get(der)
        if fn is None:
            return None, None
        return f"{fn}([{fname}])", f"{dict(SUM='Sum', AVG='Avg', COUNT='Count', COUNTD='Count Distinct', MIN='Min', MAX='Max', MEDIAN='Median', ATTR='Attr', STDEV='Std dev', VAR='Variance')[fn]} of {cap}"

    def _table_count(self, ds, oid, table, ws_name):
        cf = self._synth_calc(ds, f"{table} (Count)", f"{table} (Count)", f"TABLEROWS('{table}')", ws_name,
                              table_count=table)
        cf.datatype = "integer"
        return f"[{cf.internal_name}]", cf.caption

    def _rewrite_special_refs(self, ws: Worksheet, wb: Workbook):
        """'Orders (Count)' pills and quick table calculations ([pcto:sum:Sales:qk], [rank:cnt:...]) become
        generated calculations, so both validation engines and the DAX rules see ordinary formulas."""
        refs = list(ws.rows) + list(ws.cols) + [r for v in ws.encodings.values() for r in v] + list(ws.measure_values)
        refs += [f.field for f in ws.filters]
        refs += [s[k] for s in ws.sorts for k in ("field", "using") if s.get(k) is not None]
        for ref in refs:
            ds = wb.datasource(ref.datasource)
            if ds is None or ref.derivation in ("special", "none", "usr"):
                continue
            if ref.derivation in INNER_AGG and ref.derivation in ("cnt", "count"):
                t = self._table_of_object(ds, ref.field)
                if t is not None:
                    _, _ = self._table_count(ds, ref.field, t, ws.name)
                    ref.derivation, ref.field = "usr", f"{t} (Count)"
                continue
            if ref.derivation in INNER_AGG or ":" not in ref.field:
                continue
            inner_der, inner_field = ref.field.split(":", 1)
            if ref.derivation in FORECAST_DERIVATIONS:
                # Tableau forecast: keep the actual measure; the forecast model is Power BI's own
                ws.forecast = True
                ref.derivation, ref.field = inner_der, inner_field
                continue
            tc = ref.table_calc or {}
            qtype = tc.get("type")
            x, cap = self._inner_aggregate(ds, inner_der, inner_field, ws.name)
            formula = quick_calc_formula(qtype, x, tc) if x and qtype else None
            if formula is None:
                wb.warnings.append(f"Worksheet '{ws.name}': quick table calculation '{ref.derivation}' "
                                   f"({qtype or 'unknown type'}) on {ref.field} is not supported")
                continue
            opts = (tc.get("rank_options") or tc.get("aggregation") or "").replace(",", " ")
            internal = " ".join(x for x in ("Quick", qtype, opts, inner_der, inner_field) if x)
            internal = internal.replace(":", " ").replace("]", "").replace("[", "")
            self._synth_calc(ds, internal, f"{QUICK_CALC_LABEL.get(qtype, qtype)} {cap}", formula, ws.name,
                             quick=qtype)
            ref.derivation, ref.field = "usr", internal
        pds = {d.name for d in wb.datasources if d.name == "Parameters" or d.caption == "Parameters"}
        pds.add("Parameters")
        is_param = lambda r: r.datasource in pds and r.derivation in ("none", "") and any(
            r.field in (p.internal_name, p.caption) for p in wb.parameters.values())
        shelf = ws.rows + ws.cols + [x for v in ws.encodings.values() for x in v]
        for r in shelf:
            if is_param(r):
                # a parameter pill is one constant header: it does not split the marks
                p = next(p for p in wb.parameters.values() if r.field in (p.internal_name, p.caption))
                if p.caption not in ws.param_pills:
                    ws.param_pills.append(p.caption)
        if ws.param_pills:
            ws.rows = [r for r in ws.rows if not is_param(r)]
            ws.cols = [r for r in ws.cols if not is_param(r)]
            ws.encodings = {k: [r for r in v if not is_param(r)] for k, v in ws.encodings.items()}
        geo = {"Latitude (generated)", "Longitude (generated)", "Geometry (generated)"}
        if any(r.field in geo for r in ws.rows + ws.cols + [x for v in ws.encodings.values() for x in v]):
            # Tableau geocodes these from the geographic fields on the sheet: not part of the grain
            ws.generated_geo = True
            ws.rows = [r for r in ws.rows if r.field not in geo]
            ws.cols = [r for r in ws.cols if r.field not in geo]
            ws.encodings = {k: [r for r in v if r.field not in geo] for k, v in ws.encodings.items()}
        if ws.forecast:          # generated by Tableau's forecast, not in the data
            gen = lambda r: r.field == "Forecast Indicator" and r.field not in (wb.datasource(r.datasource) or
                                                                                 Datasource("")).columns
            ws.rows = [r for r in ws.rows if not gen(r)]
            ws.cols = [r for r in ws.cols if not gen(r)]
            ws.encodings = {k: [r for r in v if not gen(r)] for k, v in ws.encodings.items()}
            ws.filters = [f for f in ws.filters if not gen(f.field)]
            ws.sorts = [x for x in ws.sorts if not gen(x["field"])]

    def _measure_values(self, ws: Worksheet, table):
        """[:Measure Names] / [:Measure Values]: the Measure Names filter lists the measures shown.
        They become the worksheet's value measures (Power BI: one column per measure)."""
        shelves = (_text(table, "rows") or "") + (_text(table, "cols") or "")
        mn_filters = [f for f in ws.filters if f.field.field == ":Measure Names"]
        ws.filters = [f for f in ws.filters if not f.field.field.startswith(":Measure")]
        if ":Measure Names]" not in shelves and not mn_filters:
            return
        refs = []
        for f in mn_filters:
            for m in f.members:
                r = parse_field_ref(str(m)) if m is not None else None
                if r and r.derivation != "special":
                    refs.append(r)
        if refs:
            ws.measure_values = refs
            have = {r.key for r in ws.encodings.get("text", [])}
            ws.encodings.setdefault("text", []).extend(r for r in refs if r.key not in have)

    @staticmethod
    def _unset_action_filter(f, flt, wb) -> bool:
        """A filter on a filter-action group that keeps every value (the saved, unclicked state) filters
        nothing. A filter saved with a selection is kept, so a difference still shows in validation."""
        ds = wb.datasource(flt.field.datasource)
        if ds is None or flt.field.field not in ds.action_groups:
            return False
        return not any(_local(g.tag) == "groupfilter" and g.get("function") in ("member", "except")
                       for g in f.iter())

    def _read_filter(self, f, ds_name) -> Optional[Filter]:
        cls = f.get("class")
        ref = parse_field_ref(f.get("column", ""))
        if ref is None:
            return None
        flt = Filter(kind=cls or "categorical", datasource=ref.datasource, field=ref,
                     is_context=f.get("context") == "true", xml_path=self._path(f))
        if cls == "categorical":
            gf = _child(f, "groupfilter")
            if gf is not None:
                func = gf.get("function")
                if func == "end":
                    order = next((g for g in gf.iter() if _local(g.tag) == "groupfilter"
                                  and g.get("function") == "order"), None)
                    flt.kind = "top"
                    count = gf.get("count", "10")
                    if count.startswith("["):
                        ref_p = parse_field_ref(count)
                        flt.top_param = ref_p.field if ref_p else strip_brackets(count)
                        flt.top_n = None
                    else:
                        flt.top_n = int(float(count))
                    flt.top_direction = gf.get("end", "top")
                    flt.top_by = order.get("expression") if order is not None else None
                elif func == "except":
                    flt.exclude = True
                    flt.members = [parse_member(g.get("member")) for g in gf.iter()
                                   if _local(g.tag) == "groupfilter" and g.get("function") == "member"]
                elif func in ("union", "member"):
                    flt.members = [parse_member(g.get("member")) for g in gf.iter()
                                   if _local(g.tag) == "groupfilter" and g.get("function") == "member"]
                elif func == "level-members":
                    flt.members = []          # all values
                    flt.kind = "categorical-all"
                elif func == "filter":
                    flt.kind = "condition"
                    flt.top_by = gf.get("expression")
                else:
                    flt.raw = etree.tostring(gf).decode()
        elif cls == "quantitative":
            mn, mx = _text(f, "min"), _text(f, "max")
            flt.min = parse_member(mn) if mn is not None else None
            flt.max = parse_member(mx) if mx is not None else None
            flt.include_null = f.get("included-values") in ("all", "in-range-or-null")
        elif cls == "relative-date":
            flt.period_type = f.get("period-type", "day")
            flt.first_period = int(f.get("first-period", "0"))
            flt.last_period = int(f.get("last-period", "0"))
            flt.include_null = f.get("include-null") == "true"
            if f.get("anchor"):
                flt.raw = parse_member(f.get("anchor"))
        return flt

    # --------------------------------------------------------- dashboard --
    def _read_dashboard(self, el) -> Dashboard:
        db = Dashboard(name=el.get("name"), xml_path=self._path(el))
        size = _child(el, "size")
        if size is not None:
            db.width = int(size.get("maxwidth") or size.get("minwidth") or 1200)
            db.height = int(size.get("maxheight") or size.get("minheight") or 800)
        zones = _child(el, "zones")

        def walk(z, depth=0):
            ztype = z.get("type") or z.get("type-v2")
            name = z.get("name")
            if ztype is None and name:
                ztype = "worksheet"
            if ztype in ("layout-basic", "layout-flow"):
                ztype = "layout"
            text = None
            ft = _child(z, "formatted-text")
            if ft is not None:
                text = " ".join(t.strip() for t in ft.itertext() if t.strip())
            dz = DashboardZone(id=z.get("id"), type=ztype or "layout", name=name,
                               x=float(z.get("x", 0)), y=float(z.get("y", 0)),
                               w=float(z.get("w", 0)), h=float(z.get("h", 0)),
                               param=z.get("param"), text=text, mode=z.get("mode"))
            if dz.type != "layout":
                db.zones.append(dz)
            for c in z:
                if _local(c.tag) == "zone":
                    walk(c, depth + 1)
        if zones is not None:
            for z in _children(zones, "zone"):
                walk(z)
        return db

    def _read_action(self, a) -> Action:
        cmd = _child(a, "command")
        command = cmd.get("command", "") if cmd is not None else ""
        kind = {"tsc:tsl-filter": "filter", "tsc:brush": "highlight", "tsc:browser": "url",
                "tsc:goto-sheet": "goto-sheet", "tsc:change-parameter": "parameter",
                "tsc:edit-set": "set"}.get(command, command or "unknown")
        src = _child(a, "source")
        act = _child(a, "activation")
        out = Action(name=a.get("caption") or strip_brackets(a.get("name")), type=kind,
                     source_sheet=(src.get("worksheet") or src.get("dashboard")) if src is not None else None,
                     activation=act.get("type", "on-select") if act is not None else "on-select",
                     xml_path=self._path(a))
        if cmd is not None:
            for p in _children(cmd, "param"):
                if p.get("name") in ("target", "worksheet"):
                    out.target = p.get("value")
                if p.get("name") == "url":
                    out.url = p.get("value")
                if p.get("name") in ("field-captions", "target-fields"):
                    out.fields = [x.strip() for x in (p.get("value") or "").split(",") if x.strip()]
        return out


# ---------------------------------------------------------------- utils --
SECURITY_FUNCS = re.compile(r"\b(USERNAME|FULLNAME|USERDOMAIN|ISMEMBEROF|ISUSERNAME|ISFULLNAME|USERATTRIBUTE)\s*\(", re.I)


def _analyse(wb: Workbook):
    """Workbook-level findings: data blends and user (row-level security) filters."""
    for ws in wb.worksheets:
        used = {r.datasource for r in ws.all_fields()} - {"Parameters"}
        if len(used) > 1:
            wb.warnings.append(f"Worksheet '{ws.name}' blends {len(used)} data sources; Power BI needs a single "
                               f"model with relationships (blend converted per data source, review required).")
    for ds in wb.datasources:
        for cf in ds.calculations.values():
            if cf.formula and SECURITY_FUNCS.search(cf.formula):
                used_as_filter = any(f.field.field == cf.internal_name for f in ds.datasource_filters)
                cf.extra["security"] = True
                cf.extra["security_filter"] = used_as_filter
                wb.security_findings.append({
                    "datasource": ds.caption, "calculation": cf.caption, "formula": cf.formula,
                    "applied_as": "data source filter" if used_as_filter else "calculation",
                    "xml_path": cf.xml_path})

def _text(el, name) -> Optional[str]:
    c = _child(el, name)
    if c is None:
        return None
    return c.text


def _expr_pairs(expr) -> list:
    """Extract (left, right) operand pairs from an equality join expression tree."""
    out = []
    if expr is None:
        return out
    op = expr.get("op")
    subs = _children(expr, "expression")
    if op in ("=", "==") and len(subs) == 2:
        out.append((subs[0].get("op"), subs[1].get("op")))
    elif op and op.upper() == "AND":
        for s in subs:
            out += _expr_pairs(s)
    return out


def _split_qualified(text: str):
    """'[Orders].[customer_id]' -> ('Orders', 'customer_id')"""
    m = FIELD_REF_RE.search(text or "")
    if m:
        return m.group(1), m.group(2)
    return None, strip_brackets(text)


def _coerce(v, dt):
    if v is None:
        return None
    try:
        if dt == "integer":
            return int(float(v))
        if dt == "real":
            return float(v)
        if dt == "boolean":
            return v if isinstance(v, bool) else str(v).lower() == "true"
    except (TypeError, ValueError):
        return v
    return v


def read_workbook(path: Optional[str] = None, data: Optional[bytes] = None,
                  filename: Optional[str] = None) -> Workbook:
    return TableauReader(path, data, filename).read()
