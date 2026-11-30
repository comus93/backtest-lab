"""Read-only, explicitly selected catalog summaries for static Pages."""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
from html import escape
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

def render_catalog(data, site):
    root = Path(site)
    runs = []
    for r in data["runs"]:
        row = dict(r)
        parts = [r["strategy_id"], r["revision"], r["run_id"]]
        if any(not p or p in {".",".."} or "/" in p or "\\" in p for p in parts):
            raise ValueError("Invalid archive path component")
        relative = "research/archive/" + "/".join(parts)
        row["report"] = "../" + "/".join(quote(p) for p in relative.split("/")) + "/" if (root / relative / "index.html").is_file() else None
        runs.append(row)
    payload = json.dumps({**data,"runs":runs}, ensure_ascii=False, allow_nan=False).replace("<","\\u003c").replace(">","\\u003e").replace("&","\\u0026")
    template = Path(__file__).with_name("catalog_page.html").read_text(encoding="utf-8-sig")
    return template.replace("__CATALOG_DATA__", payload, 1)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="action",required=True)
    e=sub.add_parser("export");e.add_argument("--db",required=True);e.add_argument("--run",action="append",required=True);e.add_argument("--output",required=True)
    b=sub.add_parser("build");b.add_argument("--snapshot",required=True);b.add_argument("--site",required=True)
    a=p.parse_args()
    if a.action=="export":
        data=export_catalog(a.db,a.run)
        out=Path(a.output);out.parent.mkdir(parents=True,exist_ok=True)
        out.write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False)+"\n",encoding="utf-8")
        print(f"Exported {len(data['runs'])} runs / {len(data['cases'])} cases")
    else:
        data=json.loads(Path(a.snapshot).read_text(encoding="utf-8-sig"))
        out=Path(a.site)/"catalog"/"index.html";out.parent.mkdir(parents=True,exist_ok=True)
        out.write_text(render_catalog(data,a.site),encoding="utf-8")
        print(out)
if __name__=="__main__":
    main()
