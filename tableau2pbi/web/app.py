"""FastAPI web application: upload -> convert -> review -> validate -> download."""
from __future__ import annotations

import io
import json
import os
import tempfile
import time
import uuid
from datetime import date
from typing import List, Optional

import pandas as pd
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..assessment import (EstimateSettings, assess, assessment_csv, assessment_html, deployment_checklist, portfolio,
                          portfolio_csv, portfolio_html, remediation_csv, remediation_rows)
from ..catalog import catalog
from ..converter import convert
from ..formula.ast import LOD, is_aggregate
from ..formula.dax import DaxTranslator, TranslationError
from ..formula.parser import FormulaError, parse_formula
from ..parser import read_workbook
from ..pbip.writer import pbip_zip
from ..report import conversion_json, dax_mapping_csv, migration_report_html, validation_report_html
from ..validation.compare import compare_exports
from ..validation.runner import DataBinding, validate

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SAMPLES = os.path.join(ROOT, "samples", "workbooks")
SAMPLE_DB = os.path.join(ROOT, "samples", "data", "superstore.db")
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
MAX_UPLOAD = 200 * 1024 * 1024

app = FastAPI(title="Tableau to Power BI Migrator", version=__version__)
app.mount("/static", StaticFiles(directory=STATIC), name="static")
JOBS: dict = {}
PORTFOLIOS: dict = {}


def _job(job_id):
    j = JOBS.get(job_id)
    if j is None:
        raise HTTPException(404, "Conversion not found - convert the workbook again")
    return j


@app.get("/", response_class=HTMLResponse)
def index():
    with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as f:
        return f.read()


@app.get("/api/health")
def health():
    from ..ai_assist import available
    return {"status": "ok", "version": __version__, "jobs": len(JOBS), "ai_available": available()}


@app.get("/api/samples")
def samples():
    out = []
    desc = {
        "Invoice_Health.twb": "Finance showcase (procure-to-pay) · star schema · on-time %, vendor FIXED LOD, aging · Top N · parameter · USERNAME() row-level security",
        "Superstore_Sales.twb": "Relationships model · 26 calcs (LOD, table calcs, groups, sets, bins) · 4 parameters · 16 sheets · 2 dashboards",
        "Finance_CustomSQL.twb": "Custom SQL with a parameter · physical inner join · extract · LOOKUP / WINDOW_AVG",
        "HR_Analytics.twbx": "Packaged workbook with CSV data · NULL handling · FIXED LOD · RUNNING_SUM",
    }
    for f in sorted(os.listdir(SAMPLES)) if os.path.isdir(SAMPLES) else []:
        if f.lower().endswith((".twb", ".twbx")):
            out.append({"name": f, "description": desc.get(f, ""), "size": os.path.getsize(os.path.join(SAMPLES, f)),
                        "showcase": f == "Invoice_Health.twb"})
    out.sort(key=lambda x: (not x["showcase"], x["name"]))
    return out


def _do_convert(data: bytes, filename: str, join_strategy: str, sample: Optional[str]):
    t0 = time.time()
    try:
        wb = read_workbook(data=data, filename=filename)
    except Exception as e:
        raise HTTPException(400, f"Could not read the Tableau workbook: {e}")
    from ..converter import Converter
    conv = Converter(wb, join_strategy)
    res = conv.convert()
    job_id = uuid.uuid4().hex[:12]
    payload = conversion_json(res)
    payload["job_id"] = job_id
    payload["filename"] = filename
    payload["sample"] = sample
    payload["duration_s"] = round(time.time() - t0, 3)
    try:
        payload["assessment"] = assess(res)
    except ValueError:
        payload["assessment"] = None
    JOBS[job_id] = {"res": res, "conv": conv, "json": payload, "filename": filename, "sample": sample, "validation": None,
                    "join_strategy": join_strategy, "history": [], "signoff": None, "audit": [
                        {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "converted", "detail": filename}]}
    return payload


@app.post("/api/convert")
async def api_convert(file: Optional[UploadFile] = File(None), sample: Optional[str] = Form(None),
                      join_strategy: str = Form("flatten")):
    if join_strategy not in ("flatten", "star"):
        raise HTTPException(400, "join_strategy must be 'flatten' or 'star'")
    if file is not None and file.filename:
        if not file.filename.lower().endswith((".twb", ".twbx")):
            raise HTTPException(400, "Upload a Tableau workbook (.twb or .twbx)")
        data = await file.read()
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, "File is larger than 200 MB")
        return _do_convert(data, file.filename, join_strategy, None)
    if sample:
        path = os.path.join(SAMPLES, os.path.basename(sample))
        if not os.path.isfile(path):
            raise HTTPException(404, "Sample not found")
        with open(path, "rb") as f:
            return _do_convert(f.read(), os.path.basename(path), join_strategy, os.path.basename(path))
    raise HTTPException(400, "Provide a workbook file or choose a sample")


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str):
    j = _job(job_id)
    out = dict(j["json"])
    out["validation"] = j["validation"]
    out["history"] = j["history"]
    out["signoff"] = j["signoff"]
    out["audit"] = j["audit"]
    return out


def _refresh(j):
    """Re-serialise after an override (the conversion payload changed)."""
    keep = {k: j["json"][k] for k in ("job_id", "filename", "sample", "duration_s")}
    j["json"] = {**conversion_json(j["res"]), **keep, "assessment": j["json"].get("assessment") and
                 assess(j["res"], j.get("settings"))}


def _artifacts(j) -> dict:
    from ..ir import build_ir, lineage_csv
    from ..validation.gates import results_csv
    res, v = j["res"], j["validation"]
    files = {"MIGRATION_REPORT.html": migration_report_html(res, v), "DAX_MAPPING.csv": dax_mapping_csv(res),
             "lineage.csv": lineage_csv(res, v), "ir.json": json.dumps(build_ir(res, v), indent=2, default=str),
             "migration_report.json": json.dumps({**j["json"], "validation": v, "signoff": j["signoff"],
                                                  "history": j["history"], "audit": j["audit"]}, indent=2, default=str),
             ".gitignore": "*.pbix\n.pbi/localSettings.json\n.pbi/cache.abf\n"}
    a = j["json"].get("assessment") and assess(res, j.get("settings"))
    if a:
        files.update({"ASSESSMENT.html": assessment_html(a), "assessment.json": json.dumps(a, indent=2, default=str),
                      "assessment.csv": assessment_csv(a),
                      "remediation_worklist.csv": remediation_csv(remediation_rows(res, a, v)),
                      "DEPLOYMENT_CHECKLIST.md": deployment_checklist(res, v)})
    if v:
        files["VALIDATION_REPORT.html"] = validation_report_html(v)
        files["validation_results.csv"] = results_csv(v)
        files["validation.json"] = json.dumps(v, indent=2, default=str)
    if j["signoff"]:
        files["uat_signoff.json"] = json.dumps(j["signoff"], indent=2)
    return files


@app.get("/api/jobs/{job_id}/pbip")
def api_pbip(job_id: str):
    j = _job(job_id)
    res = j["res"]
    data = pbip_zip(res, _artifacts(j))
    name = os.path.splitext(j["filename"])[0]
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}_PowerBI.zip"'})


@app.get("/api/jobs/{job_id}/report", response_class=HTMLResponse)
def api_report(job_id: str):
    j = _job(job_id)
    return migration_report_html(j["res"], j["validation"])


@app.get("/api/jobs/{job_id}/mapping.csv")
def api_mapping(job_id: str):
    j = _job(job_id)
    return Response(dax_mapping_csv(j["res"]), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="DAX_MAPPING.csv"'})


@app.post("/api/jobs/{job_id}/validate")
async def api_validate(job_id: str, use_sample_data: bool = Form(False), sqlite: Optional[UploadFile] = File(None),
                       csvs: Optional[List[UploadFile]] = File(None), abs_tol: float = Form(0.01),
                       rel_tol: float = Form(0.000001), as_of: Optional[str] = Form(None),
                       scenarios: bool = Form(True)):
    j = _job(job_id)
    res = j["res"]
    tmp = tempfile.mkdtemp(prefix="t2p_")
    db_path, frames = None, {}
    if sqlite is not None and sqlite.filename:
        db_path = os.path.join(tmp, "source.db")
        with open(db_path, "wb") as f:
            f.write(await sqlite.read())
    elif use_sample_data and os.path.isfile(SAMPLE_DB):
        db_path = SAMPLE_DB
    for up in csvs or []:
        if up.filename:
            name = os.path.splitext(os.path.basename(up.filename))[0]
            frames[name] = pd.read_csv(io.BytesIO(await up.read()), dtype=str, keep_default_na=False)
            frames[os.path.basename(up.filename)] = frames[name]
    binding = DataBinding(sqlite=db_path, frames=frames, packaged=res.workbook.packaged_files)
    if not (db_path or frames or res.workbook.packaged_files):
        raise HTTPException(400, "Provide source data: the sample database, a SQLite file or CSV files")
    try:
        today = date.fromisoformat(as_of) if as_of else date(2025, 12, 31) if j["sample"] else date.today()
    except ValueError:
        raise HTTPException(400, "as_of must be YYYY-MM-DD")
    from ..validation.runner import apply_keys, apply_nullability, key_findings, nullability_findings
    found = nullability_findings(res.workbook, binding)
    mm_before = {id(r) for d in res.workbook.datasources for r in d.relationships if r.cardinality == "many-to-many"}
    mm = apply_keys(res.workbook, key_findings(res.workbook, binding))
    mm_new = [id(r) for d in res.workbook.datasources for r in d.relationships
              if r.cardinality == "many-to-many" and id(r) not in mm_before]
    if (found or mm_new) and not any(m.overridden for m in res.calc_mappings):
        from ..converter import Converter
        apply_nullability(res.workbook, found)
        if mm:
            j["audit"].append({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "profiled",
                               "detail": "Many-to-many relationships: " + ", ".join(mm)})
        conv = Converter(res.workbook, j["join_strategy"])
        res = conv.convert()
        j["res"], j["conv"] = res, conv
        _refresh(j)
        j["audit"].append({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "re-converted",
                           "detail": "Data profiling: nullable columns " + (", ".join(f["column"] for f in found) or "none")})
    rep = validate(res, binding, today=today, abs_tol=abs_tol, rel_tol=rel_tol, scenarios=scenarios).to_dict()
    from ..validation.gates import compute_gates, verdict
    rep["gates"] = compute_gates(rep, j["signoff"])
    rep["verdict"] = verdict(rep["gates"])
    j["validation"] = json.loads(json.dumps(rep, default=str))
    j["history"].append({"run": len(j["history"]) + 1, "at": rep["started"], "overall": rep["summary"]["overall"],
                         "pass_rate": rep["summary"]["pass_rate"], "verdict": rep["verdict"],
                         "overrides": sum(m.overridden for m in res.calc_mappings), "duration_s": rep["duration_s"]})
    j["audit"].append({"at": rep["started"], "event": "validated", "detail": rep["verdict"]})
    return {**j["validation"], "history": j["history"]}


@app.get("/api/jobs/{job_id}/artifact/{name}")
def api_artifact(job_id: str, name: str):
    j = _job(job_id)
    files = _artifacts(j)
    if name not in files:
        raise HTTPException(404, "Artifact not available yet (run the validation for validation artifacts)")
    ctype = {"csv": "text/csv", "json": "application/json", "html": "text/html", "md": "text/markdown"}.get(name.rsplit(".", 1)[-1], "text/plain")
    disp = "inline" if name.endswith(".html") else f'attachment; filename="{name}"'
    return Response(files[name], media_type=ctype, headers={"Content-Disposition": disp})


def _estimate_settings(rate=None, currency=None, capacity=None, sprint_weeks=None, validation_overhead=None,
                       pm_overhead=None) -> EstimateSettings:
    s = EstimateSettings()
    checks = (("hourly_rate", rate, 0, 1e6), ("capacity_per_sprint", capacity, 1, 1e5), ("sprint_weeks", sprint_weeks, 1, 8),
              ("validation_overhead", validation_overhead, 0, 5), ("pm_overhead", pm_overhead, 0, 5))
    for k, v, lo, hi in checks:
        if v is None:
            continue
        if not lo <= v <= hi:
            raise HTTPException(400, f"{k} must be between {lo} and {hi}")
        setattr(s, k, int(v) if k == "sprint_weeks" else v)
    if currency:
        s.currency = currency[:8]
    return s


@app.get("/api/jobs/{job_id}/assessment")
def api_assessment(job_id: str, rate: Optional[float] = None, currency: Optional[str] = None,
                   capacity: Optional[float] = None, sprint_weeks: Optional[int] = None,
                   validation_overhead: Optional[float] = None, pm_overhead: Optional[float] = None):
    """Re-estimate with other numbers; the settings are kept for the exported files."""
    j = _job(job_id)
    if not j["json"].get("assessment"):
        raise HTTPException(400, "This file has no data sources or worksheets to assess")
    j["settings"] = _estimate_settings(rate, currency, capacity, sprint_weeks, validation_overhead, pm_overhead)
    a = assess(j["res"], j["settings"])
    j["json"]["assessment"] = a
    return a


@app.post("/api/assess")
async def api_assess(files: List[UploadFile] = File(None), all_samples: bool = Form(False),
                     rate: Optional[float] = Form(None), currency: Optional[str] = Form(None),
                     capacity: Optional[float] = Form(None), sprint_weeks: Optional[int] = Form(None)):
    """Portfolio assessment of many workbooks: readiness, hours, sprint plan. Nothing is converted to disk."""
    st = _estimate_settings(rate, currency, capacity, sprint_weeks)
    inputs = []
    for f in files or []:
        if not f.filename:
            continue
        if not f.filename.lower().endswith((".twb", ".twbx")):
            raise HTTPException(400, f"{f.filename}: upload Tableau workbooks (.twb or .twbx)")
        data = await f.read()
        if len(data) > MAX_UPLOAD:
            raise HTTPException(413, f"{f.filename} is larger than 200 MB")
        inputs.append((f.filename, data))
    if all_samples:
        for n in sorted(os.listdir(SAMPLES)):
            if n.lower().endswith((".twb", ".twbx")):
                with open(os.path.join(SAMPLES, n), "rb") as fh:
                    inputs.append((n, fh.read()))
    if not inputs:
        raise HTTPException(400, "Upload one or more workbooks, or choose the samples")
    if len(inputs) > 200:
        raise HTTPException(400, "Assess at most 200 workbooks at a time")
    results, failed = [], []
    for name, data in inputs:
        try:
            results.append(assess(convert(read_workbook(data=data, filename=name)), st))
        except Exception as e:
            failed.append({"file": name, "error": str(e)[:300]})
    if not results:
        raise HTTPException(400, "No workbook could be read: " + "; ".join(f"{x['file']}: {x['error']}" for x in failed))
    pf = portfolio(results, st)
    pf["failed"] = failed
    pid = uuid.uuid4().hex[:12]
    PORTFOLIOS[pid] = {"portfolio": pf, "assessments": results}
    return {**pf, "portfolio_id": pid}


@app.get("/api/portfolio/{pid}/{name}")
def api_portfolio_file(pid: str, name: str):
    p = PORTFOLIOS.get(pid)
    if p is None:
        raise HTTPException(404, "Portfolio not found - run the assessment again")
    pf = p["portfolio"]
    files = {"PORTFOLIO.html": ("text/html", portfolio_html(pf)), "portfolio.csv": ("text/csv", portfolio_csv(pf)),
             "portfolio.json": ("application/json", json.dumps(pf, indent=2, default=str)),
             "assessment_detail.csv": ("text/csv", "".join(
                 assessment_csv(a) if i == 0 else assessment_csv(a).split("\n", 1)[1]
                 for i, a in enumerate(p["assessments"])))}
    if name not in files:
        raise HTTPException(404, "Unknown file")
    ctype, text = files[name]
    disp = "inline" if name.endswith(".html") else f'attachment; filename="{name}"'
    return Response(text, media_type=ctype, headers={"Content-Disposition": disp})


@app.post("/api/jobs/{job_id}/override")
async def api_override(job_id: str, payload: dict):
    from ..converter import apply_override
    j = _job(job_id)
    obj, dax = (payload or {}).get("object", ""), (payload or {}).get("dax", "").strip()
    if not obj or not dax:
        raise HTTPException(400, "object and dax are required")
    try:
        m = apply_override(j["res"], obj, dax, (payload or {}).get("note", ""), (payload or {}).get("source", "manual"))
    except KeyError as e:
        raise HTTPException(404, str(e))
    except ValueError as e:
        raise HTTPException(400, f"Override rejected: {e}")
    _refresh(j)
    if j["validation"]:
        j["validation"]["stale"] = True
    j["audit"].append({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "override",
                       "detail": f"{obj}: {m.original_dax} -> {dax}"})
    return {"ok": True, "mapping": {**m.__dict__, "classification": m.classification},
            "message": "Override applied. Re-run validation to verify the numbers."}


@app.post("/api/jobs/{job_id}/ai-suggest")
async def api_ai_suggest(job_id: str, payload: dict):
    from ..ai_assist import AIUnavailable, suggest
    j = _job(job_id)
    obj = (payload or {}).get("object", "")
    m = next((x for x in j["res"].calc_mappings if x.pbi_object == obj or x.tableau_name == obj), None)
    if m is None:
        raise HTTPException(404, f"No calculation '{obj}'")
    try:
        out = suggest(j["res"], m, client=app.state.ai_client if hasattr(app.state, "ai_client") else None)
    except AIUnavailable as e:
        raise HTTPException(400, str(e))
    j["audit"].append({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "event": "ai-suggestion", "detail": obj})
    return out


@app.post("/api/jobs/{job_id}/signoff")
async def api_signoff(job_id: str, payload: dict):
    from ..validation.gates import compute_gates, make_signoff, verdict
    j = _job(job_id)
    if not j["validation"]:
        raise HTTPException(400, "Run the validation before recording the business sign-off")
    try:
        so = make_signoff((payload or {}).get("approver", ""), (payload or {}).get("decision", ""),
                          (payload or {}).get("notes", ""))
    except ValueError as e:
        raise HTTPException(400, str(e))
    so["validation_run"] = len(j["history"])
    so["validation_verdict_before"] = j["validation"].get("verdict")
    j["signoff"] = so
    for c in j["validation"]["checks"]:
        if c["gate"] == 5:
            c["status"] = {"approved": "PASS", "approved-with-redesign": "WARN", "rejected": "FAIL"}[so["decision"]]
            c["detail"] = f"{so['decision']} by {so['approver']} on {so['recorded_at']}. {so['notes']}".strip()
    j["validation"]["gates"] = compute_gates(j["validation"], so)
    j["validation"]["verdict"] = verdict(j["validation"]["gates"])
    j["audit"].append({"at": so["recorded_at"], "event": "signoff", "detail": f"{so['decision']} by {so['approver']}"})
    return {"signoff": so, "gates": j["validation"]["gates"], "verdict": j["validation"]["verdict"]}


@app.get("/api/jobs/{job_id}/validation/report", response_class=HTMLResponse)
def api_validation_report(job_id: str):
    j = _job(job_id)
    if not j["validation"]:
        raise HTTPException(404, "Run the validation first")
    return validation_report_html(j["validation"])


@app.post("/api/translate")
async def api_translate(payload: dict):
    formula = (payload or {}).get("formula", "")
    job_id = (payload or {}).get("job_id")
    if not formula.strip():
        raise HTTPException(400, "Enter a Tableau formula")
    try:
        ast = parse_formula(formula)
    except FormulaError as e:
        return {"ok": False, "error": f"Syntax error: {e}"}
    if job_id and job_id in JOBS:
        from ..converter import _DsResolver
        res = JOBS[job_id]["res"]
        conv = JOBS[job_id]["conv"]
        resolver = _DsResolver(conv, res.workbook.datasources[0])
        schema = f"Workbook: {res.workbook.name}"
    else:
        from ..catalog import DemoResolver
        resolver = DemoResolver()
        schema = "Demo schema (Orders / Customers / Products)"
    tr = DaxTranslator(resolver)
    try:
        if isinstance(ast, LOD) and ast.kind in ("INCLUDE", "EXCLUDE"):
            r = tr.lod_measure(ast, "sum")
        else:
            agg = is_aggregate(ast, resolver.calc) or any(
                getattr(n, "name", "") in __import__("tableau2pbi.formula.ast", fromlist=["TABLE_CALCS"]).TABLE_CALCS
                for n in ast.walk())
            addressing = None
            if not job_id:
                addressing = [("Products", "Category")]
            r = tr.translate(ast, "agg" if agg else "row", addressing=addressing)
    except TranslationError as e:
        return {"ok": False, "error": str(e), "schema": schema}
    return {"ok": True, "dax": r.expression, "object": "Measure" if r.mode == "agg" else "Calculated column",
            "status": r.status, "warnings": r.warnings, "functions": sorted(r.functions), "schema": schema}


@app.get("/api/catalog")
def api_catalog():
    return catalog()


@app.post("/api/compare")
async def api_compare(tableau: UploadFile = File(...), powerbi: UploadFile = File(...),
                      keys: Optional[str] = Form(None), abs_tol: float = Form(0.01)):
    def read(up, data):
        if up.filename.lower().endswith((".xlsx", ".xls")):
            return pd.read_excel(io.BytesIO(data), dtype=str)
        return pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, sep=None, engine="python")
    t = read(tableau, await tableau.read())
    p = read(powerbi, await powerbi.read())
    k = [x.strip() for x in keys.split(",")] if keys else None
    try:
        return json.loads(json.dumps(compare_exports(t, p, k, None, abs_tol), default=str))
    except KeyError as e:
        raise HTTPException(400, f"Column not found in both files: {e}")


def main(host="127.0.0.1", port=8000):
    import uvicorn
    uvicorn.run(app, host=host, port=port)
