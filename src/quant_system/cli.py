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
        clear_out = coord.finish_release_drain(trigger_recovery=False, refresh=True)
        rec_job = None
        if trigger_recovery:
            from quant_system.live.worker import QuantBackgroundWorker

            rec_job = QuantBackgroundWorker(config_path=config_path).run_startup_recovery_job(
                trigger_source="CLI_RELEASE_CLEAR", drain_wait_seconds=0.0
            )
        res = {"status": "CLEARED", "result": clear_out, "recovery_job": rec_job, "coverage": coord.coverage_summary()}
    elif act == "recover":
        from quant_system.live.worker import QuantBackgroundWorker

        res = QuantBackgroundWorker(config_path=config_path).run_startup_recovery_job(
            trigger_source="CLI_RELEASE_RECOVER", drain_wait_seconds=0.0
        )
    elif act == "status":
        res = coord.coverage_summary()
    else:
        raise typer.BadParameter("action must be one of: start, clear, recover, status")
    console.print_json(data=res)


@app.command("audit-universe-diff")
def audit_universe_diff_cmd(
    attempt_a: str = typer.Option(..., help="Earlier scan attempt_id"),
    attempt_b: str = typer.Option(..., help="Later scan attempt_id"),
    output_dir: Path | None = typer.Option(None, help="Output directory for universe_diff.csv & inputs_manifest.json"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """P0-2 / T34: Strictly read-only forensic diff of candidate pools between two scan attempts."""
    from quant_system.data.a_share_universe import audit_scan_attempt_universe_diff

    cfg = load_config(config_path)
    data_dir = Path(cfg.system.data_dir)
    res = audit_scan_attempt_universe_diff(
        ledger_db_path=data_dir / "ledger.db",
        attempt_a_id=attempt_a,
        attempt_b_id=attempt_b,
        data_dir=data_dir,
        output_dir=output_dir,
    )
    console.print_json(data=res)


@app.command("contract-audit")
def contract_audit_cmd(
    venue: str = typer.Option("okx", help="Target OKX venue: 'okx' (live catalog) or 'demo' (simulated)"),
    as_of_utc: str | None = typer.Option(None, help="Optional UTC ISO evaluation timestamp"),
    output_path: Path | None = typer.Option(None, help="Optional JSON output file path"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """P0-2 / F28: Build read-only contract verification table for 60 US_STOCK + 8 COMMODITY + BTC swaps."""
    import json
    from quant_system.data.contract_catalog import build_contract_verification_table

    cfg = load_config(config_path)
    res = build_contract_verification_table(cfg, as_of_utc=as_of_utc, venue=venue)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
    console.print_json(data={k: v for k, v in res.items() if k != "contracts"})


@app.command("release-preflight")
def release_preflight_cmd(
    venue: str = typer.Option("okx", help="Target OKX venue: 'okx' or 'demo'"),
    as_of_utc: str | None = typer.Option(None, help="Optional UTC ISO evaluation timestamp"),
    output_path: Path | None = typer.Option(None, help="Optional JSON output file path"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """P0-3 / T38 / T43: Pre-release & G1 check across config_hash, enabled markets, data purity & batch lineage."""
    import json
    import os
    from quant_system.ops.release_preflight import evaluate_release_preflight

    cfg = load_config(config_path)
    deploy_commit = os.environ.get("DEPLOYMENT_COMMIT", "local")
    res = evaluate_release_preflight(cfg, deployment_commit=deploy_commit, as_of_utc=as_of_utc, venue=venue)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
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
    console.print_json(data=wd.inspect(enforce_block_on_stale_protection=enforce_block, record_operational_alerts=True))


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


@app.command("shadow-batch-start")
def shadow_batch_start_cmd(
    approved_at_utc: str | None = typer.Option(None, help="Explicit G1 approval UTC ISO timestamp (default: now UTC)"),
    evidence_dir: Path | None = typer.Option(None, help="Override controlled evidence directory"),
    batch_id: str | None = typer.Option(None, help="Optional custom formal batch ID"),
    notes: str = typer.Option("", help="Audit notes for formal batch initiation"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """P0-1 / T38 / T44: Anchor an independent FORMAL_SHADOW observation batch to verified G1 evidence."""
    import hashlib
    import os
    from datetime import datetime, timezone
    from quant_system.live.shadow_runner import ShadowObservationStore
    from quant_system.ops.evidence_loader import load_readiness_evidence
    from quant_system.ops.readiness_report import build_readiness_report_from_disk

    cfg = load_config(config_path)
    data_dir = Path(cfg.system.data_dir)
    reports_dir = Path(cfg.system.reports_dir)
    e_dir = evidence_dir if evidence_dir is not None else (reports_dir / "evidence")
    app_iso = approved_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    deploy_commit = os.environ.get("DEPLOYMENT_COMMIT", "local")

    # Verify G1 passes BEFORE creating formal batch!
    readiness = build_readiness_report_from_disk(
        cfg, data_dir=data_dir, reports_dir=reports_dir, evidence_dir=e_dir,
        deployment_commit=deploy_commit, as_of_utc=app_iso,
    )
    g1 = next((g for g in readiness["gates"] if g["gate"] == "ENTER_SHADOW"), None)
    if not g1 or g1["status"] != "PASSED":
        console.print_json(data={"error": "G1_NOT_PASSED", "gate1": g1})
        raise typer.Exit(code=1)

    ev_file = e_dir / "decision_parity.json"
    ev_sha = hashlib.sha256(ev_file.read_bytes()).hexdigest()
    ev_loaded = load_readiness_evidence(
        cfg, data_dir=data_dir, reports_dir=reports_dir, evidence_dir=e_dir,
        deployment_commit=deploy_commit, as_of_utc=app_iso,
    )
    ver_at = (ev_loaded.get("decision_evidence_expiry") or {}).get("verified_at_utc") or app_iso

    enabled_m = sorted(m.value for m, mc in cfg.markets.items() if mc.enabled)
    disabled_m = sorted(m.value for m, mc in cfg.markets.items() if not mc.enabled)
    shadow = ShadowObservationStore(data_dir / "shadow_ledger.db")
    batch = shadow.start_formal_batch(
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        enabled_markets=enabled_m,
        g1_approved_at_utc=app_iso,
        g1_evidence_sha256=ev_sha,
        g1_evidence_verified_at_utc=ver_at,
        deployment_commit=deploy_commit,
        timezone_name="UTC",
        batch_id=batch_id,
        notes=notes,
    )
    report = shadow.build_daily_report(
        enabled_markets=enabled_m,
        disabled_markets=disabled_m,
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        batch_id=batch["batch_id"],
        as_of_utc=app_iso,
    )
    console.print_json(data={"formal_batch": batch, "report": report})


@app.command("shadow-batch-renew")
def shadow_batch_renew_cmd(
    evidence_dir: Path | None = typer.Option(None, help="Override controlled evidence directory"),
    batch_id: str | None = typer.Option(None, help="Target formal batch ID (defaults to active formal batch)"),
    notes: str = typer.Option("", help="Renewal audit notes"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Explicit human-invoked renewal of G1 evidence BEFORE 30-day expiry (never auto-renews)."""
    import hashlib
    import os
    from datetime import datetime, timezone
    from quant_system.live.shadow_runner import ShadowObservationStore
    from quant_system.ops.evidence_loader import load_readiness_evidence

    cfg = load_config(config_path)
    data_dir = Path(cfg.system.data_dir)
    reports_dir = Path(cfg.system.reports_dir)
    e_dir = evidence_dir if evidence_dir is not None else (reports_dir / "evidence")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ev_loaded = load_readiness_evidence(
        cfg, data_dir=data_dir, reports_dir=reports_dir, evidence_dir=e_dir,
        deployment_commit=os.environ.get("DEPLOYMENT_COMMIT", "local"), as_of_utc=now_iso,
    )
    if not ev_loaded.get("decision_reproducible"):
        console.print_json(data={"error": "EVIDENCE_INVALID_OR_EXPIRED", "reason": ev_loaded.get("decision_reason")})
        raise typer.Exit(code=1)
    ev_file = e_dir / "decision_parity.json"
    ev_sha = hashlib.sha256(ev_file.read_bytes()).hexdigest()
    ver_at = (ev_loaded.get("decision_evidence_expiry") or {}).get("verified_at_utc") or now_iso
    shadow = ShadowObservationStore(data_dir / "shadow_ledger.db")
    target_bid = batch_id
    if not target_bid:
        fb = ShadowObservationStore.get_active_formal_batch_readonly(
            data_dir / "shadow_ledger.db",
            environment=cfg.system.environment,
            rule_version=cfg.framework.rule_version,
            config_hash=cfg.config_hash(),
        )
        if fb is None:
            console.print_json(data={"error": "NO_ACTIVE_FORMAL_BATCH"})
            raise typer.Exit(code=1)
        target_bid = str(fb["batch_id"])
    res = shadow.renew_formal_batch_evidence(
        batch_id=target_bid,
        new_evidence_sha256=ev_sha,
        new_evidence_verified_at_utc=ver_at,
        as_of_utc=now_iso,
        notes=notes,
    )
    console.print_json(data=res)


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
    batch_id: str | None = typer.Option(None, help="Optional explicit batch_id override"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Strictly read-only sync of completed scan_jobs into isolated shadow_ledger.db (T15 + T19 + P0-1)."""
    from quant_system.live.shadow_runner import ShadowObservationStore, make_batch_id

    cfg = load_config(config_path)
    data_dir = Path(cfg.system.data_dir)
    enabled_m = sorted(m.value for m, mc in cfg.markets.items() if mc.enabled)
    disabled_m = sorted(m.value for m, mc in cfg.markets.items() if not mc.enabled)
    ver_batch = make_batch_id(cfg.system.environment, cfg.framework.rule_version, cfg.config_hash())
    shadow = ShadowObservationStore(data_dir / "shadow_ledger.db")
    formal_b = ShadowObservationStore.get_active_formal_batch_readonly(
        data_dir / "shadow_ledger.db",
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
    )
    active_batch = batch_id or (str(formal_b["batch_id"]) if formal_b is not None else ver_batch)
    sync_res = shadow.sync_from_ledger_readonly(
        data_dir / "ledger.db",
        environment=cfg.system.environment,
        active_rule_version=cfg.framework.rule_version,
        active_config_hash=cfg.config_hash(),
    )
    # P0-3: Auto-verify frozen snapshots for completed active-batch windows right after sync
    parity_verify = shadow.verify_pending_snapshots(
        snapshot_root=data_dir / "shadow_snapshots",
        batch_id=active_batch,
        fallback_batch_id=ver_batch,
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
            batch_id=active_batch,
            fault_started_at=fault_started_at,
            detected_at=detected_at,
            recovered_at=recovered_at,
            backfill_job_id=backfill_job_id,
            orders_emitted=orders_emitted,
            ledger_db_path=data_dir / "ledger.db",
        )
    from quant_system.ops.evidence_loader import validate_controlled_g1_evidence

    g1_ev = validate_controlled_g1_evidence(cfg, reports_dir=Path(cfg.system.reports_dir))
    report = shadow.build_daily_report(
        enabled_markets=enabled_m,
        disabled_markets=disabled_m,
        environment=cfg.system.environment,
        rule_version=cfg.framework.rule_version,
        config_hash=cfg.config_hash(),
        batch_id=active_batch,
        ledger_db_path=data_dir / "ledger.db",
        expected_g1_evidence_sha256=g1_ev.get("sha256"),
        controlled_g1_evidence=g1_ev,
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
        port=int(port),
        reload=reload,
    )


@app.command("worker")
def worker_cmd(
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Start dedicated background worker (`quant-worker`) isolating protection watch, scans, WS & funding archival."""
    from quant_system.live.worker import QuantBackgroundWorker

    console.print("[bold green]Starting dedicated YC_Trading background worker...[/bold green]")
    QuantBackgroundWorker(config_path=config_path).serve_forever()


@app.command("worker-health")
def worker_health_cmd(
    max_age_seconds: float = typer.Option(120.0, help="Maximum allowed heartbeat age in seconds"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Exit 0 iff dedicated `quant-worker` heartbeat in `ledger.db` is RUNNING, fresh, config-matched, and job-healthy."""
    import os
    from quant_system.live.ledger import PortfolioLedger
    from quant_system.live.worker import read_worker_heartbeat

    cfg = load_config(config_path)
    ledger = PortfolioLedger(db_path=Path(cfg.system.data_dir) / "ledger.db", config=cfg)
    exp_commit = (os.environ.get("DEPLOYMENT_COMMIT") or "local").strip()
    hb = read_worker_heartbeat(
        ledger,
        max_age_seconds=max_age_seconds,
        expected_config_hash=cfg.config_hash(),
        expected_commit=exp_commit,
        expected_markets=cfg.enabled_markets_list(),
    )
    console.print_json(data=hb)
    if not hb.get("healthy"):
        raise typer.Exit(code=1)


@app.command("archive-funding")
def archive_funding_cmd(
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Incrementally archive signed OKX funding rates into `<data_dir>/okx_funding/*.parquet`."""
    from quant_system.data.funding_archiver import archive_funding_rates, configured_okx_inst_ids

    cfg = load_config(config_path)
    out_dir = Path(cfg.system.data_dir) / "okx_funding"
    res = archive_funding_rates(out_dir=out_dir, inst_ids=configured_okx_inst_ids(cfg))
    console.print_json(
        data={
            "archived_at_utc": res["archived_at_utc"],
            "contract_count": res["contract_count"],
            "archived_contracts": len(res["contracts"]),
            "errors": res["errors"],
        }
    )


@app.command("audit-natural-windows")
def audit_natural_windows_cmd(
    target_ashare_date: str | None = typer.Option(None, help="Target A-share close date (YYYY-MM-DD)"),
    output_path: Path | None = typer.Option(None, help="Optional JSON output path"),
    config_path: str | None = typer.Option(None, help="Path to custom YAML config"),
) -> None:
    """Read-only A-share post-close universe audit + isolated zero-diff replay of current-config snapshots."""
    from quant_system.ops.natural_window_audit import audit_natural_windows_and_ashare_refresh

    res = audit_natural_windows_and_ashare_refresh(
        config_path=config_path,
        target_ashare_date=target_ashare_date,
        out_path=output_path,
    )
    console.print_json(data=res)


if __name__ == "__main__":
    app()
