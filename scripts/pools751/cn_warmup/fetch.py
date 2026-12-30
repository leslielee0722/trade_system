"""Only 2011. Preserve daily closing records, excluding quote metadata."""

from pathlib import Path
import requests
import json
import pandas as pd

out = Path("reports/pools751/cn_warmup")
out.mkdir(parents=True, exist_ok=True)
a = requests.get(
    "https://www.csindex.com.cn/csindex-home/perf/index-perf",
    params=dict(indexCode="000985", startDate="20110101", endDate="20111231"),
    timeout=20,
)
a.raise_for_status()
f = pd.DataFrame(a.json()["data"])[["tradeDate", "indexCode", "close"]]
assert f.indexCode.eq("000985").all()
f.to_csv(out / "official.csv", index=False)
b = requests.get(
    "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/newfqkline/get",
    params=dict(
        _var="kline_dayqfq",
        param="sh000985,day,2011-01-01,2011-12-31,640,qfq",
        r="0.8205512681390605",
    ),
    timeout=20,
)
b.raise_for_status()
t = json.loads(b.text.split("=", 1)[-1])["data"]["sh000985"]
g = pd.DataFrame(t.get("day") or t["qfqday"])[[0, 2]]
g.columns = ["date", "close"]
g = g[g.date.str.startswith("2011-")]
assert g.date.str.startswith("2011-").all()
g.to_csv(out / "tencent.csv", index=False)
