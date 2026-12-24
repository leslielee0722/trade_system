"""Strongly-typed Pydantic v2 configuration loader for YC_Trading v2.1."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field

from quant_system.core.models import Market, PolicyStance


class UniverseConfig(BaseModel):
    etfs: list[str] = Field(default_factory=list)
    watchlist: list[str] = Field(default_factory=list)
    # Optional dynamic full-market screener (used by live scanner; backtests still use etfs+watchlist to avoid OOM)
    dynamic_full_market: bool = False
    exclude_st: bool = True
    exclude_bse: bool = True
    min_float_mktcap_yi: float = 30.0
    min_daily_amount_wan: float = 5000.0
    history_bars: int = 360
    max_watchlist_observations: int = 60
    max_entry_signals: int = 50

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
    universe: UniverseConfig = Field(default_factory=UniverseConfig)


class RiskConfig(BaseModel):
    """Ledger & account guardrail parameters."""

    pyramiding_max_add_ratio: float = 0.50
    max_consecutive_losses: int = 3
    cooldown_bars: int = 5
    vault_trigger_gain_pct: float = 0.50
    vault_skim_ratio: float = 0.50


class FrameworkConfig(BaseModel):
    """YC_Trading v2.1 Core Swing & Tony Pyramid Rolling Rules."""

    rule_version: str = "v2.1-tony-pyramid"

    # Independent Tony Canonical strategy controls
    tony_canonical_mode: bool = False
    tony_trend_ma_period: int = 20
    tony_support_ema_period: int = 21
    tony_breakout_lookback: int = 20
    tony_entry_modes: list[str] = Field(default_factory=lambda: ["BREAKOUT", "EMA21_PULLBACK"])
    tony_stop_buffer_atr: float = 0.10
    tony_max_stop_atr: float = 3.0
    tony_ma_max_crosses_10: int = 0  # 0 = disabled (pure close vs MA20); >0 adds chop guard
    tony_ma_deadzone_atr: float = 0.0
    tony_trial_margin_pct: float = 0.10
    tony_trial_loss_cap_pct: float = 0.05
    tony_account_halt_drawdown_pct: float = 0.30

    # Optional structural stop & EMA21 pullback fusion knobs for v2.1 ablation
    use_structural_stop: bool = False
    enable_ema21_pullback_addon_entry: bool = False
    enable_time_stop: bool = True
    enforce_idea_risk_cap: bool = True
    breakeven_cost_buffer_mult: float = 1.0  # Add fee+slippage buffer when moving stop to breakeven
    breakeven_include_cost_buffer: bool = False  # Apply cost+funding buffer on primary breakeven lift
    breakeven_counts_as_loss: bool = True  # Legacy True; set False so BREAKEVEN exits do not trigger loss cooldown

    # Pure Daily MA60 Direction Filter
    direction_ma_period: int = 60
    direction_confirm_bars: int = 2
    direction_cross_lookback: int = 20
    direction_max_crosses: int = 3

    # Execution / Trend Trailing MA (Trailing exit & Tony pullback relay anchor)
    pullback_ma_period: int = 20
    use_daily_exit_for_intraday: bool = False  # If True, intraday (4H) legs trail using completed daily close vs daily pullback_ma_period

    # Per-Market Breakout Entry (A-share strict BBWidth squeeze; US Tech & BTC 20-bar breakout)
    bb_period: int = 20
    bb_std: float = 2.0
    bb_width_window: int = 120
    bb_width_quantile: float = 0.20
    bb_min_squeeze_bars: int = 5
    market_bb_width_quantile: dict[str, float] = Field(default_factory=dict)
    market_bb_min_squeeze_bars: dict[str, int] = Field(default_factory=dict)
    breakout_lookback: int = 20
    market_breakout_lookback: dict[str, int] = Field(default_factory=dict)
    enable_us_volume_confirm: bool = True
    volume_confirm_mult: float = 1.2
    volume_confirm_window: int = 20

    # A-Share Full-Market Benchmark Gate & S7 Strength Priority (RS60 + Big-Money Turnover)
    enable_a_share_benchmark_gate: bool = True
    enable_a_share_strength_ranking: bool = True
    max_positions_per_industry: int = 0  # 0 = disabled (legacy); >0 caps simultaneous holdings per industry
    enforce_cn_limit_locks: bool = False  # True blocks one-word limit-up entries & defers one-word limit-down exits

    # Execution Microstructure Guardrails (Orderbook spread, protected limit collar, US swap liquidity window)
    max_orderbook_spread_bps: float = 35.0
    protected_limit_slippage_bps: float = 15.0
    enforce_us_swap_liquidity_hours: bool = False

    # High-Conviction 3-Tier Sizing ("高概率大机会果断重仓，高波乱市减半防守")
    enable_conviction_sizing: bool = True
    high_conviction_score_threshold: float = 65.0
    high_conviction_risk_mult: float = 2.0
    market_high_vol_risk_mult: dict[str, float] = Field(default_factory=dict)

    # Stop, Target & Exit Rules
    atr_period: int = 14
    initial_stop_atr_mult: float = 2.0
    exit_mode: str = "MA20_TRAILING"  # "MA20_TRAILING" (primary) or "FIXED_2R"
    fixed_tp_r_mult: float = 2.0
    market_exit_mode: dict[str, str] = Field(default_factory=dict)  # Optional per-market override, e.g. {"BTC": "FIXED_2R", "A_SHARE": "MA20_TRAILING"}
    market_fixed_tp_r_mult: dict[str, float] = Field(default_factory=dict)  # Optional per-market TP R multiple, e.g. {"BTC": 4.0}
    breakeven_trigger_r: float = 1.0
    market_breakeven_trigger_r: dict[str, float] = Field(default_factory=dict)
    time_stop_bars: int = 10
    max_entry_gap_atr: float = 0.5  # Reject entry if next-bar open slips unfavorably > 0.5 ATR
    market_max_entry_gap_atr: dict[str, float] = Field(default_factory=dict)

    # Position Sizing, Master Tony 4:2:1 Positive Pyramid Rolling & Tiered Drawdown Throttle
    idea_max_risk_pct: float = 0.0200
    initial_risk_pct: float = 0.0080
    market_initial_risk_pct: dict[str, float] = Field(default_factory=dict)
    per_market_independent_sizing: bool = False  # When true, each market sizes strictly from its own sub-account equity
    market_cooldown_bars: dict[str, int] = Field(default_factory=dict)
    # Compounding (复利放大): scale risk by sub-account equity / initial capital, clipped to [1, cap]. 1.0 = off.
    compounding_cap: float = 1.0
    market_compounding_cap: dict[str, float] = Field(default_factory=dict)
    # True = count add-ons over the whole idea (first entry -> fully flat). False keeps the legacy
    # "open legs - 1" count so archived replays stay bit-exact (legacy could reuse add slots).
    pyramid_count_full_cycle: bool = False
    # True (legacy) = add-ons require the first leg's stop already at breakeven. False = an add itself lifts the
    # whole position's stop to combined breakeven + costs (classic 滚仓), keeping the first-leg BE trigger independent.
    pyramid_requires_breakeven: bool = True
    addon_risk_pct: float = 0.0040
    max_sub_account_trade_risk_pct: float = 0.04
    enable_pyramiding: bool = True
    max_adds: int = 2
    market_pyramiding: dict[str, dict[str, Any]] = Field(default_factory=dict)  # Optional per-market override: {"US_STOCK": {"max_adds": 0}, "BTC": {"max_adds": 2, "ratios": [0.5, 0.25]}}
    enable_tony_pyramid: bool = True
    pyramid_qty_ratios: list[float] = Field(default_factory=lambda: [0.50, 0.25])  # Strict 4:2:1 decreasing
    pyramid_trigger_r_steps: list[float] = Field(default_factory=lambda: [1.25, 2.50])
    pyramid_allow_pullback_relay: bool = True
    pyramid_sync_stop_lift: bool = True
    max_portfolio_risk_pct: float = 0.08
    enable_correlated_us_cap: bool = True
    max_correlated_us_risk_pct: float = 0.045
    enable_tiered_dd_throttle: bool = True
    per_market_dd_throttle: bool = False  # When true (v3.0), tier1/tier2 throttling uses each market's own sub-account drawdown; global hard halt stays portfolio-wide
    dd_tier1_pct: float = 0.10
    dd_tier1_mult: float = 0.60
    dd_tier2_pct: float = 0.15
    dd_tier2_mult: float = 0.35
    drawdown_halt_pct: float = 0.25
    # F30: Explicit separation of per-market sub-account halt vs shared OKX account-level risk & margin floor
    account_halt_drawdown_pct: float = 0.0  # 0.0 = inherit drawdown_halt_pct
    shared_okx_account_max_risk_pct: float = 0.25
    shared_okx_min_free_margin_pct: float = 0.20

    # Execution Timeframes: A-share, US Stock & Commodity 1D, BTC 4H/1D
    execution_timeframes: dict[str, str] = Field(
        default_factory=lambda: {"A_SHARE": "1D", "US_STOCK": "1D", "COMMODITY": "1D", "BTC": "4H"}
    )

    def pyramiding_rules_for(self, market: Market | str) -> tuple[int, list[float]]:
        """Resolve effective (max_adds, qty_ratios) for a market, honoring market_pyramiding overrides."""
        m_key = market.value if isinstance(market, Market) else str(market).upper()
        override = self.market_pyramiding.get(m_key, {}) if self.market_pyramiding else {}
        eff_max_adds = int(override.get("max_adds", self.max_adds))
        eff_ratios = list(override.get("ratios", self.pyramid_qty_ratios))
        if not eff_ratios:
            eff_ratios = [0.50, 0.25]
        return max(0, eff_max_adds), eff_ratios

    def exit_mode_for(self, market: Market | str) -> str:
        key = market.value if isinstance(market, Market) else str(market).upper()
        raw = str(self.market_exit_mode.get(key, self.exit_mode))
        return "MA20_TRAILING" if raw == "MA_TRAILING" else raw

    def exit_mode_display_label(self, market: Market | str | None = None) -> str:
        mode = self.exit_mode_for(market) if market is not None else ("MA20_TRAILING" if self.exit_mode == "MA_TRAILING" else self.exit_mode)
        if mode == "FIXED_2R":
            mult = self.fixed_tp_r_mult_for(market) if market is not None else self.fixed_tp_r_mult
            return f"固定 {mult:g}R 止盈"
        return f"MA{self.pullback_ma_period} 趋势跟踪"

    def fixed_tp_r_mult_for(self, market: Market | str) -> float:
        key = market.value if isinstance(market, Market) else str(market).upper()
        return float(self.market_fixed_tp_r_mult.get(key, self.fixed_tp_r_mult))

    def initial_risk_pct_for(self, market: Market | str) -> float:
        key = market.value if isinstance(market, Market) else str(market).upper()
        return float(self.market_initial_risk_pct.get(key, self.initial_risk_pct))

    def breakeven_trigger_r_for(self, market: Market | str) -> float:
        key = market.value if isinstance(market, Market) else str(market).upper()
        return float(self.market_breakeven_trigger_r.get(key, self.breakeven_trigger_r))

    def breakout_lookback_for(self, market: Market | str) -> int:
        key = market.value if isinstance(market, Market) else str(market).upper()
        return int(self.market_breakout_lookback.get(key, self.breakout_lookback))

    def max_entry_gap_atr_for(self, market: Market | str) -> float:
        key = market.value if isinstance(market, Market) else str(market).upper()
        return float(self.market_max_entry_gap_atr.get(key, self.max_entry_gap_atr))

    def high_vol_risk_mult_for(self, market: Market | str) -> float:
        key = market.value if isinstance(market, Market) else str(market).upper()
        return float(self.market_high_vol_risk_mult.get(key, 0.5))

    def cooldown_bars_for(self, market: Market | str, default_cooldown: int) -> int:
        key = market.value if isinstance(market, Market) else str(market).upper()
        return int(self.market_cooldown_bars.get(key, default_cooldown))

    def compounding_cap_for(self, market: Market | str) -> float:
        key = market.value if isinstance(market, Market) else str(market).upper()
        return float(self.market_compounding_cap.get(key, self.compounding_cap))

    def effective_account_halt_pct(self) -> float:
        if self.tony_canonical_mode:
            return float(self.tony_account_halt_drawdown_pct)
        return float(self.account_halt_drawdown_pct) if self.account_halt_drawdown_pct > 0 else float(self.drawdown_halt_pct)


class SystemSectionConfig(BaseModel):
    environment: Literal["research", "paper", "shadow", "live"] = "paper"
    base_currency: str = "CNY"
    fx_rates: dict[str, float] = Field(default_factory=lambda: {"CNY": 1.0, "USD": 7.2, "USDT": 7.2})
    data_dir: str = "data_store"
    reports_dir: str = "reports"


class AppConfig(BaseModel):
    system: SystemSectionConfig = Field(default_factory=SystemSectionConfig)
    framework: FrameworkConfig = Field(default_factory=FrameworkConfig)
    markets: dict[Market, MarketConfig] = Field(default_factory=dict)
    risk: RiskConfig = Field(default_factory=RiskConfig)

    def fx_to_base(self, currency: str) -> float:
        return self.system.fx_rates.get(currency, 1.0)

    def _normalized_payload(self) -> dict[str, Any]:
        payload = self.model_dump(mode="json")
        # Preserve frozen v2.8 config_hash bit-exactly when additive v3.0/v3.1/v3.2 overrides are at legacy defaults
        fw_dump = payload.get("framework")
        if isinstance(fw_dump, dict):
            for k in (
                "market_exit_mode",
                "market_fixed_tp_r_mult",
                "market_breakout_lookback",
                "market_high_vol_risk_mult",
                "market_breakeven_trigger_r",
                "market_max_entry_gap_atr",
                "market_initial_risk_pct",
                "market_cooldown_bars",
                "market_compounding_cap",
            ):
                if not fw_dump.get(k):
                    fw_dump.pop(k, None)
            for k, legacy_default in (
                ("per_market_dd_throttle", False),
                ("per_market_independent_sizing", False),
                ("breakeven_include_cost_buffer", False),
                ("breakeven_counts_as_loss", True),
                ("compounding_cap", 1.0),
                ("pyramid_count_full_cycle", False),
                ("pyramid_requires_breakeven", True),
                ("max_positions_per_industry", 0),
                ("enforce_cn_limit_locks", False),
                ("max_orderbook_spread_bps", 35.0),
                ("protected_limit_slippage_bps", 15.0),
                ("enforce_us_swap_liquidity_hours", False),
                ("account_halt_drawdown_pct", 0.0),
                ("shared_okx_account_max_risk_pct", 0.25),
                ("shared_okx_min_free_margin_pct", 0.20),
            ):
                if fw_dump.get(k) == legacy_default:
                    fw_dump.pop(k, None)
            etf_map = fw_dump.get("execution_timeframes")
            if (
                isinstance(etf_map, dict)
                and "COMMODITY" not in (payload.get("markets") or {})
                and etf_map.get("COMMODITY") == "1D"
            ):
                etf_copy = dict(etf_map)
                etf_copy.pop("COMMODITY", None)
                fw_dump["execution_timeframes"] = etf_copy
        return payload

    def config_hash(self) -> str:
        payload = self._normalized_payload()
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    def strategy_params_hash(self) -> str:
        """Digest strictly over trading, market, universe, cost, and risk rules (independent of runtime paths/env)."""
        norm = self._normalized_payload()
        sys_d = norm.get("system") or {}
        strat_payload = {
            "base_currency": sys_d.get("base_currency"),
            "fx_rates": sys_d.get("fx_rates"),
            "framework": norm.get("framework"),
            "markets": norm.get("markets"),
            "risk": norm.get("risk"),
        }
        raw = json.dumps(strat_payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    def app_ops_hash(self) -> str:
        """Digest over operational environment, directories, and enabled/disabled market topology."""
        sys_d = self.system.model_dump(mode="json")
        ops_payload = {
            "environment": sys_d.get("environment"),
            "data_dir": sys_d.get("data_dir"),
            "reports_dir": sys_d.get("reports_dir"),
            "enabled_markets": self.enabled_markets_list(),
            "disabled_markets": self.disabled_markets_list(),
        }
        raw = json.dumps(ops_payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]

    def enabled_markets_list(self) -> list[str]:
        return sorted(m.value for m, mc in self.markets.items() if mc.enabled)

    def disabled_markets_list(self) -> list[str]:
        return sorted(m.value for m, mc in self.markets.items() if not mc.enabled)

    def config_identity(self, deployment_commit: str = "local") -> dict[str, Any]:
        return {
            "environment": self.system.environment,
            "rule_version": self.framework.rule_version,
            "config_hash": self.config_hash(),
            "strategy_params_hash": self.strategy_params_hash(),
            "app_ops_hash": self.app_ops_hash(),
            "deployment_commit": deployment_commit,
            "enabled_markets": self.enabled_markets_list(),
            "disabled_markets": self.disabled_markets_list(),
        }

    def assert_exchange_allowed(self, *, simulated: bool) -> None:
        """P0-8 Environment Guardrail: block research profiles from exchange execution & block unsafe params in live."""
        env = self.system.environment
        if env == "research":
            raise ValueError(
                f"环境安全拦截：当前配置为 research 研究专用配置 ({self.framework.rule_version})，严禁连接交易所下单接口！"
            )
        if not simulated:
            if env != "live":
                raise ValueError(
                    f"环境安全拦截：实盘下单要求 system.environment == 'live'（当前为 '{env}'），已阻止发单！"
                )
            fw = self.framework
            max_mkt_risk = max([fw.initial_risk_pct, *fw.market_initial_risk_pct.values()])
            if max_mkt_risk > 0.015 or fw.max_portfolio_risk_pct > 0.10 or fw.drawdown_halt_pct > 0.25:
                raise ValueError(
                    f"实盘风控白名单拦截：当前风险参数超出实盘安全上限 (max_market_risk={max_mkt_risk:.3f}, "
                    f"portfolio={fw.max_portfolio_risk_pct:.3f}, halt={fw.drawdown_halt_pct:.2f})！"
                    "高风险方案仅允许 paper/research，转实盘需人工单独调整白名单。"
                )


def load_config(path: str | Path | None = None) -> AppConfig:
    if path is None:
        root = Path(__file__).resolve().parents[3]
        path = root / "config" / "default.yaml"
    else:
        path = Path(path)
    with path.open("r", encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f) or {}
    # Custom profiles may contain only the intentional overrides. Merge them
    # over the repository default so a small profile cannot accidentally omit
    # a market, fee, or risk guardrail.
    root = Path(__file__).resolve().parents[3]
    default_path = root / "config" / "default.yaml"
    is_full_standalone = (
        {"system", "framework", "markets", "risk"} <= set(raw.keys())
        and isinstance(raw.get("markets"), dict)
        and {"A_SHARE", "US_STOCK", "BTC"} <= set(raw["markets"].keys())
    )
    if not is_full_standalone and path.resolve() != default_path.resolve() and default_path.exists():
        with default_path.open("r", encoding="utf-8") as f:
            base: dict[str, Any] = yaml.safe_load(f) or {}

        def _deep_merge(dst: dict[str, Any], src: dict[str, Any]) -> dict[str, Any]:
            for key, value in src.items():
                if isinstance(value, dict) and isinstance(dst.get(key), dict):
                    _deep_merge(dst[key], value)
                else:
                    dst[key] = value
            return dst

        raw = _deep_merge(base, raw)
    return AppConfig.model_validate(raw)
