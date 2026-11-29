"""Display adapter for archived partial-rebalance outputs."""
from __future__ import annotations
from pathlib import Path
from html import escape
import pandas as pd
import numpy as np
from .multi_asset_trade_charts import _ms, _curve, _columns, EVENT_KEYS, HOLD_KEYS, PNL_KEYS
from ..palette import DEFAULT_PALETTE


def prepare_monthly_allocation(folder, prices, symbol):
    folder = Path(folder)
    curves = pd.read_csv(folder/"equity_curves.csv",parse_dates=["timestamp"]).set_index("timestamp")
    fills = pd.read_csv(folder/"fills.csv",parse_dates=["timestamp"])
    weights = pd.read_csv(folder/"position_weights.csv",parse_dates=["timestamp"])
    pnl = pd.read_csv(folder/"monthly_pnl.csv",parse_dates=["timestamp","period_start"])
    strategies, allocations = {}, {}
    for name in curves:
        vals=curves[name].dropna()
        performance=_curve(vals)
        drawdown={"date":performance["date"],"value":((vals/vals.cummax()-1)*100).tolist()}
        w=weights[weights.strategy==name].set_index("timestamp")
        if not w.index.equals(prices.index) or not vals.index[1:].equals(w.index):
            raise ValueError(f"{name}: allocation/price coverage mismatch")
        if not np.allclose(w.asset_weight+w.cash_weight,1.):
            raise ValueError(f"{name}: invalid archived allocation")
        allocations[name]={"date":[_ms(d) for d in w.index],
            "actual":(w.asset_weight*100).tolist(),"target":(w.target_weight*100).tolist()}
        buys,sells=[],[]
        for r in fills[fills.strategy==name].itertuples():
            if r.symbol!=symbol or r.timestamp not in prices.index or r.side not in {"buy","sell"}:
                raise ValueError(f"{name}: unexpected archived fill")
            event=dict(date=_ms(r.timestamp),display_price=float(prices.loc[r.timestamp]),
                signal_date=r.timestamp.strftime("%Y-%m-%d"),symbol=symbol,
                position="PARTIAL REBALANCE",fill_price=float(r.fill_price),
                quantity=float(r.quantity),fee=float(r.fee))
            (buys if r.side=="buy" else sells).append(event)
        rows=[dict(date=_ms(r.timestamp),entry_date=_ms(r.period_start),symbol=r.symbol,
            return_pct=float(r.return_pct),pnl=float(r.pnl),days=int(r.days),
            color=DEFAULT_PALETTE.profit if r.pnl>=0 else DEFAULT_PALETTE.loss)
            for r in pnl[pnl.strategy==name].itertuples()]
        strategies[name]=dict(performance=performance,drawdown=drawdown,
            pnl=_columns(rows,PNL_KEYS),buys=_columns(buys,EVENT_KEYS),
            sells=_columns(sells,EVENT_KEYS),holds=_columns([],HOLD_KEYS),
            pnl_kind="monthly",note=f"<b>{escape(name)}</b> · {len(buys)} buys / {len(sells)} sells. "
            "Partial fills are shown without fabricated holding spans. Monthly P/L is fee-net "
            "portfolio mark-to-market change (realized + unrealized); allocation is actual and target weight. "
            "Execution on rebalance Close; same-close assumption.")
    return strategies,allocations

