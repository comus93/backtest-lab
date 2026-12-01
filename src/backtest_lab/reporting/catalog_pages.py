"""Read-only, explicitly selected catalog summaries for static Pages."""
from __future__ import annotations
import argparse
import csv
import re
from datetime import datetime, timezone
from html import escape
from html.parser import HTMLParser
import json
import math
from pathlib import Path
import sqlite3
from urllib.parse import quote

def _archive_created_at(db_path, archive_path):
    if not archive_path:
        return None
    repo = Path(db_path).resolve().parent.parent
    archive = (repo / archive_path).resolve()
    if not archive.is_relative_to(repo / "runs"):
        return None
    for name in ("staging.json", "manifest.json", "research/manifest.json"):
        try:
            stamp = json.loads((archive / name).read_text(encoding="utf-8-sig")).get("created_at_utc")
            if isinstance(stamp, str) and datetime.fromisoformat(stamp.replace("Z", "+00:00")).tzinfo:
                return stamp
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return None


def _verification_status(db_path, archive_path):
    if not archive_path:
        return "unknown"
    root = Path(db_path).resolve().parent.parent
    archive = (root / archive_path).resolve()
    if not archive.is_relative_to(root / "runs"):
        return "unknown"
    for name in ("research/verification.json", "verification.json"):
        try:
            data = json.loads((archive / name).read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        status = data.get("status")
        checks = data.get("checks", [])
        if status in {"fail","failed","blocked"} or any(isinstance(c,dict) and c.get("status") in {"fail","failed"} for c in checks):
            return "fail"
        if status in {"pass","passed"}:
            return "pass"
        if status == "completed" and checks and all(isinstance(c,dict) and c.get("status") in {"pass","not_applicable"} for c in checks) and any(c.get("status") == "pass" for c in checks):
            return "pass"
    return "unknown"

def export_catalog(db_path, run_keys):
    keys = sorted(set(run_keys))
    if not keys:
        raise ValueError("Explicit publication run keys required")
    db = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        runs, cases = [], []
        for key in keys:
            r = db.execute("""SELECT r.run_pk,r.run_key,r.strategy_id,s.name AS strategy_name,
                r.revision,r.run_id,r.profile,r.registration_kind,r.status,r.start_date,r.end_date,
                r.started_at,r.finished_at,r.archive_path,
                p.run_key AS parent_run_key FROM runs r JOIN strategies s USING(strategy_id)
                LEFT JOIN runs p ON p.run_pk=r.parent_run_pk WHERE r.run_key=?""", (key,)).fetchone()
            if r is None or not (r["status"] == "completed" or (r["status"] == "unknown" and r["registration_kind"] == "legacy_summary")):
                raise ValueError(f"Run not eligible for publication: {key}")
            run = dict(r); pk = run.pop("run_pk")
            path = run.pop("archive_path")
            run["verification_status"] = _verification_status(db_path, path)
            run["execution_at"] = run.pop("started_at")
            run["time_source"] = "run_started" if run["execution_at"] else "unknown"
            run["archive_created_at"] = None if run["execution_at"] else _archive_created_at(db_path, path)
            # Only expose lineage to other explicitly selected runs.
            if run["parent_run_key"] not in keys:
                run["parent_run_key"] = None
            asset_map = {}
            for a in db.execute("SELECT case_pk,symbol FROM case_assets WHERE run_pk=? AND role='trade' ORDER BY symbol", (pk,)):
                asset_map.setdefault(a["case_pk"], set()).add(a["symbol"])
            for c in db.execute("""SELECT case_pk,case_id,label,kind,start_date,end_date,currency,
                        total_return,cagr,max_drawdown,sharpe,volatility,calmar,avg_exposure
                        FROM cases WHERE run_pk=? ORDER BY case_id""", (pk,)):
                row = dict(c); row["symbols"] = sorted(asset_map.get(row.pop("case_pk"), []))
                row["run_key"] = key
                row = {k: None if isinstance(v, float) and not math.isfinite(v) else v for k,v in row.items()}
                cases.append(row)
            run["case_count"] = sum(c["run_key"] == key for c in cases)
            runs.append(run)
        return {"version": 2, "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "runs": runs, "cases": cases}
    finally:
        db.close()

_ARCHIVE_PART = re.compile(r"[A-Za-z0-9._-]+")
_SYMBOL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_CASE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def _archive_part(value):
    """One safe archive path component: no empty, dot-only, or separator value."""
    return isinstance(value, str) and value not in {".", ".."} and bool(_ARCHIVE_PART.fullmatch(value))


class _EntryLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = set()

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if isinstance(href, str):
                self.paths.add(href.removeprefix("./"))


def _report_coverage(folder, run_key, approved_ids):
    """Validate reachable HTML coverage; never infer pages from assets."""
    entry = folder / "index.html"
    manifest = folder / "report_manifest.json"
    if not entry.is_file() or not manifest.is_file():
        return set()
    if entry.resolve().parent != folder or manifest.resolve().parent != folder:
        raise ValueError("Invalid run package path")
    doc = json.loads(manifest.read_text(encoding="utf-8-sig"))
    if doc.get("version") != 1 or doc.get("run_key") != run_key or not isinstance(doc.get("pages"), list):
        raise ValueError("Invalid report manifest identity")
    links = _EntryLinks()
    links.feed(entry.read_text(encoding="utf-8", errors="replace"))
    covered, seen = set(), set()
    for item in doc["pages"]:
        path, ids = item.get("path"), item.get("case_ids")
        if not isinstance(path, str) or not path.endswith(".html") or not all(_archive_part(part) for part in path.split("/")):
            raise ValueError("Invalid detail report path")
        if path in seen:
            raise ValueError("Duplicate report file")
        seen.add(path)
        if not isinstance(ids, list) or not ids or not all(isinstance(cid,str) and _CASE_ID.fullmatch(cid) and cid in approved_ids for cid in ids):
            raise ValueError("Report includes undeclared or unapproved case")
        page = (folder / path).resolve()
        if not page.is_relative_to(folder):
            raise ValueError("Report path outside run")
        if not page.is_file() or (path != "index.html" and path not in links.paths):
            continue
        html = page.read_text(encoding="utf-8", errors="replace")
        covered.update(cid for cid in ids if _case_on_page(html, cid))
    return covered


def _case_on_page(page, case_id):
    """Token-boundary match so a case ID prefix never matches a longer case ID."""
    return bool(re.search(rf"(?<![A-Za-z0-9_]){re.escape(case_id)}(?![A-Za-z0-9_])", page))


def render_catalog(data, site, *, base="../"):
    root = Path(site).resolve()
    archive_root = (root / "research" / "archive").resolve()
    runs = []
    folders = {}
    for r in data["runs"]:
        row = dict(r)
        parts = [r["strategy_id"], r["revision"], r["run_id"]]
        if not all(_archive_part(p) for p in parts):
            raise ValueError("Invalid archive path component")
        folder = (archive_root / Path(*parts)).resolve()
        if not folder.is_relative_to(archive_root):
            raise ValueError("Invalid archive path component")
        relative = "research/archive/" + "/".join(parts)
        row["report"] = base + "/".join(quote(p) for p in relative.split("/")) + "/" if (folder / "index.html").is_file() else None
        runs.append(row)
        folders[r["run_key"]] = (folder, base + "research/archive/" + "/".join(quote(p) for p in parts) + "/")
    # Coverage is derived from an explicit Run-local package manifest.
    by_run = {}
    for case in data["cases"]:
        by_run.setdefault(case["run_key"], []).append(case)
    records = []
    for r in runs:
        children = by_run.get(r["run_key"], [])
        assets = sorted({symbol for c in children for symbol in (c.get("symbols") or []) if isinstance(symbol, str) and _SYMBOL.fullmatch(symbol)})
        strategies = sorted({c.get("label") or c["case_id"] for c in children})
        folder, _ = folders[r["run_key"]]
        approved_ids = {c["case_id"] for c in children}
        covered = len(_report_coverage(folder, r["run_key"], approved_ids))
        # Scope is the explicitly approved public cases, never the raw archive count.
        publication = "published" if children and covered == len(children) else "partial" if covered else "unpublished"
        record = {k: r.get(k) for k in ("run_id","run_key","strategy_id","revision","profile","execution_at","archive_created_at","start_date","end_date","verification_status")}
        record.update(run_name=r.get("run_name") or r.get("strategy_name") or r["strategy_id"],
                      description=r.get("description"), assets=assets, strategies=strategies,
                      publication=publication, covered_cases=covered, public_case_count=len(children),
                      report=r["report"] if covered else None)
        records.append(record)
    payload = json.dumps({"version": 3, "as_of": data.get("as_of"), "runs": records}, ensure_ascii=False, allow_nan=False).replace("<","\\u003c").replace(">","\\u003e").replace("&","\\u0026")
    template = Path(__file__).with_name("catalog_page.html").read_text(encoding="utf-8-sig")
    return template.replace("__LEGACY_HREF__", base + "legacy/").replace("__HOME_HREF__", base or "./").replace("__CATALOG_DATA__", payload, 1)


def compact_publication(data):
    """Discard obsolete duplicated performance metrics from the Pages snapshot."""
    return {"version":2, "as_of":data.get("as_of"), "runs":data["runs"],
            "cases":[{key:c[key] for key in ("run_key","case_id","label","symbols") if key in c}
                     for c in data["cases"]]}


def merge_publications(existing, addition):
    """Replace only explicitly supplied run keys; keep other published runs."""
    incoming = {r["run_key"] for r in addition["runs"]}
    old_profiles = {r["run_key"]: r["profile"] for r in existing["runs"]}
    if any(old_profiles.get(r["run_key"],r["profile"]) != r["profile"] for r in addition["runs"]):
        raise ValueError("Run identity/profile collision")
    old_runs = {r["run_key"]:r for r in existing["runs"]}
    refreshed = []
    for r in addition["runs"]:
        row = dict(r)
        for field in ("run_name","description"):
            if not row.get(field) and old_runs.get(r["run_key"],{}).get(field):
                row[field] = old_runs[r["run_key"]][field]
        refreshed.append(row)
    runs = [r for r in existing["runs"] if r["run_key"] not in incoming] + refreshed
    cases = [c for c in existing["cases"] if c["run_key"] not in incoming] + addition["cases"]
    return {"version": 2, "as_of": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "runs": sorted(runs, key=lambda r: r["run_key"]),
            "cases": sorted(cases, key=lambda c: (c["run_key"], c["case_id"]))}


def import_lite(folder, existing):
    """Project one explicitly approved, canonical LITE result without SQLite.

    Do not infer performance, execution timestamps, or symbol mappings.
    Older noncanonical archives remain accessible in Legacy until adapted.
    """
    folder = Path(folder)
    def read_json(name):
        return json.loads((folder / name).read_text(encoding="utf-8-sig"))
    m, v = read_json("manifest.json"), read_json("verification.json")
    parts = [m["strategy_id"], m["revision"], m["run_id"]]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", parts[0]) or not re.fullmatch(r"r[0-9]+", parts[1]) or not re.fullmatch(r"[0-9]{8}-[0-9]{4}", parts[2]):
        raise ValueError("Invalid run identity")
    checks = v.get("checks", [])
    if (m.get("profile") != "LITE" or m.get("status") != "completed"
            or v.get("run_id") != m["run_id"]
            or v.get("status") not in {"pass", "passed", "completed"}
            or not checks or not any(c.get("status") == "pass" for c in checks)
            or any(c.get("status") not in {"pass", "not_applicable"} for c in checks)):
        raise ValueError("LITE publication requires a completed run with passing verification")
    key = "/".join(parts)
    old = next((r for r in existing["runs"] if r["run_key"] == key), None)
    if old and old["profile"] != "LITE":
        raise ValueError("Run identity already belongs to FULL")
    execution = m.get("execution", {})
    symbols = m.get("inputs", {}).get("symbols", [])
    symbols = {x for x in symbols if isinstance(x, str)} if isinstance(symbols, list) else set()
    fields = {"total_return":"total_return", "cagr":"cagr", "max_drawdown":"max_drawdown",
              "sharpe":"sharpe", "volatility":"volatility", "calmar":"calmar",
              "avg_exposure":"avg_actual_exposure"}
    cases, seen = [], set()
    with (folder / "summary.csv").open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        required = {"case_id", "asset_id", "strategy_label", "case_kind", "start_date", "end_date", *fields.values()}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("Canonical summary.csv fields required")
        for c in reader:
            cid = c["case_id"]
            if not cid or cid in seen:
                raise ValueError("Duplicate or empty case ID")
            seen.add(cid)
            start, end = c["start_date"], c["end_date"]
            if not start or not end or datetime.fromisoformat(start) > datetime.fromisoformat(end):
                raise ValueError("Invalid case dates")
            row = {"run_key":key, "case_id":cid, "label":c["strategy_label"], "kind":c["case_kind"],
                   "start_date":start, "end_date":end, "currency":execution.get("currency"),
                   "symbols":[c["asset_id"]] if c["asset_id"] in symbols else []}
            for out, source in fields.items():
                value = float(c[source]) if c[source] not in ("", None) else None
                if value is not None and not math.isfinite(value):
                    raise ValueError("Non-finite metric; use an empty cell for missing")
                row[out] = value
            cases.append(row)
    count = m.get("cases", {})
    count = count.get("count", count.get("case_count")) if isinstance(count, dict) else None
    if not cases or count != len(cases):
        raise ValueError("Manifest/summary case count mismatch")
    started = execution.get("started_at")
    if started:
        if not datetime.fromisoformat(started.replace("Z", "+00:00")).tzinfo:
            raise ValueError("Execution timestamp must include timezone")
    run = {"run_key":key, "strategy_id":parts[0], "strategy_name":m.get("strategy_name", parts[0]),
           "run_name":m.get("run_name"), "description":m.get("description"),
           "revision":parts[1], "run_id":parts[2], "profile":"LITE", "registration_kind":"native",
           "status":"completed", "verification_status":"pass", "start_date":min(c["start_date"] for c in cases),
           "end_date":max(c["end_date"] for c in cases), "execution_at":started,
           "finished_at":execution.get("finished_at"), "time_source":"run_started" if started else "unknown",
           "archive_created_at":None, "parent_run_key":None, "case_count":len(cases)}
    return merge_publications(existing, {"runs":[run], "cases":cases})


def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="action",required=True)
    e=sub.add_parser("export");e.add_argument("--db",required=True);e.add_argument("--run",action="append",required=True);e.add_argument("--output",required=True);e.add_argument("--snapshot")
    l=sub.add_parser("import-lite");l.add_argument("--research",required=True);l.add_argument("--snapshot",required=True);l.add_argument("--output",required=True)
    b=sub.add_parser("build");b.add_argument("--snapshot",required=True);b.add_argument("--site",required=True);b.add_argument("--repo",default=".")
    a=p.parse_args()
    if a.action=="export":
        data=export_catalog(a.db,a.run)
        if a.snapshot:
            data=merge_publications(json.loads(Path(a.snapshot).read_text(encoding="utf-8-sig")),data)
        out=Path(a.output);out.parent.mkdir(parents=True,exist_ok=True)
        out.write_text(json.dumps(compact_publication(data),ensure_ascii=False,indent=2,allow_nan=False)+"\n",encoding="utf-8")
        print(f"Exported {len(data['runs'])} runs / {len(data['cases'])} cases")
    elif a.action=="import-lite":
        data=import_lite(a.research,json.loads(Path(a.snapshot).read_text(encoding="utf-8-sig")))
        out=Path(a.output);out.parent.mkdir(parents=True,exist_ok=True)
        out.write_text(json.dumps(compact_publication(data),ensure_ascii=False,indent=2,allow_nan=False)+"\n",encoding="utf-8")
        print(f"Published snapshot: {len(data['runs'])} runs / {len(data['cases'])} cases")
    else:
        from .research_index import build_index
        print(build_index(a.repo,a.site,snapshot=a.snapshot))
if __name__=="__main__":
    main()
