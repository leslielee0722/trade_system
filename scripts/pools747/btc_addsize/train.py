"""Audit the archived controls only. Never simulate the incompatible candidate."""
from pathlib import Path
import pandas as pd
from scripts.pools745.btc import train as old

root = Path("交易思路/回测报告/2026-12-30-继续探索47/BTC追加")
old.verify_lock("训练输出锁")
f = pd.read_parquet(old.ROOT / "训练成交.parquet")
f = f.query("policy == 'control' and market == 'BTC01'")
assert f.date.between(old.START,old.END).all()
keys = ["plan","cost","cycle"]
a = f.query("action == 'add'").merge(
    f.query("action == 'open'")[keys+["quantity","probe"]].rename(
        columns={"quantity":"seed","probe":"seed_probe"}), on=keys, validate="many_to_one")
a["ratio"] = a.quantity / a.seed
a["above_assumed"] = a.ratio > a.stage.map({1:.5,2:.25}) + 1e-12
a[keys+["date","stage","seed_probe","seed","quantity","ratio","above_assumed"]].to_csv(
    root / "基线成交核验.csv",index=False)
print(a.groupby(keys[:2]).above_assumed.agg(["sum","size"]))
