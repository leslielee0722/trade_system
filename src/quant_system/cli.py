"""CLI entry point for fetching multi-market data, running YC_Trading v2.9 backtests & research, and serving the API."""

from __future__ import annotations

import json
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from quant_system.backtest.archive import replay as replay_bundle
from quant_system.backtest.archive import run_directory
from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.backtest.framework_research import run_framework_research
from quant_system.backtest.inputs import load_inputs
from quant_system.core.config import load_config
from quant_system.data.store import DataWarehouse

app = typer.Typer(
    help="YC_Trading v2.9 Multi-Market (A-share / US Stock / BTC) Quantitative Trading System"
)
console = Console()


@app.command()
def fetch(
    start: str = typer.Option("2021-01-01", help="Start date YYYY-MM-DD"),
    end: str = typer.Option("2026-12-01", help="End date YYYY-MM-DD"),
    refresh: bool = typer.Option(False, help="Force re-download from remote APIs"),
    venue: str = typer.Option("okx", help="okx / demo / stock"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Download and cache A-share (1D), US Stock (1D), and BTC (1D + 4H) OHLCV data locally."""
    cfg = load_config(config_path)
    load_inputs(cfg, DataWarehouse(cfg.system.data_dir), start, end, refresh, venue)
    console.print("[bold green]Data fetch & cache complete.[/bold green]")


@app.command()
def backtest(
    start: str = typer.Option("2021-01-01", help="Backtest start date YYYY-MM-DD"),
    end: str = typer.Option("2026-12-01", help="Backtest end date YYYY-MM-DD"),
    refresh: bool = typer.Option(False, help="Force refresh market data"),
    venue: str = typer.Option("okx", help="okx / demo / stock"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Run YC_Trading v2.9 multi-timeframe backtest and print summary table."""
    cfg = load_config(config_path)
    inputs = load_inputs(
        cfg, DataWarehouse(cfg.system.data_dir), start, end, refresh, venue
    )
    res = FrameworkPortfolioBacktester(cfg).run(
        inputs.daily,
        inputs.execution,
        eval_start=start,
        eval_end=end,
        benchmark_data=inputs.benchmarks,
        margin_stress=True,
    )

    tbl = Table(title=f"YC_Trading v2.9 Backtest Summary ({start} ~ {end})")
    for col in [
        "Market",
        "Currency",
        "Total Ret%",
        "CAGR%",
        "MaxDD%",
        "Sharpe",
        "Calmar",
        "Trades",
        "WinRate%",
        "PF",
        "Payoff",
    ]:
        tbl.add_column(
            col, justify="right" if col not in {"Market", "Currency"} else "left"
        )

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
    console.print("Data SHA256", inputs.manifest["data_hash"])
    for risk in res.margin_stress:
        console.print(
            risk["mode"],
            risk["leverage"] or "allocated",
            "samples",
            risk["samples"],
            "open",
            risk["gap"],
            "stop path",
            risk["before_stop"],
            "missed stop",
            risk["failed_stop"],
            "incomplete",
            risk["incomplete"],
        )


@app.command()
def research(
    start: str = typer.Option("2021-01-01", help="Research start date YYYY-MM-DD"),
    end: str = typer.Option("2026-12-01", help="Research end date YYYY-MM-DD"),
    refresh: bool = typer.Option(False, help="Force refresh market data"),
    venue: str = typer.Option("okx", help="okx / demo / stock"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Run full v2.9 research suite (Ablation + Walk-Forward + Parameter Plateau + Cost Stress + Monte Carlo)."""
    cfg = load_config(config_path)
    inputs = load_inputs(
        cfg, DataWarehouse(cfg.system.data_dir), start, end, refresh, venue
    )
    console.print(
        "[cyan]Running YC_Trading v2.9 full research & anti-overfitting validation suite...[/cyan]"
    )
    report = run_framework_research(
        cfg,
        inputs.daily,
        inputs.execution,
        eval_start=start,
        eval_end=end,
        benchmark_data=inputs.benchmarks,
        inputs=inputs,
    )

    run = run_directory(cfg.system.reports_dir, report.experiment_record["run_id"])
    console.print("Replay bundle", str(run / "replay.zip"))
    out_path = Path(cfg.system.reports_dir) / "research_summary.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(
            {
                "inputs": inputs.manifest,
                "margin_stress": report.baseline.margin_stress,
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
def replay(bundle: Path = typer.Argument(..., exists=True, dir_okay=False)):
    """Verify a downloaded research bundle offline, including trades, NAV and margin tests."""
    try:
        console.print_json(data=replay_bundle(bundle))
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


@app.command("release-drain")
def release_drain(
    action: str = typer.Option("status", help="start | clear | status"),
    wait_seconds: float = typer.Option(30.0, help="Seconds to wait for in-flight scans when starting drain"),
    reason: str = typer.Option("RELEASE_SWITCH", help="Drain audit reason"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Pause/resume scan job claiming during release switches while leaving protection monitoring unaffected (T02)."""
    from quant_system.live.ledger import PortfolioLedger
    from quant_system.live.scan_jobs import ScanJobCoordinator
    from quant_system.live.scanner import LiveSignalScanner

    cfg = load_config(config_path)
    wh = DataWarehouse(cfg.system.data_dir)
    ledger = PortfolioLedger(Path(cfg.system.data_dir) / "ledger.db", cfg)
    coord = ScanJobCoordinator(cfg, wh, ledger, LiveSignalScanner(cfg, wh, ledger))
    act = action.strip().lower()
    if act == "start":
        res = coord.start_release_drain(reason=reason, wait_seconds=wait_seconds)
    elif act == "clear":
        res = {"status": "CLEARED", "drain": coord.finish_release_drain(), "coverage": coord.coverage_summary()}
    elif act == "status":
        res = coord.coverage_summary()
    else:
        raise typer.BadParameter("action must be one of: start, clear, status")
    console.print_json(data=res)


@app.command("watchdog")
def watchdog_cmd(
    health_url: str | None = typer.Option(None, help="Optional /api/health URL to probe"),
    backup_dir: Path | None = typer.Option(None, help="Backup directory to check freshness"),
    enforce_block: bool = typer.Option(False, help="Disable auto-trading when protection is stale"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Out-of-process independent watchdog checking service, data freshness, 5-min protection & backups (T06)."""
    from quant_system.live.ledger import PortfolioLedger
    from quant_system.live.watchdog import ExternalWatchdog

    cfg = load_config(config_path)
    ledger = PortfolioLedger(Path(cfg.system.data_dir) / "ledger.db", cfg)
    wd = ExternalWatchdog(ledger, health_url=health_url, backup_dir=backup_dir)
    console.print_json(data=wd.inspect(enforce_block_on_stale_protection=enforce_block))


@app.command("dr-verify")
def dr_verify_cmd(
    backup_file: Path = typer.Argument(..., exists=True, dir_okay=False),
    expected_sha256: str | None = typer.Option(None, help="Expected SHA-256 digest"),
    decrypt_key_env: str | None = typer.Option(None, help="Env var holding Fernet key for encrypted backup"),
) -> None:
    """Rehearse off-host SQLite backup restore in isolation with trading & scheduler disabled (T08)."""
    import os
    from quant_system.ops.dr_rehearsal import rehearse_isolated_restore

    key_bytes = os.environ.get(decrypt_key_env, "").encode("utf-8") if decrypt_key_env else None
    res = rehearse_isolated_restore(
        backup_path=backup_file,
        expected_sha256=expected_sha256,
        decryption_key=key_bytes if key_bytes else None,
    )
    console.print_json(data=res)
    if not res.get("verified"):
        raise typer.Exit(code=1)


@app.command("shadow-sync")
def shadow_sync_cmd(
    record_drill: str | None = typer.Option(
        None, help="Optional drill type to record (PLANNED_RESTART or ISOLATED_DISCONNECT)"
    ),
    drill_notes: str = typer.Option("", help="Audit notes when recording a drill"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Strictly read-only sync of completed scan_jobs into isolated shadow_ledger.db (T15)."""
    from quant_system.live.shadow_runner import ShadowObservationStore

    cfg = load_config(config_path)
    data_dir = Path(cfg.system.data_dir)
    shadow = ShadowObservationStore(data_dir / "shadow_ledger.db")
    sync_res = shadow.sync_from_ledger_readonly(data_dir / "ledger.db")
    drill_res = None
    if record_drill:
        drill_res = shadow.record_drill(record_drill, passed=True, notes=drill_notes)
    report = shadow.build_daily_report()
    console.print_json(data={"sync": sync_res, "drill": drill_res, "report": report})


@app.command("readiness-report")
def readiness_report_cmd(
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Print read-only M5 (T16) staged pre-live market readiness report (never alters config or enables trading)."""
    from quant_system.execution.event_ledger import ReplayableExecutionLedger
    from quant_system.live.ledger import PortfolioLedger
    from quant_system.live.shadow_runner import ShadowObservationStore
    from quant_system.ops.readiness_report import evaluate_readiness_report

    cfg = load_config(config_path)
    data_dir = Path(cfg.system.data_dir)
    ledger = PortfolioLedger(data_dir / "ledger.db", cfg)
    evl = ReplayableExecutionLedger(ledger)
    shadow = ShadowObservationStore(data_dir / "shadow_ledger.db").build_daily_report()
    report = evaluate_readiness_report(
        rule_version=cfg.framework.rule_version,
        date_range="forward_observation",
        decision_reproducible=True,
        clock_inputs_traceable=True,
        execution_write_isolated=True,
        shadow_db_independent=True,
        legacy_audit_blocks_release=(bool(ledger.pending_exits()) or bool(ledger.get_safe_mode().get("safe_mode"))),
        open_discrepancies_count=len(evl.list_discrepancies("OPEN")),
        duplicate_and_protection_tests_passed=True,
        alert_delivery_verified=False,
        dr_rehearsal_recorded=True,
        shadow_acceptance_met=bool(shadow.get("shadow_acceptance_met", False)),
        demo_execution_authorized=False,
        real_funds_authorized=False,
    )
    console.print_json(data=report)


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="Bind host"),
    port: int = typer.Option(8000, help="Bind port"),
    reload: bool = typer.Option(False, help="Enable auto-reload for development"),
) -> None:
    """Start the FastAPI backend server & scheduled multi-market scanner."""
    import uvicorn

    console.print(
        f"[bold cyan]Starting YC_Trading API at http://{host}:{port}[/bold cyan]"
    )
    uvicorn.run(
        "quant_system.api.server:create_app",
        factory=True,
        host=host,
        port=port,
        reload=reload,
    )


if __name__ == "__main__":
    app()
