"""Research-only profiles and the documented synthetic delivery example."""

import json
import re
from pathlib import Path

import pandas as pd
import pytest
from pydantic import ValidationError

from quant_system.backtest.commodity import Contract, simulate_contract
from quant_system.backtest.strategy_library import (
    PROFILES,
    daily_inputs,
    research_config,
)
from quant_system.core.config import load_config
from quant_system.core.models import Market

ROOT = Path(__file__).resolve().parents[1]
LIB = ROOT / "交易思路"


@pytest.fixture
def cfg():
    return load_config(ROOT / "config/default.yaml")


@pytest.fixture
def sample():
    df = pd.read_csv(
        LIB / "交易案例/CF01-合成行情.csv", index_col="date", parse_dates=["date"]
    )
    spec = Contract.model_validate_json(
        (LIB / "交易成本/CF01-合约示例.json").read_text()
    )
    return df, spec


@pytest.mark.parametrize("market", PROFILES.values())
def test_isolated_market_never_changes_default(cfg, market):
    original = cfg.config_hash()
    trial = research_config(cfg, market, 2)
    assert cfg.config_hash() == original
    assert [m for m, a in trial.markets.items() if a.enabled] == [market]
    with pytest.raises(ValueError, match="research"):
        trial.assert_exchange_allowed(simulated=True)
    mc = trial.markets[market]
    assert mc.commission_rate == 2 * cfg.markets[market].commission_rate
    if market == Market.US_STOCK:
        assert (
            mc.margin_annual_rate == 0
            and mc.funding_rate_8h == 0
            and mc.max_leverage == 1
            and not mc.allow_short
        )
    if market == Market.BTC:
        assert mc.allow_short and trial.framework.fixed_tp_r_mult_for(market) == 4
    if market == Market.A_SHARE:
        assert mc.t_plus_one and trial.framework.enable_a_share_benchmark_gate


def test_end_is_a_hard_cut_and_stale_benchmark_rejected(cfg, sample, tmp_path):
    df, _ = sample
    path = tmp_path / "btc/1d"
    path.mkdir(parents=True)
    file = path / "BTC_USDT.parquet"
    df.to_parquet(file)
    args = (tmp_path, cfg, Market.BTC, "2026-03-01")
    _, bm, fingerprint = daily_inputs(*args, "2026-04-09")
    assert bm.index[-1] == df.index[-2]
    df.loc[df.index[-1], "close"] *= 10
    df.to_parquet(file)
    assert daily_inputs(*args, "2026-04-09")[2] == fingerprint
    with pytest.raises(ValueError, match="截止日"):
        daily_inputs(*args, "2026-04-11")


@pytest.mark.parametrize(("cost", "expected"), [(1, 120), (2, -10)])
@pytest.mark.parametrize("side", [1, -1])
def test_cf_next_open_contract_costs_and_delivery(cfg, sample, cost, expected, side):
    df, spec = sample
    if side == -1:
        df[["open", "high", "low", "close"]] = (
            2134 - df[["open", "low", "high", "close"]].values
        )
    nav, trades = simulate_contract(df, spec, cfg, cost)
    assert nav.lots.iloc[:64].eq(0).all()
    assert nav.lots.iloc[64] == 5 * side
    assert nav.lots.iloc[-1] == 0
    assert len(trades) == 1 and trades.reason.iloc[0] == "DELIVERY"
    assert trades.net.iloc[0] == expected
    assert nav.nav.iloc[-1] == spec.capital + expected


@pytest.mark.parametrize(
    "case",
    [
        "volume",
        "interest",
        "gap",
        "failed_breakout",
        "margin",
        "flat",
        "locked",
        "risk",
    ],
)
def test_cf_skip_unqualified_breakout(cfg, sample, case):
    df, spec = sample
    if case == "volume":
        df["volume"] = 100
    elif case == "interest":
        df["open_interest"] = 500
    elif case == "gap":
        df.loc[df.index[64], ["open", "high"]] = 1100
    elif case == "failed_breakout":
        df.loc[df.index[64], ["open", "low"]] = 1062
    elif case == "margin":
        spec.margin_budget = 0.001
    elif case == "risk":
        spec.capital = 10000
    elif case == "flat":
        spec.flat_from = df.index[64].date()
    else:
        df.loc[df.index[64], "open_tradable"] = 0
    nav, trades = simulate_contract(df, spec, cfg)
    assert trades.empty and nav.lots.eq(0).all()


def test_cf_blocked_stop_does_not_fabricate_exit(cfg, sample):
    df, spec = sample
    df.loc[df.index[64], "low"] = 1050
    _, trades = simulate_contract(df, spec, cfg)
    assert trades.iloc[0].fees == 5 * (3 + 6)
    assert trades.iloc[0].exit_price == 1062
    df.loc[df.index[64], "stop_tradable"] = 0
    df.loc[df.index[65], ["open", "low"]] = 1040
    nav, trades = simulate_contract(df, spec, cfg)
    assert nav.iloc[64].queued_exit == "BLOCKED_STOP"
    assert trades.iloc[0].fees == 5 * (3 + 3)
    assert trades.iloc[0].exit_price == 1039
    assert trades.iloc[0].exit_time == df.index[65]


def test_cf_blocked_delivery_retains_open_exposure(cfg, sample):
    df, spec = sample
    df.loc[df.index[-1], "open_tradable"] = 0
    nav, trades = simulate_contract(df, spec, cfg)
    assert trades.empty and nav.iloc[-1].queued_exit == "DELIVERY"
    assert nav.iloc[-1].lots == 5
    assert nav.iloc[-1].nav == spec.capital + (1072 - 1068) * 10 * 5 - 3 * 5


def test_cf_no_fictitious_roll_or_missing_fees(cfg, sample):
    df, spec = sample
    df.loc[df.index[-1], "symbol"] = "OTHER"
    with pytest.raises(ValueError, match="同一交割合约"):
        simulate_contract(df, spec, cfg)
    with pytest.raises(ValidationError):
        Contract.model_validate(spec.model_dump(exclude={"close_today_fee"}))


def test_archive_links_and_closed_pnl():
    for doc in LIB.rglob("*.md"):
        for link in re.findall(r"\]\(([^)#]+)", doc.read_text()):
            if "://" not in link:
                assert (doc.parent / link).is_file(), (doc, link)
    for code in PROFILES:
        hashes = set()
        for mult in (1, 2):
            stem = LIB / "回测报告/2026-12-17" / f"{code}-{mult}x"
            meta = json.loads(stem.with_suffix(".json").read_text())
            hashes.add(meta["inputs_sha256"])
            summary = meta["summary"]
            trades = pd.read_csv(stem.with_suffix(".csv"))
            assert len(trades) == summary["trade_count"]
            assert trades.realized_pnl.sum() == pytest.approx(
                summary["closed_net_pnl"], abs=0.01
            )
            costs = trades[["fees", "slippage", "funding_or_borrow_cost"]].sum().sum()
            assert costs == pytest.approx(summary["total_costs"], abs=0.01)
        assert len(hashes) == 1
