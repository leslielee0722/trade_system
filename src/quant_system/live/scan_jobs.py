"""Persistent scan job orchestration, lease exclusivity, startup recovery & release drain (T01 / T02).

Single authoritative entry point shared by:
- Scheduled interval / post-close scans
- Manual API / CLI scans
- Startup missed & interrupted window recovery (STRICTLY read-only / zero order execution)
- Release switch drain & post-switch handoff
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import socket
import time
from typing import Any

import pandas as pd

from quant_system.core.config import AppConfig
from quant_system.core.models import Market, Timeframe
from quant_system.data.store import DataWarehouse
from quant_system.data.contract_catalog import us_session_review
from quant_system.live.ledger import (
    PortfolioLedger,
    ScanDrainActiveError,
    ScanLeaseBusyError,
    ScanLeaseLostError,
)
from quant_system.live.market_clock import try_latest_bar
from quant_system.live.scanner import (
    SCAN_STATUS_NOT_EVALUATED,
    LiveSignalScanner,
)

logger = logging.getLogger(__name__)


def _default_clock() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def _ts_to_iso(ts: pd.Timestamp) -> str:
    utc = ts.tz_convert("UTC") if ts.tzinfo else ts.tz_localize("UTC")
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def _target_close_str(bar_ts: pd.Timestamp, tf: Timeframe) -> str:
    return str(bar_ts.date()) if tf == Timeframe.D1 else bar_ts.isoformat()


class ScanJobCoordinator:
    """Coordinates persistent, crash-recoverable, lease-fenced multi-market scans."""

    def __init__(
        self,
        config: AppConfig,
        warehouse: DataWarehouse,
        ledger: PortfolioLedger,
        scanner: LiveSignalScanner,
        *,
        clock: Callable[[], pd.Timestamp] | None = None,
        worker_id: str | None = None,
        lease_ttl_seconds: int = 300,
        max_retries: int = 3,
    ) -> None:
        self.config = config
        self.warehouse = warehouse
        self.ledger = ledger
        self.scanner = scanner
        self.clock = clock or _default_clock
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self.lease_ttl_seconds = max(5, int(lease_ttl_seconds))
        self.max_retries = max(1, int(max_retries))

    def _exec_tf(self, market: Market) -> Timeframe:
        raw = self.config.framework.execution_timeframes.get(market.value, "1D").upper()
        return Timeframe.H4 if raw == "4H" else Timeframe.D1

    def expected_windows_with_status(
        self, as_of: pd.Timestamp | None = None
    ) -> tuple[dict[Market, tuple[pd.Timestamp, str]], dict[str, dict[str, Any]]]:
        """Resolve per-market expected windows while isolating single-market CalendarCoverageError.

        If one market's verified exchange calendar expires (e.g. A_SHARE XSHG on 2027-01-01),
        ONLY that market is paused (`PAUSED_CALENDAR_UNAVAILABLE`); other markets (e.g. BTC)
        continue normal scanning without falling back to generic weekdays.
        """
        now_ts = self.clock() if as_of is None else as_of
        now_utc = now_ts.tz_convert("UTC") if now_ts.tzinfo else now_ts.tz_localize("UTC")
        out: dict[Market, tuple[pd.Timestamp, str]] = {}
        paused: dict[str, dict[str, Any]] = {}
        for m, mc in self.config.markets.items():
            if not mc.enabled:
                continue
            tf = self._exec_tf(m)
            bar_ts, cal_err = try_latest_bar(m, tf, now_utc)
            if cal_err is not None or bar_ts is None:
                paused[m.value] = {
                    "market": m.value,
                    "status": "PAUSED_CALENDAR_UNAVAILABLE",
                    "calendar_covered": False,
                    "last_trusted_date": cal_err.last_trusted_date if cal_err else None,
                    "reason": str(cal_err) if cal_err else f"{m.value} 交易日历不可用",
                }
                continue
            out[m] = (bar_ts, _target_close_str(bar_ts, tf))
        return out, paused

    def expected_windows(self, as_of: pd.Timestamp | None = None) -> dict[Market, tuple[pd.Timestamp, str]]:
        windows, _ = self.expected_windows_with_status(as_of)
        return windows

    def coverage_summary(self, as_of: pd.Timestamp | None = None) -> dict[str, Any]:
        windows, paused_cal = self.expected_windows_with_status(as_of)
        expected = {m.value: close_str for m, (_ts, close_str) in windows.items()}
        summary = self.ledger.get_scan_coverage_summary(expected_by_market=expected)
        summary["paused_calendar_markets"] = paused_cal
        if paused_cal:
            mkts = summary.setdefault("markets", {})
            for m_str, info in paused_cal.items():
                mkts[m_str] = {
                    **mkts.get(m_str, {}),
                    "status": "PAUSED_CALENDAR_UNAVAILABLE",
                    "calendar_covered": False,
                    "last_trusted_date": info.get("last_trusted_date"),
                    "reason": info.get("reason"),
                    "is_complete_coverage": False,
                }
        return summary

    def run_scan(
        self,
        *,
        trigger_type: str = "MANUAL",
        refresh: bool = False,
        lookback_days: int = 360,
        push_webhooks: bool = False,
        markets: list[Market] | None = None,
        recovery_only: bool = False,
        as_of: pd.Timestamp | None = None,
        allow_rerun_completed: bool = True,
    ) -> dict[str, Any]:
        """Claim per-market leases, execute scan with heartbeats, and commit coverage atomically."""
        now_ts = self.clock() if as_of is None else as_of
        now_utc = now_ts.tz_convert("UTC") if now_ts.tzinfo else now_ts.tz_localize("UTC")
        now_iso = _ts_to_iso(now_utc)
        windows, paused_cal = self.expected_windows_with_status(now_utc)
        selected_markets = [
            m for m in sorted(windows.keys(), key=lambda x: x.value) if markets is None or m in markets
        ]
        affected_paused = {
            m_str: info
            for m_str, info in paused_cal.items()
            if markets is None or Market(m_str) in markets
        }
        for m_str, info in affected_paused.items():
            logger.warning("Paused scan for %s due to exchange calendar coverage: %s", m_str, info["reason"])
            self.ledger.record_alert(
                market=m_str,
                symbol=self.config.markets[Market(m_str)].benchmark or m_str,
                alert_type="CALENDAR_COVERAGE_EXCEEDED",
                severity="WARNING",
                title=f"交易所日历覆盖已到期，仅暂停 {m_str} 扫描",
                message=f"{info['reason']}。系统已仅暂停 `{m_str}` 扫描（严禁用普通工作日替代），其余市场继续独立运行。",
                detail=info,
                dedup_key=f"CAL_EXCEEDED:{m_str}:{now_utc.strftime('%Y-%m-%d')}",
            )

        cfg_hash = self.config.config_hash()
        rule_version = self.config.framework.rule_version
        claims: dict[Market, dict[str, Any]] = {}
        frozen_universes: dict[Market, list[str]] = {}
        skipped_markets: list[str] = []
        session_reviews: set[Market] = set()

        for m in selected_markets:
            _bar_ts, target_close = windows[m]
            if (
                m == Market.US_STOCK
                and self._exec_tf(m) == Timeframe.D1
                and us_session_review(target_close, now_utc)
            ):
                session_reviews.add(m)
            allow_uni_transition = False
            if m == Market.A_SHARE and self.config.markets[m].universe.dynamic_full_market:
                try:
                    allow_uni_transition = bool(
                        self.scanner.a_share_universe.check_target_date_readiness(target_close).get("ready", False)
                    )
                except Exception:
                    allow_uni_transition = False
            claim = self.ledger.claim_scan_job(
                market=m.value,
                target_close_date=target_close,
                scheduled_at=now_iso,
                rule_version=rule_version,
                config_hash=cfg_hash,
                trigger_type="SESSION_REVIEW" if m in session_reviews and not recovery_only else trigger_type,
                lease_owner=self.worker_id,
                now_iso=now_iso,
                lease_ttl_seconds=self.lease_ttl_seconds,
                recovery_only=recovery_only or m in session_reviews,
                max_retries=self.max_retries,
                universe_known=False,
                universe_symbols=None,
                allow_rerun_completed=allow_rerun_completed,
                allow_universe_refresh_transition=allow_uni_transition,
            )
            if claim is None:
                skipped_markets.append(m.value)
                continue
            claims[m] = claim
            if claim.get("frozen_symbols"):
                frozen_universes[m] = list(claim["frozen_symbols"])

        if not claims:
            return {
                "scanned_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                "recovery_only": recovery_only,
                "trigger_type": trigger_type,
                "skipped_markets": skipped_markets,
                "paused_calendar_markets": affected_paused,
                "job_ids": {},
                "attempt_ids": {},
                "regimes": {},
                "entry_signals": [],
                "watchlist": [],
                "data_gaps": [info["reason"] for info in affected_paused.values()],
                "market_coverage": {m_str: info for m_str, info in affected_paused.items()},
                "position_monitors": [],
                "new_alerts_count": 0,
                "accounts": self.ledger.get_market_accounts(),
            }

        def _heartbeat() -> None:
            hb_iso = _ts_to_iso(self.clock() if as_of is None else now_utc)
            for cl in claims.values():
                self.ledger.heartbeat_scan_attempt(
                    job_id=cl["job_id"],
                    attempt_id=cl["attempt_id"],
                    lease_token=cl["lease_token"],
                    now_iso=hb_iso,
                    lease_ttl_seconds=self.lease_ttl_seconds,
                )

        try:
            result = self.scanner.scan_all(
                refresh=refresh,
                lookback_days=lookback_days,
                push_webhooks=(push_webhooks and not recovery_only),
                as_of=now_utc,
                markets=list(claims.keys()),
                recovery_only=recovery_only,
                frozen_universes=frozen_universes or None,
                heartbeat_cb=_heartbeat,
            )
        except ScanLeaseLostError:
            raise
        except Exception as exc:
            err_iso = _ts_to_iso(self.clock() if as_of is None else now_utc)
            for m, cl in claims.items():
                frozen = cl.get("frozen_symbols")
                not_eval = (
                    [
                        {
                            "symbol": s,
                            "status": SCAN_STATUS_NOT_EVALUATED,
                            "bar_count": 0,
                            "last_bar_date": None,
                            "detail": f"扫描异常中断: {type(exc).__name__}",
                            "rank_index": None,
                            "signal": None,
                        }
                        for s in frozen
                    ]
                    if frozen
                    else []
                )
                try:
                    self.ledger.commit_scan_attempt(
                        job_id=cl["job_id"],
                        attempt_id=cl["attempt_id"],
                        lease_token=cl["lease_token"],
                        now_iso=err_iso,
                        status="FAILED",
                        end_reason=f"{type(exc).__name__}: {str(exc)[:160]}",
                        universe_known=bool(frozen),
                        universe_symbols=frozen,
                        symbol_results=not_eval,
                        is_complete_coverage=False,
                        summary={"error": type(exc).__name__},
                    )
                except ScanLeaseLostError:
                    pass
            raise

        commit_iso = _ts_to_iso(self.clock() if as_of is None else now_utc)
        job_ids: dict[str, str] = {}
        attempt_ids: dict[str, str] = {}
        persisted_jobs: dict[str, dict[str, Any]] = {}

        for m, cl in claims.items():
            cov = result.get("market_coverage", {}).get(m.value, {})
            uni_known = bool(cov.get("universe_known", False))
            uni_syms = cov.get("universe_symbols")
            uni_refresh_ready = bool(cov.get("universe_refresh_ready", True))
            uni_refresh_reason = str(cov.get("universe_refresh_reason") or "OK")
            clock_ok = bool(cov.get("clock_consistent", True))
            clock_status = str(((cov.get("contract_source_audit") or {}).get("clock") or {}).get("clock_status") or "OK")
            sym_results = list(cov.get("symbol_results", []))
            is_complete = bool(cov.get("is_complete_coverage", False)) and uni_refresh_ready and clock_ok
            status_counts = dict(cov.get("status_counts", {}))
            fault_cnt = int(cov.get("fault_count", 0))
            if m in session_reviews and (
                not (cov.get("contract_source_audit") or {}).get("review_only")
                or any(
                    r.get("status") == "SIGNAL_APPROVED" or (r.get("signal") or {}).get("approved")
                    for r in sym_results
                )
            ):
                is_complete = False
                final_status = "DEGRADED"
                end_reason = "SESSION_REVIEW_NOT_VERIFIED"
            elif not uni_known:
                final_status = "DEGRADED"
                end_reason = "UNIVERSE_LOAD_FAILED"
                is_complete = False
            elif not uni_refresh_ready:
                final_status = "DEGRADED"
                end_reason = uni_refresh_reason
                is_complete = False
            elif not clock_ok:
                final_status = "DEGRADED"
                end_reason = f"CONTRACT_CLOCK_UNALIGNED:{clock_status}"
                is_complete = False
            elif is_complete:
                final_status = "COMPLETED"
                end_reason = (
                    "SESSION_REVIEW_ONLY"
                    if m in session_reviews
                    else ("OK_RECOVERY" if recovery_only else "OK")
                )
            else:
                final_status = "DEGRADED"
                end_reason = f"DATA_GAPS:{fault_cnt}"

            summary = {
                "trigger_type": trigger_type,
                "recovery_only": recovery_only or m in session_reviews,
                "session_review": (cov.get("contract_source_audit") if m in session_reviews else None),
                "benchmark_fresh": bool(cov.get("benchmark_fresh", False)),
                "universe_refresh_ready": uni_refresh_ready,
                "universe_refresh_reason": uni_refresh_reason,
                "universe_trade_date": cov.get("universe_trade_date"),
                "status_counts": status_counts,
                "fault_count": fault_cnt,
                "signals_total": sum(
                    1 for s in result.get("entry_signals", []) if s.get("market") == m.value
                ),
                "signals_approved": sum(
                    1
                    for s in result.get("entry_signals", [])
                    if s.get("market") == m.value and s.get("approved")
                ),
            }
            if cl.get("universe_repair_diff"):
                summary["universe_repair_diff"] = cl["universe_repair_diff"]
            job_rec = self.ledger.commit_scan_attempt(
                job_id=cl["job_id"],
                attempt_id=cl["attempt_id"],
                lease_token=cl["lease_token"],
                now_iso=commit_iso,
                status=final_status,
                end_reason=end_reason,
                universe_known=uni_known,
                universe_symbols=uni_syms,
                symbol_results=sym_results,
                is_complete_coverage=is_complete,
                summary=summary,
                universe_refresh_ready=uni_refresh_ready,
            )
            job_ids[m.value] = cl["job_id"]
            attempt_ids[m.value] = cl["attempt_id"]
            persisted_jobs[m.value] = job_rec

        result["trigger_type"] = trigger_type
        result["recovery_only"] = recovery_only
        result["job_ids"] = job_ids
        result["attempt_ids"] = attempt_ids
        result["persisted_jobs"] = persisted_jobs
        result["skipped_markets"] = skipped_markets
        result["paused_calendar_markets"] = affected_paused
        if affected_paused:
            result.setdefault("market_coverage", {}).update(affected_paused)

        # P0-1 / P0-3: Immutably freeze FULL universe inputs + REAL committed scanner decisions
        # (STRICTLY NEVER re-generating observed decisions via decide_bar_portfolio!) so an
        # independent process (`qsys shadow-verify`) can replay and catch any real divergence.
        parity_snapshots: dict[str, str] = {}
        try:
            from quant_system.live.shadow_runner import ShadowObservationStore, save_frozen_window_snapshot
            from quant_system.strategies.decision_kernel import build_observed_decisions_from_scan

            p_ctx = result.get("parity_context") or {}
            snap_root = Path(self.config.system.data_dir) / "shadow_snapshots"
            shadow_db = Path(self.config.system.data_dir) / "shadow_ledger.db"
            for m, job_rec in persisted_jobs.items():
                if job_rec.get("status") != "COMPLETED" or not job_rec.get("is_complete_coverage"):
                    continue
                m_enum = Market(m)
                if m_enum in session_reviews:
                    continue  # A historical review is not a new decision or a parity observation.
                target_close = str(job_rec["target_close_date"])
                m_cfg = self.config.markets[m_enum]
                cov = result.get("market_coverage", {}).get(m, {})
                sym_results = list(cov.get("symbol_results", []))
                if not sym_results:
                    continue
                # Freeze the FULL committed universe (including dynamic A-share pool), zero network calls!
                snap_syms = list(
                    dict.fromkeys(
                        [str(s) for s in (cov.get("universe_symbols") or [])]
                        + [str(r["symbol"]) for r in sym_results]
                    )
                )
                end_dt = pd.Timestamp(target_close)
                start_dt = end_dt - pd.Timedelta(days=360)
                from quant_system.core.models import is_okx_swap_market
                from quant_system.data.contract_catalog import (
                    is_proxy_bar_source,
                    summarize_visible_bars_contract_purity,
                )
                from quant_system.live.discipline import bar_closes

                vis_bars: dict[str, pd.DataFrame] = {}
                for sym in snap_syms:
                    p_path = self.warehouse._parquet_path(m_enum, sym, Timeframe.D1)
                    if p_path.exists():
                        try:
                            df_s = self.warehouse.cached_ohlcv(m_enum, sym, Timeframe.D1)
                            if not df_s.empty and is_okx_swap_market(m_enum) and "bar_source" in df_s.columns:
                                df_s = df_s.loc[~df_s["bar_source"].map(is_proxy_bar_source)]
                            if not df_s.empty:
                                df_s = df_s.loc[bar_closes(df_s, m_enum, Timeframe.D1) <= now_utc]
                            df_s = df_s.loc[(df_s.index >= start_dt) & (df_s.index <= end_dt)]
                            vis_bars[sym] = df_s
                        except Exception:
                            vis_bars[sym] = pd.DataFrame(columns=["open", "high", "low", "close", "volume", "turnover"])
                    else:
                        vis_bars[sym] = pd.DataFrame(columns=["open", "high", "low", "close", "volume", "turnover"])
                bm_df = None
                if m_cfg.benchmark:
                    bm_path = self.warehouse._parquet_path(m_enum, m_cfg.benchmark, Timeframe.D1)
                    if bm_path.exists():
                        b0 = self.warehouse.cached_ohlcv(m_enum, m_cfg.benchmark, Timeframe.D1)
                        if not b0.empty and is_okx_swap_market(m_enum) and "bar_source" in b0.columns:
                            b0 = b0.loc[~b0["bar_source"].map(is_proxy_bar_source)]
                        if not b0.empty:
                            b0 = b0.loc[bar_closes(b0, m_enum, Timeframe.D1) <= now_utc]
                        bm_df = b0.loc[(b0.index >= start_dt) & (b0.index <= end_dt)]
                contract_purity = summarize_visible_bars_contract_purity(
                    m_enum,
                    vis_bars,
                    target_close_date=target_close,
                    as_of_utc=now_utc,
                )
                if not contract_purity["contract_pure"] or not contract_purity["clock_consistent"]:
                    continue
                if vis_bars:
                    g_eq = float(p_ctx.get("global_equity_base", 500000.0))
                    f_cash = float((p_ctx.get("free_cash_by_market") or {}).get(m, m_cfg.initial_capital))
                    m_eq_ccy = (p_ctx.get("market_equity_by_market") or {}).get(m)
                    o_syms = set((p_ctx.get("open_symbols_by_market") or {}).get(m, []))
                    o_risk = (
                        float((p_ctx.get("market_open_risk_base") or {}).get(m, 0.0))
                        if self.config.framework.per_market_independent_sizing
                        else float(p_ctx.get("open_risk_base", 0.0))
                    )
                    g_dd = float(p_ctx.get("global_dd_ratio", 0.0))
                    m_dd = float((p_ctx.get("market_dd_ratios") or {}).get(m, 0.0))
                    sm_act = bool(p_ctx.get("safe_mode_active", False))
                    ks_act = bool(p_ctx.get("kill_switch_active", False))
                    mh_act = bool((p_ctx.get("market_halts_active") or {}).get(m, False))
                    obs_decs = build_observed_decisions_from_scan(
                        config=self.config,
                        market=m_enum,
                        target_close_date=target_close,
                        symbol_results=sym_results,
                    )
                    target_batch = ShadowObservationStore.resolve_target_batch_for_window_readonly(
                        shadow_db,
                        environment=self.config.system.environment,
                        rule_version=self.config.framework.rule_version,
                        config_hash=self.config.config_hash(),
                        market=m_enum,
                        target_close_date=target_close,
                    )
                    # P0-2 (F23): ALWAYS bind universe_manifest directly to THIS attempt's actual scanned symbols
                    # and attempt_id; never attach an independent post-refresh disk manifest that could diverge!
                    src_man = cov.get("universe_source_manifest") or {}
                    uni_manifest: dict[str, Any] = {
                        "market": m_enum.value,
                        "target_close_date": target_close,
                        "job_id": str(job_ids.get(m, "")),
                        "attempt_id": str(attempt_ids.get(m, "")),
                        "dynamic_full_market": bool(m_cfg.universe.dynamic_full_market),
                        "static_symbols": sorted(set(str(s) for s in m_cfg.universe.all_symbols)),
                        "scanned_symbols": sorted(set(snap_syms)),
                        "universe_count": len(set(snap_syms)),
                        "universe_snapshot_hash": str(job_rec.get("universe_snapshot_hash") or ""),
                        "universe_refresh_ready": bool(cov.get("universe_refresh_ready", True)),
                        "universe_trade_date": cov.get("universe_trade_date") or target_close,
                        "contract_source_audit": {
                            **(cov.get("contract_source_audit") or {}),
                            "frozen_bars_purity": contract_purity,
                        },
                    }
                    if src_man:
                        uni_manifest["source_manifest_trade_date"] = src_man.get("trade_date")
                        uni_manifest["source_raw_sha256"] = cov.get("universe_raw_sha256") or src_man.get("raw_sha256")
                        uni_manifest["source_eligible_sha256"] = cov.get("universe_eligible_sha256") or src_man.get("eligible_sha256")
                        uni_manifest["source_rules"] = src_man.get("rules")
                        uni_manifest["source_filter_stats"] = src_man.get("filter_stats")
                        uni_manifest["source_upstream_integrity"] = src_man.get("upstream_integrity")
                    uni_diff = (claims.get(m_enum) or {}).get("universe_repair_diff") or (
                        (job_rec.get("summary") or {}).get("universe_diff")
                    )
                    snap_path = save_frozen_window_snapshot(
                        snapshot_root=snap_root,
                        config=self.config,
                        market=m_enum,
                        target_close_date=target_close,
                        visible_bars=vis_bars,
                        benchmark_bars=bm_df,
                        observed_decisions=obs_decs,
                        global_equity_base=g_eq,
                        free_cash_ccy=f_cash,
                        open_symbols=o_syms,
                        open_risk_base=o_risk,
                        global_dd_ratio=g_dd,
                        market_dd_ratio=m_dd,
                        recovery_only=recovery_only,
                        market_equity_ccy=float(m_eq_ccy) if m_eq_ccy is not None else None,
                        safe_mode_active=sm_act,
                        kill_switch_active=ks_act,
                        market_halt_active=mh_act,
                        job_id=str(job_ids.get(m, "")),
                        attempt_id=str(attempt_ids.get(m, "")),
                        universe_snapshot_hash=str(job_rec.get("universe_snapshot_hash") or ""),
                        expected_symbol_count=len(sym_results),
                        observed_source="LIVE_SCANNER_COMMITTED",
                        batch_id=target_batch,
                        universe_manifest=uni_manifest,
                        universe_diff=uni_diff,
                    )
                    parity_snapshots[m] = str(snap_path)
        except Exception as snap_exc:
            logger.warning("Frozen parity snapshot skipped: %s", snap_exc)
        result["parity_snapshots"] = parity_snapshots
        return result

    def recover_on_startup(
        self,
        *,
        refresh: bool = True,
        as_of: pd.Timestamp | None = None,
        push_webhooks: bool = False,
    ) -> dict[str, Any]:
        """Detect expired/interrupted/missed scan windows and run zero-order recovery backfill."""
        auto_rec = self.ledger.get_auto_recovery_config()
        if not auto_rec.get("enabled", True):
            return {"status": "DISABLED", "reason": auto_rec.get("reason", ""), "recovered_markets": []}

        drain = self.ledger.get_scan_drain()
        if drain.get("active"):
            return {"status": "DRAIN_ACTIVE", "reason": drain.get("reason", ""), "recovered_markets": []}

        now_ts = self.clock() if as_of is None else as_of
        now_utc = now_ts.tz_convert("UTC") if now_ts.tzinfo else now_ts.tz_localize("UTC")
        now_iso = _ts_to_iso(now_utc)

        interrupted = self.ledger.interrupt_stale_scan_jobs(
            now_iso=now_iso,
            reason="LEASE_EXPIRED_ON_STARTUP",
            force_all_running=False,
        )

        windows, paused_cal = self.expected_windows_with_status(now_utc)
        cur_cfg_hash = self.config.config_hash()
        cur_rule_ver = self.config.framework.rule_version
        needed: list[Market] = []
        version_superseded: set[Market] = set()
        exhausted: list[str] = []
        for m, (_bar_ts, close_str) in sorted(windows.items(), key=lambda x: x[0].value):
            existing = self.ledger.list_scan_jobs(market=m.value, limit=5)
            match = next((j for j in existing if j["target_close_date"] == close_str), None)
            if match is None:
                needed.append(m)
            elif match["status"] == "RUNNING":
                # Active healthy lease held by another process
                continue
            elif (
                match.get("config_hash") != cur_cfg_hash
                or match.get("rule_version") != cur_rule_ver
            ):
                # P0-1: Existing window belongs to an OLD config/rule version -> recover under current version!
                needed.append(m)
                version_superseded.add(m)
            elif match["status"] == "COMPLETED" and match["is_complete_coverage"]:
                continue
            elif int(match.get("recovery_attempts") or 0) >= min(int(match.get("max_retries") or self.max_retries), self.max_retries):
                exhausted.append(m.value)
                self.ledger.record_alert(
                    market=m.value,
                    symbol=self.config.markets[m].benchmark or m.value,
                    alert_type="SCAN_RECOVERY_EXHAUSTED",
                    severity="WARNING",
                    title=f"扫描补扫达到重试上限 | {m.value} ({close_str})",
                    message=f"窗口 `{close_str}` 补扫已达最大重试次数，仍存在缺口，保留人工复核。",
                    detail={"market": m.value, "target_close_date": close_str, "job_id": match["job_id"]},
                    dedup_key=f"SCAN_EXHAUSTED:{m.value}:{close_str}",
                )
            else:
                needed.append(m)

        if not needed:
            return {
                "status": "NO_RECOVERY_NEEDED",
                "interrupted_reclaimed": interrupted,
                "recovered_markets": [],
                "exhausted_markets": exhausted,
                "paused_calendar_markets": paused_cal,
            }

        try:
            scan_res = self.run_scan(
                trigger_type="RECOVERY",
                refresh=refresh,
                push_webhooks=False,
                markets=needed,
                recovery_only=True,
                as_of=now_utc,
                allow_rerun_completed=bool(version_superseded),
            )
            return {
                "status": "RECOVERED",
                "interrupted_reclaimed": interrupted,
                "recovered_markets": [m.value for m in needed],
                "version_superseded_markets": [m.value for m in sorted(version_superseded, key=lambda x: x.value)],
                "exhausted_markets": exhausted,
                "paused_calendar_markets": paused_cal,
                "job_ids": scan_res.get("job_ids", {}),
                "approved_orders": sum(1 for s in scan_res.get("entry_signals", []) if s.get("approved")),
                "scan_result": scan_res,
            }
        except (ScanLeaseBusyError, ScanDrainActiveError) as exc:
            return {
                "status": "SKIPPED_CONTENTION",
                "reason": str(exc),
                "interrupted_reclaimed": interrupted,
                "recovered_markets": [],
                "exhausted_markets": exhausted,
            }

    def start_release_drain(
        self,
        *,
        reason: str = "RELEASE_SWITCH",
        wait_seconds: float = 30.0,
        poll_interval: float = 0.5,
    ) -> dict[str, Any]:
        """Pause new scan claims, wait for in-flight scans or explicitly mark INTERRUPTED.

        Protection monitoring (`ops.watch`) stays completely independent and uninterrupted.
        """
        now_iso = _ts_to_iso(self.clock())
        self.ledger.set_scan_drain(True, reason, now_iso=now_iso)
        deadline = time.monotonic() + max(0.0, float(wait_seconds))
        while True:
            running = self.ledger.list_scan_jobs(status="RUNNING", limit=20)
            if not running:
                return {"status": "DRAINED_CLEAN", "interrupted": [], "drain": self.ledger.get_scan_drain()}
            if time.monotonic() >= deadline:
                interrupted = self.ledger.interrupt_stale_scan_jobs(
                    now_iso=_ts_to_iso(self.clock()),
                    reason=f"INTERRUPTED_BY_{reason}",
                    force_all_running=True,
                )
                return {
                    "status": "DRAINED_WITH_INTERRUPT",
                    "interrupted": interrupted,
                    "drain": self.ledger.get_scan_drain(),
                }
            time.sleep(max(0.05, min(poll_interval, 1.0)))

    def finish_release_drain(self, *, trigger_recovery: bool = False, refresh: bool = True) -> dict[str, Any]:
        drain_res = self.ledger.set_scan_drain(False, "RELEASE_COMPLETE", now_iso=_ts_to_iso(self.clock()))
        if trigger_recovery:
            rec = self.recover_on_startup(refresh=refresh, push_webhooks=False)
            return {"drain": drain_res, "recovery": rec}
        return drain_res
