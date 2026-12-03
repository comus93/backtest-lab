from pathlib import Path
import json
import sqlite3
import pytest
from backtest_lab.reporting.catalog_pages import export_catalog, render_catalog


def published_records(html):
    payload = html.split('<script type="application/json" id="catalog-data">', 1)[1].split('</script>', 1)[0]
    return json.loads(payload)


def make_asset_catalog(assets, kinds=6):
    run_key = 's/r01/20261201-0002'
    run = {'run_key': run_key, 'strategy_id': 's', 'strategy_name': 'Example', 'revision': 'r01',
           'run_id': '20261201-0002', 'profile': 'LITE', 'registration_kind': 'native',
           'status': 'completed', 'verification_status': 'pass', 'start_date': '2020-01-02',
           'end_date': '2025-01-02', 'execution_at': None, 'finished_at': None,
           'time_source': 'unknown', 'archive_created_at': None, 'parent_run_key': None,
           'case_count': len(assets) * kinds}
    cases = []
    for asset in assets:
        for number in range(kinds):
            cases.append({'run_key': run_key, 'case_id': f'{asset}__C{number}', 'label': asset,
                          'kind': 'trend', 'start_date': '2020-01-02', 'end_date': '2025-01-02',
                          'currency': 'USD', 'total_return': .1, 'cagr': .05, 'max_drawdown': -.2,
                          'sharpe': .4, 'volatility': .1, 'calmar': .25, 'avg_exposure': .8,
                          'symbols': [asset]})
    return {'version': 2, 'as_of': '2026-12-01T00:00:00+00:00', 'runs': [run], 'cases': cases}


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
    assert published_records(html)['runs'][0]['publication']=='unpublished'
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
    for field in ('execution_at','profile','run_name','verification_status','publication','start_date'):
        assert f'data-sort="{field}"' in html
    assert 'Asia/Seoul' in html and 'aria-sort' in html


def test_index_does_not_duplicate_stored_metrics(tmp_path):
    p=tmp_path/'catalog.sqlite';make_db(p)
    data=export_catalog(p,['s/r01/20261129-0005'])
    assert data['cases'][0]['volatility']==.12
    assert data['cases'][0]['calmar']==.33
    html=render_catalog(data,tmp_path)
    assert 'caseHead' not in html
    assert 'cagr' not in html and 'volatility' not in html
    from backtest_lab.reporting.catalog_pages import compact_publication
    compact=compact_publication(data)
    assert set(compact['cases'][0])=={'run_key','case_id','label','symbols'}


def test_unified_index_uses_publication_snapshot_and_exact_reports(tmp_path):
    from backtest_lab.reporting.research_index import build_index
    p=tmp_path/'data'/'catalog.sqlite'; p.parent.mkdir(); make_db(p)
    snapshot=tmp_path/'publication'/'catalog_summary.json'; snapshot.parent.mkdir()
    snapshot.write_text(json.dumps(export_catalog(p,['s/r01/20261129-0005'])),encoding='utf-8')
    (tmp_path/'runs'/'unlisted'/'r01'/'20261129-0006').mkdir(parents=True)
    site=tmp_path/'site'
    archive=site/'research/archive/s/r01/20261129-0005'
    archive.mkdir(parents=True); (archive/'index.html').write_text('run')
    publish_package(archive,'s/r01/20261129-0005',{'spy_research_report.html':['A']})
    preview=site/'research/review/s/r01/20261130-0001'
    preview.mkdir(parents=True); (preview/'index.html').write_text('review')
    html=build_index(tmp_path,site).read_text(encoding='utf-8')
    assert 'id="runRows"' in html and 'id="strategyRows"' not in html
    assert 'href="legacy/"' in html
    assert published_records(html)['runs'][0]['report']=='research/archive/s/r01/20261129-0005/'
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


def test_snapshot_merge_retains_baseline_and_compacts_approved_full_cases():
    from backtest_lab.reporting.catalog_pages import compact_publication, merge_publications

    baseline = compact_publication(make_asset_catalog(['SPY', 'QQQ', 'GLD'], kinds=6))
    baseline['runs'][0]['profile'] = 'FULL'
    baseline['runs'][0]['run_name'] = 'Official baseline'
    baseline_run = dict(baseline['runs'][0])
    baseline_cases = [dict(case) for case in baseline['cases']]
    run_key = 'gold_trend_research/r02/20261203-0001'
    assets = ('SPY', 'GLD', 'MCHI', 'INDA', 'EWJ')
    strategies = ('BH', 'TREND25', 'PYRAMID')
    cases = [
        {'run_key': run_key, 'case_id': f'{asset}__{strategy}', 'label': strategy,
         'symbols': [asset], 'total_return': 0.5, 'currency': 'USD'}
        for asset in assets for strategy in strategies
    ]
    addition = {'runs': [{'run_key': run_key, 'profile': 'FULL', 'case_count': 15}],
                'cases': cases}
    merged = compact_publication(merge_publications(baseline, addition))

    assert baseline_run in merged['runs']
    assert [case for case in merged['cases'] if case['run_key'] == baseline_run['run_key']] == sorted(
        baseline_cases, key=lambda case: case['case_id']
    )
    approved = [case for case in merged['cases'] if case['run_key'] == run_key]
    assert {case['case_id'] for case in approved} == {
        f'{asset}__{strategy}' for asset in assets for strategy in strategies
    }
    assert len(approved) == 15
    assert all(set(case) == {'run_key', 'case_id', 'label', 'symbols'} for case in approved)
    assert all(case['symbols'] == [case['case_id'].split('__')[0]] for case in approved)


def test_empty_publication_keeps_unregistered_report_accessible(tmp_path):
    from backtest_lab.reporting.research_index import build_index
    site=tmp_path/'site'
    folder=site/'research/archive/old_report/r01/20260101-0001'
    folder.mkdir(parents=True); (folder/'index.html').write_text('archived')
    html=build_index(tmp_path,site).read_text(encoding='utf-8')
    assert published_records(html)['runs']==[]
    assert 'old_report' not in html
    assert '../research/archive/old_report/r01/20260101-0001/' in (site/'legacy/index.html').read_text(encoding='utf-8')


def publish_package(folder, key, pages, *, link=True):
    folder.mkdir(parents=True,exist_ok=True)
    for name,ids in pages.items():
        page=folder/name; page.parent.mkdir(parents=True,exist_ok=True)
        page.write_text(" ".join(json.dumps(cid) for cid in ids),encoding="utf-8")
    if "index.html" not in pages:
        (folder/"index.html").write_text("".join(f'<a href="{name}">Open</a>' for name in pages) if link else "No links",encoding="utf-8")
    (folder/"report_manifest.json").write_text(json.dumps({"version":1,"run_key":key,"pages":[{"path":name,"case_ids":ids} for name,ids in pages.items()]}),encoding="utf-8")


def test_dashboard_publication_filter(tmp_path):
    data=make_asset_catalog(['SPY'],kinds=1)
    folder=tmp_path/'research/archive/s/r01/20261201-0002'
    folder.mkdir(parents=True)
    (folder/'index.html').write_text('run index')
    html=render_catalog(data,tmp_path)
    assert 'id="publication"' in html
    for value in ('published','partial','unpublished'):
        assert f'value="{value}"' in html
    row=published_records(html)['runs'][0]
    assert row['publication']=='unpublished' and row['report'] is None
    publish_package(folder,data['runs'][0]['run_key'],{'index.html':['SPY__C0']})
    row=published_records(render_catalog(data,tmp_path))['runs'][0]
    assert row['publication']=='published'
    assert row['covered_cases']==1
    assert row['report']=='../research/archive/s/r01/20261201-0002/'
    assert 'dashboards' not in row


def test_run_package_covers_eighteen_cases_and_one_entry_link(tmp_path):
    assets=['SPY','QQQ','GLD','EEM','EWJ','EWY','SLV','USO']
    data=make_asset_catalog(assets)
    folder=tmp_path/'research/archive/s/r01/20261201-0002'
    publish_package(folder,data['runs'][0]['run_key'],{f'{asset.lower()}_research_report.html':[f'{asset}__C{n}' for n in range(6)] for asset in ('SPY','QQQ','GLD')})
    row=published_records(render_catalog(data,tmp_path,base=''))['runs'][0]
    assert row['publication']=='partial'
    assert row['public_case_count']==48 and row['covered_cases']==18
    assert row['report']=='research/archive/s/r01/20261201-0002/'
    assert 'dashboards' not in row


def test_run_index_alone_leaves_run_unpublished(tmp_path):
    data=make_asset_catalog(['SPY','EEM'],kinds=2)
    folder=tmp_path/'research/archive/s/r01/20261201-0002'
    folder.mkdir(parents=True);(folder/'index.html').write_text('run index')
    (folder/'spy_research_report.html').write_text('"SPY__C0"')
    row=published_records(render_catalog(data,tmp_path,base=''))['runs'][0]
    assert row['publication']=='unpublished' and row['covered_cases']==0
    assert row['report'] is None


def test_report_groups_are_not_asset_keys_and_cover_multisymbol_cases(tmp_path):
    data=make_asset_catalog(['SPY'],kinds=3)
    data['cases'][1]['symbols']=['SPY','QQQ']
    folder=tmp_path/'research/archive/s/r01/20261201-0002'
    publish_package(folder,data['runs'][0]['run_key'],{'parameter/symmetric.html':['SPY__C0','SPY__C1'],'asymmetric.html':['SPY__C1','SPY__C2']})
    row=published_records(render_catalog(data,tmp_path,base=''))['runs'][0]
    assert row['publication']=='published'
    assert row['covered_cases']==3 and row['public_case_count']==3
    assert row['assets']==['QQQ','SPY']
    assert row['report']=='research/archive/s/r01/20261201-0002/'


def test_report_manifest_requires_exact_case_token(tmp_path):
    data=make_asset_catalog(['SPY'],kinds=4)
    for c,cid in zip(data['cases'],('SPY__TREND2','SPY__TREND25','SPY__BH','SPY__PRIVATE')):
        c['case_id']=cid
    folder=tmp_path/'research/archive/s/r01/20261201-0002'
    publish_package(folder,data['runs'][0]['run_key'],{'trend.html':['SPY__TREND2','SPY__TREND25','SPY__BH']})
    (folder/'trend.html').write_text('"SPY__TREND25" "SPY__BH"')
    row=published_records(render_catalog(data,tmp_path,base=''))['runs'][0]
    assert row['covered_cases']==2 and row['public_case_count']==4
    assert row['publication']=='partial'


def test_report_manifest_requires_reachable_page_and_entry(tmp_path):
    data=make_asset_catalog(['SPY'],kinds=1)
    folder=tmp_path/'research/archive/s/r01/20261201-0002'
    publish_package(folder,data['runs'][0]['run_key'],{'parameter.html':['SPY__C0']},link=False)
    row=published_records(render_catalog(data,tmp_path,base=''))['runs'][0]
    assert row['publication']=='unpublished'
    (folder/'index.html').write_text('<a href="parameter.html">Open</a>')
    (folder/'parameter.html').unlink()
    assert published_records(render_catalog(data,tmp_path))['runs'][0]['report'] is None


def test_report_manifest_rejects_wrong_identity_private_case_and_traversal(tmp_path):
    data=make_asset_catalog(['SPY'],kinds=1)
    key=data['runs'][0]['run_key']
    folder=tmp_path/'research/archive/s/r01/20261201-0002'
    publish_package(folder,key,{'param.html':['SPY__C0']})
    m=folder/'report_manifest.json'
    for other_key,path,ids in [('wrong','param.html',['SPY__C0']),(key,'../outside.html',['SPY__C0']),(key,'param.html',['PRIVATE'])]:
        m.write_text(json.dumps({'version':1,'run_key':other_key,'pages':[{'path':path,'case_ids':ids}]}))
        with pytest.raises(ValueError): render_catalog(data,tmp_path)


def test_render_rejects_unsafe_archive_components(tmp_path):
    data=make_asset_catalog(['SPY'],kinds=1)
    data['runs'][0]['strategy_id']='../escape'
    with pytest.raises(ValueError): render_catalog(data,tmp_path)
    data=make_asset_catalog(['SPY'],kinds=1)
    data['runs'][0]['run_id']='..'
    with pytest.raises(ValueError): render_catalog(data,tmp_path)
    data=make_asset_catalog(['SPY'],kinds=1)
    data['runs'][0]['revision']='r01/../r02'
    with pytest.raises(ValueError): render_catalog(data,tmp_path)
    assert not (tmp_path/'escape').exists()


def test_run_only_payload_and_partial_coverage(tmp_path):
    data=make_asset_catalog(['SPY','QQQ','GLD'],kinds=2)
    data['runs'][0]['description']='A comparison run'
    folder=tmp_path/'research/archive/s/r01/20261201-0002'
    publish_package(folder,data['runs'][0]['run_key'],{'symmetric.html':['SPY__C0','SPY__C1'],'asymmetric.html':['QQQ__C1']})
    html=render_catalog(data,tmp_path,base='')
    payload=published_records(html)
    assert set(payload)=={'version','as_of','runs'}
    row=payload['runs'][0]
    assert row['assets']==['GLD','QQQ','SPY']
    assert row['description']=='A comparison run'
    assert row['publication']=='partial'
    assert row['covered_cases']==3 and row['public_case_count']==6
    assert row['report']=='research/archive/s/r01/20261201-0002/'
    assert 'dashboards' not in row
    assert 'caseRows' not in html and 'strategyRows' not in html
    assert 'cagr' not in html and 'SPY__C1' not in html
    assert 'value="partial"' in html


def test_run_id_is_visible_sortable_and_single_dashboard_entry(tmp_path):
    data=make_asset_catalog(['SPY'],kinds=1)
    folder=tmp_path/'research/archive/s/r01/20261201-0002'
    publish_package(folder,data['runs'][0]['run_key'],{'index.html':['SPY__C0']})
    html=render_catalog(data,tmp_path,base='')
    assert 'data-sort="run_id">Run ID</button>' in html
    assert html.index('data-sort="run_id"') < html.index('data-sort="execution_at"')
    assert 'a.textContent=r.run_id' in html
    assert 'a.href=r.report' in html
    assert 'sub(name,r.run_id)' not in html
    assert 'a.textContent="Open"' not in html
    assert 'add(tr,"run-id",r.report?"":r.run_id)' in html
    assert published_records(html)['runs'][0]['report']=='research/archive/s/r01/20261201-0002/'


def test_strategy_revision_has_independent_sortable_column(tmp_path):
    html=render_catalog(make_asset_catalog(['SPY'],kinds=1),tmp_path,base='')
    assert 'data-sort="strategy_revision">Strategy ID - Revision</button>' in html
    assert html.index('data-sort="run_name"') < html.index('data-sort="strategy_revision"') < html.index('data-sort="run_id"')
    assert 'add(tr,"strategy-revision",strategyRevision(r))' in html
    assert 'sub(name,r.strategy_id+"-"+r.revision)' not in html
    assert 'td.colSpan=11' in html
