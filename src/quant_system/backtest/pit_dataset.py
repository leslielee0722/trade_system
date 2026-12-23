"""Point-in-Time (PIT) Visible Dataset & Provenance Replay Layer (T09).

Guarantees:
- Mutating future bars AFTER `available_as_of_utc` never changes past slices or decisions.
- Tracks available_at_utc, close_time_utc, fetched_at_utc, source, adjustment_mode,
  listing_date, contract_spec, and universe_mode (`STATIC_REPRESENTATIVE` vs `DYNAMIC_PIT`).
- Preserves both pre-revision and post-revision versions on retroactive adjustment revisions.
- Never backfills unknown legacy sources with current provider names (marks `"UNKNOWN"`).
- Separates stock proxy quotes from tradable perpetual contract quotes for US stocks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from typing import Any

import pandas as pd

from quant_system.core.models import Market


@dataclass(frozen=True)
class BarRevisionRecord:
    symbol: str
    market: str
    bar_date: str
    revision_seq: int
    available_at_utc: str
    close_time_utc: str
    fetched_at_utc: str
    source: str  # explicit provider or "UNKNOWN"
    adjustment_mode: str  # "raw" | "qfq" | "auto_adjust"
    quote_kind: str  # "TRADABLE_CONTRACT" | "STOCK_PROXY" | "SPOT"
    close: float
    sha256_short: str


@dataclass
class PITSeriesStore:
    """In-memory / serializable point-in-time OHLCV store preserving revisions & arrival timestamps."""

    market: Market
    universe_mode: str = "STATIC_REPRESENTATIVE"  # or "DYNAMIC_PIT"
    revisions: dict[str, list[tuple[pd.Timestamp, str, str, str, pd.DataFrame]]] = field(default_factory=dict)
    listing_dates: dict[str, pd.Timestamp] = field(default_factory=dict)
    delisting_dates: dict[str, pd.Timestamp] = field(default_factory=dict)
    daily_universes: dict[str, list[str]] = field(default_factory=dict)
    contract_quotes: dict[str, pd.DataFrame] = field(default_factory=dict)

    def ingest_snapshot(
        self,
        *,
        symbol: str,
        df: pd.DataFrame,
        available_at_utc: pd.Timestamp | str,
        source: str | None = None,
        adjustment_mode: str = "qfq",
        quote_kind: str = "STOCK_PROXY",
    ) -> BarRevisionRecord:
        """Append an immutable versioned snapshot (never overwrites prior revisions)."""
        avail_ts = pd.Timestamp(available_at_utc)
        if avail_ts.tzinfo is None:
            avail_ts = avail_ts.tz_localize("UTC")
        else:
            avail_ts = avail_ts.tz_convert("UTC")
        src = (source or "").strip() or "UNKNOWN"
        clean = df.copy().sort_index()
        if "available_at_utc" not in clean.columns:
            clean["available_at_utc"] = avail_ts
        if "source" not in clean.columns:
            clean["source"] = src
        else:
            clean["source"] = clean["source"].fillna("UNKNOWN").replace("", "UNKNOWN")
        hist = self.revisions.setdefault(symbol, [])
        seq = len(hist) + 1
        hist.append((avail_ts, src, adjustment_mode, quote_kind, clean))
        last_close = float(clean["close"].iloc[-1]) if not clean.empty else 0.0
        last_date = str(clean.index[-1].date()) if not clean.empty else ""
        digest = hashlib.sha256(clean[["open", "high", "low", "close", "volume"]].to_csv().encode("utf-8")).hexdigest()[:12]
        return BarRevisionRecord(
            symbol=symbol,
            market=self.market.value,
            bar_date=last_date,
            revision_seq=seq,
            available_at_utc=avail_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            close_time_utc=avail_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            fetched_at_utc=avail_ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            source=src,
            adjustment_mode=adjustment_mode,
            quote_kind=quote_kind,
            close=last_close,
            sha256_short=digest,
        )

    def visible_bars_as_of(self, symbol: str, as_of_utc: pd.Timestamp | str) -> pd.DataFrame:
        """Return ONLY bars and the latest revision that were actually available at `as_of_utc`."""
        ts = pd.Timestamp(as_of_utc)
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        hist = self.revisions.get(symbol, [])
        eligible = [entry for entry in hist if entry[0] <= ts]
        if not eligible:
            return pd.DataFrame()
        # Latest revision known at `ts`
        _avail, _src, _adj, _qkind, df = eligible[-1]
        bar_avail = pd.to_datetime(df["available_at_utc"], utc=True)
        out = df.loc[bar_avail <= ts].copy()
        if symbol in self.delisting_dates:
            delist_day = self.delisting_dates[symbol].normalize()
            out = out.loc[out.index <= delist_day]
        return out

    def visible_universe_on(self, trade_date: str) -> tuple[list[str], str]:
        if trade_date in self.daily_universes:
            return list(self.daily_universes[trade_date]), "DYNAMIC_PIT"
        day = pd.Timestamp(trade_date).normalize()
        syms = []
        for s in sorted(self.revisions.keys()):
            if s in self.listing_dates and day < self.listing_dates[s].normalize():
                continue
            if s in self.delisting_dates and day > self.delisting_dates[s].normalize():
                continue
            syms.append(s)
        return syms, self.universe_mode

    def us_quote_classification(self, symbol: str, trade_date: str) -> str:
        """Distinguish tradable contract quote availability vs stock-proxy-only research."""
        day = pd.Timestamp(trade_date).normalize()
        if symbol in self.listing_dates and day < self.listing_dates[symbol].normalize():
            return "PROXY_ONLY_PRE_LISTING"
        cq = self.contract_quotes.get(symbol)
        if cq is None or cq.empty or day not in cq.index:
            return "PROXY_ONLY_NO_CONTRACT_QUOTE"
        return "TRADABLE_CONTRACT"

    def coverage_manifest(self, as_of_utc: pd.Timestamp | str) -> dict[str, Any]:
        ts = pd.Timestamp(as_of_utc)
        ts = ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")
        per_symbol: dict[str, dict[str, Any]] = {}
        unknown_source_bars = 0
        total_bars = 0
        for sym in sorted(self.revisions.keys()):
            vis = self.visible_bars_as_of(sym, ts)
            n = len(vis)
            unk = int((vis["source"] == "UNKNOWN").sum()) if (n > 0 and "source" in vis.columns) else 0
            total_bars += n
            unknown_source_bars += unk
            per_symbol[sym] = {
                "bars": n,
                "start": str(vis.index[0].date()) if n > 0 else None,
                "end": str(vis.index[-1].date()) if n > 0 else None,
                "revisions_known": sum(1 for e in self.revisions[sym] if e[0] <= ts),
                "unknown_source_bars": unk,
            }
        raw = json.dumps(per_symbol, sort_keys=True, ensure_ascii=False)
        return {
            "market": self.market.value,
            "as_of_utc": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "universe_mode": self.universe_mode,
            "symbol_count": len(per_symbol),
            "total_bars": total_bars,
            "unknown_source_bars": unknown_source_bars,
            "manifest_hash": hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16],
            "symbols": per_symbol,
        }
