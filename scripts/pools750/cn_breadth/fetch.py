import akshare as ak
from pathlib import Path

out = Path("reports/pools750/cn_breadth")
for name, fn, symbol in [
    ("csindex", ak.index_hist_csindex, "000985"),
    ("tencent", ak.index_zh_daily_tx, "sh000985"),
]:
    df = fn(symbol=symbol, start_date="20120101", end_date="20161231")
    print(df.head(2), df.tail(1))
    df.to_csv(out / (name + ".csv"), index=False)
