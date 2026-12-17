"""CLI entry point for fetching multi-market data, running backtests, and ablation research."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pandas as pd
import typer
from rich.console import Console
from rich.table import Table

from quant_system.backtest.engine import PortfolioBacktester
from quant_system.backtest.research import export_markdown_report, run_full_research
from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.screener import FundamentalScreener, SecurityMeta
from quant_system.data.store import DataWarehouse

app = typer.Typer(help="Multi-market (A-share / US Stock / BTC) Adaptive Trend Quant System")
console = Console()


def _load_all_market_data(
    cfg: AppConfig,
    start: str,
    end: str,
    refresh: bool = False,
) -> tuple[dict[Market, dict[str, pd.DataFrame]], dict[Market, pd.DataFrame], pd.DataFrame]:
    wh = DataWarehouse(data_dir=cfg.system.data_dir)
    screener = FundamentalScreener(cfg.screener)
    # Fetch extra warmup history so 200d MA, Weekly MA20, and Vegas EMA169 are ready at `start`
    warm_start = (pd.Timestamp(start) - pd.Timedelta(days=365)).strftime("%Y-%m-%d")

    market_data: dict[Market, dict[str, pd.DataFrame]] = {}
    benchmarks: dict[Market, pd.DataFrame] = {}

    console.print(f"[cyan]Loading macro liquidity data ({warm_start} ~ {end})...[/cyan]")
    macro_df = wh.load_macro(start=warm_start, end=end, refresh=refresh)

    for m, m_cfg in cfg.markets.items():
        if not m_cfg.enabled:
            continue
        console.print(f"[cyan]Loading {m.value} benchmark ({m_cfg.benchmark}) & universe...[/cyan]")
        bm_df = wh.load_ohlcv(m, m_cfg.benchmark, start=warm_start, end=end, timeframe=Timeframe.D1, refresh=refresh)
        if bm_df.empty:
            console.print(f"[yellow]Warning: empty benchmark for {m.value} ({m_cfg.benchmark})[/yellow]")
            continue
        benchmarks[m] = bm_df
        sym_map: dict[str, pd.DataFrame] = {}
        for sym in m_cfg.universe.all_symbols:
            df = wh.load_ohlcv(m, sym, start=warm_start, end=end, timeframe=Timeframe.D1, refresh=refresh)
            if df.empty:
                console.print(f"  [yellow]Skipped empty symbol {sym}[/yellow]")
                continue
            is_etf = sym in m_cfg.universe.etfs
            meta = SecurityMeta(symbol=sym, market=m, is_etf_or_index=is_etf)
            res = screener.evaluate(meta, ohlcv=df)
            if not res.passed:
                console.print(f"  [yellow]Screened out {sym}: {'; '.join(res.reasons)}[/yellow]")
                continue
            sym_map[sym] = df
        market_data[m] = sym_map
        console.print(f"  [green]{m.value}: loaded {len(sym_map)} symbols + benchmark ({len(bm_df)} bars)[/green]")

    return market_data, benchmarks, macro_df


@app.command()
def fetch(
    start: str = typer.Option("2021-01-01", help="Backtest start date YYYY-MM-DD"),
    end: str = typer.Option("2026-12-01", help="Backtest end date YYYY-MM-DD"),
    refresh: bool = typer.Option(False, help="Force re-download from remote APIs"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Download and cache A-share, US Stock, BTC, and macro data locally."""
    cfg = load_config(config_path)
    _load_all_market_data(cfg, start=start, end=end, refresh=refresh)
    console.print("[bold green]Data fetch & cache complete.[/bold green]")


@app.command()
def backtest(
    start: str = typer.Option("2021-01-01", help="Backtest start date YYYY-MM-DD"),
    end: str = typer.Option("2026-12-01", help="Backtest end date YYYY-MM-DD"),
    refresh: bool = typer.Option(False, help="Force refresh market data"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Run three-market backtest and print summary table."""
    cfg = load_config(config_path)
    market_data, benchmarks, macro_df = _load_all_market_data(cfg, start=start, end=end, refresh=refresh)
    res = PortfolioBacktester(cfg).run(market_data, benchmarks, macro_df, eval_start=start)

    tbl = Table(title=f"Multi-Market Backtest Summary ({start} ~ {end})")
    for col in ["Market", "Currency", "Total Ret%", "CAGR%", "MaxDD%", "Sharpe", "Calmar", "Trades", "WinRate%", "PF", "Vault"]:
        tbl.add_column(col, justify="right" if col not in {"Market", "Currency"} else "left")

    for m, r in res.market_results.items():
        s = r.summary
        tbl.add_row(
            m.value,
            s.currency,
            f"{s.total_return_pct:+.2f}%",
            f"{s.cagr_pct:+.2f}%",
            f"{s.max_drawdown_pct:.2f}%",
            f"{s.sharpe_ratio:.2f}",
            f"{s.calmar_ratio:.2f}",
            str(s.trade_count),
            f"{s.win_rate_pct:.1f}%",
            f"{s.profit_factor:.2f}",
            f"{s.vault_locked:,.0f}",
        )
    gs = res.global_summary
    tbl.add_row(
        "[bold]GLOBAL[/bold]",
        gs.currency,
        f"[bold]{gs.total_return_pct:+.2f}%[/bold]",
        f"[bold]{gs.cagr_pct:+.2f}%[/bold]",
        f"[bold]{gs.max_drawdown_pct:.2f}%[/bold]",
        f"[bold]{gs.sharpe_ratio:.2f}[/bold]",
        f"[bold]{gs.calmar_ratio:.2f}[/bold]",
        f"[bold]{gs.trade_count}[/bold]",
        f"[bold]{gs.win_rate_pct:.1f}%[/bold]",
        f"[bold]{gs.profit_factor:.2f}[/bold]",
        f"[bold]{gs.vault_locked:,.0f}[/bold]",
    )
    console.print(tbl)


@app.command()
def research(
    start: str = typer.Option("2021-01-01", help="Research start date YYYY-MM-DD"),
    end: str = typer.Option("2026-12-01", help="Research end date YYYY-MM-DD"),
    refresh: bool = typer.Option(False, help="Force refresh market data"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
    output: str = typer.Option("reports/phase1_research_report.md", help="Output Markdown report path"),
) -> None:
    """Run complete Leaderboard + Ablation Study + Tier Validation + Walk-Forward and export report."""
    cfg = load_config(config_path)
    market_data, benchmarks, macro_df = _load_all_market_data(cfg, start=start, end=end, refresh=refresh)
    console.print("[cyan]Running full Kaufman research suite (Baseline + Leaderboard + Ablation + Walk-Forward)...[/cyan]")
    report = run_full_research(cfg, market_data, benchmarks, macro_df, eval_start=start)
    out_path = export_markdown_report(report, output_path=output, start=start, end=end)

    # Export trade review snapshots for study
    reviews_path = Path(cfg.system.reports_dir) / "trade_reviews.json"
    reviews_path.parent.mkdir(parents=True, exist_ok=True)
    all_reviews = [asdict(rv) for r in report.baseline.market_results.values() for rv in r.reviews]
    reviews_path.write_text(json.dumps(all_reviews, default=str, ensure_ascii=False, indent=2), encoding="utf-8")

    console.print(f"[bold green]Research report saved to {out_path}[/bold green]")
    console.print(f"[bold green]Trade review snapshots ({len(all_reviews)} trades) saved to {reviews_path}[/bold green]")


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="Bind host"),
    port: int = typer.Option(8000, help="Bind port"),
    reload: bool = typer.Option(False, help="Enable auto-reload for development"),
) -> None:
    """Start the FastAPI backend server & scheduled multi-market scanner."""
    import uvicorn

    console.print(f"[bold cyan]Starting Quant System API at http://{host}:{port}[/bold cyan]")
    uvicorn.run("quant_system.api.server:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    app()
