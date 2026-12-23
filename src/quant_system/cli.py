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
    action: str = typer.Option("status", help="start | clear | recover | status"),
    wait_seconds: float = typer.Option(30.0, help="Seconds to wait for in-flight scans when starting drain"),
    reason: str = typer.Option("RELEASE_SWITCH", help="Drain audit reason"),
    trigger_recovery: bool = typer.Option(False, help="Run zero-order recovery backfill immediately after clearing drain"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Pause/resume scan job claiming during release switches while leaving protection monitoring unaffected (T02 + P0-1)."""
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
        clear_out = coord.finish_release_drain(trigger_recovery=trigger_recovery, refresh=True)
        res = {"status": "CLEARED", "result": clear_out, "coverage": coord.coverage_summary()}
    elif act == "recover":
        res = coord.recover_on_startup(refresh=True, push_webhooks=False)
    elif act == "status":
        res = coord.coverage_summary()
    else:
        raise typer.BadParameter("action must be one of: start, clear, recover, status")
    console.print_json(data=res)


@app.command("shadow-verify")
def shadow_verify_cmd(
    snapshot_dir: Path = typer.Option(..., exists=True, file_okay=False, help="Frozen scan snapshot directory"),
    output_dir: Path | None = typer.Option(None, help="Optional directory to write decision_diff.csv & decision_parity.json"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Independent-process replay of a frozen scan snapshot -> diff -> write back to shadow_ledger.db (P0-3 / T35)."""
    from quant_system.live.shadow_runner import replay_frozen_window_snapshot

    cfg = load_config(config_path)
    data_dir = Path(cfg.system.data_dir)
    shadow_db = data_dir / "shadow_ledger.db"
    res = replay_frozen_window_snapshot(
        snapshot_dir=snapshot_dir,
        shadow_db_path=shadow_db,
        ledger_db_path=data_dir / "ledger.db",
        output_dir=output_dir,
    )
    console.print_json(data=res)
    if not res.get("verified"):
        raise typer.Exit(code=1)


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
        None, help="Optional drill type to register (PLANNED_RESTART or ISOLATED_DISCONNECT)"
    ),
    drill_notes: str = typer.Option("", help="Audit notes when registering a drill"),
    fault_started_at: str | None = typer.Option(None, help="UTC ISO timestamp when injected fault started"),
    detected_at: str | None = typer.Option(None, help="UTC ISO timestamp when fault was detected"),
    recovered_at: str | None = typer.Option(None, help="UTC ISO timestamp when recovery completed"),
    backfill_job_id: str | None = typer.Option(None, help="Linked scan/backfill job_id"),
    orders_emitted: int | None = typer.Option(None, help="Order count emitted during drill (must be 0)"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Strictly read-only sync of completed scan_jobs into isolated shadow_ledger.db (T15 + T19)."""
    from quant_system.live.shadow_runner import ShadowObservationStore, make_batch_id

    cfg = load_config(config_path)
    data_dir = Path(cfg.system.data_dir)
    enabled_m = sorted(m.value for m, mc in cfg.markets.items() if mc.enabled)
    disabled_m = sorted(m.value for m, mc in cfg.markets.items() if not mc.enabled)
    batch_id = make_batch_id(cfg.system.environment, cfg.framework.rule_version, cfg.config_hash())
    shadow = ShadowObservationStore(data_dir / "shadow_ledger.db")
    sync_res = shadow.sync_from_ledger_readonly(
        data_dir / "ledger.db",
        environment=cfg.system.environment,
        active_rule_version=cfg.framework.rule_version,
        active_config_hash=cfg.config_hash(),
    )
    # P0-3: Auto-verify frozen snapshots for completed active-batch windows right after sync
    parity_verify = shadow.verify_pending_snapshots(
        snapshot_root=data_dir / "shadow_snapshots",
        batch_id=batch_id,
        enabled_markets=enabled_m,
        ledger_db_path=data_dir / "ledger.db",
        output_root=Path(cfg.system.reports_dir) / "integration" / "shadow_parity",
    )
    drill_res = None
    if record_drill:
        drill_res = shadow.record_drill(
            record_drill,
            passed=True,
            notes=drill_notes,
            batch_id=batch_id,
            fault_started_at=fault_started_at,
            detected_at=detected_at,
            recovered_at=recovered_at,
            backfill_job_id=backfill_job_id,
            orders_emitted=orders_emitted,
        )
    report = shadow.build_daily_report(
        enabled_markets=enabled_m,
        disabled_markets=disabled_m,
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        batch_id=batch_id,
    )
    console.print_json(data={"sync": sync_res, "parity_verification": parity_verify, "drill": drill_res, "report": report})


@app.command("readiness-report")
def readiness_report_cmd(
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
    evidence_dir: Path | None = typer.Option(None, help="Optional evidence directory override"),
) -> None:
    """Print strictly read-only M5/T18 staged readiness report (never creates DBs, alters config, or enables trading)."""
    import os
    from quant_system.ops.readiness_report import build_readiness_report_from_disk

    cfg = load_config(config_path)
    report = build_readiness_report_from_disk(
        cfg,
        data_dir=Path(cfg.system.data_dir),
        reports_dir=Path(cfg.system.reports_dir),
        evidence_dir=evidence_dir,
        deployment_commit=os.environ.get("DEPLOYMENT_COMMIT", "local"),
    )
    console.print_json(data=report)


@app.command("forward-review")
def forward_review_cmd(
    output_md: Path | None = typer.Option(None, help="Optional path to write forward_review.md"),
    evidence_dir: Path | None = typer.Option(None, help="Optional evidence directory override"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Generate strictly read-only T28 per-market forward observation review report."""
    import os
    from quant_system.ops.forward_review import render_forward_review_markdown

    cfg = load_config(config_path)
    md, payload = render_forward_review_markdown(
        cfg,
        data_dir=Path(cfg.system.data_dir),
        reports_dir=Path(cfg.system.reports_dir),
        evidence_dir=evidence_dir,
        deployment_commit=os.environ.get("DEPLOYMENT_COMMIT", "local"),
    )
    if output_md is not None:
        output_md.parent.mkdir(parents=True, exist_ok=True)
        output_md.write_text(md, encoding="utf-8")
    console.print(md)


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
