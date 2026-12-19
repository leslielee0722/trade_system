"""CLI entry point for fetching multi-market data, running YC_Trading v2.1 backtests & research, and serving the API."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import typer
from rich.console import Console
from rich.table import Table

from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.framework_research import run_framework_research
from quant_system.core.config import AppConfig, load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.store import DataWarehouse

app = typer.Typer(help="YC_Trading v2.1 Multi-Market (A-share / US Stock / BTC) Quantitative Trading System")
console = Console()


def _load_framework_data(
    cfg: AppConfig,
    start: str,
    end: str,
    refresh: bool = False,
) -> tuple[dict[Market, dict[str, pd.DataFrame]], dict[Market, dict[str, pd.DataFrame]]]:
    wh = DataWarehouse(data_dir=cfg.system.data_dir)
    warm_start = (pd.Timestamp(start) - pd.Timedelta(days=150)).strftime("%Y-%m-%d")

    daily_data: dict[Market, dict[str, pd.DataFrame]] = {}
    exec_data: dict[Market, dict[str, pd.DataFrame]] = {}

    for m, m_cfg in cfg.markets.items():
        if not m_cfg.enabled:
            continue
        tf = Timeframe.H4 if cfg.framework.execution_timeframes.get(m.value, "1D").upper() == "4H" else Timeframe.D1
        console.print(f"[cyan]Loading {m.value} ({tf.value}) universe...[/cyan]")
        d_map: dict[str, pd.DataFrame] = {}
        e_map: dict[str, pd.DataFrame] = {}
        for sym in list(dict.fromkeys([m_cfg.benchmark] + m_cfg.universe.all_symbols)):
            d_df = wh.load_ohlcv(m, sym, start=warm_start, end=end, timeframe=Timeframe.D1, refresh=refresh)
            if d_df.empty:
                console.print(f"  [yellow]Skipped empty symbol {sym}[/yellow]")
                continue
            if sym in m_cfg.universe.all_symbols:
                e_df = (
                    wh.load_ohlcv(m, sym, start=warm_start, end=end, timeframe=Timeframe.H4, refresh=refresh)
                    if tf == Timeframe.H4
                    else d_df
                )
                if not e_df.empty:
                    d_map[sym] = d_df
                    e_map[sym] = e_df
        daily_data[m] = d_map
        exec_data[m] = e_map
        console.print(f"  [green]{m.value}: loaded {len(d_map)} symbols ({tf.value})[/green]")

    return daily_data, exec_data


@app.command()
def fetch(
    start: str = typer.Option("2021-01-01", help="Start date YYYY-MM-DD"),
    end: str = typer.Option("2026-12-01", help="End date YYYY-MM-DD"),
    refresh: bool = typer.Option(False, help="Force re-download from remote APIs"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Download and cache A-share (1D), US Stock (1D), and BTC (1D + 4H) OHLCV data locally."""
    cfg = load_config(config_path)
    _load_framework_data(cfg, start=start, end=end, refresh=refresh)
    console.print("[bold green]Data fetch & cache complete.[/bold green]")


@app.command()
def backtest(
    start: str = typer.Option("2021-01-01", help="Backtest start date YYYY-MM-DD"),
    end: str = typer.Option("2026-12-01", help="Backtest end date YYYY-MM-DD"),
    refresh: bool = typer.Option(False, help="Force refresh market data"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Run YC_Trading v2.1 multi-timeframe backtest and print summary table."""
    cfg = load_config(config_path)
    daily_data, exec_data = _load_framework_data(cfg, start=start, end=end, refresh=refresh)
    res = FrameworkPortfolioBacktester(cfg).run(daily_data, exec_data, eval_start=start, eval_end=end)

    tbl = Table(title=f"YC_Trading v2.1 Backtest Summary ({start} ~ {end})")
    for col in ["Market", "Currency", "Total Ret%", "CAGR%", "MaxDD%", "Sharpe", "Calmar", "Trades", "WinRate%", "PF", "Payoff"]:
        tbl.add_column(col, justify="right" if col not in {"Market", "Currency"} else "left")

    for m, s in res.market_summaries.items():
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
            f"{s.payoff_ratio:.2f}:1",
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
        f"[bold]{gs.payoff_ratio:.2f}:1[/bold]",
    )
    console.print(tbl)


@app.command()
def research(
    start: str = typer.Option("2021-01-01", help="Research start date YYYY-MM-DD"),
    end: str = typer.Option("2026-12-01", help="Research end date YYYY-MM-DD"),
    refresh: bool = typer.Option(False, help="Force refresh market data"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Run full v2.1 research suite (Ablation + Walk-Forward + Parameter Plateau + Cost Stress + Monte Carlo)."""
    cfg = load_config(config_path)
    daily_data, exec_data = _load_framework_data(cfg, start=start, end=end, refresh=refresh)
    console.print("[cyan]Running YC_Trading v2.1 full research & anti-overfitting validation suite...[/cyan]")
    report = run_framework_research(cfg, daily_data, exec_data, eval_start=start, eval_end=end)

    out_path = Path(cfg.system.reports_dir) / "v21_research_summary.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "experiment": report.experiment_record,
                "variant_comparison": report.variant_comparison,
                "walk_forward": report.walk_forward,
                "stress_tests": report.stress_tests,
                "monte_carlo": report.monte_carlo,
                "pass_checklist": report.pass_checklist,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    console.print(f"[bold green]Research summary saved to {out_path}[/bold green]")


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="Bind host"),
    port: int = typer.Option(8000, help="Bind port"),
    reload: bool = typer.Option(False, help="Enable auto-reload for development"),
) -> None:
    """Start the FastAPI backend server & scheduled multi-market scanner."""
    import uvicorn

    console.print(f"[bold cyan]Starting YC_Trading API at http://{host}:{port}[/bold cyan]")
    uvicorn.run("quant_system.api.server:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    app()
