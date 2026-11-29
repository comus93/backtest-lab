import numpy as np
import pandas as pd
import pytest

from backtest_lab.strategies.gold_trend_research.r01 import heikin_ashi, run_gold
from backtest_lab.reporting.gold_trend_research_report import build_gold_charts, render


def test_heikin_ashi_recursive_and_causal():
    dates = pd.date_range("2024-01-01", periods=3)
    raw = pd.DataFrame({"Open":[10,12,9], "High":[14,15,12],
                        "Low":[8,10,7], "Close":[12,14,8]}, index=dates)
    ha = heikin_ashi(raw)
    assert ha["ha_close"].tolist() == [11,12.75,9]
    assert ha["ha_open"].tolist() == [11,11,11.875]
    assert ha["ha_high"].tolist() == [14,15,12]
    assert ha["ha_low"].tolist() == [8,10,7]
    assert ha["direction"].tolist() == [0,1,-1]
    pd.testing.assert_frame_equal(ha.iloc[:2], heikin_ashi(raw.iloc[:2]))


def test_gold_run_and_native_visuals(tmp_path):
    dates = pd.bdate_range("2016-01-04", periods=360)
    close = 100 + 10*np.sin(np.arange(len(dates))/13) + np.arange(len(dates))*.03
    raw = pd.DataFrame({"Open":close-.3,"High":close+1,"Low":close-1,
                        "Close":close,"GLL_Close":2000/close},index=dates)
    out = run_gold(raw, start="2016-11-21", end="2017-07-01")
    out.write_csv(tmp_path)
    raw.to_csv(tmp_path/"input_prices.csv",index_label="timestamp")
    s = pd.read_csv(tmp_path/"performance_summary.csv")
    assert s.strategy.tolist()[-3:] == ["Heikin Ashi Long/Cash","Heikin Ashi Long/Inverse","Buy & Hold"]
    fills = pd.read_csv(tmp_path/"fills.csv",parse_dates=["timestamp"])
    ha = fills[fills.strategy=="Heikin Ashi Long/Cash"]
    assert len(ha)>0 and set(ha.symbol)=={"GLD"}
    assert all(np.isclose(r.reference_price, raw.loc[r.timestamp,"Close"]) for r in ha.itertuples())
    decisions = pd.read_csv(tmp_path/"daily_signals.csv",parse_dates=["signal_date","execution_date"])
    assert (decisions.signal_date < decisions.execution_date).all()
    layout = build_gold_charts(tmp_path)
    selector, note, price, signal, perf, pnl, dd = layout.children
    assert all(p.x_range is price.x_range for p in (signal,perf,pnl,dd))
    from bokeh.models import ResetTool
    assert price.xaxis.visible and signal.xaxis.visible
    assert all(any(isinstance(t, ResetTool) for t in p.tools) for p in (price,signal))
    assert price.min_border_left == signal.min_border_left
    assert price.min_border_right == signal.min_border_right
    assert all(p.window_axis=="x" for p in (price,signal,perf,pnl,dd))
    assert {"Line","VBar","Segment"} <= {type(r.glyph).__name__ for r in signal.renderers if hasattr(r,"glyph")}
    assert len(selector.js_property_callbacks["change:value"])==2
    assert selector.options == ["SMA105 LONG","3LB LineBreak Long/Cash","3LB LineBreak Long/Inverse","Buy & Hold"]
    assert selector.value == "SMA105 LONG"
    control=layout.select_one({"name":"gold-chart-layers"})
    assert control.labels==["Raw close","Raw candles","SMA105","3LB extended","Execution / holding"]
    assert control.active==[0,2,4]
    assert not any(str(r.name or "").startswith("ha:") for r in signal.renderers)
    assert signal.select_one({"name":"lb:1"}).glyph.line_dash
    assert signal.select_one({"name":"sma:0"}).data_source.data["value"] == pytest.approx(
        pd.read_csv(tmp_path/"sma_signals.csv").loc[lambda x:x.signal_date.between(s.start_date.min(),s.end_date.max()),"sma105"].tolist())

    # Reporting must work without HA data and must not serialize removed strategies.
    (tmp_path/"heikin_ashi_signals.csv").unlink()
    result=render(tmp_path, tmp_path/"gold.html")
    html=result.read_text(encoding="utf-8")
    assert result.stat().st_size > 10000
    assert "SMA105 LONG" in html and "3LB LineBreak Long/Inverse" in html
    assert "Heikin Ashi" not in html
    # All displayed data (including tables) use only the approved aliases.
    from bokeh.models import Div
    from backtest_lab.reporting.gold_trend_research_report import _display_rows, _display_columns
    assert _display_rows(s).strategy.tolist()==selector.options
    assert _display_columns(pd.read_csv(tmp_path/"equity_curves.csv"),"timestamp").columns.tolist()==["timestamp",*selector.options]
    assert pd.read_csv(tmp_path/"performance_summary.csv").strategy.tolist()==s.strategy.tolist()


def test_expanded_asset_native_report(tmp_path):
    from backtest_lab.strategies.gold_trend_research.r01 import load_assets, run_trend_asset
    from backtest_lab.reporting.gold_trend_research_report import publish_assets
    assets=load_assets()
    assert [a["id"] for a in assets]==["gold","sp500","silver"]
    assert (assets[-1]["long"],assets[-1]["inverse"],assets[-1]["currency"],assets[-1]["inverse_multiple"])==("SLV","ZSL","USD",-2)
    dates=pd.bdate_range("2016-01-04",periods=360)
    close=100+10*np.sin(np.arange(len(dates))/13)+np.arange(len(dates))*.03
    for a in assets:
        raw=pd.DataFrame({"Open":close-.3,"High":close+1,"Low":close-1,
            "Close":close,a["inverse"]+"_Close":2000/close},index=dates)
        folder=tmp_path/"run"/"assets"/a["id"]
        out=run_trend_asset(raw,a,start="2016-11-21",end="2017-07-01")
        out.write_csv(folder)
        raw.to_csv(folder/"input_prices.csv",index_label="timestamp")
        assert set(out.tables["fills.csv"].symbol)=={a["long"],a["inverse"]}
        assert len(out.tables["performance_summary.csv"])==8
    site=tmp_path/"site"
    publish_assets(tmp_path/"run",site)
    import json
    assert json.loads((site/"assets.json").read_text(encoding="utf-8"))==assets
    assert (site/"navigation.js").is_file()
    for a in assets:
        html=(site/a["page"]).read_text(encoding="utf-8")
        assert "navigation.js" in html and a["long"] in html
        assert "Trend Research r01" in html
        # BokehJS itself contains the literal string <body>; navigation
        # must be placed in the real document body, never in a script.
        from html.parser import HTMLParser
        class DocumentParser(HTMLParser):
            def __init__(self):
                super().__init__()
                self.in_body=False
                self.nav=[]
                self.external_scripts=[]
            def handle_starttag(self,tag,attrs):
                attrs=dict(attrs)
                if tag=="body": self.in_body=True
                if tag=="nav" and attrs.get("id")=="trend-navigation":
                    self.nav.append((self.in_body,attrs.get("data-asset")))
                if tag=="script" and attrs.get("src")=="../navigation.js":
                    self.external_scripts.append(self.in_body)
        parser=DocumentParser()
        parser.feed(html)
        assert parser.nav==[(True,a["id"])]
        assert parser.external_scripts==[True]
    assert (site/"index.html").is_file()
    assert not (site/"assets/nikkei225.html").exists()

def test_ohlc_roundoff_tolerated_without_accepting_bad_prices():
    from backtest_lab.strategies.gold_trend_research.r01 import validate_ohlc
    dates=pd.date_range("2024-01-01",periods=2)
    raw=pd.DataFrame({"Open":[100.,200.],"High":[np.nextafter(100.,0),201.],
        "Low":[99.,np.nextafter(200.,np.inf)],"Close":[100.,200.]},index=dates)
    cleaned=validate_ohlc(raw)
    assert cleaned.High.iloc[0]==100.
    assert cleaned.Low.iloc[1]==200.
    pd.testing.assert_series_equal(cleaned.Close,raw.Close)
    for col,row,value in [("High",0,99.9),("Low",1,200.1)]:
        bad=raw.copy()
        bad.iloc[row,bad.columns.get_loc(col)]=value
        with pytest.raises(ValueError,match="Invalid OHLC geometry"):
            validate_ohlc(bad)

def test_line_break_sensitivity_reproduces_archived_control():
    from pathlib import Path
    from backtest_lab.strategies.gold_trend_research.r01 import load_line_break_snapshot, run_line_break_sensitivity
    root=Path("runs/gold_trend_research/r01/20261128-0002/assets")
    prices=load_line_break_snapshot()
    out=run_line_break_sensitivity(prices)
    for asset in ("gold","sp500"):
        prefix=f"line_break_sensitivity/{asset}/"
        summary=out.tables[prefix+"performance_summary.csv"]
        assert summary.strategy.tolist()==["3LB Long/Cash","4LB Long/Cash","5LB Long/Cash","Buy & Hold"]
        old=pd.read_csv(root/asset/"performance_summary.csv").set_index("strategy")
        new=summary.set_index("strategy")
        for name,baseline in [("3LB Long/Cash","LineBreak Long/Cash"),("Buy & Hold","Buy & Hold")]:
            for metric in ("total_return","cagr","sharpe","max_drawdown"):
                assert new.loc[name,metric]==pytest.approx(old.loc[baseline,metric],abs=1e-10)
        signals=out.tables[prefix+"line_break_signals.csv"]
        assert set(signals.reversal_lines)=={3,4,5}
        assert not signals[signals.reversal_lines==3].direction.reset_index(drop=True).equals(
            signals[signals.reversal_lines==5].direction.reset_index(drop=True))
        decisions=out.tables[prefix+"daily_signals.csv"]
        assert (decisions.signal_date<decisions.execution_date).all()
        assert set(out.tables[prefix+"fills.csv"].symbol)=={("GLD" if asset=="gold" else "SPY")}
    assert not any("silver" in name for name in out.tables)


def test_monthly_gold_cash_rebalance_trades_only_weight_difference():
    from backtest_lab.core import Runtime, RuntimeConfig
    from backtest_lab.strategies.gold_trend_research.r01 import GoldCashMonthly80
    dates=pd.to_datetime(["2024-01-16","2024-01-31","2024-02-01","2024-02-02","2024-03-01"])
    prices=pd.DataFrame({"GLD":[100.,125.,125.,100.,100.]},index=dates)
    result=Runtime(GoldCashMonthly80(),1000,RuntimeConfig()).run(prices)
    assert [f.timestamp for f in result.fills]==list(dates[[0,2,4]])
    assert [f.side for f in result.fills]==["buy","sell","buy"]
    assert [f.quantity for f in result.fills]==pytest.approx([8,.32,.384])
    assert result.equity.tolist()==pytest.approx([1000,1200,1200,1008,1008])
    assert result.portfolio.cash==pytest.approx(201.6)
    assert result.portfolio.quantity("GLD")==pytest.approx(8.064)


def test_gold_cash_monthly_snapshot_comparable():
    from backtest_lab.strategies.gold_trend_research.r01 import load_gold_cash_snapshot, run_gold_cash_monthly
    raw=load_gold_cash_snapshot()
    out=run_gold_cash_monthly(raw)
    summary=out.tables["gold_cash_monthly/performance_summary.csv"]
    assert summary.strategy.tolist()==["GLD 80 / Cash 20 Monthly"]
    assert str(summary.start_date.iloc[0])=="2016-11-21"
    assert str(summary.end_date.iloc[0])=="2026-11-20"
    fills=out.tables["gold_cash_monthly/fills.csv"]
    weights=out.tables["gold_cash_monthly/position_weights.csv"]
    dates=pd.to_datetime(fills.timestamp)
    assert dates.dt.to_period("M").is_unique
    assert len(fills)==121
    assert set(fills.side)=={"buy","sell"}
    at_rebalance=weights.set_index("timestamp").loc[list(fills.timestamp)]
    assert np.allclose(at_rebalance.gold_weight,.8,atol=.0002)
    assert (weights.cash>=0).all()
    assert np.allclose(weights.gold_weight+weights.cash_weight,1.)
    assert weights.equity.iloc[-1]/1_000_000-1==pytest.approx(summary.total_return.iloc[0])


def test_monthly_trend_weight_simple_return_and_boundary_recovery():
    from backtest_lab.core import Runtime, RuntimeConfig
    from backtest_lab.strategies.gold_trend_research.r01 import MonthlyTrendWeight
    dates=pd.to_datetime(["2024-01-15","2024-01-31","2024-02-01","2024-03-01",
        "2024-04-01","2024-05-01","2024-06-03","2024-07-01","2024-08-01"])
    prices=pd.DataFrame({"SPY":[100.,110.,120.,100.,200.,220.,22.,11.,13.2]},index=dates)
    strategy=MonthlyTrendWeight("SPY")
    result=Runtime(strategy,1000,RuntimeConfig()).run(prices)
    assert [x["target_weight"] for x in strategy.decisions]==pytest.approx(
        [.6,.8,.8-1/6,1.,1.,.1,0.,.2])
    assert [x["timestamp"] for x in strategy.decisions]==list(dates.delete(1))
    assert all(f.symbol=="SPY" for f in result.fills)
    assert result.portfolio.quantity("SPY")*13.2/result.equity.iloc[-1]==pytest.approx(.2)
    assert result.portfolio.cash>=0


def test_monthly_trend_weight_snapshot_comparison():
    from backtest_lab.strategies.gold_trend_research.r01 import (
        load_monthly_trend_snapshot, run_monthly_trend_comparison)
    out=run_monthly_trend_comparison(load_monthly_trend_snapshot())
    for key,symbol in (("gold","GLD"),("sp500","SPY"),("silver","SLV")):
        root=f"monthly_trend/{key}/"
        summary=out.tables[root+"performance_summary.csv"]
        assert len(summary)==2
        assert set(summary.strategy)=={"Monthly Trend 60 k=1","Monthly Fixed 80/20"}
        assert set(summary.start_date.astype(str))=={"2016-11-21"}
        assert set(summary.end_date.astype(str))=={"2026-11-20"}
        fills=out.tables[root+"fills.csv"]
        assert set(fills.symbol)=={symbol}
        weights=out.tables[root+"position_weights.csv"]
        assert np.allclose(weights.asset_weight+weights.cash_weight,1.)
        assert (weights.cash>=-1e-7).all()
        assert weights.asset_weight.between(-1e-9,1+1e-9).all()
        for name,g in weights.groupby("strategy"):
            assert g.equity.iloc[-1]/1_000_000-1==pytest.approx(
                summary.set_index("strategy").loc[name,"total_return"])
        decisions=out.tables[root+"rebalance_targets.csv"]
        assert len(decisions)==121
        assert decisions.target_weight.iloc[0]==pytest.approx(.6)
        assert decisions.target_weight.between(0,1).all()
        assert pd.to_datetime(decisions.timestamp).dt.to_period("M").is_unique
        assert np.allclose(decisions.target_weight.iloc[1:],
            np.clip(decisions.target_weight.shift().iloc[1:]+decisions.price_return.iloc[1:],0,1))


def test_monthly_candidate_outputs_and_report(tmp_path):
    from pathlib import Path
    from backtest_lab.strategies.gold_trend_research.r01 import (
        load_monthly_trend_snapshot, run_monthly_candidates, MONTHLY_CANDIDATES)
    from backtest_lab.reporting.gold_trend_research_report import build_gold_charts, render
    archived=Path("runs/gold_trend_research/r01/20261128-0002/assets")
    out=run_monthly_candidates(load_monthly_trend_snapshot())
    expected={"gold":[.10679,.10824,.10931],"sp500":[.11319,.12090,.11696],
              "silver":[.08500,.09164,.09153]}
    names=[name for name,_,_ in MONTHLY_CANDIDATES]+["Monthly Fixed 80/20"]
    for key in expected:
        prefix=f"monthly_candidates/{key}/"
        s=out.tables[prefix+"performance_summary.csv"]
        assert s.strategy.tolist()==names
        assert s.cagr.iloc[:3].tolist()==pytest.approx(expected[key],abs=5e-6)
        weights=out.tables[prefix+"position_weights.csv"]
        targets=out.tables[prefix+"rebalance_targets.csv"]
        for name,up,down in MONTHLY_CANDIDATES:
            d=targets[targets.strategy==name]
            assert len(d)==121 and d.target_weight.iloc[0]==pytest.approx(.6)
            assert np.allclose(d.target_weight.iloc[1:],
                np.clip(d.target_weight.shift().iloc[1:]+np.where(d.price_return.iloc[1:]>=0,up,down)*d.price_return.iloc[1:],0,1))
        assert np.allclose(weights.asset_weight+weights.cash_weight,1.)
        pnl=out.tables[prefix+"monthly_pnl.csv"]
        for name,g in pnl.groupby("strategy"):
            end=weights[weights.strategy==name].equity.iloc[-1]
            assert g.pnl.sum()==pytest.approx(end-1_000_000)
        folder=tmp_path/key
        folder.mkdir()
        for filename,frame in out.tables.items():
            if filename.startswith(prefix):
                frame.to_csv(folder/filename.removeprefix(prefix),index=False)
        layout=build_gold_charts(archived/key,monthly=folder,
            asset=next(a for a in __import__("backtest_lab.strategies.gold_trend_research.r01",fromlist=["load_assets"]).load_assets() if a["id"]==key))
        selector=layout.children[0]
        assert selector.options[-4:]==names
        weight=layout.select_one({"name":"monthly-weight-chart"})
        assert weight.x_range is layout.select_one({"name":"trade-panel-execution"}).x_range
        callback=selector.js_property_callbacks["change:value"][0]
        for name in names:
            payload=callback.args["payload"][name]
            assert payload["pnl_kind"]=="monthly"
            assert not payload["holds"]["entry_date"]
            assert len(payload["buys"]["date"])+len(payload["sells"]["date"])==len(out.tables[prefix+"fills.csv"].query("strategy == @name"))
    html=render(archived/"gold",tmp_path/"gold.html",monthly=tmp_path/"gold").read_text(encoding="utf-8")
    assert all(name in html for name in names)
    assert "Monthly P/L" in html and "Actual allocation" in html
    assert '<main id="trend-report-content">' in html
    assert 'margin-inline: var(--trend-scroll-gutter)' in html
    assert '--trend-scroll-gutter: 24px' in html
    assert 'name="viewport" content="width=device-width, initial-scale=1"' in html
