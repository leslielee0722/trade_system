"""Two-phase position lifecycle manager: Probe (3-day + BE) -> Confirmed (wide trailing) -> Climax Trim."""

from __future__ import annotations

from dataclasses import dataclass

from quant_system.core.config import RiskConfig
from quant_system.core.models import Direction, ExitReason, Position, PositionStage


@dataclass
class LifecycleDecision:
    action: str  # "HOLD" / "EXIT_ALL" / "PARTIAL_TRIM"
    exit_price: float | None = None
    exit_reason: ExitReason | None = None
    trim_ratio: float = 0.0
    updated_stop: float | None = None
    note: str = ""


class PositionLifecycleManager:
    """Evaluates bar-by-bar stop-outs, 3-day probe rule, breakeven stop, trailing stop, and climax trim."""

    def __init__(self, risk_cfg: RiskConfig) -> None:
        self.risk_cfg = risk_cfg

    def evaluate_bar(
        self,
        pos: Position,
        bar_open: float,
        bar_high: float,
        bar_low: float,
        bar_close: float,
        cur_atr: float,
        cur_kama: float,
        climax_up: bool,
        climax_down: bool,
        liquidation_price: float | None = None,
        can_sell_today: bool = True,
    ) -> LifecycleDecision:
        """Process one bar for an open position without lookahead bias."""
        pos.bars_held += 1

        # 1. Check liquidation first (cannot be deferred even under T+1 in leveraged markets)
        if liquidation_price is not None:
            if pos.direction == Direction.LONG and bar_low <= liquidation_price:
                return LifecycleDecision("EXIT_ALL", liquidation_price, ExitReason.LIQUIDATION, note="Liquidation hit")
            if pos.direction == Direction.SHORT and bar_high >= liquidation_price:
                return LifecycleDecision("EXIT_ALL", liquidation_price, ExitReason.LIQUIDATION, note="Liquidation hit")

        # 2. Check existing stop-loss hit intra-bar (gap-aware conservative execution)
        if can_sell_today:
            if pos.direction == Direction.LONG and bar_low <= pos.stop_price:
                fill_p = min(bar_open, pos.stop_price)
                reason = self._classify_stop_reason(pos)
                return LifecycleDecision("EXIT_ALL", fill_p, reason, note=f"Stop triggered at {fill_p:.4f}")
            if pos.direction == Direction.SHORT and bar_high >= pos.stop_price:
                fill_p = max(bar_open, pos.stop_price)
                reason = self._classify_stop_reason(pos)
                return LifecycleDecision("EXIT_ALL", fill_p, reason, note=f"Stop triggered at {fill_p:.4f}")

        # Update peak favorable excursions after surviving stop check
        pos.highest_price = max(pos.highest_price, bar_high)
        pos.lowest_price = min(pos.lowest_price, bar_low)

        # 3. Phase 1 (PROBE): 3-day unprofitable exit rule (only active during PROBE stage!)
        if (
            self.risk_cfg.enable_three_day_rule
            and pos.stage == PositionStage.PROBE
            and pos.bars_held >= self.risk_cfg.three_day_bars
            and can_sell_today
        ):
            if pos.unrealized_pnl(bar_close) <= 0:
                return LifecycleDecision(
                    "EXIT_ALL",
                    bar_close,
                    ExitReason.THREE_DAY_RULE,
                    note=f"Probe unprofitable after {pos.bars_held} bars",
                )
            else:
                # Survived probe window in profit -> graduate to CONFIRMED phase
                pos.stage = PositionStage.CONFIRMED

        # 4. Tony's Break-even Stop promotion once position escapes entry cost zone
        if (
            self.risk_cfg.enable_breakeven_stop
            and not pos.breakeven_activated
            and pos.unrealized_atr(bar_close) >= self.risk_cfg.breakeven_trigger_atr
        ):
            buf = self.risk_cfg.breakeven_buffer_pct
            if pos.direction == Direction.LONG:
                be_stop = pos.avg_entry_price * (1.0 + buf)
                if be_stop > pos.stop_price:
                    pos.stop_price = be_stop
                    pos.breakeven_activated = True
                    if pos.stage == PositionStage.PROBE:
                        pos.stage = PositionStage.CONFIRMED
            else:
                be_stop = pos.avg_entry_price * (1.0 - buf)
                if be_stop < pos.stop_price:
                    pos.stop_price = be_stop
                    pos.breakeven_activated = True
                    if pos.stage == PositionStage.PROBE:
                        pos.stage = PositionStage.CONFIRMED

        # 5. Parabolic Climax Acceleration protection (trim partial + tighten remaining stop)
        climax_hit = (pos.direction == Direction.LONG and climax_up) or (
            pos.direction == Direction.SHORT and climax_down
        )
        if (
            self.risk_cfg.enable_climax_exit
            and climax_hit
            and not pos.climax_trimmed
            and pos.unrealized_atr(bar_close) >= 2.0
            and can_sell_today
        ):
            pos.climax_trimmed = True
            pos.stage = PositionStage.CLIMAX_TRIMMED
            tight_stop = self._compute_tight_climax_stop(pos, cur_atr)
            self._ratchet_stop(pos, tight_stop)
            return LifecycleDecision(
                "PARTIAL_TRIM",
                exit_price=bar_close,
                exit_reason=ExitReason.CLIMAX_PARTIAL,
                trim_ratio=self.risk_cfg.climax_trim_ratio,
                updated_stop=pos.stop_price,
                note=f"Climax acceleration: trimmed {self.risk_cfg.climax_trim_ratio:.0%}, stop tightened to {pos.stop_price:.4f}",
            )

        # 6. Dynamic Trailing Stop update (monotonic ratchet — never moves backward!)
        if pos.stage in {PositionStage.CONFIRMED, PositionStage.CLIMAX_TRIMMED} and cur_atr > 0:
            if pos.stage == PositionStage.CLIMAX_TRIMMED:
                candidate = self._compute_tight_climax_stop(pos, cur_atr)
            else:
                candidate = self._compute_wide_trailing_stop(pos, cur_atr, cur_kama)
            self._ratchet_stop(pos, candidate)

        return LifecycleDecision("HOLD", updated_stop=pos.stop_price)

    def _compute_wide_trailing_stop(self, pos: Position, cur_atr: float, cur_kama: float) -> float:
        mult = self.risk_cfg.trailing_atr_mult
        mode = self.risk_cfg.trailing_stop_mode
        if pos.direction == Direction.LONG:
            chand = pos.highest_price - mult * cur_atr
            kama_stop = cur_kama - 1.0 * cur_atr if cur_kama > 0 else chand
            if mode == "chandelier":
                return chand
            if mode == "kama":
                return kama_stop
            # Hybrid: pick the wider (lower) of chandelier & KAMA so normal trend pullbacks don't whipsaw us
            return min(chand, kama_stop)
        else:
            chand = pos.lowest_price + mult * cur_atr
            kama_stop = cur_kama + 1.0 * cur_atr if cur_kama > 0 else chand
            if mode == "chandelier":
                return chand
            if mode == "kama":
                return kama_stop
            return max(chand, kama_stop)

    def _compute_tight_climax_stop(self, pos: Position, cur_atr: float) -> float:
        mult = self.risk_cfg.climax_tight_atr_mult
        if pos.direction == Direction.LONG:
            return pos.highest_price - mult * cur_atr
        return pos.lowest_price + mult * cur_atr

    @staticmethod
    def _ratchet_stop(pos: Position, candidate: float) -> None:
        if pos.direction == Direction.LONG and candidate > pos.stop_price:
            pos.stop_price = candidate
        elif pos.direction == Direction.SHORT and candidate < pos.stop_price:
            pos.stop_price = candidate

    @staticmethod
    def _classify_stop_reason(pos: Position) -> ExitReason:
        if pos.stage == PositionStage.CLIMAX_TRIMMED:
            return ExitReason.CLIMAX_STOP
        if pos.stage == PositionStage.PROBE:
            return ExitReason.INITIAL_STOP
        if pos.breakeven_activated:
            if pos.direction == Direction.LONG and abs(pos.stop_price - pos.avg_entry_price) / max(pos.avg_entry_price, 1e-9) < 0.005:
                return ExitReason.BREAKEVEN_STOP
            if pos.direction == Direction.SHORT and abs(pos.stop_price - pos.avg_entry_price) / max(pos.avg_entry_price, 1e-9) < 0.005:
                return ExitReason.BREAKEVEN_STOP
        return ExitReason.TRAILING_STOP
