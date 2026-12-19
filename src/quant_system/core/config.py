"""Strongly-typed Pydantic v2 configuration loader."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from quant_system.core.models import ConvictionTier, Market, PolicyStance


class UniverseConfig(BaseModel):
    etfs: list[str] = Field(default_factory=list)
    watchlist: list[str] = Field(default_factory=list)

    @property
    def all_symbols(self) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for s in self.etfs + self.watchlist:
            if s not in seen:
                seen.add(s)
                out.append(s)
        return out


class MarketConfig(BaseModel):
    enabled: bool = True
    currency: str = "USD"
    initial_capital: float = 100000.0
    allow_short: bool = False
    max_leverage: float = 1.0
    normal_leverage_cap: float = 1.0
    t_plus_one: bool = False
    price_limit_pct: float | None = None
    commission_rate: float = 0.0005
    stamp_duty_sell_rate: float = 0.0
    slippage_bps: float = 5.0
    margin_annual_rate: float = 0.0
    funding_rate_8h: float = 0.0
    maintenance_margin_rate: float = 0.0
    benchmark: str = ""
    policy_switch: PolicyStance = PolicyStance.NEUTRAL
    max_open_positions: int = 4
    position_budget_multiplier: float = 1.0  # e.g. 2.0 for single-asset BTC sub-account
    short_min_tier: ConvictionTier = ConvictionTier.MEDIUM
    enabled_strategies: list[str] | None = None
    universe: UniverseConfig = Field(default_factory=UniverseConfig)


class ScreenerConfig(BaseModel):
    enabled: bool = True
    exclude_st: bool = True
    min_roe: float = 0.05
    min_net_profit_positive_years: int = 1
    min_avg_daily_turnover_cny: float = 100_000_000.0
    min_avg_daily_turnover_usd: float = 20_000_000.0
    min_price_usd: float = 5.0


class RegimeConfig(BaseModel):
    enabled: bool = True
    weekly_ma_period: int = 20
    daily_ma_fast: int = 20
    daily_ma_slow: int = 60
    daily_ma_long: int = 200
    dow_pivot_lookback: int = 5
    er_period: int = 20
    er_chop_threshold: float = 0.22
    adx_period: int = 14
    adx_chop_threshold: float = 18.0
    enable_valuation_throttle: bool = True
    high_deviation_200d_pct: float = 0.35
    high_deviation_size_mult: float = 0.60
    enable_macro_liquidity: bool = True


class StrategiesConfig(BaseModel):
    enabled_list: list[str] = Field(default_factory=list)
    params: dict[str, dict[str, Any]] = Field(default_factory=dict)


class TierActionConfig(BaseModel):
    trade_enabled: bool = True
    probe_fraction: float = 0.30
    target_position_pct: float = 0.30
    max_leverage: float = 1.0
    risk_per_trade_pct: float = 0.01
    allow_pyramiding: bool = False


class ScoringWeightsConfig(BaseModel):
    regime_alignment: float = 30.0
    pattern_quality: float = 25.0
    macro_and_policy: float = 15.0
    relative_strength: float = 15.0
    risk_reward: float = 15.0


class ScoringTiersConfig(BaseModel):
    low_max: float = 60.0
    medium_max: float = 80.0


class ScoringConfig(BaseModel):
    weights: ScoringWeightsConfig = Field(default_factory=ScoringWeightsConfig)
    tiers: ScoringTiersConfig = Field(default_factory=ScoringTiersConfig)
    tier_actions: dict[ConvictionTier, TierActionConfig] = Field(default_factory=dict)


class EquityLeverageTier(BaseModel):
    min_multiple: float
    leverage_cap: float


class RiskConfig(BaseModel):
    enable_three_day_rule: bool = True
    three_day_bars: int = 3
    enable_breakeven_stop: bool = True
    breakeven_trigger_atr: float = 1.2
    breakeven_buffer_pct: float = 0.001

    pyramiding_min_profit_atr: float = 1.0
    pyramiding_max_adds: int = 2
    pyramiding_max_add_ratio: float = 1.0
    pyramiding_cap_at_initial_leverage: bool = False  # 老恶魔铁律：滚仓后实际杠杆不超初始杠杆
    require_addon_confirmation: bool = True

    # 高波动振幅自动降杠杆（老恶魔：大振幅日降杠杆防插针）
    enable_volatility_leverage_cut: bool = True
    high_amplitude_threshold_crypto: float = 0.10     # BTC 单日振幅 > 10% 降杠杆
    high_amplitude_threshold_equity: float = 0.06     # 股票单日振幅 > 6% 降杠杆
    high_amplitude_leverage_mult: float = 0.50

    initial_stop_atr_mult: float = 2.0
    trailing_stop_mode: str = "hybrid"
    trailing_atr_mult: float = 3.0

    enable_climax_exit: bool = True
    climax_deviation_ma20_pct: float = 0.22
    climax_roc_atr_mult: float = 4.5
    climax_trim_ratio: float = 0.40
    climax_tight_atr_mult: float = 1.5

    max_consecutive_losses: int = 3
    cooldown_bars: int = 5
    enable_martingale_retry: bool = False
    max_total_portfolio_exposure: float = 1.0
    max_open_positions_per_market: int = 4
    liquidation_safety_buffer: float = 0.20

    enable_equity_leverage_decay: bool = True
    equity_leverage_tiers: list[EquityLeverageTier] = Field(default_factory=list)

    enable_profit_vault: bool = True
    vault_trigger_gain_pct: float = 0.50
    vault_skim_ratio: float = 0.50


class FrameworkConfig(BaseModel):
    """Authoritative v1.0 Swing Framework rules (docs/trading_system_framework.md)."""

    rule_version: str = "v1.0-framework"
    # Direction filter (Sec. 6): Daily MA60
    direction_ma_period: int = 60
    direction_confirm_bars: int = 2
    direction_cross_lookback: int = 20
    direction_max_crosses: int = 3

    # Entry Module A (Sec. 7): MA20 pullback
    enable_module_a: bool = True
    pullback_ma_period: int = 20

    # Entry Module B (Sec. 8): BBWidth contraction + 20-bar breakout (per-market override supported)
    enable_module_b: bool = False
    bb_period: int = 20
    bb_std: float = 2.0
    bb_width_window: int = 120
    bb_width_quantile: float = 0.20
    bb_min_squeeze_bars: int = 5
    market_bb_width_quantile: dict[str, float] = Field(default_factory=dict)
    market_bb_min_squeeze_bars: dict[str, int] = Field(default_factory=dict)
    breakout_lookback: int = 20
    enable_us_volume_confirm: bool = True
    volume_confirm_mult: float = 1.2
    volume_confirm_window: int = 20

    # High-Conviction Heavy Sizing ("高概率大机会果断重仓")
    enable_conviction_sizing: bool = True
    high_conviction_score_threshold: float = 75.0
    high_conviction_risk_mult: float = 2.0

    # Stop, Target & Exit Rules (Sec. 9)
    atr_period: int = 14
    initial_stop_atr_mult: float = 2.0
    exit_mode: str = "FIXED_2R"  # "FIXED_2R" (v1) or "MA20_TRAILING" (v2)
    fixed_tp_r_mult: float = 2.0
    breakeven_trigger_r: float = 1.0
    time_stop_bars: int = 10
    max_entry_gap_atr: float = 0.5  # Reject entry if next-bar open slips unfavorably > 0.5 ATR

    # Position Sizing, Pyramiding & Tiered Drawdown Throttle (Sec. 10 & 11)
    idea_max_risk_pct: float = 0.0075
    initial_risk_pct: float = 0.0045
    addon_risk_pct: float = 0.0030
    max_sub_account_trade_risk_pct: float = 0.04  # Cap single-trade risk vs sub-account own equity
    enable_pyramiding: bool = True
    max_adds: int = 2
    enable_tony_pyramid: bool = True
    pyramid_qty_ratios: list[float] = Field(default_factory=lambda: [0.50, 0.25])  # Strict 1 : 0.5 : 0.25 decreasing pyramid
    pyramid_trigger_r_steps: list[float] = Field(default_factory=lambda: [1.0, 2.0])  # +1R for Add#1, +2R acceleration for Add#2
    pyramid_allow_pullback_relay: bool = True  # Tony HH/HL pullback relay + breakout acceleration
    pyramid_sync_stop_lift: bool = True  # Synchronously lift ALL legs' stop-loss on every add-on (profit cushion / lock profit)
    max_portfolio_risk_pct: float = 0.03
    enable_correlated_us_cap: bool = True
    max_correlated_us_risk_pct: float = 0.015
    enable_tiered_dd_throttle: bool = True
    dd_tier1_pct: float = 0.10
    dd_tier1_mult: float = 0.60
    dd_tier2_pct: float = 0.15
    dd_tier2_mult: float = 0.35
    drawdown_halt_pct: float = 0.25

    # Execution Timeframes (Sec. 5)
    execution_timeframes: dict[str, str] = Field(
        default_factory=lambda: {"A_SHARE": "1D", "US_STOCK": "1D", "BTC": "4H"}
    )


class SystemSectionConfig(BaseModel):
    base_currency: str = "CNY"
    fx_rates: dict[str, float] = Field(default_factory=lambda: {"CNY": 1.0, "USD": 7.2, "USDT": 7.2})
    data_dir: str = "data_store"
    reports_dir: str = "reports"


class AppConfig(BaseModel):
    system: SystemSectionConfig = Field(default_factory=SystemSectionConfig)
    framework: FrameworkConfig = Field(default_factory=FrameworkConfig)
    markets: dict[Market, MarketConfig] = Field(default_factory=dict)
    screener: ScreenerConfig = Field(default_factory=ScreenerConfig)
    regime: RegimeConfig = Field(default_factory=RegimeConfig)
    strategies: StrategiesConfig = Field(default_factory=StrategiesConfig)
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)

    def fx_to_base(self, currency: str) -> float:
        return self.system.fx_rates.get(currency, 1.0)


def load_config(path: str | Path | None = None) -> AppConfig:
    if path is None:
        root = Path(__file__).resolve().parents[3]
        path = root / "config" / "default.yaml"
    else:
        path = Path(path)
    with path.open("r", encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f) or {}
    return AppConfig.model_validate(raw)
