"""Profit Vault: Tony's '提半留半' high-water-mark profit skimming mechanism."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from quant_system.core.config import RiskConfig


@dataclass
class VaultEvent:
    timestamp: datetime
    amount_skimmed: float
    vault_balance_after: float
    active_equity_after: float


@dataclass
class ProfitVault:
    """Locks excess profits above high-water-mark into a safe vault excluded from trading margin."""

    risk_cfg: RiskConfig
    initial_capital: float
    locked_balance: float = 0.0
    anchor_equity: float = 0.0
    events: list[VaultEvent] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.anchor_equity <= 0:
            self.anchor_equity = self.initial_capital

    def try_skim(self, timestamp: datetime, active_equity: float, free_cash: float) -> float:
        """If active_equity exceeded anchor by trigger %, skim ratio of gains from free_cash into vault."""
        if not self.risk_cfg.enable_profit_vault:
            return 0.0
        threshold = self.anchor_equity * (1.0 + self.risk_cfg.vault_trigger_gain_pct)
        if active_equity < threshold or free_cash <= 0:
            return 0.0

        excess_gain = active_equity - self.anchor_equity
        desired_skim = excess_gain * self.risk_cfg.vault_skim_ratio
        actual_skim = min(desired_skim, free_cash * 0.85)
        if actual_skim <= 1e-6:
            return 0.0

        self.locked_balance += actual_skim
        new_active_equity = active_equity - actual_skim
        # Advance anchor so we don't re-trigger until next +50% leg
        self.anchor_equity = max(self.anchor_equity, new_active_equity)
        self.events.append(
            VaultEvent(
                timestamp=timestamp,
                amount_skimmed=actual_skim,
                vault_balance_after=self.locked_balance,
                active_equity_after=new_active_equity,
            )
        )
        return actual_skim
