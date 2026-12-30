"""Training data gate only. No validation observations or full-file market hashes."""
import hashlib
import json
from pathlib import Path
import pandas as pd

out = Path("reports/pools747/cn_regime")
doc = Path("交易思路/回测报告/2026-12-30-继续探索47/A股过滤")
root = Path("交易思路/回测报告/2026-12-30-新仓与增量回报/沪深有效资金")
raw = Path("reports/v34_long/raw/cn")
bounds = [("date", ">=", pd.Timestamp("2012-01-01")),
          ("date", "<=", pd.Timestamp("2016-12-30"))]
def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

locks = {}
def visit(path):
    if str(path) in locks:
        return
    locks[str(path)] = digest(path)
    for key, value in json.loads(path.read_text()).items():
        if key.endswith("/训练输入.json"):
            assert digest(Path(key)) == value
            visit(Path(key))

visit(root / "训练输入.json")
assert not any("000985" in Path(k).read_text() or "中证全指" in Path(k).read_text() for k in locks)
a = pd.read_parquet(raw / "index_daily.parquet", filters=bounds, columns=["date","index_code","close"])
b = pd.read_parquet(raw / "index/2011.parquet", filters=bounds).reset_index()
days = pd.DatetimeIndex(pd.read_parquet("reports/pools739/cnactive/fit/daily.parquet", columns=["date"], filters=bounds).date.unique()).sort_values()
a = a.sort_values("date").reset_index(drop=True)
assert set(a.index_code) == {"000001"}
assert days.equals(pd.DatetimeIndex(a.date))
assert a.close.equals(b.sort_values("date").reset_index(drop=True).close)
trace = out / "fit_index.csv"
a.to_csv(trace,index=False)
locks.update({str(k):digest(k) for k in (Path("scripts/pools747/cn_regime/audit.py"),doc / "事前约定.md",trace)})
(out / "lock.json").write_text(json.dumps(dict(files=locks, days=len(days), start=str(days.min()), end=str(days.max()), source=str(raw / "index_daily.parquet"), available=["000001"], required="000985.CSI", matched=0, status="BLOCKED_INPUT"),ensure_ascii=False,indent=2))
print(len(days),days.min(),days.max(),len(locks))
