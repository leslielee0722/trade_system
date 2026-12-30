"""7.46 static attribution. Only archived training ledgers are inputs."""
from pathlib import Path
import pandas as pd
import numpy as np

root = Path(__file__).resolve().parents[3] / "交易思路/回测报告"
src = root / "2026-12-30-继续探索45/共享资金"
out = root / "2026-12-30-继续探索46/回撤归因"
out.mkdir(parents=True, exist_ok=True)
plans = ['baseline', 'regime_tilt']
markets = ['US01', 'CM01', 'BTC01']
keys = ['cost','plan','cycle']
days = pd.date_range('2012-01-01','2016-12-31')


def read(name, date):
    x = pd.read_parquet(src / ('训练'+name+'.parquet'))
    assert x.window.eq('train').all() and x[date].isin(days).all()
    assert x.source.eq('continuous_proxy').all()
    return x


def check(x, y):
    np.testing.assert_allclose(x, y, rtol=0, atol=1e-6)


d = read('日账','date')
t = read('成交','date')
c = read('交易周期','start').set_index(keys)
assert c.index.is_unique
assert c.end.isin(days).all() and d.funding.eq(0).all()
# Allocate exit fee by quantity. Infer the common final mark from open-cycle net.
entry = t.action.isin(['open','add'])
lots = t[entry].copy()
exit_rows = t[~entry].set_index(keys).reindex(c.index)
assert exit_rows.price.notna().equals(c.closed)
lots['value'] = lots.price * lots.quantity
sums = lots.groupby(keys)[['quantity','value','fee']].sum().reindex(c.index)
check(sums.quantity[c.closed], exit_rows.quantity[c.closed])
sums['mark'] = exit_rows.price.fillna((sums.value + c.side*(c.net+sums.fee))/sums.quantity)
sums['exit_unit'] = exit_rows.fee.fillna(0)/sums.quantity
lots = lots.join(sums[['mark','exit_unit']],on=keys)
lots['lot_net'] = lots.quantity*((lots.mark-lots.price)*lots.side-lots.exit_unit)-lots.fee
by_leg = lots.groupby(keys+['action']).lot_net.sum().unstack(fill_value=0)
c = c.join(by_leg)
check(c.open+c['add'],c.net)
c = c.reset_index()
periods, totals, tails, pairs = [], [], [], []
for cost in [1,2]:
    books = {p:d[(d.cost==cost)&(d.plan==p)].set_index('date').select_dtypes('number') for p in plans}
    windows = {'full':(days[0],days[-1])}
    for p,b in books.items():
        assert b.index.equals(days)
        check(b.equity-65000,b[[m+'_pnl' for m in markets]].sum(axis=1))
        v = (b.equity/b.equity.cummax()).idxmin()
        windows[p] = (b.equity.loc[:v].idxmax(), v)
    for label,(a,z) in windows.items():
        for p,b in books.items():
            x = b.loc[z]-b.loc[a]
            f = t[(t.cost==cost)&(t.plan==p)&(t.date>a)&(t.date<=z)]
            check(x.fees,f.fee.sum())
            row = dict(cost=cost,window=label,plan=p,start=a,end=z,
                       initial=b.at[a,'equity'],net=x.equity,pct=100*x.equity/b.at[a,'equity'],
                       before_fees=x.equity+x.fees,fees=x.fees)
            for m in markets:
                row[m] = x[m+'_pnl']
                row[m+'_fees'] = f.loc[f.market==m,'fee'].sum()
            for action in ['open','add']:
                row[action] = (f.action==action).sum()
            if label == 'regime_tilt' and cost == 2:
                btc = c[(c.plan==p)&(c.cost==cost)&(c.market=='BTC01')&(c.start<=z)&(c.end>a)]
                carry = btc[btc.start<=a]
                fresh = btc[btc.start>a]
                assert len(carry)==1 and carry.adds.eq(0).all() and btc.end.le(z).all()
                row['btc_new'] = fresh.open.sum()
                row['btc_add'] = fresh['add'].sum()
                row['btc_carry'] = row['BTC01'] - fresh.net.sum()
            periods.append(row)
    data = c[c.cost==cost]
    for (p,m),g in data.groupby(['plan','market']):
        check(g.net.sum(),books[p][m+'_pnl'].iloc[-1])
        totals.append(dict(cost=cost,plan=p,market=m,net=g.net.sum(),initial_leg=g.open.sum(),
                           add_leg=g['add'].sum(),closed_add=g.loc[g.closed,'add'].sum(),
                           added_cycles=g.adds.gt(0).sum()))
    for closed in [False,True]:
        g = data[data.closed] if closed else data
        idx = ['market','symbol','side','start']
        paired = g.pivot(index=idx,columns='plan',values='net')[plans]
        paired['matched'] = paired.notna().all(axis=1)
        paired['delta'] = paired.regime_tilt.fillna(0)-paired.baseline.fillna(0)
        paired = paired.sort_values('delta',ascending=False)
        if not closed:
            pairs.append(paired.reset_index().assign(cost=cost))
        pos = paired.delta[paired.delta>0]
        delta = paired.delta.sum()
        for k in [1,3,5,10]:
            removed = pos.head(k).sum()
            tails.append(dict(cost=cost,closed_only=closed,k=k,delta=delta,
                              matched=paired.matched.sum(),unmatched=(~paired.matched).sum(),
                              positive_sum=pos.sum(),removed=removed,remaining=delta-removed,
                              to_nonpositive=int((pos.cumsum()<delta).sum()+1)))
for name,rows in [('峰谷',periods),('分腿',totals),('集中度',tails),('周期配对',pd.concat(pairs))]:
    pd.DataFrame(rows).to_csv(out/(name+'.csv'),index=False,float_format='%.8f')
