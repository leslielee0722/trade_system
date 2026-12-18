"""Unified Asset Master Registry (canonical asset_id, cross-venue mappings, lot sizes, tick sizes, trading hours)."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

from quant_system.core.config import AppConfig
from quant_system.core.models import Market


@dataclass(frozen=True)
class AssetSpec:
    asset_id: str                # Canonical ID, e.g. "US:EQ:NVDA", "CN:ETF:510300", "CRYPTO:PERP:BTC"
    market: Market
    asset_type: str              # "EQUITY" / "ETF" / "INDEX" / "CRYPTO"
    currency: str
    data_symbol: str             # Internal data/backtest symbol
    okx_swap_id: str | None      # e.g. "NVDA-USDT-SWAP", "BTC-USDT-SWAP"
    okx_spot_id: str | None      # e.g. "XNVDA-USDT", "BTC-USDT"
    lot_size: float              # Min quantity step (A-share buy = 100 shares, US = 0.01, BTC = 0.01)
    tick_size: float             # Min price increment
    timezone: str                # Exchange local timezone
    price_limit_pct: float | None
    trading_hours: str


class AssetMasterRegistry:
    """Single source of truth for instrument identifiers, exchange mappings, and market microstructure rules."""

    def __init__(self, config: AppConfig) -> None:
        self._by_id: dict[str, AssetSpec] = {}
        self._by_symbol: dict[tuple[Market, str], AssetSpec] = {}
        self._by_okx: dict[str, AssetSpec] = {}
        self._build_from_config(config)

    def _build_from_config(self, config: AppConfig) -> None:
        for m, mc in config.markets.items():
            etf_set = set(mc.universe.etfs)
            all_syms = list(dict.fromkeys(([mc.benchmark] if mc.benchmark else []) + mc.universe.all_symbols))
            for sym in all_syms:
                if sym == mc.benchmark and sym not in mc.universe.all_symbols:
                    atype = "INDEX"
                elif m == Market.BTC:
                    atype = "CRYPTO"
                elif sym in etf_set:
                    atype = "ETF"
                else:
                    atype = "EQUITY"

                spec = self._make_spec(m, sym, atype, mc.currency, mc.price_limit_pct)
                self._by_id[spec.asset_id] = spec
                self._by_symbol[(m, sym.upper())] = spec
                if spec.okx_swap_id:
                    self._by_okx[spec.okx_swap_id.upper()] = spec
                if spec.okx_spot_id:
                    self._by_okx[spec.okx_spot_id.upper()] = spec

    @staticmethod
    def _make_spec(
        market: Market,
        symbol: str,
        asset_type: str,
        currency: str,
        price_limit_pct: float | None,
    ) -> AssetSpec:
        sym_u = symbol.strip().upper()
        if market == Market.A_SHARE:
            code = sym_u.split(".")[0]
            aid = f"CN:{asset_type}:{code}"
            is_star_or_gem = code.startswith(("300", "301", "688"))
            limit = 0.20 if is_star_or_gem else (price_limit_pct or 0.10)
            return AssetSpec(
                asset_id=aid,
                market=market,
                asset_type=asset_type,
                currency=currency,
                data_symbol=sym_u,
                okx_swap_id=None,
                okx_spot_id=None,
                lot_size=100.0,  # SSE/SZSE standard 100-share board lot
                tick_size=0.001 if asset_type == "ETF" else 0.01,
                timezone="Asia/Shanghai",
                price_limit_pct=limit,
                trading_hours="09:30-11:30, 13:00-15:00 CST (T+1)",
            )
        if market == Market.US_STOCK:
            base = sym_u.replace(".US", "")
            aid = f"US:{asset_type}:{base}"
            return AssetSpec(
                asset_id=aid,
                market=market,
                asset_type=asset_type,
                currency=currency,
                data_symbol=base,
                okx_swap_id=f"{base}-USDT-SWAP",
                okx_spot_id=f"X{base}-USDT",
                lot_size=0.01,
                tick_size=0.01,
                timezone="America/New_York",
                price_limit_pct=None,
                trading_hours="09:30-16:00 EST / OKX 24x7",
            )
        # BTC / Crypto
        base = sym_u.replace("/USDT", "").replace("-USDT", "")
        return AssetSpec(
            asset_id=f"CRYPTO:PERP:{base}",
            market=market,
            asset_type="CRYPTO",
            currency=currency,
            data_symbol=f"{base}/USDT",
            okx_swap_id=f"{base}-USDT-SWAP",
            okx_spot_id=f"{base}-USDT",
            lot_size=0.01,
            tick_size=0.1,
            timezone="UTC",
            price_limit_pct=None,
            trading_hours="24x7 UTC",
        )

    def get_by_id(self, asset_id: str) -> AssetSpec | None:
        return self._by_id.get(asset_id)

    def get_by_symbol(self, market: Market, symbol: str) -> AssetSpec | None:
        return self._by_symbol.get((market, symbol.strip().upper()))

    def get_by_okx_inst_id(self, inst_id: str) -> AssetSpec | None:
        return self._by_okx.get(inst_id.strip().upper())

    def round_lot_quantity(self, market: Market, symbol: str, raw_qty: float) -> float:
        """Align quantity down to exchange minimum board lot (e.g., 100-share multiples for A-share)."""
        spec = self.get_by_symbol(market, symbol)
        lot = spec.lot_size if spec else (100.0 if market == Market.A_SHARE else 0.01)
        if raw_qty <= 0 or lot <= 0:
            return 0.0
        steps = math.floor(raw_qty / lot)
        return round(steps * lot, 6)

    def list_all(self) -> list[dict[str, Any]]:
        out = []
        for spec in self._by_id.values():
            d = asdict(spec)
            d["market"] = spec.market.value
            out.append(d)
        return out
