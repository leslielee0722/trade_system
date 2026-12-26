"""Contract Verification Registry & Source-Purity Audit for OKX Perpetual Swap Markets (P0-2 / F28 / T34 / T36).

Separates:
1. Reference Stock / Futures Proxy Prices (`yfinance:adjusted`, `yfinance:<FUT>`) -> strictly OFFLINE_PROXY_RESEARCH.
2. Execution Perpetual Swap Prices (`okx:swap` `1Dutc`, `confirm == '1'`) -> live/shadow contract scan & parity.
3. Dual Session Close Boundaries (`XNYS 16:00 America/New_York` vs `OKX SWAP 1Dutc 00:00 UTC`).
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from quant_system.core.asset_master import COMMODITY_SPECS, AssetMasterRegistry
from quant_system.core.config import AppConfig
from quant_system.core.models import Market, Timeframe, is_okx_swap_market

_PROXY_PREFIXES = (
    "yfinance:",
    "proxy:",
    "equity_proxy",
    "futures_proxy",
    "akshare:",
    "tencent:",
    "sina:",
)

_VERIFIED_SWAP_SOURCES = frozenset({"okx:swap", "ccxt:okx_swap"})


def is_proxy_bar_source(val: Any) -> bool:
    """Return True if `bar_source` identifies a cash-equity or continuous-futures proxy rather than OKX SWAP."""
    s = str(val).strip().lower()
    if not s:
        return False
    return s.startswith(_PROXY_PREFIXES)


def is_verified_okx_swap_source(val: Any) -> bool:
    """Return True iff `bar_source` explicitly confirms an OKX perpetual swap candle."""
    return str(val).strip().lower() in _VERIFIED_SWAP_SOURCES


def okx_1dutc_close_utc(bar_date: str | pd.Timestamp) -> pd.Timestamp:
    """Exact UTC timestamp when an OKX `1Dutc` candle for `bar_date` closes and confirms (`D + 1 day 00:00:00Z`)."""
    d = pd.Timestamp(bar_date).tz_localize(None).normalize()
    return pd.Timestamp(d, tz="UTC") + pd.Timedelta(days=1)


def evaluate_close_boundaries(
    market: Market,
    target_bar_date: str,
    as_of_utc: pd.Timestamp,
) -> dict[str, Any]:
    """Compare the configured market schedule close vs the OKX `1Dutc` contract close for `target_bar_date`."""
    from quant_system.live.market_clock import latest_bar, session_close_utc
    utc_now = as_of_utc.tz_convert("UTC") if as_of_utc.tzinfo else as_of_utc.tz_localize("UTC")
    swap_close = okx_1dutc_close_utc(target_bar_date)
    swap_confirmed = bool(utc_now >= swap_close)
    latest_1dutc_date = str((utc_now.floor("24h") - pd.Timedelta(hours=24)).date())

    if market == Market.US_STOCK:
        xnys_close: pd.Timestamp | None = None
        is_xnys_session = False
        try:
            xnys_close = session_close_utc(Market.US_STOCK, target_bar_date)
            is_xnys_session = True
        except Exception:
            xnys_close = None
            is_xnys_session = False
        xnys_closed = bool(xnys_close is not None and utc_now >= xnys_close)
        in_dual_gap = bool(xnys_closed and not swap_confirmed)
        # Note: on weekends/US holidays, latest_1dutc_date advances (24x7 swap) while XNYS stays on Friday.
        schedule_date = str(latest_bar(Market.US_STOCK, Timeframe.D1, utc_now).date())
        same_target_day = (
            is_xnys_session and target_bar_date == schedule_date == latest_1dutc_date and not in_dual_gap
        )
        return {
            "market": market.value,
            "target_bar_date": target_bar_date,
            "as_of_utc": utc_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "reference_schedule_clock": "XNYS_1600_America_New_York",
            "execution_contract_clock": "OKX_SWAP_1DUTC_0000Z",
            "reference_session_exists": is_xnys_session,
            "reference_close_utc": xnys_close.strftime("%Y-%m-%dT%H:%M:%SZ") if xnys_close is not None else None,
            "reference_closed": xnys_closed,
            "okx_1dutc_close_utc": swap_close.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "okx_1dutc_confirmed": swap_confirmed,
            "latest_schedule_bar_date": schedule_date,
            "latest_okx_1dutc_bar_date": latest_1dutc_date,
            "in_dual_boundary_gap": in_dual_gap,
            "clock_consistent": bool(swap_confirmed and same_target_day),
            "clock_status": (
                "DUAL_CLOCK_PENDING_OKX_1DUTC_CLOSE"
                if in_dual_gap
                else (
                    "NON_TRADING_DAY_DIVERGENCE_XNYS_VS_24X7_SWAP"
                    if not same_target_day
                    else "ALIGNED_POST_UTC_CLOSE"
                )
            ),
        }

    return {
        "market": market.value,
        "target_bar_date": target_bar_date,
        "as_of_utc": utc_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reference_schedule_clock": "OKX_SWAP_1DUTC_0000Z",
        "execution_contract_clock": "OKX_SWAP_1DUTC_0000Z",
        "reference_session_exists": True,
        "reference_close_utc": swap_close.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reference_closed": swap_confirmed,
        "okx_1dutc_close_utc": swap_close.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "okx_1dutc_confirmed": swap_confirmed,
        "latest_schedule_bar_date": latest_1dutc_date,
        "latest_okx_1dutc_bar_date": latest_1dutc_date,
        "in_dual_boundary_gap": False,
        "clock_consistent": swap_confirmed,
        "clock_status": "ALIGNED_24X7_UTC" if swap_confirmed else "PENDING_OKX_1DUTC_CLOSE",
    }


def executable_signal(signal: dict[str, Any], market: Market, tf: Timeframe) -> bool:
    """Require a shared, closed session for US daily execution.

    A reference-market bar can still be current for research after a 24/7
    contract has advanced. All order paths must additionally check the venue.
    """
    from quant_system.live.market_clock import current_signal

    if not current_signal(signal, market, tf):
        return False
    if market != Market.US_STOCK or tf != Timeframe.D1:
        return True
    try:
        target = str(pd.to_datetime(signal["signal_date"], utc=True).date())
        return bool(evaluate_close_boundaries(market, target, pd.Timestamp.now(tz="UTC"))["clock_consistent"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def us_session_review(target_date: str, now: pd.Timestamp) -> dict[str, Any] | None:
    """When 24/7 candles advance over a NYSE holiday, audit the last common close only.

    Keep both timestamps. A complete historical audit never licenses an entry or add-on.
    Missing calendar coverage and the cash-close-to-00:00 UTC gap are not holidays.
    """
    observed = evaluate_close_boundaries(Market.US_STOCK, target_date, now)
    if not (
        observed["reference_session_exists"]
        and observed["reference_closed"]
        and observed["okx_1dutc_confirmed"]
        and not observed["in_dual_boundary_gap"]
        and observed["latest_schedule_bar_date"] == target_date
        and observed["latest_okx_1dutc_bar_date"] > target_date
    ):
        return None
    closed = evaluate_close_boundaries(Market.US_STOCK, target_date, okx_1dutc_close_utc(target_date))
    if not closed["clock_consistent"]:
        return None
    return {"clock": closed, "execution_clock": observed, "review_only": True}


def _safe_sym_filename(symbol: str) -> str:
    return symbol.replace("/", "_").replace(".", "_").replace("^", "_") + ".parquet"


def build_contract_verification_table(
    cfg: AppConfig,
    *,
    data_dir: str | Path | None = None,
    as_of_utc: str | pd.Timestamp | None = None,
    venue: str = "okx",
) -> dict[str, Any]:
    """Build per-contract audit table for all configured OKX SWAP symbols (60 US_STOCK + 8 COMMODITY + 1 BTC).

    Strictly read-only: inspects local cached Parquet files without making network requests or writing to disk.
    """
    from quant_system.backtest.inputs import LISTED
    from quant_system.live.market_clock import latest_bar

    eff_dir = Path(data_dir) if data_dir is not None else Path(cfg.system.data_dir)
    if as_of_utc is None:
        utc_now = pd.Timestamp(datetime.now(timezone.utc))
    else:
        ts_in = pd.Timestamp(as_of_utc)
        utc_now = ts_in.tz_convert("UTC") if ts_in.tzinfo else ts_in.tz_localize("UTC")

    reg = AssetMasterRegistry(cfg)
    req_warmup = max(60, int(cfg.framework.direction_ma_period))
    latest_1dutc_ts = (utc_now.floor("24h") - pd.Timedelta(hours=24)).tz_localize(None)
    latest_1dutc_str = str(latest_1dutc_ts.date())

    rows: list[dict[str, Any]] = []
    market_summaries: dict[str, dict[str, Any]] = {}

    for m in (Market.US_STOCK, Market.COMMODITY, Market.BTC):
        mc = cfg.markets.get(m)
        if mc is None:
            continue
        syms = list(dict.fromkeys(([mc.benchmark] if mc.benchmark else []) + mc.universe.all_symbols))
        sched_target_ts = latest_bar(m, Timeframe.D1, utc_now)
        sched_target_str = str(sched_target_ts.date())
        clock_info = evaluate_close_boundaries(m, sched_target_str, utc_now)

        status_counts: dict[str, int] = {}
        blocking_reasons: list[str] = []
        ready_cnt = 0
        warmup_short_cnt = 0
        proxy_only_cnt = 0
        stale_or_gap_cnt = 0
        missing_cnt = 0
        unlisted_cnt = 0

        for sym in syms:
            spec = reg.get_by_symbol(m, sym)
            inst_id = spec.okx_swap_id if spec and spec.okx_swap_id else f"{sym.split('/')[0]}-USDT-SWAP"
            live_list = "2020-01-01" if m == Market.BTC else LISTED.get("okx", {}).get(sym)
            demo_list = "2020-01-01" if m == Market.BTC else LISTED.get("demo", {}).get(sym)
            venue_list = demo_list if venue == "demo" else live_list

            ref_src = (
                "yfinance:adjusted (XNYS cash equity, split/dividend back-adjusted)"
                if m == Market.US_STOCK
                else (
                    f"yfinance:{COMMODITY_SPECS.get(sym, {}).get('yfinance_ticker', 'FUT')} (continuous futures)"
                    if m == Market.COMMODITY
                    else "ccxt:spot_or_swap"
                )
            )
            tradable_window = (
                "OKX SWAP 24x7 UTC (underlying XNYS cash RTH 09:30-16:00 America/New_York)"
                if m == Market.US_STOCK
                else "OKX SWAP 24x7 UTC (1Dutc closes 00:00:00Z)"
            )
            fee_src = (
                f"CONFIG_SIMULATED_ASSUMPTION(commission={mc.commission_rate:.4f}, "
                f"slippage_bps={mc.slippage_bps}, funding_8h={mc.funding_rate_8h:.4f}, "
                f"maint_margin={mc.maintenance_margin_rate:.2f})"
            )

            pq_path = eff_dir / m.value.lower() / "1d" / _safe_sym_filename(sym)
            contract_bar_cnt = 0
            proxy_bar_cnt = 0
            unlabeled_bar_cnt = 0
            contract_first: str | None = None
            contract_last: str | None = None
            proxy_last: str | None = None
            latest_bar_date: str | None = None
            latest_bar_source = "MISSING"
            gap_dates: list[str] = []

            if pq_path.exists():
                try:
                    df = pd.read_parquet(pq_path)
                    if not isinstance(df.index, pd.DatetimeIndex):
                        if "timestamp" in df.columns:
                            df = df.set_index(pd.to_datetime(df["timestamp"]))
                        else:
                            df.index = pd.to_datetime(df.index)
                    if df.index.tz is not None:
                        df.index = df.index.tz_convert("UTC").tz_localize(None)
                    df = df[~df.index.duplicated(keep="last")].sort_index()

                    if not df.empty:
                        if "bar_source" in df.columns:
                            srcs = df["bar_source"].fillna("unknown").astype(str)
                            # Filter visible rows by each source's true completion boundary!
                            is_swap = srcs.map(is_verified_okx_swap_source)
                            is_prx = srcs.map(is_proxy_bar_source)

                            swap_df = df.loc[is_swap]
                            swap_df = swap_df.loc[
                                (swap_df.index.tz_localize("UTC") + pd.Timedelta(hours=24)) <= utc_now
                            ]
                            prx_df = df.loc[is_prx]
                            if not prx_df.empty and m == Market.US_STOCK:
                                prx_df = prx_df.loc[prx_df.index <= sched_target_ts]
                            unlbl_df = df.loc[~is_swap & ~is_prx]
                            unlbl_df = unlbl_df.loc[unlbl_df.index <= latest_1dutc_ts]

                            contract_bar_cnt = len(swap_df)
                            proxy_bar_cnt = len(prx_df)
                            unlabeled_bar_cnt = len(unlbl_df)
                            if not swap_df.empty:
                                contract_first = str(swap_df.index[0].date())
                                contract_last = str(swap_df.index[-1].date())
                            if not prx_df.empty:
                                proxy_last = str(prx_df.index[-1].date())

                            vis_all = pd.concat([swap_df, prx_df, unlbl_df]).sort_index()
                            vis_all = vis_all[~vis_all.index.duplicated(keep="last")]
                            if not vis_all.empty:
                                latest_bar_date = str(vis_all.index[-1].date())
                                latest_bar_source = str(vis_all["bar_source"].iloc[-1])

                            if not swap_df.empty:
                                gap_start = pd.Timestamp(contract_first)
                                if live_list:
                                    gap_start = max(gap_start, pd.Timestamp(live_list))
                                gap_end = min(latest_1dutc_ts, pd.Timestamp(contract_last))
                                if gap_end >= gap_start:
                                    expected_idx = pd.date_range(gap_start, gap_end, freq="D")
                                    present_idx = swap_df.index.normalize()
                                    missing_idx = expected_idx.difference(present_idx)
                                    gap_dates = [str(d.date()) for d in missing_idx]
                        else:
                            vis_df = df.loc[df.index <= latest_1dutc_ts]
                            unlabeled_bar_cnt = len(vis_df)
                            if not vis_df.empty:
                                latest_bar_date = str(vis_df.index[-1].date())
                                latest_bar_source = "UNLABELED_LEGACY"
                except Exception as exc:
                    latest_bar_source = f"READ_ERROR:{type(exc).__name__}"

            if venue == "demo" and venue_list is None:
                v_status = "VENUE_UNLISTED"
                v_reason = f"OKX 模拟盘 (Demo) 未上线 {inst_id}（实盘上线日 {live_list}）"
                unlisted_cnt += 1
            elif clock_info["in_dual_boundary_gap"]:
                v_status = "DUAL_CLOCK_PENDING_UTC_CLOSE"
                v_reason = (
                    f"美股现金日历 ({sched_target_str}) 已收盘，但 OKX 1Dutc 合约日线需至 "
                    f"{clock_info['okx_1dutc_close_utc']} 方可收盘确认"
                )
            elif contract_bar_cnt == 0 and proxy_bar_cnt > 0:
                v_status = "PROXY_ONLY_UNVERIFIED"
                v_reason = (
                    f"本地缓存仅为代理行情 ({latest_bar_source}, 截至 {proxy_last})，缺少已确认 okx:swap 合约行情，"
                    "仅允许用于离线代理研究，禁止计入合约扫描与准入验证"
                )
                proxy_only_cnt += 1
            elif contract_bar_cnt == 0:
                v_status = "CONTRACT_CACHE_MISSING"
                v_reason = (
                    f"缺少已确认 okx:swap 合约日线缓存 (latest_source={latest_bar_source})"
                )
                missing_cnt += 1
            elif contract_last != latest_1dutc_str:
                v_status = "CONTRACT_STALE"
                v_reason = f"okx:swap 最新确认日线为 {contract_last}，滞后于应完成 UTC 日线 {latest_1dutc_str}"
                stale_or_gap_cnt += 1
            elif gap_dates:
                v_status = "CONTRACT_INTERNAL_GAPS"
                v_reason = f"okx:swap 合约历史存在 {len(gap_dates)} 个缺失日（示例: {gap_dates[:5]}）"
                stale_or_gap_cnt += 1
            elif contract_bar_cnt < req_warmup:
                v_status = "CONTRACT_WARMUP_INSUFFICIENT"
                v_reason = (
                    f"已确认 okx:swap 合约日线 {contract_bar_cnt} 根（上市日 {live_list}），"
                    f"不足 MA{req_warmup} 预热门槛（禁止用股票/期货代理补足合约准入预热）"
                )
                warmup_short_cnt += 1
            else:
                v_status = "CONFIRMED_CONTRACT_READY"
                v_reason = "已确认 okx:swap 合约行情完整且无代理污染"
                ready_cnt += 1

            status_counts[v_status] = status_counts.get(v_status, 0) + 1
            rows.append(
                {
                    "market": m.value,
                    "enabled": bool(mc.enabled),
                    "symbol": sym,
                    "inst_id": inst_id,
                    "venue": venue,
                    "okx_live_list_date": live_list,
                    "okx_demo_list_date": demo_list,
                    "delist_or_halt_status": "DEMO_UNLISTED" if (venue == "demo" and demo_list is None) else "ACTIVE",
                    "reference_price_source": ref_src,
                    "execution_contract_source": "okx:swap",
                    "tradable_hours": tradable_window,
                    "reference_schedule_clock": clock_info["reference_schedule_clock"],
                    "execution_contract_clock": clock_info["execution_contract_clock"],
                    "quote_source": "okx:v5/market/candles(1Dutc,confirm=1)" if contract_bar_cnt > 0 else "NONE",
                    "fee_and_funding_source": fee_src,
                    "contract_bar_count": contract_bar_cnt,
                    "contract_first_date": contract_first,
                    "contract_last_date": contract_last,
                    "proxy_bar_count": proxy_bar_cnt,
                    "proxy_last_date": proxy_last,
                    "unlabeled_bar_count": unlabeled_bar_cnt,
                    "latest_bar_date": latest_bar_date,
                    "latest_bar_source": latest_bar_source,
                    "contract_gap_count": len(gap_dates),
                    "contract_gap_dates_sample": gap_dates[:10],
                    "required_warmup_bars": req_warmup,
                    "verification_status": v_status,
                    "verification_reason": v_reason,
                    "admission_eligible_symbol": v_status == "CONFIRMED_CONTRACT_READY",
                    "offline_proxy_research_only": proxy_bar_cnt > 0 and contract_bar_cnt == 0,
                }
            )

        if not clock_info["clock_consistent"]:
            blocking_reasons.append(f"时钟边界不一致: {clock_info['clock_status']}")
        if proxy_only_cnt > 0:
            blocking_reasons.append(f"{proxy_only_cnt} 个标的仅为股票/期货代理行情 (PROXY_ONLY_UNVERIFIED)")
        if missing_cnt > 0:
            blocking_reasons.append(f"{missing_cnt} 个标的缺少已确认合约缓存 (CONTRACT_CACHE_MISSING)")
        if stale_or_gap_cnt > 0:
            blocking_reasons.append(f"{stale_or_gap_cnt} 个标的合约日线滞后或存在缺口")
        if ready_cnt == 0:
            blocking_reasons.append("无满足完整合约预热的已确认合约标的")

        market_summaries[m.value] = {
            "market": m.value,
            "enabled": bool(mc.enabled),
            "venue": venue,
            "total_configured_symbols": len(syms),
            "confirmed_contract_ready_count": ready_cnt,
            "contract_warmup_insufficient_count": warmup_short_cnt,
            "proxy_only_unverified_count": proxy_only_cnt,
            "stale_or_gap_count": stale_or_gap_cnt,
            "missing_count": missing_cnt,
            "venue_unlisted_count": unlisted_cnt,
            "status_counts": status_counts,
            "clock": clock_info,
            "admission_parity_eligible": len(blocking_reasons) == 0,
            "blocking_reasons": blocking_reasons,
        }

    return {
        "generated_at_utc": utc_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "venue": venue,
        "rule_version": cfg.framework.rule_version,
        "config_hash": cfg.config_hash(),
        "latest_expected_okx_1dutc_date": latest_1dutc_str,
        "markets": market_summaries,
        "contracts": rows,
    }


def summarize_visible_bars_contract_purity(
    market: Market,
    visible_bars: dict[str, pd.DataFrame],
    *,
    target_close_date: str,
    as_of_utc: pd.Timestamp | None = None,
) -> dict[str, Any]:
    """Inspect frozen `visible_bars` for an OKX SWAP market and flag any proxy (`yfinance:*`) contamination or clock mismatch."""
    if not is_okx_swap_market(market):
        return {
            "is_swap_market": False,
            "contract_pure": True,
            "proxy_contaminated_symbols": [],
            "clock_consistent": True,
            "clock_status": "EXCHANGE_CALENDAR",
        }

    proxy_syms: list[str] = []
    verified_swap_syms: list[str] = []
    unlabeled_syms: list[str] = []
    for sym, df in sorted(visible_bars.items()):
        if df is None or df.empty:
            continue
        if "bar_source" not in df.columns:
            unlabeled_syms.append(sym)
            continue
        srcs = df["bar_source"].fillna("").astype(str)
        if srcs.map(is_proxy_bar_source).any():
            proxy_syms.append(sym)
        elif srcs.map(is_verified_okx_swap_source).all():
            verified_swap_syms.append(sym)
        else:
            unlabeled_syms.append(sym)

    clock_consistent = True
    clock_status = "OK"
    if as_of_utc is not None:
        cb = evaluate_close_boundaries(market, target_close_date, as_of_utc)
        clock_consistent = bool(cb["clock_consistent"])
        clock_status = str(cb["clock_status"])

    return {
        "is_swap_market": True,
        "market": market.value,
        "target_close_date": target_close_date,
        "contract_pure": len(proxy_syms) == 0,
        "verified_swap_symbols_count": len(verified_swap_syms),
        "unlabeled_symbols_count": len(unlabeled_syms),
        "proxy_contaminated_symbols": proxy_syms,
        "clock_consistent": clock_consistent,
        "clock_status": clock_status,
    }
