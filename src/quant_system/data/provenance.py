"""Canonical bar content for research manifests. Keep source labels separate from price identity."""

import hashlib
import json
from collections import Counter

import numpy as np

from quant_system.data.providers.base import STANDARD_OHLCV_COLS


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_json(value) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def prices(df):
    if (
        df.index.has_duplicates
        or not df.index.is_monotonic_increasing
        or df.index.hasnans
    ):
        raise ValueError("行情时间必须严格递增")
    out = df.loc[:, [c for c in STANDARD_OHLCV_COLS if c in df]].astype("float64")
    if out.empty or not np.isfinite(out.to_numpy()).all():
        raise ValueError("缺少行情或存在非有限数值")
    return out


def encode(df):
    out = prices(df)
    out.index = out.index.as_unit("ns").asi8
    return out.to_csv(index_label="timestamp_ns", lineterminator="\n").encode()


def capture(df, market, symbol, period):
    raw = encode(df)
    sources = (
        df["bar_source"].fillna("unknown").astype(str).tolist()
        if "bar_source" in df
        else ["unknown"] * len(df)
    )
    parts = []
    for i, source in enumerate(sources):
        if i == 0 or source != sources[i - 1]:
            parts.append([i, source])
    info = {
        "market": market.value,
        "symbol": symbol,
        "timeframe": period.value,
        "bars": len(df),
        "first": str(df.index[0]),
        "last": str(df.index[-1]),
        "sha256": digest(raw),
        "sources": dict(Counter(sources)),
        "source_ranges": parts,
    }
    return info, raw


def fingerprint(series):
    return digest(canonical_json({k: v["sha256"] for k, v in series.items()}))
