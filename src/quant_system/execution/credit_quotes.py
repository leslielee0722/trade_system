"""Per-operation ptrade market data adapter shared by the dashboard and Worker."""

import math
from typing import ClassVar

import pandas as pd
import requests

from quant_system._vendor.ptrade.datasource import (
    DataSource,
    DataUnavailable,
    _round2,
    price_limit_pct,
)
from quant_system.core.models import Market
from quant_system.data.a_share_universe import (
    SINA_HQ_BATCH_URL,
    _canonical_to_tx_symbol,
)
from quant_system.live.market_clock import _extended_schedule


class _AkNames:
    """AKShare 1.20.44–46 renamed these providers. Keep the upstream engine intact."""

    aliases: ClassVar = {
        "tool_trade_date_hist_sina": "calendar_trade_date_hist_sina",
        "stock_zh_a_daily": "stock_zh_a_hist_sina",
        "stock_zh_a_hist": "stock_zh_a_hist_em",
        "stock_zh_a_spot": "stock_zh_a_spot_sina",
        "stock_zh_index_daily": "index_zh_daily_sina",
        "stock_zh_index_daily_em": "index_zh_daily_em",
    }

    def __init__(self, module):
        self.module = module

    def __getattr__(self, name):
        if name in self.aliases:
            provider = getattr(self.module, self.aliases[name], None)
            if provider is not None:
                return provider
        return getattr(self.module, name)


class CreditQuotes(DataSource):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.enriched = {}

    def spot(self, codes=None):
        # A new instance is used for each request. Sina enrichment is network-only
        # upstream, so retain its result for the locked source-limit check.
        if not codes:
            return super().spot(codes)
        key = tuple(codes)
        if key not in self.enriched:
            self.enriched[key] = super().spot(codes)
        return self.enriched[key]

    def _ak(self):
        return _AkNames(super()._ak())


class SessionQuotes(CreditQuotes):
    """One immutable provider snapshot per AS01 cycle. Never download data under a trade lock."""

    def __init__(self, cfg, clock):
        super().__init__(cfg, offline=True)
        self.clock = clock
        self.rows = {}

    def trade_dates(self):
        closes, _, _, _ = _extended_schedule(Market.A_SHARE)
        return closes.index.strftime("%Y-%m-%d").tolist()

    def prepare(self, symbols):
        self.rows.clear()
        names = {_canonical_to_tx_symbol(s) for s in symbols}
        if not names:
            return
        try:
            res = requests.get(
                SINA_HQ_BATCH_URL + ",".join(sorted(names)),
                headers={"Referer": "https://finance.sina.com.cn"},
                timeout=(3, 8),
            )
            res.raise_for_status()
        except requests.RequestException as exc:
            raise DataUnavailable("无法读取盘中批量报价") from exc
        for line in res.content.decode("gb18030", errors="replace").splitlines():
            name, _, raw = line.strip().partition("=")
            name = name.removeprefix("var hq_str_")
            fields = raw.strip('";').split(",")
            if name not in names or len(fields) < 33 or fields[32] != "00":
                continue
            try:
                code = name[2:]
                last, prev, volume = (float(fields[i]) for i in (3, 2, 8))
                ts = pd.Timestamp(fields[30] + " " + fields[31], tz="Asia/Shanghai")
                if pd.isna(ts) or not all(
                    math.isfinite(x) and x > 0 for x in (last, prev, volume)
                ):
                    continue
            except (ValueError, TypeError, OverflowError):
                continue
            limit = price_limit_pct(code, fields[0])
            self.rows[code] = (
                ts,
                {
                    "code": code,
                    "name": fields[0],
                    "last": last,
                    "prev_close": prev,
                    "limit_up": _round2(prev * (1 + limit)),
                    "limit_down": _round2(prev * (1 - limit)),
                    "suspended": False,
                },
            )

    def live_quote(self, code, *, require_today=True):
        if code not in self.rows:
            raise DataUnavailable("无可交易的盘中报价")
        ts, quote = self.rows[code]
        now = self.clock().tz_convert("Asia/Shanghai")
        if ts.date() != now.date() or not 0 <= (now - ts).total_seconds() <= 60:
            raise DataUnavailable("盘中报价已过期")
        return {
            "quote": quote,
            "asof": str(ts.date()),
            "source": "live",
            "fetched_at": ts.isoformat(),
            "stale": False,
        }

    def quote(self, code, asof, *, allow_fetch=True):
        live = self.live_quote(code)
        if live["asof"] != asof:
            raise DataUnavailable("报价日期不匹配")
        return live["quote"]

    def last_close(self, code, asof):
        return self.quote(code, asof)["last"]
