from pathlib import Path
import json
import sqlite3
import pytest
from backtest_lab.reporting.catalog_pages import export_catalog, render_catalog

def make_db(path):
    db = sqlite3.connect(path)
    db.executescript("""
    CREATE TABLE strategies(strategy_id TEXT,name TEXT);
    CREATE TABLE runs(run_pk INTEGER,run_key TEXT,strategy_id TEXT,revision TEXT,run_id TEXT,profile TEXT,registration_kind TEXT,status TEXT,start_date TEXT,end_date TEXT,parent_run_pk INTEGER);
    CREATE TABLE cases(run_pk INTEGER,case_pk INTEGER,case_id TEXT,label TEXT,kind TEXT,start_date TEXT,end_date TEXT,currency TEXT,metric_basis TEXT,total_return REAL,cagr REAL,max_drawdown REAL,sharpe REAL,avg_exposure REAL);
    CREATE TABLE case_assets(run_pk INTEGER,case_pk INTEGER,symbol TEXT,role TEXT);
    INSERT INTO strategies VALUES('s','Example');
    INSERT INTO runs VALUES(1,'s/r01/20261129-0005','s','r01','20261129-0005','LITE','legacy_summary','completed','2020','2025',NULL),(2,'s/r01/20261130-0001','s','r01','20261130-0001','FULL','native','staging','2020','2025',1),(3,'s/r01/20261129-0007','s','r01','20261129-0007','FULL','legacy_summary','completed','2020','2025',1);
    INSERT INTO cases VALUES(1,1,'A','<script>test</script>','trend','2020','2025','USD','index',0.2,0.1,-0.3,0.5,0.7),(2,1,'B','candidate','trend','2020','2025','USD','index',0.2,0.1,-0.3,0.5,0.7),(3,1,'C','other','trend','2020','2025','USD','index',0.2,0.1,-0.3,0.5,0.7);
    INSERT INTO case_assets VALUES(1,1,'SPY','trade'),(1,1,'QQQ','signal');
    """)
    db.execute("ALTER TABLE runs ADD COLUMN started_at TEXT")
    db.execute("ALTER TABLE runs ADD COLUMN finished_at TEXT")
    db.execute("ALTER TABLE runs ADD COLUMN archive_path TEXT")
    db.execute("UPDATE runs SET started_at='2026-11-29T04:22:25+00:00' WHERE run_pk=1")
    db.execute("ALTER TABLE cases ADD COLUMN volatility REAL")
    db.execute("ALTER TABLE cases ADD COLUMN calmar REAL")
    db.execute("UPDATE cases SET volatility=0.12,calmar=0.33")
    db.commit();db.close()

def test_export_only_explicit_completed_runs(tmp_path):
    p=tmp_path/'catalog.sqlite';make_db(p)
    data=export_catalog(p, ['s/r01/20261129-0005'])
    assert [r['run_id'] for r in data['runs']]==['20261129-0005']
    assert data['cases'][0]['symbols']==['SPY']
    assert data['cases'][0]['cagr']==.1
    assert data['cases'][0]['max_drawdown']==-.3
    assert 'archive_path' not in data['runs'][0]
    assert 'parameters_json' not in data['cases'][0]

def test_reject_staging_and_missing(tmp_path):
    p=tmp_path/'catalog.sqlite';make_db(p)
    with pytest.raises(ValueError): export_catalog(p,['s/r01/20261130-0001'])
    with pytest.raises(ValueError): export_catalog(p,['missing'])

def test_render_safe_and_only_exact_archive_links(tmp_path):
    p=tmp_path/'catalog.sqlite';make_db(p)
    data=export_catalog(p,['s/r01/20261129-0005','s/r01/20261129-0007'])
    archive=tmp_path/'research/archive/s/r01/20261129-0005';archive.mkdir(parents=True);(archive/'index.html').write_text('published')
    html=render_catalog(data,tmp_path)
    assert '<script>test</script>' not in html
    assert '../research/archive/s/r01/20261129-0005/' in html
    assert '../research/archive/s/r01/20261129-0007/' not in html
    assert '20261130-0001' not in html
    assert 'aria-live' in html



def test_legacy_unknown_can_be_published_without_claiming_completion(tmp_path):
    p=tmp_path/'catalog.sqlite';make_db(p)
    with sqlite3.connect(p) as db:
        db.execute("UPDATE runs SET status='unknown' WHERE run_pk=1")
        db.execute("UPDATE runs SET status='unknown' WHERE run_pk=2")
    data=export_catalog(p,['s/r01/20261129-0005'])
    assert data['runs'][0]['status']=='unknown'
    with pytest.raises(ValueError): export_catalog(p,['s/r01/20261130-0001'])


def test_execution_time_and_sort_controls(tmp_path):
    p=tmp_path/'data'/'catalog.sqlite';p.parent.mkdir();make_db(p)
    archive=tmp_path/'runs'/'old';archive.mkdir(parents=True)
    (archive/'staging.json').write_text(json.dumps({'created_at_utc':'2026-11-29T10:20:37+00:00'}))
    with sqlite3.connect(p) as db:
        db.execute("UPDATE runs SET archive_path='runs/old' WHERE run_pk=3")
    data=export_catalog(p,['s/r01/20261129-0005','s/r01/20261129-0007'])
    a,b=data['runs']
    assert a['execution_at']=='2026-11-29T04:22:25+00:00' and a['time_source']=='run_started'
    assert b['execution_at'] is None and b['archive_created_at']=='2026-11-29T10:20:37+00:00'
    html=render_catalog(data,tmp_path)
    for field in ('execution_at','profile','registration_kind','status','cagr','sharpe','max_drawdown'):
        assert f'data-sort="{field}"' in html
    assert 'Asia/Seoul' in html and 'aria-sort' in html


def test_case_table_prioritizes_stored_metrics(tmp_path):
    p=tmp_path/'catalog.sqlite';make_db(p)
    data=export_catalog(p,['s/r01/20261129-0005'])
    assert data['cases'][0]['volatility']==.12
    assert data['cases'][0]['calmar']==.33
    assert 'metric_basis' not in data['cases'][0]
    html=render_catalog(data,tmp_path)
    head=html.split('<thead id="caseHead">')[1].split('</thead>')[0]
    assert 'data-sort="metric_basis"' not in head
    assert head.index('data-sort="cagr"') < head.index('data-sort="start_date"')
    for key in ('execution_at','total_return','cagr','max_drawdown','sharpe','volatility','calmar','avg_exposure'):
        assert f'data-sort="{key}"' in head


def test_unified_index_uses_publication_snapshot_and_exact_reports(tmp_path):
    from backtest_lab.reporting.research_index import build_index
    p=tmp_path/'data'/'catalog.sqlite'; p.parent.mkdir(); make_db(p)
    snapshot=tmp_path/'publication'/'catalog_summary.json'; snapshot.parent.mkdir()
    snapshot.write_text(json.dumps(export_catalog(p,['s/r01/20261129-0005'])),encoding='utf-8')
    (tmp_path/'runs'/'unlisted'/'r01'/'20261129-0006').mkdir(parents=True)
    site=tmp_path/'site'
    archive=site/'research/archive/s/r01/20261129-0005'
    archive.mkdir(parents=True); (archive/'index.html').write_text('run')
    (archive/'spy_research_report.html').write_text('asset')
    preview=site/'research/review/s/r01/20261130-0001'
    preview.mkdir(parents=True); (preview/'index.html').write_text('review')
    html=build_index(tmp_path,site).read_text(encoding='utf-8')
    assert 'id="strategyRows"' in html and 'id="strategy"' in html
    assert 'href="legacy/"' in html
    assert '"report": "research/archive/s/r01/20261129-0005/spy_research_report.html"' in html
    assert '20261130-0001' not in html and 'unlisted' not in html
    assert '검증 상태' in html
    legacy=(site/'legacy/index.html').read_text(encoding='utf-8')
    assert 'data-strategy="unlisted"' in legacy
    assert 'href="../research/review/s/r01/20261130-0001/"' in legacy
    assert 'href="../research/archive/s/r01/20261129-0005/"' not in legacy
    alias=(site/'catalog/index.html').read_text(encoding='utf-8')
    assert 'url=../' in alias and 'catalog-data' not in alias


def test_lite_publication_without_db(tmp_path):
    from backtest_lab.reporting.catalog_pages import import_lite
    import csv
    folder=tmp_path/'research'; folder.mkdir()
    manifest={'contract_version':'1.1','profile':'LITE','run_id':'20261201-0001','strategy_id':'s','revision':'r01','status':'completed','execution':{'currency':'USD','started_at':'2026-12-01T03:00:00Z'},'inputs':{'symbols':['SPY']},'cases':{'count':1}}
    (folder/'manifest.json').write_text(json.dumps(manifest))
    verification={'run_id':manifest['run_id'],'status':'pass','checks':[{'check_id':'coverage','status':'pass'}]}
    (folder/'verification.json').write_text(json.dumps(verification))
    cols='case_id,asset_id,strategy_label,case_kind,start_date,end_date,total_return,cagr,max_drawdown,sharpe,volatility,calmar,avg_actual_exposure,turnover,cost_total'.split(',')
    with (folder/'summary.csv').open('w',newline='') as out:
        writer=csv.writer(out); writer.writerow(cols)
        writer.writerow(['SPY__A','SPY','Trend','strategy','2020-01-02','2025-01-02',.2,.1,-.3,.5,.12,.33,.7,.01,1])
    data=import_lite(folder,{'version':2,'runs':[],'cases':[]})
    assert data['runs'][0]['profile']=='LITE'
    assert data['runs'][0]['verification_status']=='pass'
    assert data['cases'][0]['cagr']==.1 and data['cases'][0]['avg_exposure']==.7
    assert data['cases'][0]['symbols']==['SPY']
    assert import_lite(folder,data)['runs']==data['runs']
    verification['checks'][0]['status']='fail'
    (folder/'verification.json').write_text(json.dumps(verification))
    with pytest.raises(ValueError): import_lite(folder,data)


def test_merge_preserves_unrelated_publications_and_rejects_profile_collision(tmp_path):
    from backtest_lab.reporting.catalog_pages import merge_publications
    p=tmp_path/'catalog.sqlite';make_db(p)
    lite=export_catalog(p,['s/r01/20261129-0005'])
    full=export_catalog(p,['s/r01/20261129-0007'])
    merged=merge_publications(lite,full)
    assert len(merged['runs'])==2 and len(merged['cases'])==2
    assert merge_publications(merged,lite)['cases']==merged['cases']
    full['runs'][0]['run_key']=lite['runs'][0]['run_key']
    with pytest.raises(ValueError): merge_publications(lite,full)


def test_empty_publication_keeps_unregistered_report_accessible(tmp_path):
    from backtest_lab.reporting.research_index import build_index
    site=tmp_path/'site'
    folder=site/'research/archive/old_report/r01/20260101-0001'
    folder.mkdir(parents=True); (folder/'index.html').write_text('archived')
    html=build_index(tmp_path,site).read_text(encoding='utf-8')
    assert '"runs": [], "cases": []' in html
    assert 'old_report' not in html
    assert '../research/archive/old_report/r01/20260101-0001/' in (site/'legacy/index.html').read_text(encoding='utf-8')


def test_dashboard_publication_filter(tmp_path):
    p=tmp_path/'catalog.sqlite';make_db(p)
    data=export_catalog(p,['s/r01/20261129-0005','s/r01/20261129-0007'])
    archive=tmp_path/'research/archive/s/r01/20261129-0005'
    archive.mkdir(parents=True);(archive/'index.html').write_text('published')
    html=render_catalog(data,tmp_path)
    assert 'id="publication"' in html
    assert 'value="published"' in html and 'value="unpublished"' in html
    assert 'matchesPublication(c,publication)' in html
    assert '"report": "../research/archive/s/r01/20261129-0005/"' in html
    assert '"report": null' in html
