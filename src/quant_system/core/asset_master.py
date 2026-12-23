"""Unified Asset Master Registry (canonical asset_id, cross-venue mappings, lot sizes, tick sizes, trading hours)."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

from quant_system.core.config import AppConfig
from quant_system.core.models import Market


# Authoritative OKX Commodity SWAP metadata (verified live against OKX v5 instType=SWAP, instCategory=4)
COMMODITY_SPECS: dict[str, dict[str, Any]] = {
    "XAU": {"name_zh": "黄金永续", "yfinance_ticker": "GC=F", "ct_val": 0.001, "lot_size": 0.001, "tick_size": 0.1},
    "XAG": {"name_zh": "白银永续", "yfinance_ticker": "SI=F", "ct_val": 0.01, "lot_size": 0.01, "tick_size": 0.01},
    "XPT": {"name_zh": "铂金永续", "yfinance_ticker": "PL=F", "ct_val": 0.001, "lot_size": 0.001, "tick_size": 0.1},
    "XPD": {"name_zh": "钯金永续", "yfinance_ticker": "PA=F", "ct_val": 0.001, "lot_size": 0.001, "tick_size": 0.1},
    "XCU": {"name_zh": "铜永续", "yfinance_ticker": "HG=F", "ct_val": 1.0, "lot_size": 1.0, "tick_size": 0.0001},
    "CL": {"name_zh": "WTI原油永续", "yfinance_ticker": "CL=F", "ct_val": 0.1, "lot_size": 0.1, "tick_size": 0.01},
    "BZ": {"name_zh": "布伦特原油永续", "yfinance_ticker": "BZ=F", "ct_val": 0.01, "lot_size": 0.01, "tick_size": 0.01},
    "NG": {"name_zh": "天然气永续", "yfinance_ticker": "NG=F", "ct_val": 1.0, "lot_size": 1.0, "tick_size": 0.001},
}

KNOWN_COMMODITY_BASES: frozenset[str] = frozenset(COMMODITY_SPECS.keys())


def classify_okx_inst_market(inst_id: str, config: AppConfig | None = None) -> tuple[Market, str]:
    """Deterministically classify an OKX SWAP `inst_id` into `(Market, canonical_data_symbol)`.

    - `BTC-USDT-SWAP` -> `(Market.BTC, "BTC/USDT")`
    - `XAU-USDT-SWAP` / `CL-USDT-SWAP` / configured COMMODITY symbols -> `(Market.COMMODITY, "XAU")`
    - `NVDA-USDT-SWAP` / `XNVDA-USDT-SWAP` / other equity swaps -> `(Market.US_STOCK, "NVDA")`
    """
    upper = str(inst_id or "").strip().upper()
    if upper.startswith("BTC-") or upper == "BTC/USDT":
        return Market.BTC, "BTC/USDT"
    base = upper.split("-")[0].split("/")[0]
    cmdty_syms: set[str] = set(KNOWN_COMMODITY_BASES)
    if config is not None and Market.COMMODITY in config.markets:
        cmdty_syms |= {s.strip().upper().replace("-USDT-SWAP", "") for s in config.markets[Market.COMMODITY].universe.all_symbols}
        if config.markets[Market.COMMODITY].benchmark:
            cmdty_syms.add(config.markets[Market.COMMODITY].benchmark.strip().upper())
    if base in cmdty_syms:
        return Market.COMMODITY, base
    us_syms: set[str] = set()
    if config is not None and Market.US_STOCK in config.markets:
        us_syms = {s.strip().upper() for s in config.markets[Market.US_STOCK].universe.all_symbols}
    if base not in us_syms and base.startswith("X") and len(base) > 2 and base[1:] in us_syms:
        base = base[1:]
    return Market.US_STOCK, base


def validate_a_share_symbol_exchange(symbol: str, *, asset_type: str = "EQUITY") -> tuple[bool, str]:
    """Validate A-share symbol prefix vs exchange suffix (T34).

    Prevents silent cross-exchange misidentification such as `000858.SH` (SSE CSI index)
    being mistaken for `000858.SZ` (Wuliangye SZSE equity).
    """
    sym_u = symbol.strip().upper()
    if "." not in sym_u:
        return False, f"A股代码缺少交易所后缀: {symbol}"
    code, suffix = sym_u.rsplit(".", 1)
    if len(code) != 6 or not code.isdigit():
        return False, f"A股代码格式非法 (需6位数字): {symbol}"
    if suffix not in {"SH", "SZ", "BJ"}:
        return False, f"不支持的A股交易所后缀: {symbol}"

    atype = asset_type.upper()
    if atype == "INDEX":
        if suffix == "SH" and code.startswith(("000", "930", "931", "932", "950")):
            return True, "OK"
        if suffix == "SZ" and code.startswith(("399", "980")):
            return True, "OK"
        return False, f"指数代码与交易所不匹配: {symbol}"
    if atype == "ETF":
        if suffix == "SH" and code.startswith(("51", "52", "56", "58", "60", "68")):
            return True, "OK"
        if suffix == "SZ" and code.startswith(("15", "16", "00", "30")):
            return True, "OK"
        return False, f"ETF 代码与交易所不匹配: {symbol}"
    # Default: EQUITY
    if suffix == "SH":
        if code.startswith(("60", "68")):
            return True, "OK"
        return False, f"沪市个股代码应为 60/68 开头，疑似深市个股误写为 .SH 或与沪市指数重号: {symbol}"
    if suffix == "SZ":
        if code.startswith(("00", "30")):
            return True, "OK"
        return False, f"深市个股代码应为 00/30 开头，疑似沪市个股误写为 .SZ: {symbol}"
    if suffix == "BJ":
        if code.startswith(("4", "8", "92")):
            return True, "OK"
        return False, f"北交所个股代码前缀不合法: {symbol}"
    return False, f"无法校验代码归属: {symbol}"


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
                    atype = "COMMODITY" if m == Market.COMMODITY else "INDEX"
                elif m == Market.BTC:
                    atype = "CRYPTO"
                elif m == Market.COMMODITY:
                    atype = "COMMODITY"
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
            ok_ex, err_ex = validate_a_share_symbol_exchange(sym_u, asset_type=asset_type)
            if not ok_ex:
                raise ValueError(f"A股标的身份校验失败: {err_ex}")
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
            base = sym_u.replace(".US", "").replace("-USDT-SWAP", "")
            aid = f"US:{asset_type}:{base}"
            return AssetSpec(
                asset_id=aid,
                market=market,
                asset_type=asset_type,
                currency=currency,
                data_symbol=base,
                okx_swap_id=f"{base}-USDT-SWAP",
                okx_spot_id=None,  # SWAP-only contract trading on OKX
                lot_size=0.01,
                tick_size=0.01,
                timezone="America/New_York",
                price_limit_pct=None,
                trading_hours="OKX 24x7 SWAP / NYSE 09:30-16:00 EST",
            )
        if market == Market.COMMODITY:
            base = sym_u.replace("/USDT", "").replace("-USDT-SWAP", "").replace("-USDT", "")
            meta_c = COMMODITY_SPECS.get(base, {})
            return AssetSpec(
                asset_id=f"CMDTY:PERP:{base}",
                market=market,
                asset_type="COMMODITY",
                currency=currency,
                data_symbol=base,
                okx_swap_id=f"{base}-USDT-SWAP",
                okx_spot_id=None,  # SWAP-only contract trading on OKX
                lot_size=float(meta_c.get("lot_size", 0.01)),
                tick_size=float(meta_c.get("tick_size", 0.01)),
                timezone="UTC",
                price_limit_pct=None,
                trading_hours="OKX 24x7 UTC (SWAP)",
            )
        # BTC / Crypto (SWAP-only contract trading on OKX)
        base = sym_u.replace("/USDT", "").replace("-USDT-SWAP", "").replace("-USDT", "")
        return AssetSpec(
            asset_id=f"CRYPTO:PERP:{base}",
            market=market,
            asset_type="CRYPTO",
            currency=currency,
            data_symbol=f"{base}/USDT",
            okx_swap_id=f"{base}-USDT-SWAP",
            okx_spot_id=None,
            lot_size=0.01,
            tick_size=0.1,
            timezone="UTC",
            price_limit_pct=None,
            trading_hours="24x7 UTC (SWAP)",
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
