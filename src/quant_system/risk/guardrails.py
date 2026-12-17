"""Behavioral & constitutional guardrails: 3-loss cooldown breaker + optional martingale ablation."""

from __future__ import annotations

from quant_system.core.config import RiskConfig


class RiskGuardrails:
    """Tracks consecutive stops and enforces mandatory cooldown ('连亏三次无条件休息')."""

    def __init__(self, risk_cfg: RiskConfig) -> None:
        self.risk_cfg = risk_cfg
        self.consecutive_losses: int = 0
        self.cooldown_remaining: int = 0
        self.cooldown_triggers: int = 0

    def on_new_bar(self) -> None:
        if self.cooldown_remaining > 0:
            self.cooldown_remaining -= 1

    def can_open_new_position(self) -> bool:
        return self.cooldown_remaining == 0

    def record_trade_outcome(self, net_pnl: float) -> None:
        if net_pnl < 0:
            self.consecutive_losses += 1
            if self.consecutive_losses >= self.risk_cfg.max_consecutive_losses:
                self.cooldown_remaining = self.risk_cfg.cooldown_bars
                self.consecutive_losses = 0
                self.cooldown_triggers += 1
        elif net_pnl > 0:
            self.consecutive_losses = 0

    def retry_size_multiplier(self) -> float:
        """Optional experimental BitKing slight-increase retry (default OFF for safety)."""
        if not self.risk_cfg.enable_martingale_retry:
            return 1.0
        # 1st loss -> 1.07x, 2nd loss -> 1.15x (capped before 3rd triggers mandatory cooldown)
        if self.consecutive_losses == 1:
            return 1.07
        if self.consecutive_losses == 2:
            return 1.15
        return 1.0
