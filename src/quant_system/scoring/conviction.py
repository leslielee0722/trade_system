"""Five-factor Conviction Scoring Engine -> LOW / MEDIUM / HIGH tiers with full attribution."""

from __future__ import annotations

import numpy as np

from quant_system.core.config import ScoringConfig
from quant_system.core.models import (
    ConvictionScore,
    ConvictionTier,
    Direction,
    MarketRegime,
    PolicyStance,
    RegimeState,
    Signal,
)


class ConvictionScorer:
    """Evaluates signal quality on a 0..100 scale and assigns LOW / MEDIUM / HIGH tiers."""

    def __init__(self, config: ScoringConfig) -> None:
        self.config = config

    def score(
        self,
        primary_signal: Signal,
        regime: RegimeState,
        relative_strength: float = 0.5,
        confluence_strategies: list[str] | None = None,
    ) -> ConvictionScore:
        w = self.config.weights
        confluence = confluence_strategies or [primary_signal.strategy_name]

        # 1. Regime alignment & Kaufman ER cleanliness (0..1)
        regime_f = 0.0
        if primary_signal.direction == Direction.LONG and regime.regime == MarketRegime.BULL:
            regime_f += 0.45
            if regime.weekly_above_ma20:
                regime_f += 0.15
            if regime.dow_trend == "UP":
                regime_f += 0.15
        elif primary_signal.direction == Direction.SHORT and regime.regime == MarketRegime.BEAR:
            regime_f += 0.45
            if not regime.weekly_above_ma20:
                regime_f += 0.15
            if regime.dow_trend == "DOWN":
                regime_f += 0.15
        elif regime.regime != MarketRegime.CHOP:
            regime_f += 0.10

        # Add Kaufman ER purity contribution (0..0.25)
        er_norm = float(np.clip(regime.efficiency_ratio / 0.55, 0.0, 1.0))
        regime_f = float(np.clip(regime_f + 0.25 * er_norm, 0.0, 1.0))
        # Penalize if valuation throttle is triggered
        if regime.valuation_size_mult < 0.9:
            regime_f *= 0.80

        # 2. Pattern / squeeze / structural quality (0..1)
        pattern_f = float(np.clip(primary_signal.pattern_quality, 0.0, 1.0))

        # 3. Macro liquidity & policy tailwind (0..1)
        # For LONG, positive macro_score is tailwind; for SHORT, negative macro_score is tailwind
        dir_sign = 1.0 if primary_signal.direction == Direction.LONG else -1.0
        macro_aligned = float(np.clip((regime.macro_score * dir_sign + 1.0) / 2.0, 0.0, 1.0))
        policy_bonus = 0.0
        if regime.policy_stance == PolicyStance.TAILWIND and primary_signal.direction == Direction.LONG:
            policy_bonus = 0.20
        elif regime.policy_stance == PolicyStance.HEADWIND and primary_signal.direction == Direction.LONG:
            policy_bonus = -0.25
        macro_f = float(np.clip(macro_aligned + policy_bonus, 0.0, 1.0))

        # 4. Relative strength & multi-strategy confluence (0..1)
        rs_aligned = relative_strength if primary_signal.direction == Direction.LONG else (1.0 - relative_strength)
        confluence_bonus = min(0.40, 0.20 * max(0, len(set(confluence)) - 1))
        rs_f = float(np.clip(0.60 * rs_aligned + confluence_bonus, 0.0, 1.0))

        # 5. Risk/Reward & clean stop geometry (0..1)
        # R:R >= 5.0 -> 1.0, R:R == 3.0 -> 0.70, R:R <= 1.5 -> 0.20
        rr = max(0.0, primary_signal.expected_rr)
        rr_f = float(np.clip((rr - 1.0) / 4.0, 0.0, 1.0))

        breakdown = {
            "regime_alignment": round(regime_f * w.regime_alignment, 2),
            "pattern_quality": round(pattern_f * w.pattern_quality, 2),
            "macro_and_policy": round(macro_f * w.macro_and_policy, 2),
            "relative_strength": round(rs_f * w.relative_strength, 2),
            "risk_reward": round(rr_f * w.risk_reward, 2),
        }
        total = round(sum(breakdown.values()), 2)

        if total < self.config.tiers.low_max:
            tier = ConvictionTier.LOW
        elif total < self.config.tiers.medium_max:
            tier = ConvictionTier.MEDIUM
        else:
            tier = ConvictionTier.HIGH

        return ConvictionScore(
            total=total,
            tier=tier,
            breakdown=breakdown,
            supporting_strategies=sorted(set(confluence)),
        )
