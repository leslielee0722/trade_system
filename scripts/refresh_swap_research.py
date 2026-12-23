"""Download confirmed UTC swap bars only to an isolated research cache. No API keys."""
import argparse
import json
import time
from pathlib import Path

import pandas as pd
import requests

from quant_system.core.config import load_config
from quant_system.core.models import Market


def get(session, path, **params):
    for attempt in range(4):
        try:
            response = session.get("https://www.okx.com/api/v5/" + path, params=params, timeout=12)
            response.raise_for_status()
            payload = response.json()
            if str(payload["code"]) != "0":
                raise ValueError(payload["code"])
            return payload["data"]
        except (requests.RequestException, ValueError):
            if attempt == 3:
                raise
            time.sleep(1 + attempt)


def download(session, inst, start, end):
    rows = {}
    after = None
    while True:
        time.sleep(0.14)
        params = {"instId": inst, "bar": "1Dutc", "limit": 300}
        if after is not None:
            params["after"] = after
        batch = get(session, "market/history-candles" if after else "market/candles", **params)
        if not batch:
            break
        for item in batch:
            ts = pd.Timestamp(int(item[0]), unit="ms")
            if start <= ts <= end and item[8] == "1":
                rows[ts] = [float(item[k]) for k in (1,2,3,4,5,7)]
        oldest = min(int(item[0]) for item in batch)
        if pd.Timestamp(oldest, unit="ms") <= start or (after and oldest >= after):
            break
        after = oldest
    df = pd.DataFrame.from_dict(rows, orient="index", columns=["open","high","low","close","volume","turnover"]).sort_index()
    if df.empty or df.index[-1] != end or (df.index.to_series().diff().dropna() != pd.Timedelta(days=1)).any():
        raise ValueError(f"{inst} incomplete daily bars {len(df)}")
    return df


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out",required=True,type=Path)
    parser.add_argument("--config", type=Path,default=Path("config/default.yaml"))
    parser.add_argument("--end", required=True)
    args=parser.parse_args()
    base=load_config(args.config)
    args.out.mkdir(parents=True,exist_ok=True)
    with requests.Session() as session:
        specs={item["instId"]:item for item in get(session,"public/instruments",instType="SWAP")}
        manifest={}
        for market,mc in base.markets.items():
            if market == Market.A_SHARE:
                continue
            for symbol in mc.universe.all_symbols:
                inst=symbol.split("/")[0]+"-USDT-SWAP"
                meta=specs[inst]
                start=max(pd.Timestamp("2020-01-01"),pd.Timestamp(int(meta["listTime"]),unit="ms").normalize())
                bars=download(session,inst,start,pd.Timestamp(args.end))
                bars.to_parquet(args.out/f"{inst}.parquet")
                manifest[inst]={k:meta[k] for k in ("listTime","ctVal","lotSz","minSz","tickSz")}
                print(inst,len(bars),bars.index[0].date(),flush=True)
        (args.out/"specs.json").write_text(json.dumps(manifest,indent=2)+"\n")


if __name__ == "__main__":
    main()
