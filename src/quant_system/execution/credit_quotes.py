"""Per-operation ptrade market data adapter shared by the dashboard and Worker."""

from typing import ClassVar

from quant_system._vendor.ptrade.datasource import DataSource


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
