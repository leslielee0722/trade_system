import json
from pathlib import Path
from itertools import product
from unittest.mock import patch
import pandas as pd
from scripts.pools745.btc import train as old
from scripts.pools74.offshore import panels as p

root = old.ROOT.parents[1] / "2026-12-30-继续探索51/商品短突破"
out = Path("reports/pools751/cm")
start, end = old.START, old.END
assert (start, end) == ("2012-01-01","2016-12-31")
engine = old.baseline
keys = dict(daily="逐日净值", fills="成交", cycles="周期")


def lock(name, paths):
    body = json.dumps({str(f): p.digest(f) for f in paths}, indent=2,
                      sort_keys=True, ensure_ascii=False) + "\n"
    path = root / (name+"锁.json")
    if path.exists():
        old.check(path.read_text() == body, name)
    else:
        path.write_text(body)


def main():
    paths = [root/"事前约定.md", Path("scripts/pools751/cm/train.py"),
             Path("scripts/pools74/offshore/panels.py"),
             Path("scripts/pools75/shared/model.py"), Path("scripts/pools714/btcclose/model.py"),
             Path("src/quant_system/backtest/shared_pool.py"),
             Path("src/quant_system/backtest/horizon/market.py")]
    for n in ("训练输入锁", "训练输出锁"):
        f = old.ROOT/(n+".json")
        old.verify_lock(n)
        paths.extend([f, *map(Path, json.loads(f.read_text()))])
    paths.extend(map(Path, p.inventory(["train"])))
    lock("训练输入", paths)
    prior = pd.read_csv(old.ROOT/"训练账户.csv", float_precision="round_trip")
    refs = {k: pd.read_parquet(old.ROOT/f"训练{v}.parquet") for k,v in keys.items()}
    ledgers = {k: [] for k in keys}
    rows, yearly, gates = [], [], []
    assert p.FIXED == "U1C1B0BF" and p.TRIGGERS[1][1] == "b30"
    assert (p.TREND[1][1],p.EXIT[1][1]) == (90,30)
    for policy in ("control","b20"):
        u,c,b = p.TRIGGERS
        with patch.object(p,"TRIGGERS",(u,(c[0],policy if policy=="b20" else c[1],*c[2:]),b)):
            batch,sim = engine.build("train",start,end)
        engine.install(sim)
        sim.stress = "base"
        for plan,cost in product("WF",(1,2)):
            sim.plan = plan
            r,z,_ = engine.simulate(batch,sim,"P301",cost,levels="W",
                                    label=("base" if policy=="control" else policy)+"_W_"+plan)
            r.update(plan="J"+plan,policy=policy,cost=cost)
            assert r["case"] == p.FIXED and r["CM01_opens"] > 0
            def select(df):
                return df[df.plan.eq("J"+plan)&df.cost.eq(cost)&df.policy.eq("control")].reset_index(drop=True)
            if policy=="control":
                a = pd.read_csv(__import__("io").StringIO(pd.DataFrame([r]).to_csv(index=False,float_format="%.17g")),float_precision="round_trip")
                old.exact_row(a, select(prior)[a.columns])
            for k in keys:
                df=z[k].assign(plan="J"+plan,cost=cost,policy=policy).reset_index(drop=True)
                if policy=="control":
                    pd.testing.assert_frame_equal(df,select(refs[k]),check_dtype=False,check_exact=True)
                ledgers[k].append(df)
            rows.append(r)
            print(policy,plan,cost,r["profit"],flush=True)
    for i in range(4):
        x,y = rows[i],rows[i+4]
        a,b = [ledgers["daily"][j].set_index("date").equity for j in (i,i+4)]
        diff = b-a
        delta = diff.groupby(pd.to_datetime(diff.index).year).last().diff()
        delta.iloc[0] = diff.loc[pd.to_datetime(diff.index).year==2012].iloc[-1]
        assert list(delta.index)==list(range(2012,2017))
        tag=dict(plan=x["plan"],cost=x["cost"])
        yearly.extend(dict(**tag, year=t, delta=v) for t,v in delta.items())
        n,h,d = [y[k]-x[k] for k in ("profit","realized","dd_pct")]
        assert abs(delta.sum()-n)<1e-7
        count,rest = int((delta>0).sum()),n-delta.max()
        halt=bool(x["halt"] or y["halt"])
        gates.append(dict(**tag,net_delta=n,closed_delta=h,dd_delta_pp=d,halt=halt,
                          positive_years=count,ex_best=rest,
                          passed=n>0 and h>0 and d<=1 and not halt and count>=4 and rest>0))
    lock("训练输入",paths)
    outputs=[root/"训练输入锁.json"]
    for name,data in (("账户",rows),("判定",gates),("年度",yearly)):
        outputs.append(root/f"训练{name}.csv")
        pd.DataFrame(data).to_csv(outputs[-1],index=False,float_format="%.17g")
    for k,frames in ledgers.items():
        outputs.append(out/(k+".parquet"))
        pd.concat(frames,ignore_index=True).to_parquet(outputs[-1],index=False,compression="zstd")
    lock("训练输出",outputs)


if __name__ == "__main__":
    main()
