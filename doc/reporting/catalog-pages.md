# Backtest-Lab unified publication index

The root GitHub Pages URL is the single Run-level navigation list. Run and Case storage remain independent of Pages.
The publication snapshot is a static, explicitly approved projection of stored results,
not a new database, a replica of the local database, or a live SQLite connection.
The research SQLite on MCSVR remains independent of Pages.

## Navigation

- `/`: one row per published catalog Run, showing Run name/ID, actual execution
  time (KST), profile, assets, strategies, description, backtest period,
  verification, Dashboard publication state and exact report links.
  Search matches Run, assets, strategies and description. Profile, publication,
  verification and column sorting are supported. There are no separate Strategy
  or Case tables, duplicated performance statistics, Baseline markers or Run
  version/history management. Performance analysis remains in detailed HTML.
  Publication is complete when all approved public cases have exact detail
  coverage, partial when only some do, and unpublished when none do.
  The public HTML embeds only aggregated Run records; individual case IDs are
  used at build time to prove exact report coverage, not shown as rows.
- `/legacy/`: historical document/run discovery, existing unversioned research
  dashboards, unregistered archives and previously approved review previews.
  A review preview is not an official Run promotion. Registered exact-run links
  are not duplicated here; legacy document/overview links remain accessible.
- `/catalog/`: compatibility redirect to the root (no second catalog payload).
- Existing detailed report paths remain unchanged. Dashboard links resolve
  only within the exact-run archive under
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
unique case IDs. Performance values remain in the original research outputs. Input symbols are linked only when
the asset ID explicitly matches a declared symbol; otherwise no symbol is inferred.
The adapter projects the stored verification status, not a new independent
verification of the research. Noncanonical legacy mappings require an explicit
adapter; failed, blocked and staging runs are not admitted. Existing legacy
unknown execution/verification statuses remain unknown. Future LITE runs may use
this same import command without MCSVR access; publication itself stays explicit.

Both paths use the same snapshot format and retain previously approved unrelated
runs. Identical run keys with a different profile are rejected. A full refresh
without `--snapshot` remains a deliberate replacement of the snapshot.

The persisted publication snapshot contains Run metadata and only
`run_key`, `case_id`, `label`, `symbols` for individual approved cases; the
CLI removes duplicated numeric metrics and per-case dates and currency.
Display names and descriptions can be set explicitly on the Run publication
record; merge preserves them when a refreshed source has no replacement.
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
Official 20261201-0002 has three exact asset reports (18 of 48 approved public cases). Existing archives and review links remain intact. This change does not alter research schema, strategy implementation, archives, or official promotion. Decisions on future Baseline and Run version management are deferred.
