"""Core domain models and enums for YC_Trading v2.1."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Market(str, Enum):
    A_SHARE = "A_SHARE"
    US_STOCK = "US_STOCK"
    COMMODITY = "COMMODITY"
    BTC = "BTC"


OKX_SWAP_MARKETS: frozenset[Market] = frozenset({Market.BTC, Market.US_STOCK, Market.COMMODITY})
OKX_SWAP_MARKET_NAMES: frozenset[str] = frozenset(m.value for m in OKX_SWAP_MARKETS)


def is_okx_swap_market(market: Market | str) -> bool:
    """Return True iff the market trades on OKX via perpetual SWAP contracts (BTC, US_STOCK, COMMODITY)."""
    key = market.value if isinstance(market, Market) else str(market).strip().upper()
    return key in OKX_SWAP_MARKET_NAMES


class Direction(str, Enum):
    LONG = "LONG"
    SHORT = "SHORT"


class Timeframe(str, Enum):
    H1 = "1H"
    H4 = "4H"
    D1 = "1D"
    W1 = "1W"


class MarketRegime(str, Enum):
    BULL = "BULL"
    BEAR = "BEAR"
    CHOP = "CHOP"


class DirectionState(str, Enum):
    """Pure daily MA60 direction filter output."""

    LONG_ONLY = "LONG_ONLY"
    SHORT_ONLY = "SHORT_ONLY"
    NO_TRADE = "NO_TRADE"


class TradeState(str, Enum):
    """5-state execution lifecycle machine."""

    FLAT = "FLAT"
    PENDING_ENTRY = "PENDING_ENTRY"
    INITIAL_POSITION = "INITIAL_POSITION"
    BREAKEVEN_POSITION = "BREAKEVEN_POSITION"
    PYRAMID_POSITION = "PYRAMID_POSITION"


class FrameworkExitReason(str, Enum):
    """Canonical 7 exit reason enums."""

    STOP_LOSS = "STOP_LOSS"
    TAKE_PROFIT = "TAKE_PROFIT"
    PREMISE_INVALIDATED = "PREMISE_INVALIDATED"
    TIME_STOP = "TIME_STOP"
    BREAKEVEN = "BREAKEVEN"
    RISK_HALT = "RISK_HALT"
    EXECUTION_ERROR = "EXECUTION_ERROR"


class PolicyStance(str, Enum):
    TAILWIND = "TAILWIND"
    NEUTRAL = "NEUTRAL"
    HEADWIND = "HEADWIND"


class ConvictionTier(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class PositionStage(str, Enum):
    PROBE = "PROBE"
    CONFIRMED = "CONFIRMED"
    CLIMAX_TRIMMED = "CLIMAX_TRIMMED"


@dataclass
class StandardTradeLog:
    """Exact 30-field standardized trade log."""

    trade_id: str
    symbol: str
    asset_class: str          # "A_SHARE" / "US_STOCK" / "BTC"
    module: str               # "TREND_BREAKOUT" / "TONY_PYRAMID_ADDON"
    direction: str            # "LONG" / "SHORT"
    signal_time: str
    entry_time: str
    entry_price: float
    initial_stop: float
    target_price: float | None
    atr_at_entry: float
    initial_risk_pct: float
    add_on_flag: bool
    add_on_price: float | None
    exit_time: str
    exit_price: float
    exit_reason: str          # One of FrameworkExitReason 7 enums
    quantity: float
    contract_multiplier: float
    fees: float
    funding_or_borrow_cost: float
    slippage: float
    realized_pnl: float
    r_multiple: float
    equity_before: float
    equity_after: float
    trend_state: str          # "LONG_ONLY" / "SHORT_ONLY"
    market_regime: str        # "BULL" / "BEAR" / "CHOP"
    rule_version: str
    execution_exception: str = ""
    # Auxiliary analytics fields (not replacing the 30 canonical fields)
    bars_held: int = 0
    holding_days: float = 0.0
    volatility_regime: str = "LOW_VOL"
    notional_usd_or_cny: float = 0.0
    currency: str = "USD"
