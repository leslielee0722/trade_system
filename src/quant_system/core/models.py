"""Domain models for signals, positions, regimes, conviction scores, and trade records."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class Market(str, Enum):
    A_SHARE = "A_SHARE"
    US_STOCK = "US_STOCK"
    BTC = "BTC"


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
    """Pure daily MA60 direction filter output (trading_system_framework.md Sec. 6)."""

    LONG_ONLY = "LONG_ONLY"
    SHORT_ONLY = "SHORT_ONLY"
    NO_TRADE = "NO_TRADE"


class TradeState(str, Enum):
    """5-state execution lifecycle machine (trading_system_framework.md Sec. 13)."""

    FLAT = "FLAT"
    PENDING_ENTRY = "PENDING_ENTRY"
    INITIAL_POSITION = "INITIAL_POSITION"
    BREAKEVEN_POSITION = "BREAKEVEN_POSITION"
    PYRAMID_POSITION = "PYRAMID_POSITION"


class FrameworkExitReason(str, Enum):
    """Exact 7 exit reason enums (trading_system_framework.md Sec. 16)."""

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
    PROBE = "PROBE"           # 阶段1：试探仓（启用3天规则+窄止损）
    CONFIRMED = "CONFIRMED"   # 阶段2：脱离成本/浮盈加码主趋势期（宽动态止损）
    CLIMAX_TRIMMED = "CLIMAX_TRIMMED"  # 已触发加速赶顶减仓，剩余仓位收紧止损


class ExitReason(str, Enum):
    INITIAL_STOP = "INITIAL_STOP"
    THREE_DAY_RULE = "THREE_DAY_RULE"
    BREAKEVEN_STOP = "BREAKEVEN_STOP"
    TRAILING_STOP = "TRAILING_STOP"
    CLIMAX_PARTIAL = "CLIMAX_PARTIAL"
    CLIMAX_STOP = "CLIMAX_STOP"
    REGIME_FLIP = "REGIME_FLIP"
    LIQUIDATION = "LIQUIDATION"
    END_OF_BACKTEST = "END_OF_BACKTEST"
    # Framework v1.0 canonical exit reasons
    STOP_LOSS = "STOP_LOSS"
    TAKE_PROFIT = "TAKE_PROFIT"
    PREMISE_INVALIDATED = "PREMISE_INVALIDATED"
    TIME_STOP = "TIME_STOP"
    BREAKEVEN = "BREAKEVEN"
    RISK_HALT = "RISK_HALT"
    EXECUTION_ERROR = "EXECUTION_ERROR"


@dataclass
class RegimeState:
    timestamp: datetime
    market: Market
    regime: MarketRegime
    weekly_above_ma20: bool
    dow_trend: str  # "UP" / "DOWN" / "RANGE"
    efficiency_ratio: float
    adx: float
    deviation_200d: float
    valuation_size_mult: float
    macro_score: float  # -1.0 (headwind) to +1.0 (tailwind)
    policy_stance: PolicyStance = PolicyStance.NEUTRAL
    notes: str = ""

    def allows_direction(self, direction: Direction, allow_short: bool) -> bool:
        if self.regime == MarketRegime.CHOP:
            return False
        if self.regime == MarketRegime.BULL:
            return direction == Direction.LONG
        if self.regime == MarketRegime.BEAR:
            return direction == Direction.SHORT and allow_short
        return False


@dataclass
class Signal:
    timestamp: datetime
    market: Market
    symbol: str
    strategy_name: str
    direction: Direction
    timeframe: Timeframe
    entry_price: float
    stop_price: float
    target_price: float | None = None
    pattern_quality: float = 0.5  # 0.0 ~ 1.0 形态/蓄势质量
    expected_rr: float = 3.0      # 预期盈亏比
    reason: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class AddonTriggerSignal:
    timestamp: datetime
    symbol: str
    trigger_name: str  # e.g. "third_buy_retest", "vegas_pullback", "new_breakout"
    direction: Direction
    price: float
    stop_price: float
    reason: str = ""


@dataclass
class ConvictionScore:
    total: float
    tier: ConvictionTier
    breakdown: dict[str, float] = field(default_factory=dict)
    supporting_strategies: list[str] = field(default_factory=list)


@dataclass
class Tranche:
    entry_time: datetime
    entry_price: float
    quantity: float
    notional: float
    margin_used: float
    stop_price: float
    is_probe: bool = True
    trigger_name: str = ""


@dataclass
class Position:
    position_id: str
    market: Market
    symbol: str
    direction: Direction
    timeframe: Timeframe
    strategy_name: str
    conviction: ConvictionScore
    stage: PositionStage
    entry_time: datetime
    avg_entry_price: float
    quantity: float
    initial_quantity: float
    notional: float
    margin_used: float
    leverage: float
    stop_price: float
    initial_stop_price: float
    highest_price: float
    lowest_price: float
    entry_atr: float
    bars_held: int = 0
    adds_count: int = 0
    breakeven_activated: bool = False
    climax_trimmed: bool = False
    realized_pnl: float = 0.0
    fees_paid: float = 0.0
    funding_paid: float = 0.0
    tranches: list[Tranche] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def unrealized_pnl(self, mark_price: float) -> float:
        if self.direction == Direction.LONG:
            return (mark_price - self.avg_entry_price) * self.quantity
        return (self.avg_entry_price - mark_price) * self.quantity

    def unrealized_r(self, mark_price: float) -> float:
        risk_per_unit = abs(self.avg_entry_price - self.initial_stop_price)
        if risk_per_unit <= 1e-12:
            return 0.0
        if self.direction == Direction.LONG:
            return (mark_price - self.avg_entry_price) / risk_per_unit
        return (self.avg_entry_price - mark_price) / risk_per_unit

    def unrealized_atr(self, mark_price: float) -> float:
        if self.entry_atr <= 1e-12:
            return 0.0
        if self.direction == Direction.LONG:
            return (mark_price - self.avg_entry_price) / self.entry_atr
        return (self.avg_entry_price - mark_price) / self.entry_atr


@dataclass
class TradeRecord:
    trade_id: str
    market: Market
    symbol: str
    direction: Direction
    timeframe: Timeframe
    strategy_name: str
    conviction_tier: ConvictionTier
    conviction_score: float
    score_breakdown: dict[str, float]
    entry_time: datetime
    exit_time: datetime
    avg_entry_price: float
    exit_price: float
    max_quantity: float
    peak_leverage: float
    adds_count: int
    gross_pnl: float
    fees: float
    funding_and_interest: float
    net_pnl: float
    return_on_margin: float
    r_multiple: float
    bars_held: int
    exit_reason: ExitReason
    notes: str = ""


@dataclass
class ReviewSnapshot:
    """Trade review snapshot for pattern recall & post-trade study (比特皇复盘心法)."""

    trade_id: str
    market: Market
    symbol: str
    strategy_name: str
    conviction_tier: ConvictionTier
    conviction_score: float
    entry_time: datetime
    exit_time: datetime
    r_multiple: float
    net_pnl: float
    exit_reason: ExitReason
    regime_at_entry: str
    er_at_entry: float
    context_bars: list[dict[str, Any]] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)


@dataclass
class StandardTradeLog:
    """Exact 30-field standardized trade log (trading_system_framework.md Sec. 16)."""

    trade_id: str
    symbol: str
    asset_class: str          # "A_SHARE" / "US_STOCK" / "BTC"
    module: str               # "MODULE_A_PULLBACK" / "MODULE_B_CONTRACTION_BREAKOUT"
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
    market_regime: str        # "BULL" / "BEAR" / "CHOP" | "HIGH_VOL" / "LOW_VOL"
    rule_version: str
    execution_exception: str = ""
    # Auxiliary analytics fields (not replacing the 30 canonical fields)
    bars_held: int = 0
    holding_days: float = 0.0
    volatility_regime: str = "LOW_VOL"
    notional_usd_or_cny: float = 0.0
    currency: str = "USD"
