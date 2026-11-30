# Research Catalog Pages

The public catalog is a static projection of the local Catalog SQLite, not a database replica. The source database remains on MCSVR. The current public snapshot contains only explicitly selected historical runs; an unknown legacy completion status is displayed as such, never silently upgraded to completed. Native staging/failed/blocked/unknown runs are excluded.

## Refresh after publication approval

From a checkout containing this module, using the existing Python environment:

```powershell
python -m backtest_lab.reporting.catalog_pages export --db D:\Workspace\github\backtest-lab\data\catalog.sqlite --run gold_trend_research/r01/20261129-0005 --run gold_trend_research/r01/20261129-0007 --output publication/catalog_summary.json
python -m backtest_lab.reporting.catalog_pages build --snapshot publication/catalog_summary.json --site _site
```

Supply the full explicitly approved set on each export; the snapshot is a replacement. Add future run keys only after the required publication approval. Do not export the database, local paths, settings, parameters, detailed prices, fills, or holdings. Review the snapshot diff and commit only the summary. The existing Pages workflow builds the static catalog and links it from Research Index. Detailed report links are emitted only for exact run-specific pages present in the generated site.

Run tests with `python -m pytest tests/test_catalog_pages.py tests/test_research_index.py -q`. The catalog refresh is manual; hosted Actions cannot read the local Catalog database. The page displays stored metrics without computing new performance statistics.
