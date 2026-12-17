"""Base strategy interface for pluggable strategies ('先做加法，再做减法')."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

import pandas as pd

from quant_system.core.models import Direction, Market, Signal, Timeframe


class BaseStrategy(ABC):
    """All trading strategies inherit from BaseStrategy and register into strategy_registry."""

    name: str = "base"

    def __init__(self, params: dict[str, Any] | None = None) -> None:
        self.params: dict[str, Any] = params or {}
        tf_str = str(self.params.get("timeframe", "1D"))
        self.timeframe: Timeframe = Timeframe(tf_str)

    @abstractmethod
    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        """Precompute all strictly causal indicator columns needed by this strategy."""
        raise NotImplementedError

    @abstractmethod
    def generate_signals(
        self,
        market: Market,
        symbol: str,
        df: pd.DataFrame,
        prepared: pd.DataFrame,
    ) -> dict[pd.Timestamp, Signal]:
        """Generate all candidate entry signals indexed by bar timestamp."""
        raise NotImplementedError

    @staticmethod
    def _estimate_rr(
        entry: float,
        stop: float,
        atr_val: float,
        direction: Direction,
        target_atr_mult: float = 6.0,
    ) -> tuple[float, float]:
        risk = max(abs(entry - stop), 1e-9)
        target = entry + target_atr_mult * atr_val if direction == Direction.LONG else max(0.01, entry - target_atr_mult * atr_val)
        rr = abs(target - entry) / risk
        return target, float(rr)
