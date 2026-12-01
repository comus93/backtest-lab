# Backtest-Lab unified publication index

The root GitHub Pages URL is the single entry point for Strategies / Runs / Cases.
The publication snapshot is a static, explicitly approved projection of stored results,
not a new database, a replica of the local database, or a live SQLite connection.
The research SQLite on MCSVR remains independent of Pages.

## Navigation

- `/`: published strategies, run history, and case metrics from
  `publication/catalog_summary.json`. Strategy selection filters Runs and Cases;
  selecting a Run filters Cases. Profile, search, sorting and stored metrics are retained. The Dashboard publication filter shows all, published, or unpublished cases based on the presence of the case's own exact published asset report link, independently of execution and verification status. A run index alone does not mark its cases published.
- `/legacy/`: historical document/run discovery, existing unversioned research
  dashboards, unregistered archives and previously approved review previews.
  A review preview is not an official Run promotion. Registered exact-run links
  are not duplicated here; legacy document/overview links remain accessible.
- `/catalog/`: compatibility redirect to the root (no second catalog payload).
- Existing detailed report paths remain unchanged. Run links point only to
  existing exact-run archive index pages under
  `research/archive/<strategy_id>/<revision>/<run_id>/`. A case link points only
  to an existing matching asset HTML for that case's single declared symbol in
  that exact run, and only when that page contains the case's exact ID as a
  complete token; otherwise the case is unpublished and has no detail link. A
  run index is never substituted for a case link, so the presence of a run does
  not mark its cases published. Cases with multiple or unmatched symbols, or a
  page that does not include the case, also have no detail link. Legitimate
  legacy asset HTML under the same run archive is retained. No link is
  fabricated from an unversioned/latest report.
  For a new approved static report package, commit only the report files under
  `publication/archive/<strategy_id>/<revision>/<run_id>/`. Pages copies this
  tree before building the unified index; review files remain under
  `publication/review/`. Do not treat preview publication as official promotion.

## Refresh after explicit publication approval

FULL or already registered historical LITE/FULL results: extract an approved
subset from the existing local research catalog, merging into the existing
publication snapshot rather than replacing unrelated runs.

```powershell
python -m backtest_lab.reporting.catalog_pages export --db D:\Workspace\github\backtest-lab\data\catalog.sqlite --run gold_trend_research/r01/20261129-0007 --snapshot publication/catalog_summary.json --output publication/catalog_summary.json
```

Canonical LITE results: use the approved run's existing `research/` folder,
with `manifest.json`, `verification.json`, and `summary.csv` in the standard
Run Output Contract shape. No SQLite conversion or new calculations are needed.

```powershell
python -m backtest_lab.reporting.catalog_pages import-lite --research runs/<strategy_id>/<revision>/<run_id>/research --snapshot publication/catalog_summary.json --output publication/catalog_summary.json
```

Use this command only when the run and **all** summary cases have publication approval.
The adapter requires completed LITE status, matching verification run ID, recorded
passing checks, matching case count, canonical ratio-valued summary fields and
unique case IDs. Unknown metrics remain null. Input symbols are linked only when
the asset ID explicitly matches a declared symbol; otherwise no symbol is inferred.
The adapter projects the stored verification status, not a new independent
verification of the research. Noncanonical legacy mappings require an explicit
adapter; failed, blocked and staging runs are not admitted. Existing legacy
unknown execution/verification statuses remain unknown. Future LITE runs may use
this same import command without MCSVR access; publication itself stays explicit.

Both paths use the same snapshot format and retain previously approved unrelated
runs. Identical run keys with a different profile are rejected. A full refresh
without `--snapshot` remains a deliberate replacement of the snapshot.

Do not export the database, local paths, settings, parameters, detailed prices,
fills, or holdings. Review the summary diff before committing. Build:

```powershell
python -m backtest_lab.reporting.research_index --repo . --site _site
python -m pytest tests/test_catalog_pages.py tests/test_research_index.py -q
```

The existing Pages workflow builds detailed reports and copies approved review
HTML before the unified index; it does not access the local DB or rerun research
for the index. Current historical Runs 20261129-0005 and 20261129-0007 have no
exact published archive HTML in the snapshot's site, so they show no detail link.
Previously published candidate review HTML remains accessible via Legacy until
explicit catalog publication approval. This change does not alter research
schema, strategy implementation, archives, run status or official promotion.
