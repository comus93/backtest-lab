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
  or Case tables, duplicated performance statistics or Baseline markers.
  Strategy/Revision and Run identity follow the Run Output Contract §2.5. Performance analysis remains in detailed HTML.
  Publication is complete when all approved public cases have exact detail
  coverage, partial when only some do, and unpublished when none do.
  The public HTML embeds only aggregated Run records; individual case IDs are
  used at build time to prove exact report coverage, not shown as rows.
- `/legacy/`: historical document/run discovery, existing unversioned research
  dashboards, unregistered archives and previously approved review previews.
  A review preview is not an official Run promotion. Registered exact-run links
  are not duplicated here; legacy document/overview links remain accessible.
- `/catalog/`: compatibility redirect to the root (no second catalog payload).
- Run identity is `strategy_id/revision/run_id`. Display the strategy as
  `strategy_id-rNN` and Run ID separately; do not introduce a Dashboard ID
  or parent Revision/Run tracking requirement. The existing nullable parent
  field is retained for compatibility. One Run has one logical Dashboard and
  one entry URL, `research/archive/<strategy_id>/<revision>/<run_id>/`.
  The Run entry `index.html` may itself contain charts, or link to multiple
  internal HTML files according to the research design (asset, parameter,
  portfolio, etc.). The main Index displays a separate sortable Strategy ID - Revision column (`strategy_id-rNN`) between Run Name and Run ID. The main Index exposes the Run ID in its own sortable column near Run Name; the ID itself is the sole Dashboard link for published or partially published Runs. Unpublished IDs are plain text.
- The approved Run package must contain `index.html` and
  `report_manifest.json` (version 1, exact `run_key`, `pages` list of
  relative HTML `path` and approved `case_ids`). Example:
  ```json
  {"version":1,"run_key":"example/r01/20261201-0001","pages":[{"path":"parameter_compare.html","case_ids":["CASE_A","CASE_B"]}]}
  ```
  Each listed page must exist inside the exact Run folder, be directly linked
  from its entry (or be index.html itself), and contain the declared case ID
  tokens. Coverage is the union of verified approved case IDs, not number
  of files, assets or links. Repeated cases are counted once. Missing
  manifests/entries/pages do not confer publication. Unsafe paths, wrong
  run identity and unapproved IDs are rejected. No filename inference from
  asset symbols. This is a static file inventory, not a second managed entity
  or DB schema. Future renderer/adapters must emit the approved package;
  the current Momentum renderer's SPY/QQQ/GLD grouping is a study-specific
  implementation, not a common contract.
- Commit only approved files under
  `publication/archive/<strategy_id>/<revision>/<run_id>/`. The existing
  Pages copy step publishes the package before constructing the Index.
  Review files remain under `publication/review/`. Existing detailed
  URLs are retained. Official 0002 is the first package under this contract.

## Run and Revision lifecycle

[Run Output Contract §2.5](../run-output-contract.md#25-strategy-revision--run--dashboard-관리-규약-2026-12-01) is the authoritative management rule. Increment Revision for a change to the core strategy logic, use independent Run IDs for experiments within a revision, preserve existing archives, and do not require parent lineage. A Run's displayed ID is the sole entry link. The existing date/serial allocator remains unchanged pending FULL/LITE harmonization.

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
approved report packages, so their Run IDs remain plain text.
Official 20261201-0002 has three exact asset reports (18 of 48 approved public cases). Existing archives and review links remain intact. This change does not alter research schema, strategy implementation, archives, or official promotion. Baseline UI remains deferred. Revision is a separate existing column, sequential per Strategy ID; core logic changes require a new revision, ordinary parameter/asset/period experiments create new Runs under the same revision. Existing date/serial Run ID format is retained. Harmonizing FULL/LITE allocator collision/date rules is a separate task pending final agreement; no prior IDs are renumbered.
