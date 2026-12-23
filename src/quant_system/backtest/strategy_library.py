"""Offline, single-market experiments for 交易思路. No exchange or ledger access."""

from __future__ import annotations

import argparse
import hashlib
import json
from dataclasses import asdict, fields
from pathlib import Path
from tempfile import TemporaryDirectory

import pandas as pd

from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.v3_repro import _scale_costs
from quant_system.core.asset_master import validate_a_share_symbol_exchange
from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market, StandardTradeLog

PROFILES = {"AS01": Market.A_SHARE, "US01": Market.US_STOCK, "BTC01": Market.BTC}


def research_config(base: AppConfig, market: Market, cost: int, *, allow_pyramiding: bool = True) -> AppConfig:
    cfg = _scale_costs(base, cost)
    cfg.system.environment = "research"
    for key, account in cfg.markets.items():
        account.enabled = key == market
    if market == Market.US_STOCK:
        # Cash-only carrier control. Avoid mixing perpetual funding with fully paid shares.
        us = cfg.markets[market]
        us.allow_short = False
        us.max_leverage = us.normal_leverage_cap = 1.0
        us.margin_annual_rate = 0.0
        us.funding_rate_8h = 0.0
    if not allow_pyramiding and (cfg.framework.enable_pyramiding or cfg.framework.enable_tony_pyramid):
        raise ValueError("首仓基线不允许滚仓，请另建实验编号")
    return cfg


def daily_inputs(root: Path, cfg: AppConfig, market: Market, start: str, end: str):
    directory = root / market.value.lower() / "1d"
    mc = cfg.markets[market]
    digest = hashlib.sha256()

    def read(symbol):
        name = symbol.replace(".", "_").replace("/", "_")
        frame = pd.read_parquet(directory / f"{name}.parquet")
        if not frame.index.is_monotonic_increasing or not frame.index.is_unique:
            raise ValueError(f"{symbol} 时间轴重复或乱序")
        frame = frame.loc[:end]
        if frame.empty or frame.index[-1] < pd.Timestamp(start):
            raise ValueError(f"{symbol} 无区间内数据")
        return frame

    if market == Market.A_SHARE:
        symbols = []
        for path in sorted(directory.glob("*.parquet")):
            sym = path.stem.replace("_", ".")
            if (
                sym == mc.benchmark
                or sym.endswith(".BJ")
                or sym.startswith(("51", "159"))
            ):
                continue
            if validate_a_share_symbol_exchange(sym, asset_type="EQUITY")[0]:
                symbols.append(sym)
    else:
        symbols = mc.universe.all_symbols
    frames = {}
    for sym in symbols:
        df = read(sym)
        if market != Market.A_SHARE or len(df) >= 200:
            frames[sym] = df
    if not frames:
        raise ValueError(f"{market.value} 缺少可用行情")
    benchmark = frames[mc.benchmark] if mc.benchmark in frames else read(mc.benchmark)
    if benchmark.index[-1] < pd.Timestamp(end):
        raise ValueError(f"{mc.benchmark} 行情未覆盖截止日，请指定已收盘交易日")
    for symbol, frame in sorted({**frames, mc.benchmark: benchmark}.items()):
        digest.update(json.dumps([symbol, list(frame.columns)]).encode())
        digest.update(pd.util.hash_pandas_object(frame, index=True).values.tobytes())
    return frames, benchmark, digest.hexdigest()


def replay(base, root, code, start, end, out):
    market = PROFILES[code]
    frames, bm, fingerprint = daily_inputs(root, base, market, start, end)
    rows = []
    for mult in (1, 2):
        cfg = research_config(base, market, mult)
        run = FrameworkPortfolioBacktester(cfg).run(
            {market: frames},
            eval_start=start,
            eval_end=end,
            benchmark_data={market: bm},
        )
        summary = run.market_summaries[market]
        name = f"{code}-{mult}x"
        (out / f"{name}.json").write_text(
            json.dumps(
                {
                    "profile": code,
                    "start": start,
                    "end": end,
                    "cost_multiplier": mult,
                    "base_hash": base.config_hash(),
                    "research_hash": cfg.config_hash(),
                    "inputs_sha256": fingerprint,
                    "symbols": len(frames),
                    "late_start": sum(
                        df.index[0] > pd.Timestamp(start) for df in frames.values()
                    ),
                    "early_end": sum(
                        df.index[-1] < pd.Timestamp(end) for df in frames.values()
                    ),
                    "benchmark": cfg.markets[market].benchmark,
                    "summary": asdict(summary),
                    "rejected_gaps": run.rejected_gap_entries,
                },
                ensure_ascii=False,
                indent=2,
                allow_nan=False,
            )
            + "\n",
            encoding="utf-8",
        )
        pd.DataFrame(
            [asdict(t) for t in run.trades],
            columns=[f.name for f in fields(StandardTradeLog)],
        ).to_csv(out / f"{name}.csv", index=False, encoding="utf-8-sig")
        rows.append(
            f"| [{name}]({name}.json) | {len(frames)} | {summary.currency} "
            f"{summary.initial_capital:,.0f} | {summary.total_return_pct:.2f}% | "
            f"{summary.cagr_pct:.2f}% | {summary.max_drawdown_pct:.2f}% | "
            f"[{len(run.trades)}]({name}.csv) | {summary.win_rate_pct:.2f}% | "
            f"{summary.total_costs:,.2f} | {summary.open_net_pnl:,.2f} |"
        )
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--data", type=Path, default=Path("data_store"))
    parser.add_argument("--config", type=Path, default=Path("config/default.yaml"))
    parser.add_argument(
        "--profiles", nargs="+", choices=PROFILES, default=list(PROFILES)
    )
    args = parser.parse_args()
    if args.out.exists():
        parser.error("报告目录已存在，请指定新批次")
    if pd.Timestamp(args.start) >= pd.Timestamp(args.end):
        parser.error("起止日期有误")
    cfg = load_config(args.config)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=args.out.parent) as temp:
        out = Path(temp)
        lines = [
            f"# 单市场回测 · {args.start} 至 {args.end}",
            "",
            (
                f"策略 `{cfg.framework.rule_version}`，基础配置 `{cfg.config_hash()}`。"
                "各市场独立使用本币本金，只有首仓。美股按全额现金多头模拟。"
            ),
            "",
            "| 方案 | 标的数 | 本金 | 累计 | 年化 | 最大回撤 | 已平仓笔数 | 胜率 | 已平仓成本 | 未平仓净损益 |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for code in dict.fromkeys(args.profiles):
            print(f"Running {code}", flush=True)
            lines.extend(replay(cfg, args.data, code, args.start, args.end, out))
        lines += [
            "",
            (
                "点击方案查看输入摘要和行情指纹，点击笔数查看成交明细。"
                "2x 将费率、税率、滑点和持有成本参数同时翻倍后重跑。"
                "累计收益含未平仓浮动损益。不同市场不能直接相加。"
                "静态标的池存在选择偏差，历史回测不代表未来表现。"
            ),
        ]
        (out / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        out.rename(args.out)


if __name__ == "__main__":
    main()
