"""Import all built-in strategies so they auto-register into strategy_registry."""

from quant_system.strategies.addons import AddonTriggerEngine
from quant_system.strategies.base import BaseStrategy
from quant_system.strategies.s1_consolidation_breakout import ConsolidationBreakoutStrategy
from quant_system.strategies.s2_vegas_tunnel import VegasTunnelStrategy
from quant_system.strategies.s3_kama_adaptive import KamaAdaptiveStrategy
from quant_system.strategies.s4_structural_patterns import StructuralPatternsStrategy
from quant_system.strategies.s5_trend_shock_pullback import TrendShockPullbackStrategy
from quant_system.strategies.s6_volume_impulse_continuation import VolumeImpulseContinuationStrategy

__all__ = [
    "AddonTriggerEngine",
    "BaseStrategy",
    "ConsolidationBreakoutStrategy",
    "KamaAdaptiveStrategy",
    "StructuralPatternsStrategy",
    "TrendShockPullbackStrategy",
    "VegasTunnelStrategy",
    "VolumeImpulseContinuationStrategy",
]
