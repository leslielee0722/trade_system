"""Build OKX-aware research datasets for the 4-market rolling-strategy study.

US universe = OKX USDT stock perps (instCategory=3), rule-filtered:
  - drop leveraged/inverse ETFs, non-US listings, pre-IPO/private names, index CFDs
  - yfinance ticker must exist and last close within ±30% of OKX perp last price (catches ticker mismatches)
  - OKX 24h turnover >= MIN_TURNOVER_USD (point-in-time liquidity, recorded)
Outputs (research cache only, no ledger / no keys):
  reports/okx_universe_20261224/us_universe.csv
  reports/okx_universe_20261224/yf_us_1d/<SYM>.parquet   (underlying proxy history)
  reports/okx_universe_20261224/okx_bars/<INST>.parquet  (real OKX 1Dutc confirmed bars)
  data_store/okx_funding/<INST>.parquet                  (signed funding, via archive_okx_funding)
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

ROOT = Path("/Users/yuchi/program/量化交易系统")
sys.path.insert(0, str(ROOT / "scripts"))
from archive_okx_funding import archive_funding_rates  # noqa: E402

OUT = ROOT / "reports/okx_universe_20261224"
YF_DIR = OUT / "yf_us_1d"
BARS_DIR = OUT / "okx_bars"
for d in (YF_DIR, BARS_DIR):
    d.mkdir(parents=True, exist_ok=True)
MIN_TURNOVER_USD = 250_000.0

EXCLUDE = {
    # leveraged / inverse / volatility ETFs
    "TQQQ", "SQQQ", "SOXL", "SOXS", "TSLL", "NVDL", "MSTU", "UVXY", "KORU", "TMF", "AMDL", "NVD", "DAMD",
    "ANUU", "ANDD", "MUU", "SKUU", "SKDD", "CSOPSAMSUNG2L", "CSOPSKHYNIX2L", "SNXX", "MVLL", "BITO",
    # non-US primary listings / HK / KR / JP / CN A
    "SAMSUNG", "SKHYNIX", "HYUNDAI", "XIAOMI", "TENCENT", "KUAISHOU", "MEITUAN", "ZHONGJI", "POPMART", "SOFTBANK",
    "KIOXIA", "MURATA", "NAVER", "HANMI", "LGELECTRONICS", "LENOVO", "KBLAMINATES", "BYD", "WUXIBIO", "GIGADEV",
    "CXMT", "UNITREE", "SKHY", "KR200", "JP225",
    # pre-IPO / private / synthetic
    "OPENAI", "ANTHROPIC", "SPCX", "MOONSHOT", "MINIMAX", "ZHIPU", "SHEIN",
    # index CFDs (SPY/QQQ already cover)
    "US500", "US100",
}
TICKER_MAP = {"BRKB": "BRK-B", "CATERPILLAR": "CAT"}


def okx(path, **params):
    for a in range(4):
        try:
            r = requests.get(f"https://www.okx.com/api/v5/{path}", params=params, timeout=15)
            r.raise_for_status()
            j = r.json()
            if str(j.get("code")) != "0":
                raise ValueError(j)
            return j["data"]
        except Exception:
            if a == 3:
                raise
            time.sleep(1 + a)


def okx_daily(inst, list_ms):
    rows, after = {}, None
    start = pd.Timestamp(int(list_ms), unit="ms").normalize()
    while True:
        time.sleep(0.12)
        params = {"instId": inst, "bar": "1Dutc", "limit": 300}
        if after:
            params["after"] = after
        batch = okx("market/history-candles" if after else "market/candles", **params)
        if not batch:
            break
        for it in batch:
            ts = pd.Timestamp(int(it[0]), unit="ms")
            if it[8] == "1":
                rows[ts] = [float(it[k]) for k in (1, 2, 3, 4, 5, 7)]
        oldest = min(int(it[0]) for it in batch)
        if pd.Timestamp(oldest, unit="ms") <= start or (after and oldest >= int(after)):
            break
        after = str(oldest)
    df = pd.DataFrame.from_dict(rows, orient="index", columns=["open", "high", "low", "close", "volume", "turnover"]).sort_index()
    df["bar_source"] = "okx:swap"
    return df


def main():
    inst = okx("public/instruments", instType="SWAP")
    tick = {t["instId"]: t for t in okx("market/tickers", instType="SWAP")}
    stock = [x for x in inst if x.get("instCategory") == "3" and x.get("settleCcy") == "USDT" and x.get("state") == "live"]
    cand = []
    for x in stock:
        sym = x["instId"].replace("-USDT-SWAP", "")
        t = tick.get(x["instId"], {})
        last = float(t.get("last") or 0)
        turnover = float(t.get("volCcy24h") or 0) * last
        cand.append({"symbol": sym, "instId": x["instId"], "listTime": int(x["listTime"]), "lever": float(x["lever"]),
                     "ctVal": x["ctVal"], "lotSz": x["lotSz"], "minSz": x["minSz"], "tickSz": x.get("tickSz"),
                     "okx_last": last, "okx_turnover24h_usd": round(turnover, 0), "excluded": sym in EXCLUDE})
    df = pd.DataFrame(cand)
    keep = df[~df.excluded].copy()
    tickers = [TICKER_MAP.get(s, s) for s in keep.symbol]
    print(f"OKX stock perps {len(df)} | after exclusion list {len(keep)} | downloading yfinance...", flush=True)
    raw = yf.download(tickers, start="2020-01-01", end="2026-12-23", auto_adjust=True, group_by="ticker", progress=False, threads=True)
    status = []
    for _, r in keep.iterrows():
        tk = TICKER_MAP.get(r.symbol, r.symbol)
        try:
            sub = raw[tk].dropna(subset=["Close"])
        except Exception:
            sub = pd.DataFrame()
        if sub.empty:
            status.append("NO_YF_DATA")
            continue
        ratio = float(sub["Close"].iloc[-1]) / max(r.okx_last, 1e-9)
        if not (0.70 <= ratio <= 1.43):
            status.append(f"PRICE_MISMATCH({ratio:.2f})")
            continue
        if r.okx_turnover24h_usd < MIN_TURNOVER_USD:
            status.append("ILLIQUID")
            continue
        out = pd.DataFrame({"open": sub["Open"], "high": sub["High"], "low": sub["Low"], "close": sub["Close"],
                            "volume": sub["Volume"].fillna(0.0)})
        out.index = pd.to_datetime(out.index).tz_localize(None).normalize()
        out["turnover"] = out["close"] * out["volume"]
        out.to_parquet(YF_DIR / f"{r.symbol}.parquet")
        status.append("OK")
    keep["status"] = status
    df = df.merge(keep[["symbol", "status"]], on="symbol", how="left")
    df["status"] = df["status"].fillna("EXCLUDED_RULE")
    df.to_csv(OUT / "us_universe.csv", index=False)
    ok = df[df.status == "OK"]
    print(df.status.str.replace(r"\(.*\)", "", regex=True).value_counts().to_dict(), flush=True)
    print(f"US universe OK = {len(ok)}", flush=True)

    # Real OKX bars for every OK US name + 8 commodities + BTC (reuse existing cache where present)
    old = ROOT / "reports/return_study/bars"
    specs = {}
    targets = list(ok.instId) + [f"{s}-USDT-SWAP" for s in ("XAU", "XAG", "XPT", "XPD", "XCU", "CL", "BZ", "NG", "BTC")]
    meta = {x["instId"]: x for x in inst}
    for i, ins in enumerate(targets, 1):
        m = meta[ins]
        specs[ins] = {k: m[k] for k in ("listTime", "ctVal", "lotSz", "minSz", "tickSz", "lever")}
        dst = BARS_DIR / f"{ins}.parquet"
        if dst.exists():
            continue
        if (old / f"{ins}.parquet").exists():
            b = pd.read_parquet(old / f"{ins}.parquet")
            b["bar_source"] = "okx:swap"
            b.to_parquet(dst)
            continue
        try:
            okx_daily(ins, m["listTime"]).to_parquet(dst)
        except Exception as exc:
            print("  bars fail", ins, exc, flush=True)
        if i % 25 == 0:
            print(f"  okx bars {i}/{len(targets)}", flush=True)
    (BARS_DIR / "specs.json").write_text(json.dumps(specs, indent=2) + "\n")

    man = archive_funding_rates(out_dir=ROOT / "data_store/okx_funding", inst_ids=targets)
    print(f"funding archived: {len(man['contracts'])}/{len(targets)} errors={len(man['errors'])}", flush=True)


if __name__ == "__main__":
    main()
