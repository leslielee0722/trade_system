"""Fundamental & liquidity screener ('绝不染指垃圾股' guardrail)."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from quant_system.core.config import ScreenerConfig
from quant_system.core.models import Market


@dataclass
class SecurityMeta:
    symbol: str
    market: Market
    name: str = ""
    is_etf_or_index: bool = False
    is_st: bool = False
    roe: float | None = None
    net_profit_positive: bool = True


@dataclass
class ScreenResult:
    symbol: str
    passed: bool
    reasons: list[str]


class FundamentalScreener:
    """Filters out junk stocks: ST, loss-making, low ROE, penny stocks, and illiquid tickers."""

    def __init__(self, config: ScreenerConfig) -> None:
        self.config = config

    def evaluate(
        self,
        meta: SecurityMeta,
        ohlcv: pd.DataFrame | None = None,
    ) -> ScreenResult:
        if not self.config.enabled:
            return ScreenResult(symbol=meta.symbol, passed=True, reasons=[])

        reasons: list[str] = []

        # Crypto BTC/major spot bypasses stock fundamental checks
        if meta.market == Market.BTC:
            return ScreenResult(symbol=meta.symbol, passed=True, reasons=[])

        if not meta.is_etf_or_index:
            if self.config.exclude_st and meta.is_st:
                reasons.append("Excluded: ST/*ST risk stock")
            if not meta.net_profit_positive:
                reasons.append("Excluded: negative net profit")
            if meta.roe is not None and meta.roe < self.config.min_roe:
                reasons.append(f"Excluded: ROE {meta.roe:.2%} < {self.config.min_roe:.2%}")

        if ohlcv is not None and not ohlcv.empty:
            recent = ohlcv.tail(20)
            avg_turnover = float(recent["turnover"].mean())
            last_close = float(recent["close"].iloc[-1])

            if meta.market == Market.A_SHARE:
                if avg_turnover < self.config.min_avg_daily_turnover_cny:
                    reasons.append(
                        f"Excluded: avg turnover {avg_turnover:,.0f} CNY < {self.config.min_avg_daily_turnover_cny:,.0f}"
                    )
            elif meta.market == Market.US_STOCK:
                if avg_turnover < self.config.min_avg_daily_turnover_usd:
                    reasons.append(
                        f"Excluded: avg turnover {avg_turnover:,.0f} USD < {self.config.min_avg_daily_turnover_usd:,.0f}"
                    )
                if not meta.is_etf_or_index and last_close < self.config.min_price_usd:
                    reasons.append(f"Excluded: penny stock price {last_close:.2f} < {self.config.min_price_usd:.2f}")

        return ScreenResult(symbol=meta.symbol, passed=len(reasons) == 0, reasons=reasons)
