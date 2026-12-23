"""CF01 single dated contract simulator. Deliberately outside the order routing enum."""

from __future__ import annotations

import argparse
import hashlib
import json
from datetime import date
from math import ceil, floor
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, PositiveFloat, PositiveInt

from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Direction, DirectionState
from quant_system.indicators.core import atr
from quant_system.regime.ma60_filter import compute_daily_direction_series
from quant_system.risk.allocator import excessive_gap


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    symbol: str = Field(min_length=1)
    currency: str = Field(min_length=1)
    capital: PositiveFloat
    multiplier: PositiveFloat
    tick: PositiveFloat
    margin_rate: float = Field(gt=0, le=1)
    margin_budget: float = Field(gt=0, le=1)
    max_lots: PositiveInt
    open_fee: float = Field(ge=0)
    close_fee: float = Field(ge=0)
    close_today_fee: float = Field(ge=0)
    slip_ticks: int = Field(ge=0)
    flat_from: date  # First session to flatten at open. Never roll across price series.


def simulate_contract(df: pd.DataFrame, spec: Contract, cfg: AppConfig, cost: int = 1):
    """Signal on a completed session, fill on the next. Price P&L includes slippage."""
    if cost not in (1, 2):
        raise ValueError("成本倍数须为 1 或 2")
    prices = ["open", "high", "low", "close"]
    flags = ["open_tradable", "stop_tradable"]
    numbers = prices + ["volume", "open_interest"]
    if (
        df.empty
        or not isinstance(df.index, pd.DatetimeIndex)
        or df.index.hasnans
        or not df.index.is_monotonic_increasing
        or not df.index.normalize().is_unique
        or not {"symbol", *numbers, *flags}.issubset(df.columns)
        or not df.symbol.eq(spec.symbol).fillna(False).all()
    ):
        raise ValueError("CF01 需要同一交割合约的有序、唯一交易日及完整字段")
    if (
        not np.isfinite(df[numbers].to_numpy(dtype=float)).all()
        or not df[flags].isin([0, 1]).all().all()
        or (df[prices] <= 0).any().any()
        or (df[["volume", "open_interest"]] < 0).any().any()
        or (df.high < df[["open", "close", "low"]].max(axis=1)).any()
        or (df.low > df[["open", "close"]].min(axis=1)).any()
    ):
        raise ValueError("CF01 行情或可成交标志无效")
    fw = cfg.framework
    states = compute_daily_direction_series(
        df,
        fw.direction_ma_period,
        fw.direction_confirm_bars,
        fw.direction_cross_lookback,
        fw.direction_max_crosses,
        fw.atr_period,
    ).direction_state
    volatility = atr(df, fw.atr_period)
    upper = df.high.shift().rolling(55).max()
    lower = df.low.shift().rolling(55).min()
    trail_low = df.low.shift().rolling(20).min()
    trail_high = df.high.shift().rolling(20).max()
    vol_mean = df.volume.shift().rolling(20).mean()
    slip = spec.tick * spec.slip_ticks * cost
    mult = spec.multiplier
    fee_reserve = cost * (spec.open_fee + max(spec.close_fee, spec.close_today_fee))
    cash = peak = spec.capital
    pending = side = lots = losses = 0
    blocked_until = -1
    queued_exit = ""
    halted = False
    trades, equity = [], []
    for i, (ts, bar) in enumerate(df.iterrows()):
        flatten = ts.date() >= spec.flat_from
        opening = float(bar.open)
        if side and flatten:
            queued_exit = "DELIVERY"
        if pending and not side and not flatten and bar.open_tradable and not halted:
            direction = Direction.LONG if pending == 1 else Direction.SHORT
            v = volatility.iloc[i - 1]
            prev = df.iloc[i - 1]
            level = upper.iloc[i - 1] if pending == 1 else lower.iloc[i - 1]
            if pending * (opening - level) > 0 and not excessive_gap(
                direction, opening, prev.close, v, fw.max_entry_gap_atr
            ):
                entry = opening + pending * slip
                distance = ceil(fw.initial_stop_atr_mult * v / spec.tick) * spec.tick
                stop = entry - pending * distance
                dd = 1 - cash / peak
                throttle = (
                    fw.dd_tier2_mult
                    if dd >= fw.dd_tier2_pct
                    else fw.dd_tier1_mult
                    if dd >= fw.dd_tier1_pct
                    else 1.0
                )
                risk = cash * min(
                    fw.initial_risk_pct * throttle,
                    fw.idea_max_risk_pct,
                    fw.max_sub_account_trade_risk_pct,
                    fw.max_portfolio_risk_pct,
                )
                per_lot = (distance + slip) * mult + fee_reserve
                margin = max(opening, entry) * mult * spec.margin_rate + fee_reserve
                if min(stop, entry, distance) > 0 and distance > slip:
                    lots = min(
                        spec.max_lots,
                        floor(risk / per_lot),
                        floor(cash * spec.margin_budget / margin),
                    )
                    if lots > 0:
                        side, entry_day, initial_stop = pending, ts, stop
        pending = 0
        if side:
            hit = bar.low <= stop if side == 1 else bar.high >= stop
            raw = None
            if queued_exit and bar.open_tradable:
                raw = opening
            elif hit and bar.stop_tradable and bar.open_tradable:
                raw = min(opening, stop) if side == 1 else max(opening, stop)
                queued_exit = "PROTECT" if stop == entry else "STOP"
            elif hit:
                queued_exit = "BLOCKED_STOP"
            if raw is not None:
                fill = raw - side * slip
                close_fee = spec.close_today_fee if ts == entry_day else spec.close_fee
                fees = cost * (spec.open_fee + close_fee) * lots
                net = (fill - entry) * side * mult * lots - fees
                cash += net
                trades.append(
                    {
                        "symbol": spec.symbol,
                        "entry_time": entry_day,
                        "exit_time": ts,
                        "side": side,
                        "lots": lots,
                        "entry": entry,
                        "initial_stop": initial_stop,
                        "exit_price": fill,
                        "reason": queued_exit,
                        "fees": fees,
                        "slippage": 2 * slip * mult * lots,
                        "net": net,
                    }
                )
                side, queued_exit = 0, ""
                losses = losses + 1 if net <= 0 else 0
                if losses >= cfg.risk.max_consecutive_losses:
                    blocked_until, losses = i + cfg.risk.cooldown_bars, 0
        nav = cash
        if side:
            nav += ((bar.close - entry) * side * mult - cost * spec.open_fee) * lots
            extreme = bar.high if side == 1 else bar.low
            if (extreme - entry) * side >= fw.breakeven_trigger_r * distance:
                stop = entry
            expected = (
                DirectionState.LONG_ONLY if side == 1 else DirectionState.SHORT_ONLY
            )
            line = trail_low.iloc[i] if side == 1 else trail_high.iloc[i]
            if not queued_exit and (
                states.iloc[i] != expected.value or side * (bar.close - line) < 0
            ):
                queued_exit = "TREND_EXIT"
        peak = max(peak, nav)
        halted |= bool(nav <= peak * (1 - fw.drawdown_halt_pct))
        if halted and side:
            queued_exit = "RISK_HALT"
        equity.append(
            {
                "date": ts,
                "nav": nav,
                "lots": side * lots,
                "queued_exit": queued_exit,
                "halted": halted,
            }
        )
        if (
            side
            or halted
            or flatten
            or i <= blocked_until
            or i < 55
            or bar.volume <= vol_mean.iloc[i]
            or bar.open_interest <= df.open_interest.iloc[i - 1]
        ):
            continue
        if (
            states.iloc[i] == DirectionState.LONG_ONLY.value
            and bar.close > upper.iloc[i]
        ):
            pending = 1
        elif (
            states.iloc[i] == DirectionState.SHORT_ONLY.value
            and bar.close < lower.iloc[i]
        ):
            pending = -1
    columns = [
        "symbol",
        "entry_time",
        "exit_time",
        "side",
        "lots",
        "entry",
        "initial_stop",
        "exit_price",
        "reason",
        "fees",
        "slippage",
        "net",
    ]
    return pd.DataFrame(equity).set_index("date"), pd.DataFrame(trades, columns=columns)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--contract", required=True, type=Path)
    parser.add_argument("--bars", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    spec = Contract.model_validate_json(args.contract.read_text(encoding="utf-8"))
    df = pd.read_csv(args.bars, index_col="date", parse_dates=["date"])
    cfg = load_config("config/default.yaml")
    if args.out.exists():
        parser.error("报告目录已存在，请指定新批次")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.out.parent) as temp:
        out = Path(temp)
        results = []
        for mult in (1, 2):
            nav, trades = simulate_contract(df, spec, cfg, mult)
            nav.to_csv(out / f"CF01-{mult}x-nav.csv")
            trades.to_csv(out / f"CF01-{mult}x.csv", index=False)
            last = nav.iloc[-1]
            peak = nav.nav.cummax().clip(lower=spec.capital)
            results.append(
                {
                    "cost_multiplier": mult,
                    "closed_trades": len(trades),
                    "final_equity": float(last.nav),
                    "open_lots": int(last.lots),
                    "pending_exit": last.queued_exit,
                    "total_return_pct": round((last.nav / spec.capital - 1) * 100, 4),
                    "max_drawdown_pct": round((nav.nav / peak - 1).min() * 100, 4),
                    "closed_costs": float((trades.fees + trades.slippage).sum()),
                }
            )
            print(
                f"CF01 {mult}x 期末权益 {last.nav:.2f} {spec.currency}，未平手数 {last.lots}，"
                f"待退出 {last.queued_exit or '无'}"
            )
        report = {
            "profile": "CF01",
            "contract": spec.model_dump(mode="json"),
            "base_hash": cfg.config_hash(),
            "bars_sha256": hashlib.sha256(args.bars.read_bytes()).hexdigest(),
            "start": str(df.index[0].date()),
            "end": str(df.index[-1].date()),
            "results": results,
        }
        (out / "CF01.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        out.rename(args.out)


if __name__ == "__main__":
    main()
