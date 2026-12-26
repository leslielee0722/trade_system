import type { LiveAccount } from "../hooks/useManualLive";
import { amount, liveChart, openChoice, side, isLiveSignal, type ReviewSignal } from "../utils/account";
import { displayCode } from "../utils/labels";
import { selectMarket } from "../types/navigation";
import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowLeft, Newspaper, RefreshCw, ShieldAlert } from "lucide-react";
import {
  api,
  type ChartPayload,
  type DashboardPayload,
  type Market,
  type PolicyIntelPayload,
} from "../api";
import { CandidateList } from "../components/CandidateList";
import { KlineChart } from "../components/KlineChart";
import { OperationalBanner } from "../components/OperationalBanner";
import type { OrderDrawerSeed } from "../components/OrderDrawer";
import { ScanCoveragePanel } from "../components/ScanCoveragePanel";
import { TimeText } from "../components/TimeText";
import type {
  CrossPageContext,
  DisplayTimezone,
  PrimaryPage,
  SignalsPageState,
  SnapshotLoadState,
} from "../types/navigation";
import type { OperationalEventsSummary } from "../utils/events";
import {
  fmtCloseDate,
  fmtPrice,
  fmtRRDisplay,
  MARKET_CALENDAR_META,
  MARKET_LABELS,
  MARKET_TF_LABELS,
  resolveDefaultInstId,
} from "../utils/format";

interface Props {
  live?:LiveAccount;
  data: DashboardPayload;
  events: OperationalEventsSummary;
  snapshotState: SnapshotLoadState;
  tz: DisplayTimezone;
  state: SignalsPageState;
  setState: React.Dispatch<React.SetStateAction<SignalsPageState>>;
  navContext: CrossPageContext | null;
  onClearContext: () => void;
  onReturnOrigin: () => void;
  onNavigate: (page: PrimaryPage, ctx?: CrossPageContext) => void;
  onOpenOrder: (seed: OrderDrawerSeed) => void;
  onRetrySnapshot: () => void;
  pushOnScan: boolean;
  onChangePushOnScan: (checked: boolean) => void;
  onRunScan: () => void;
  scanning: boolean;
}

interface SingleQuoteState {
  symbolKey: string;
  instId: string;
  last: number;
  quotedAt: string | null;
  environment: string;
}

export function SignalsChartsPage({
  live,
  data,
  events,
  snapshotState,
  tz,
  state,
  setState,
  navContext,
  onClearContext,
  onReturnOrigin,
  onNavigate,
  onOpenOrder,
  onRetrySnapshot,
  pushOnScan,
  onChangePushOnScan,
  onRunScan,
  scanning,
}: Props) {
  const isLost = snapshotState === "STALE_LOST";
  const chartPanelRef = useRef<HTMLElement>(null);
  const listSearch = state.listSearch ?? "";
  const setListSearch = (value: string) => {
    setState(prev => ({ ...prev, listSearch: value, listScrollTop: 0 }));
    if (listContainerRef.current) listContainerRef.current.scrollTop = 0;
  };
  const listContainerRef = useRef<HTMLDivElement | null>(null);

  const [loadedChart, setChart] = useState<ChartPayload | null>(null);
  const chart = useMemo(()=>{
    if(loadedChart?.market!==state.selectedMarket || loadedChart.symbol!==state.selectedSymbol) return null;
    return live ? liveChart(loadedChart,live.desk) : loadedChart;
  },[loadedChart, state.selectedMarket, state.selectedSymbol, !!live, live?.desk]);
  const [chartLoading, setChartLoading] = useState(false);
  const [chartErr, setChartErr] = useState("");
  const chartSeqRef = useRef(0);
  const [chartRetry, setChartRetry] = useState(0);

  // Single-symbol read-only quote: strictly defaults to null ("未获取") and clears immediately on symbol switch!
  const [singleQuote, setSingleQuote] = useState<SingleQuoteState | null>(null);
  const [quoteLoading, setQuoteLoading] = useState(false);
  const [quoteErr, setQuoteErr] = useState("");
  const quoteSeqRef = useRef(0);

  // Scan job detail state (for scan-gap inspection path)
  const [jobDetail, setJobDetail] = useState<any | null>(null);
  const [jobHistory, setJobHistory] = useState<{ market: Market; jobs: any[] } | null>(null);
  const recentJobs = jobHistory?.market === state.inspectMarket ? jobHistory.jobs : [];
  const [jobLoading, setJobLoading] = useState(false);

  const [universe, setUniverse] = useState<Record<string, { symbols: string[] }>>({});
  const [aShareQuery, setAShareQuery] = useState("");
  const [aShareMatches, setAShareMatches] = useState<{ symbol: string; name: string; float_mktcap_yi: number }[]>([]);
  const [aShareSyncing, setAShareSyncing] = useState(false);
  const [aShareSyncMsg, setAShareSyncMsg] = useState("");
  const [policyIntel, setPolicyIntel] = useState<PolicyIntelPayload | null>(null);
  const [policyLoading, setPolicyLoading] = useState(false);
  const [policyError, setPolicyError] = useState("");

  // Restore signal list scroll position from persistent page memory
  useEffect(() => {
    if (listContainerRef.current && state.listScrollTop > 0) {
      listContainerRef.current.scrollTop = state.listScrollTop;
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.viewMode]);

  useEffect(() => {
    api.getUniverse().then((u) => setUniverse(u)).catch(() => {});
  }, []);

  // Immediately clear old quote whenever selected market or symbol changes!
  const environment = !live && data.okx_config?.simulated ? "demo" : "live";
  const currentSymbolKey = [state.selectedMarket, state.selectedSymbol, state.selectedDirection,
    state.selectedSignalDate, environment, data.scanned_at, state.viewMode, isLost].join(":");
  useEffect(() => {
    quoteSeqRef.current += 1;
    setSingleQuote(null);
    setQuoteLoading(false);
    setQuoteErr("");
  }, [currentSymbolKey]);

  useEffect(() => {
    if (!singleQuote?.quotedAt) return;
    const expiry = Date.parse(singleQuote.quotedAt) + 90_000;
    const timer = window.setTimeout(() => {
      setSingleQuote(null);
      setQuoteErr("报价超过 90 秒，请重新查询");
    }, Math.max(0, expiry - Date.now()));
    return () => window.clearTimeout(timer);
  }, [singleQuote]);

  const fetchSingleQuote = async () => {
    if (live || state.selectedMarket === "A_SHARE" || isLost) return;
    const seq = ++quoteSeqRef.current;
    const instId = resolveDefaultInstId(state.selectedMarket, state.selectedSymbol);
    setQuoteLoading(true);
    setSingleQuote(null);
    setQuoteErr("");
    try {
      const res = await api.getOKXTicker(instId);
      if (seq !== quoteSeqRef.current) return;
      if (res.inst_id !== instId || res.environment !== environment || !Number.isFinite(res.last) || res.last <= 0) {
        throw new Error("返回的合约、交易环境或价格异常，请重新查询");
      }
      const age = Date.now() - Date.parse(res.quoted_at ?? "");
      if (!Number.isFinite(age) || age >= 90_000 || age < -5_000) {
        throw new Error("报价时间无效或已过期，请重新查询");
      }
      setSingleQuote({
        symbolKey: currentSymbolKey,
        instId: res.inst_id,
        last: res.last,
        quotedAt: res.quoted_at || null,
        environment,
      });
    } catch (e: any) {
      if (seq !== quoteSeqRef.current) return;
      setSingleQuote(null);
      setQuoteErr(e?.message || "单笔实时报价获取失败");
    } finally {
      if (seq === quoteSeqRef.current) setQuoteLoading(false);
    }
  };

  // Load scan job details when in scan_job mode (strictly read-only GET!)
  useEffect(() => {
    if (state.viewMode !== "scan_job" || isLost) return;
    let active = true;
    const cov = data.scan_coverage?.markets?.[state.inspectMarket];
    const targetJobId = state.inspectJobId || cov?.latest_job?.job_id || null;
    setJobLoading(true);
    setJobDetail(null);
    Promise.all([
      api.getScanJobs(state.inspectMarket, 8).catch(() => null),
      targetJobId ? api.getScanJobDetail(targetJobId, false).catch(() => null) : Promise.resolve(null),
    ])
      .then(([jobsRes, detailRes]) => {
        if (!active) return;
        setJobHistory({ market: state.inspectMarket, jobs: jobsRes?.jobs || [] });
        setJobDetail(detailRes);
      })
      .finally(() => {
        if (active) setJobLoading(false);
      });
    return () => {
      active = false;
    };
  }, [state.viewMode, state.inspectMarket, state.inspectJobId, data.scan_coverage, isLost]);

  // A-Share dynamic symbol search
  useEffect(() => {
    const term = aShareQuery.trim();
    if (state.selectedMarket !== "A_SHARE" || !term) {
      setAShareMatches([]);
      return;
    }
    let active = true;
    const t = window.setTimeout(() => {
      api
        .getAShareUniverse(term, 15)
        .then((res) => {
          if (active) setAShareMatches(res.items || []);
        })
        .catch(() => {
          if (active) setAShareMatches([]);
        });
    }, 200);
    return () => {
      active = false;
      window.clearTimeout(t);
    };
  }, [state.selectedMarket, aShareQuery]);

  // Fetch K-line chart for selected symbol (discards out-of-order late responses)
  useEffect(() => {
    const seq = ++chartSeqRef.current;
    setChart(null);
    setChartErr("");
    setChartLoading(false);
    if (isLost || !state.selectedSymbol || state.viewMode !== "signals") return;
    setChartLoading(true);
    api
      .getChart(state.selectedMarket, state.selectedSymbol, 360)
      .then((res) => {
        if (seq !== chartSeqRef.current) return;
        if (res.market !== state.selectedMarket || res.symbol !== state.selectedSymbol) {
          throw new Error("行情与所选标的不一致，请重新选择");
        }
        setChart(res);
      })
      .catch((e: any) => {
        if (seq === chartSeqRef.current) {
          setChart(null);
          setChartErr(e?.message || "暂无本地行情数据，请先刷新行情");
        }
      })
      .finally(() => {
        if (seq === chartSeqRef.current) setChartLoading(false);
      });
    return () => { chartSeqRef.current += 1; };
  }, [state.selectedMarket, state.selectedSymbol, state.viewMode, isLost, data.scanned_at, chartRetry]);

  const loadPolicy = async (refresh = false) => {
    if (policyLoading || isLost) return;
    setPolicyLoading(true);
    setPolicyError("");
    try {
      const p = refresh ? await api.refreshPolicyIntel(undefined, false) : await api.getPolicyIntel(false);
      setPolicyIntel(p);
    } catch (error) {
      setPolicyError(error instanceof Error ? error.message : "参考情报读取失败");
    } finally {
      setPolicyLoading(false);
    }
  };

  useEffect(() => {
    if (state.policyOpen && !policyIntel) {
      void loadPolicy(false);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [state.policyOpen]);

  const handleSyncAShare = async () => {
    if (live) return;
    setAShareSyncing(true);
    setAShareSyncMsg("");
    try {
      const res = await api.syncAShareUniverse(false);
      setAShareSyncMsg(
        res.status === "ALREADY_RUNNING"
          ? `后台同步进行中：${res.synced_count}/${res.eligible_count}`
          : "已启动全市场 A 股后台增量任务"
      );
    } catch (e: any) {
      setAShareSyncMsg(e?.message || "启动同步失败");
    } finally {
      setAShareSyncing(false);
    }
  };

  const perm = data.execution_permission;
  const fw = data.framework_config;
  const allSignals:ReviewSignal[] = live?.signals ?? data.entry_signals ?? [];
  const approvedSignals = useMemo(() => allSignals.filter((s) => s.approved), [allSignals]);

  const filteredSignals = useMemo(
    () =>
      allSignals.filter((s) => {
        if (state.marketFilter !== "ALL" && s.market !== state.marketFilter) return false;
        if (!state.showBlocked && !s.approved) return false;
        return true;
      }),
    [allSignals, state.marketFilter, state.showBlocked]
  );

  // Never silently substitute a different direction or trading day.
  const selected = allSignals.find((s) =>
    s.market === state.selectedMarket && s.symbol === state.selectedSymbol &&
    (!state.selectedDirection || s.direction === state.selectedDirection) &&
    (!state.selectedSignalDate || s.signal_date === state.selectedSignalDate)
  ) ?? null;
  const activeSignal = selected && !isLiveSignal(selected) ? selected : null;
  const realSignal = selected && isLiveSignal(selected) ? selected : null;
  const expiredSelection = Boolean(state.selectedSignalDate && !selected);

  const changeMarket = (market: SignalsPageState["marketFilter"]) => {
    onClearContext();
    setAShareQuery("");
    setListSearch("");
    setState((prev) => selectMarket({ ...prev, viewMode: "signals" }, market, allSignals));
  };

  const approvedRankIndex = activeSignal
    ? approvedSignals.findIndex(
        (s) =>
          s.market === activeSignal.market &&
          s.symbol === activeSignal.symbol &&
          s.direction === activeSignal.direction &&
          s.signal_date === activeSignal.signal_date
      )
    : -1;

  // Detect if cross-page target record changed since click ("原记录已变化")
  const recordChangedNotice = useMemo(() => {
    const exp = navContext?.expectedRecordKey;
    if (!exp || isLost) return null;
    if (exp.startsWith("job:")) {
      const expJobId = exp.slice(4);
      const latestId = data.scan_coverage?.markets?.[state.inspectMarket]?.latest_job?.job_id;
      if (latestId && latestId !== expJobId) {
        return `原扫描批次 (${expJobId}) 已更新为新批次 (${latestId})，请核对最新结果或返回上一页。`;
      }
      if (!latestId && !jobLoading && !jobDetail) {
        return `原扫描批次 (${expJobId}) 已不在当前快照中。`;
      }
    } else if (exp.startsWith("sig:")) {
      const [, m, sym, dir, ...dateParts] = exp.split(":");
      const dt = dateParts.join(":");
      const found = allSignals.some(
        (s) => s.market === m && s.symbol === sym && s.direction === dir && s.signal_date === dt
      );
      if (!found) {
        return `原记录已变化：定位的信号 (${sym} ${dir} · ${dt}) 已不在最新扫描快照中，未自动切换至其他标的。`;
      }
    }
    return null;
  }, [navContext?.expectedRecordKey, isLost, data.scan_coverage, state.inspectMarket, jobLoading, jobDetail, allSignals]);

  const selectSymbolAndSignal = (sig: ReviewSignal) => {
    onClearContext();
    setState((prev) => ({
      ...prev,
      viewMode: "signals",
      selectedMarket: sig.market,
      selectedSymbol: sig.symbol,
      selectedDirection: sig.direction,
      selectedSignalDate: sig.signal_date,
    }));
  };

  const switchSymbolOnly = (market: Market, symbol: string) => {
    onClearContext();
    const matches = allSignals.filter((s) => s.market === market && s.symbol === symbol);
    const matchingSig = matches.find((s) => s.approved) ?? matches[0];
    setState((prev) => ({
      ...prev,
      marketFilter: prev.marketFilter === "ALL" ? "ALL" : market,
      selectedMarket: market,
      selectedSymbol: symbol,
      selectedDirection: matchingSig?.direction,
      selectedSignalDate: matchingSig?.signal_date,
    }));
  };

  const openOrderFor = (sig: ReviewSignal) => {
    if (isLiveSignal(sig)) {
      live?.choose(openChoice(sig));
      return;
    }
    if (live) return;
    onOpenOrder({
      channel: sig.market === "A_SHARE" ? "LOCAL" : "OKX",
      market: sig.market,
      symbol: sig.symbol,
      direction: sig.direction,
      entryPrice: sig.entry_price,
      stopPrice: sig.stop_price,
      suggestedBaseQty: sig.suggested_qty,
      leverage: sig.suggested_leverage,
      strategyName: sig.strategy,
      signal: sig,
    });
  };

  const query = listSearch.trim().toLowerCase();
  const listSignals = query ? filteredSignals.filter((s) =>
    [s.symbol, s.symbol_name, MARKET_LABELS[s.market]].some((text) => text?.toLowerCase().includes(query))
  ) : filteredSignals;

  const reviewSignal = (signal: ReviewSignal) => {
    selectSymbolAndSignal(signal);
    chartPanelRef.current?.scrollIntoView({ block: "start" });
    chartPanelRef.current?.focus({ preventScroll: true });
  };

  const symbolsInMarket = Array.from(
    new Set([
      ...(universe[state.selectedMarket]?.symbols || []),
      ...allSignals.filter((s) => s.market === state.selectedMarket).map((s) => s.symbol),
      state.selectedSymbol,
    ].filter(Boolean))
  );

  // Snapshot lost state view
  if (isLost) {
    return (
      <div className="stack">
        {!live && <OperationalBanner
          banner={events.banner}
          currentPage="signals"
          onNavigate={onNavigate}
          onRetrySnapshot={onRetrySnapshot}
        />}
        <ScanCoveragePanel
          rows={events.scanRows}
          scanCoverage={data.scan_coverage}
          isLost
          currentPage="signals"
          showReturnToWorkbench
          onNavigate={onNavigate}
        />
        <section className="panel">
          <h2>候选信号与图表</h2>
          <p className="muted" style={{ marginTop: 8 }}>
            快照已失联，无法核实当前候选信号与有效批次。请先点击上方「重试只读快照」恢复连接。
          </p>
        </section>
      </div>
    );
  }

  // Active scan coverage & job detail for state.inspectMarket
  const inspectCov = data.scan_coverage?.markets?.[state.inspectMarket];
  // Never show the latest job's counts or status as if they belonged to a selected historical batch.
  const latest = inspectCov?.latest_job;
  const targetId = state.inspectJobId || latest?.job_id;
  const historicalJob = Boolean(targetId && targetId !== latest?.job_id);
  const effectiveJob = !targetId ? null : jobDetail?.job_id === targetId
    ? jobDetail : latest?.job_id === targetId ? latest : null;
  const classified = effectiveJob?.classified_total;
  const total = effectiveJob?.universe_known ? effectiveJob.universe_count : null;
  const missing = total != null && classified != null ? Math.max(0, total - classified) : null;
  const complete = effectiveJob?.status === "COMPLETED" && effectiveJob.is_complete_coverage && missing === 0;
  const jobSummary = !effectiveJob ? (jobLoading ? "正在读取批次" : "暂无批次记录")
    : complete ? "完整" : effectiveJob.status === "COMPLETED" ? "覆盖不完整" : displayCode(effectiveJob.status);
  const endReason = effectiveJob?.end_reason;
  const calMeta = MARKET_CALENDAR_META[state.inspectMarket];
  const activeQuote = singleQuote && singleQuote.symbolKey === currentSymbolKey ? singleQuote : null;

  const aUni = data.a_share_universe;
  const aStats = data.a_share_scan_stats;
  const aBenchState = aStats?.benchmark_direction_state || data.regimes?.A_SHARE?.direction_state;
  const aGateEnabled = aStats?.benchmark_gate_enabled ?? fw?.enable_a_share_benchmark_gate ?? true;
  const aGateOpen = aStats?.benchmark_gate_open ?? aBenchState === "LONG_ONLY";

  return (
    <div className="stack">
      {/* Conditional Alert Banner when abnormal/blocking issue exists */}
      {!live && events.hasActiveAlert && (
        <OperationalBanner
          banner={events.banner}
          currentPage="signals"
          onNavigate={onNavigate}
          onRetrySnapshot={onRetrySnapshot}
        />
      )}

      {/* Target Record Changed Guard ("原记录已变化") */}
      {recordChangedNotice && (
        <div className="warn-box between" role="status">
          <span>{recordChangedNotice}</span>
          <div className="row" style={{ gap: 8 }}>
            {navContext?.originPage && (
              <button type="button" className="btn btn-sm btn-warn" onClick={onReturnOrigin}>
                <ArrowLeft size={13} /> 返回上一页
              </button>
            )}
            <button type="button" className="btn btn-sm" onClick={onClearContext}>
              留在当前页查看最新记录
            </button>
          </div>
        </div>
      )}

      {/* Mode Switch & Task Batch Strip (Always first!) */}
      <section className="panel signal-tools" aria-label="信号工具栏">
        <div className="between">
          <div className="row" style={{ gap: 10 }}>
            <div className="segment" role="group" aria-label="信号页视图切换">
              <button
                type="button"
                aria-pressed={state.viewMode === "signals"}
                onClick={() => {
                  onClearContext();
                  setState(p => ({ ...p, viewMode: "signals" }));
                }}
              >
                候选与图表 ({filteredSignals.length})
              </button>
              <button
                type="button"
                aria-pressed={state.viewMode === "scan_job"}
                onClick={() => {
                  if (state.viewMode === "scan_job") return;
                  onClearContext();
                  setState(p => ({ ...p, viewMode: "scan_job", inspectJobId: null,
                    inspectMarket: p.marketFilter === "ALL" ? p.selectedMarket : p.marketFilter }));
                }}
              >
                扫描任务 {events.scanGapCount > 0 ? `(${events.scanGapCount} 缺口)` : ""}
              </button>
            </div>

            <div className="segment market-filter" role="group" aria-label="市场筛选">
              {(["ALL", "BTC", "COMMODITY", "US_STOCK", "A_SHARE"] as const).map((m) => {
                const active =
                  state.viewMode === "scan_job"
                    ? m !== "ALL" && state.inspectMarket === m
                    : state.marketFilter === m;
                if (state.viewMode === "scan_job" && m === "ALL") return null;
                return (
                  <button
                    key={m}
                    aria-label={m === "ALL" ? "全部市场" : MARKET_LABELS[m]}
                    type="button"
                    aria-pressed={active}
                    onClick={() => {
                      if (state.viewMode === "scan_job" && m !== "ALL") {
                        onClearContext();
                        const nextJob = data.scan_coverage?.markets?.[m]?.latest_job?.job_id || null;
                        setState((p) => ({ ...p, inspectMarket: m, inspectJobId: nextJob }));
                      } else {
                        changeMarket(m);
                      }
                    }}
                  >
                    <span className="market-full">{m === "ALL" ? "全部市场" : MARKET_LABELS[m]}</span>
                    <span className="market-short" aria-hidden="true">{{ALL: "全部", A_SHARE: "A 股", US_STOCK: "美股", COMMODITY: "商品", BTC: "BTC"}[m]}</span>
                  </button>
                );
              })}
            </div>
          </div>

          {!live && <div className="row scan-controls">
            {state.viewMode === "signals" && (
              <label
                style={{
                  display: "inline-flex",
                  alignItems: "center",
                  gap: 5,
                  fontSize: 12.5,
                  color: "var(--muted)",
                  cursor: "pointer",
                }}
              >
                <input
                  type="checkbox"
                  checked={state.showBlocked}
                  onChange={(e) => {
                    const showBlocked = e.target.checked;
                    setState((p) => {
                      const next = { ...p, showBlocked };
                      return (!showBlocked && activeSignal && !activeSignal.approved) || !p.selectedSymbol
                        ? selectMarket(next, p.marketFilter, allSignals) : next;
                    });
                  }}
                />
                包含被拒信号
              </label>
            )}
            {state.viewMode === "scan_job" && <>
            <label className="row">
              <input type="checkbox" checked={pushOnScan} disabled={scanning}
                onChange={(e) => onChangePushOnScan(e.target.checked)} />
              扫描时推送新预警
            </label>
            <button type="button" className="btn btn-sm" onClick={onRunScan} disabled={scanning}>
              <RefreshCw size={12} /> {scanning ? "扫描中..." : "刷新行情并扫描"}
            </button>
            </>}
          </div>}
        </div>
      </section>

      {/* VIEW A: Scan Gap / Task Batch Detail First (Entered from Scan Gap or Batch Tab) */}
      {state.viewMode === "scan_job" ? (
        <>
          {/* A-Share Screener Strip (when enabled) */}
          {aUni?.enabled && state.inspectMarket === "A_SHARE" && (
            <section className="panel" style={{ padding: "12px 18px" }}>
              <div className="between">
                <div className="row" style={{ gap: 8, fontSize: 13 }}>
                  <span className={`chip ${aUni.running ? "amber" : aUni.synced_count > 0 ? "green" : ""}`}>
                    {aUni.running ? `A 股同步中 (${aUni.phase})` : "A 股全市场海选池"}
                  </span>
                  {aGateEnabled && aBenchState && (
                    <span className={`chip ${aGateOpen ? "green" : "amber"}`}>
                      {aGateOpen ? "沪深300闸门: 多头放行" : `沪深300闸门: 空仓拦截 (${aBenchState})`}
                    </span>
                  )}
                  <span className="mono">
                    活跃股 {aUni.eligible_count.toLocaleString()} / {aUni.total_raw.toLocaleString()} · 已同步{" "}
                    {aUni.synced_count.toLocaleString()}
                  </span>
                  {aShareSyncMsg && <span className="chip blue">{aShareSyncMsg}</span>}
                </div>
                {!live && <button
                  type="button"
                  className="btn btn-sm"
                  onClick={handleSyncAShare}
                  disabled={aShareSyncing || aUni.running}
                >
                  <RefreshCw size={12} />{" "}
                  {aUni.running
                    ? `同步中 ${aUni.backfill_done}/${aUni.backfill_total || aUni.eligible_count}`
                    : "同步 A 股行情池"}
                </button>}
              </div>
            </section>
          )}

          <section className="panel card-focus-ring" aria-label="扫描任务批次详情">
            <div className="between" style={{ marginBottom: 12 }}>
              <div>
                <h2>
                  {MARKET_LABELS[state.inspectMarket]}日线扫描 · {historicalJob ? "历史收盘日" : "应跑收盘日"}{" "}
                  {fmtCloseDate(historicalJob ? effectiveJob?.target_close_date : inspectCov?.expected_close_date)}
                </h2>
                <small>{calMeta.closeLabel}（{calMeta.tzName}）</small>
              </div>
              {historicalJob && <button className="link-btn" onClick={() => {
                onClearContext();
                setState(p => ({ ...p, inspectJobId: null }));
              }}>返回最新批次</button>}
            </div>

            <div className="queue-list">
              <div className="queue-item">
                <div className="queue-item-main">
                  <b>任务批次 {targetId || "尚无任务记录"}</b>
                  <small>
                    {calMeta.tzName} · 目标收盘日{" "}
                    {fmtCloseDate(effectiveJob?.target_close_date, false, "—")}
                    {effectiveJob?.trigger_type ? ` · 触发方式 ${displayCode(effectiveJob.trigger_type)}` : ""}
                    {effectiveJob?.attempt_count != null ? ` · 已尝试 ${effectiveJob.attempt_count} 次` : ""}
                  </small>
                </div>
                <span className={`chip ${complete ? "green" : effectiveJob?.status === "FAILED" ? "red" : "amber"}`}>
                  {historicalJob && effectiveJob && !complete ? "历史待核查 · " : ""}{jobSummary}
                </span>
              </div>

              <div className="queue-item">
                <div className="queue-item-main">
                  <b>本批次分类覆盖（已分类 / 标的总数）</b>
                  <small>
                    {!effectiveJob ? (jobLoading ? "正在读取本批次记录…" : "未取得本批次记录，覆盖情况待核验。")
                      : missing == null ? "标的总数或分类数未知，覆盖情况待核验。"
                      : missing > 0 ? `仍有 ${missing} 个标的未完成分类。`
                      : complete ? "全部标的已分类，本批次覆盖完整。"
                      : "已完成标的分类，批次覆盖尚未确认。"}
                  </small>
                  {endReason && endReason !== "OK" && (
                    <div className="scan-reason">
                      {displayCode(endReason)}
                      {displayCode(endReason) !== endReason && <details>
                        <summary>查看原始原因</summary>
                        <code>{endReason}</code>
                      </details>}
                    </div>
                  )}
                </div>
                <strong className="mono">{classified ?? "—"} / {total ?? "未知"}</strong>
              </div>

              <div className="queue-item">
                <div className="queue-item-main">
                  <b>最近完整收盘日</b>
                  <small>
                    最近完整成功时间：
                    {inspectCov?.last_successful_at ? (
                      <>
                        {" "}
                        <TimeText value={inspectCov.last_successful_at} tz={tz} />
                      </>
                    ) : (
                      " 尚无记录"
                    )}
                  </small>
                </div>
                <strong className="mono">
                  {fmtCloseDate(inspectCov?.last_successful_close_date, false, "尚未完成")}
                </strong>
              </div>

              {effectiveJob?.status_counts && Object.keys(effectiveJob.status_counts).length > 0 && (
                <div className="queue-item">
                  <div className="queue-item-main">
                    <b>标的分类统计明细</b>
                    <small>
                      {Object.entries(effectiveJob.status_counts)
                        .map(([k, v]) => `${displayCode(k)} ${v}`)
                        .join(" · ")}
                    </small>
                  </div>
                </div>
              )}
            </div>

            {Array.isArray(effectiveJob?.gap_symbols) && effectiveJob.gap_symbols.length > 0 && (
              <details style={{ marginTop: 12 }} open>
                <summary>未完成或异常分类标的明细 ({effectiveJob.gap_symbols.length})</summary>
                <div className="table-wrap" style={{ marginTop: 8 }}>
                  <table className="resp-table">
                    <thead>
                      <tr>
                        <th>标的代码</th>
                        <th>分类状态</th>
                        <th>K线根数 / 末根日期</th>
                        <th style={{ textAlign: "right" }}>原因说明</th>
                      </tr>
                    </thead>
                    <tbody>
                      {effectiveJob.gap_symbols.slice(0, 30).map((g: any) => (
                        <tr key={g.symbol}>
                          <td className="mono">{g.symbol}</td>
                          <td data-label="分类状态">
                            <span className="chip amber">{displayCode(g.status)}</span>
                          </td>
                          <td data-label="K线 / 末根日期" className="mono">
                            {g.bar_count ?? "—"} / {g.last_bar_date || "—"}
                          </td>
                          <td data-label="原因说明">{g.detail || "未记录"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </details>
            )}

            {(recentJobs.length > 0 || (inspectCov?.unfinished_jobs?.length ?? 0) > 0) && (
              <details style={{ marginTop: 10 }}>
                <summary>
                  历史与未完结批次记录 ({recentJobs.length || inspectCov?.unfinished_jobs?.length || 0})
                </summary>
                <div className="table-wrap" style={{ marginTop: 8 }}>
                  <table className="resp-table">
                    <thead>
                      <tr>
                        <th>任务编号</th>
                        <th>目标收盘日</th>
                        <th>分类 / 分母</th>
                        <th style={{ textAlign: "right" }}>状态</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(recentJobs.length > 0 ? recentJobs : inspectCov?.unfinished_jobs || []).map((j: any) => (
                        <tr
                          key={j.job_id}
                          style={{ cursor: "pointer" }}
                          onClick={() => { onClearContext(); setState(p => ({ ...p, inspectJobId: j.job_id })); }}
                        >
                          <td className="mono">
                            <button className="link-btn" type="button" aria-pressed={targetId === j.job_id}
                              onClick={(e) => {
                                e.stopPropagation();
                                setState((p) => ({ ...p, inspectJobId: j.job_id }));
                              }}>{j.job_id}</button>
                          </td>
                          <td data-label="目标收盘日" className="mono">
                            {fmtCloseDate(j.target_close_date)}
                          </td>
                          <td data-label="分类 / 分母" className="mono">
                            {j.universe_known === false || j.universe_count == null
                              ? j.classified_total != null
                                ? `${j.classified_total} / 范围未知`
                                : "未记录"
                              : `${j.classified_total ?? 0} / ${j.universe_count}`}
                          </td>
                          <td>
                            <span
                              className={`chip ${
                                j.status === "COMPLETED" && j.is_complete_coverage ? "green" : "amber"
                              }`}
                            >
                              {displayCode(j.status)}
                            </span>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </details>
            )}

            <div className="row" style={{ marginTop: 14, gap: 10 }}>
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => changeMarket(state.inspectMarket)}
              >
                查看当前候选 ({approvedSignals.filter((s) => s.market === state.inspectMarket).length})
              </button>
              {jobLoading && <small>正在同步任务明细...</small>}
            </div>
          </section>

          <ScanCoveragePanel
            rows={events.scanRows}
            scanCoverage={data.scan_coverage}
            dataGaps={data.data_gaps}
            currentPage="signals"
            showReturnToWorkbench={false}
            onNavigate={onNavigate}
            onSelectMarketJob={(m, jid) =>
              setState((p) => ({ ...p, viewMode: "scan_job", inspectMarket: m, inspectJobId: jid }))
            }
          />
        </>
      ) : (
        /* VIEW B: Candidate & Blocked Signals + Chart + Signal Review */
        <>
          {/* Top Chart + Signal Review Grid (Matches prototype's fast symbol review & K-line pairing) */}
          <div className={`split-pane-chart-first signal-review ${filteredSignals.length ? "with-candidates" : ""}`}>
            {filteredSignals.length > 0 && (
              <CandidateList candidates={listSignals} active={selected} total={filteredSignals.length}
                query={listSearch} onSearch={setListSearch} onSelect={selectSymbolAndSignal} />
            )}
            {/* Left: Selected Symbol Chart */}
            <section ref={chartPanelRef} tabIndex={-1} className="panel chart-panel" aria-label="选中标的图表">
              <div className="between" style={{ marginBottom: 12 }}>
                <div className="row" style={{ gap: 8 }}>
                  <h2>
                    {state.selectedSymbol || "选择标的"} · {MARKET_LABELS[state.selectedMarket]}
                  </h2>
                  {chart?.direction_state && (
                    <span
                      className={`chip ${
                        chart.direction_state === "LONG_ONLY"
                          ? "green"
                          : chart.direction_state === "SHORT_ONLY"
                          ? "red"
                          : "amber"
                      }`}
                    >
                      {displayCode(chart.direction_state, "方向待核验")}
                    </span>
                  )}
                </div>

              </div>

              <details className="chart-controls" open={!state.selectedSymbol}>
                <summary>切换标的与图表设置</summary>
              <div className="between" style={{ marginBottom: 10 }}>
                <div className="row" style={{ gap: 8 }}>
                  <select
                    aria-label="选择图表市场"
                    className="control-input"
                    style={{ width: "auto" }}
                    value={state.selectedMarket}
                    onChange={(e) => changeMarket(e.target.value as Market)}
                  >
                    <option value="BTC">{MARKET_LABELS.BTC}</option>
                    <option value="COMMODITY">{MARKET_LABELS.COMMODITY}</option>
                    <option value="US_STOCK">{MARKET_LABELS.US_STOCK}</option>
                    <option value="A_SHARE">{MARKET_LABELS.A_SHARE}</option>
                  </select>

                  <select
                    aria-label="选择标的代码"
                    className="control-input"
                    style={{ width: "auto" }}
                    value={state.selectedSymbol}
                    onChange={(e) => switchSymbolOnly(state.selectedMarket, e.target.value)}
                  >
                    {!state.selectedSymbol && <option value="" disabled>请选择标的</option>}
                    {symbolsInMarket.map((sym) => (
                      <option key={sym} value={sym}>
                        {sym}
                      </option>
                    ))}
                  </select>

                  {state.selectedMarket === "A_SHARE" && aUni?.enabled && (
                    <div style={{ position: "relative" }}>
                      <input
                        type="text"
                        className="control-input"
                        aria-label="搜索 A 股代码或简称"
                        placeholder="搜全市场代码/简称..."
                        value={aShareQuery}
                        onChange={(e) => setAShareQuery(e.target.value)}
                        style={{ width: 160 }}
                      />
                      {aShareMatches.length > 0 && (
                        <div
                          style={{
                            position: "absolute",
                            top: "100%",
                            left: 0,
                            zIndex: 35,
                            background: "var(--panel)",
                            border: "1px solid var(--line)",
                            borderRadius: 8,
                            marginTop: 4,
                            maxHeight: 220,
                            overflowY: "auto",
                            minWidth: 220,
                          }}
                        >
                          {aShareMatches.map((item) => (
                            <button
                              key={item.symbol}
                              type="button"
                              className="btn btn-sm"
                              style={{ width: "100%", justifyContent: "space-between", border: 0, borderRadius: 0 }}
                              onClick={() => {
                                switchSymbolOnly("A_SHARE", item.symbol);
                                setAShareQuery("");
                                setAShareMatches([]);
                              }}
                            >
                              <span className="mono">{item.symbol}</span>
                              <span className="muted">{item.name}</span>
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </div>

                <div className="row" style={{ gap: 10 }}>
                  <label style={{ fontSize: 12, color: "var(--muted)", display: "inline-flex", gap: 4, alignItems: "center" }}>
                    <input
                      type="checkbox"
                      checked={state.showMA}
                      onChange={(e) => setState((p) => ({ ...p, showMA: e.target.checked }))}
                    />
                    均线 {fw?.pullback_ma_period ?? 30}/{fw?.direction_ma_period ?? 60}
                  </label>
                  <label style={{ fontSize: 12, color: "var(--muted)", display: "inline-flex", gap: 4, alignItems: "center" }}>
                    <input
                      type="checkbox"
                      checked={state.showMarkers}
                      onChange={(e) => setState((p) => ({ ...p, showMarkers: e.target.checked }))}
                    />
                    历史标记
                  </label>
                </div>
              </div>

              </details>
              {!state.selectedSymbol ? (
                <div className="empty-state">暂无选中的候选，可手动选择标的查看行情。</div>
              ) : chartLoading ? (
                <div className="empty-state">正在加载 {state.selectedSymbol} K 线与均线数据...</div>
              ) : chartErr ? (
                <div className="warn-box">
                  <ShieldAlert size={14} style={{ display: "inline", verticalAlign: "middle", marginRight: 6 }} />
                  无本地行情或加载失败：{chartErr}{" "}
                  <button className="link-btn" onClick={() => setChartRetry(n => n + 1)}>重新读取图表</button>
                </div>
              ) : chart && !chart.candles?.length ? (
                <div className="empty-state">暂无 K 线数据</div>
              ) : chart ? (
                <>
                  <KlineChart key={state.selectedMarket+":"+state.selectedSymbol} data={chart} showMA={state.showMA} showMarkers={state.showMarkers}
                    directionPeriod={fw?.direction_ma_period} />
                  <div className="between" style={{ marginTop: 8 }}>
                    <small>
                      {live ? "实线为实盘账本均价和止损，虚线为实盘候选计划价，箭头为历史策略信号。" :
                      "实线 = 已确认持仓均价/止损 · 虚线 = 信号计划价/计划止损 · 箭头 = 历史信号标记"}
                    </small>
                    <small className="mono">
                      末根 {chart.last_bar_time || "—"} · {displayCode(chart.timeframe, "日线")} ·{" "}
                      {MARKET_CALENDAR_META[state.selectedMarket].tzName}
                    </small>
                  </div>
                </>
              ) : null}
            </section>

            {/* Right: Signal Review Panel (Strictly distinguishes Signal Ref Price vs Precheck Quote vs Block Reason vs Strategy Diff) */}
            {state.selectedSymbol && live && (
              <section className="panel account-rows" aria-label="信号复核">
                <div className="between">
                  <h2>信号复核 · {state.selectedSymbol}</h2>
                  {realSignal && <button type="button" aria-haspopup="dialog" className="btn btn-primary btn-sm"
                    disabled={live.noOpen || live.busy || !!realSignal.restriction} onClick={()=>openOrderFor(realSignal)}>预检与下单</button>}
                </div>
                {realSignal ? <>
                  <button type="button" className="link-btn" onClick={()=>onNavigate("activity",{
                    market:realSignal.market,symbol:realSignal.symbol,signalDate:realSignal.signal_date})}>
                    查看同标的实盘记录</button>
                  <div className="metric-row"><span>策略候选 · {fmtCloseDate(realSignal.signal_date)}</span>
                    <strong className={realSignal.direction==="LONG"?"green":"red"}>{side(realSignal.direction)}</strong></div>
                  <div className="metric-row">信号参考价 / 止损
                    <strong className="mono">{amount(realSignal.entry_price)} / {amount(realSignal.stop_price)}</strong></div>
                  <div className="metric-row">实盘报价<b>预检时获取</b></div>
                  <div className="metric-row">交易方式<b>逐笔人工确认</b></div>
                  {realSignal.restriction ? <p className="amber">{realSignal.restriction}</p> :
                    <p>最迟有效至 <TimeText value={new Date(realSignal.signal_deadline * 1000).toISOString()} tz={tz} compact={false}/></p>}
                  {realSignal.reason && <p>{realSignal.reason}</p>}
                  {realSignal.confirmed_at && <small>信号确认 <TimeText value={realSignal.confirmed_at} tz={tz} compact={false}/></small>}
                </> : <div className="empty-state">
                  {state.selectedMarket==="A_SHARE"?"A 股仅支持模拟交易，当前可查看行情。"
                  : !live.desk ? "正在核对实盘候选。" : expiredSelection ? "原信号已变化，请从列表重新选择。"
                  : "当前标的没有可开仓的实盘候选。"}
                </div>}
                {!!live.desk?.positions.some(p=>p.symbol===state.selectedSymbol && p.market===state.selectedMarket) &&
                  <button className="link-btn" onClick={()=>onNavigate("positions",{market:state.selectedMarket,
                    symbol:state.selectedSymbol})}>查看当前持仓</button>}
              </section>
            )}
            {state.selectedSymbol && !live && (
            <section className="panel" aria-label="信号复核">
              {expiredSelection && <p role="alert" className="warn-box">原信号已变化，请从列表重新选择。</p>}
              <div className="between" style={{ marginBottom: 10 }}>
                <h2>信号复核 · {state.selectedSymbol}</h2>
                <button aria-haspopup="dialog"
                  type="button"
                  className="btn btn-primary btn-sm"
                  disabled={expiredSelection || Boolean(activeSignal && !activeSignal.approved)}
                  onClick={() =>
                    onOpenOrder({
                      channel: state.selectedMarket === "A_SHARE" ? "LOCAL" : "OKX",
                      market: state.selectedMarket,
                      symbol: state.selectedSymbol,
                      direction: activeSignal?.direction || "LONG",
                      entryPrice:
                        activeSignal?.entry_price ||
                        chart?.candles?.[chart.candles.length - 1]?.close,
                      stopPrice: activeSignal?.stop_price,
                      suggestedBaseQty: activeSignal?.suggested_qty,
                      leverage:
                        activeSignal?.suggested_leverage || (state.selectedMarket === "A_SHARE" ? 1 : 2),
                      strategyName: activeSignal?.strategy || "chart_review",
                      signal: activeSignal || undefined,
                    })
                  }
                >
                  预检与下单
                </button>
              </div>

              {activeSignal?.approved && <button type="button" className="link-btn" onClick={() =>
                onNavigate("activity", { market: activeSignal.market, symbol: activeSignal.symbol, signalDate: activeSignal.signal_date })}>
                查看同标的模拟记录
              </button>}
              <div className="queue-list">
                <div className="queue-item">
                  <div className="queue-item-main">
                    <b>
                      {activeSignal
                        ? activeSignal.approved
                          ? `策略候选 · 排名 ${approvedRankIndex + 1} / ${approvedSignals.length}`
                          : "被拦截信号 · 仅供复盘"
                        : "当前标的未触发近 3 根 K 线入场信号"}
                    </b>
                    <small>
                      {activeSignal
                        ? `${displayCode(activeSignal.strategy)} · ${activeSignal.direction === "LONG" ? "多头" : "空头"} · 收盘日 ${fmtCloseDate(activeSignal.signal_date)}`
                        : "可在左侧查看历史 K 线或手工打开预检抽屉试算风险"}
                    </small>
                  </div>
                  {activeSignal && Number.isFinite(activeSignal.conviction_score) && (
                    <span className={`chip ${activeSignal.approved ? "blue" : "amber"}`}>
                      {activeSignal.conviction_score == null ? "得分未记录" : Math.round(
                        activeSignal.conviction_score <= 1
                          ? activeSignal.conviction_score * 100
                          : activeSignal.conviction_score
                      ) + " 分"} · {displayCode(activeSignal.conviction_tier)}
                    </span>
                  )}
                </div>

                {/* 1. Signal Reference Price vs Stop Price */}
                <div className="queue-item">
                  <div className="queue-item-main">
                    <b>信号参考价 / 计划止损价</b>
                    <small>基于收盘 K 线计算的静态信号价格，非实时盘口成交报价</small>
                  </div>
                  <strong className="mono">
                    {activeSignal
                      ? `${fmtPrice(activeSignal.entry_price)} / ${fmtPrice(activeSignal.stop_price)}`
                      : "无信号价"}
                  </strong>
                </div>

                {/* 2. Single-Order Precheck Live Quote (Strictly Cleared on Symbol Switch!) */}
                <div className="queue-item">
                  <div className="queue-item-main">
                    <b>单笔预检实时报价</b>
                    <small>
                      {state.selectedMarket === "A_SHARE"
                        ? "手工录单使用本地账本，自动模拟另见执行记录"
                        : activeQuote
                        ? `${activeQuote.instId} (${activeQuote.environment === "demo" ? "模拟盘" : "实盘"})`
                        : quoteErr
                        ? quoteErr
                        : "切换标的已自动清除旧报价；下单前需重新获取单笔报价"}
                    </small>
                  </div>
                  {state.selectedMarket === "A_SHARE" ? (
                    <span className="chip">本地录单</span>
                  ) : activeQuote ? (
                    <div style={{ textAlign: "right" }}>
                      <strong className="mono">{fmtPrice(activeQuote.last)} USD</strong>{" "}
                      <button className="link-btn" type="button" onClick={() => void fetchSingleQuote()}>重新查价</button>
                      <div style={{ fontSize: 11 }}>
                        <TimeText value={activeQuote.quotedAt} tz={tz} />
                      </div>
                    </div>
                  ) : (
                    <div className="row" style={{ gap: 6 }}>
                      <span className="chip">未获取</span>
                      {data.okx_config?.configured && (
                        <button
                          type="button"
                          className="btn btn-sm"
                          disabled={quoteLoading}
                          onClick={() => void fetchSingleQuote()}
                        >
                          {quoteLoading ? "查询中..." : "查报价"}
                        </button>
                      )}
                    </div>
                  )}
                </div>

                {/* 3. Rejection / Block Reason vs Account Execution Permission */}
                <div className="queue-item">
                  <div className="queue-item-main">
                    <b>规则结论与账户增仓许可</b>
                    <small>
                      {activeSignal && !activeSignal.approved
                        ? `策略/风控拒绝原因：${activeSignal.block_reason || "不满足过滤条件"}`
                        : state.selectedMarket === "A_SHARE"
                        ? perm?.local_ledger_allowed
                          ? "本地账本允许记录"
                          : perm?.local_blocking_reasons?.[0] || "全局锁定中"
                        : events.effectiveOkxAllowed
                        ? "账户级许可已通过，仍需单笔预检核实张数与保证金"
                        : perm?.blocking_reasons?.[0] || "对账差异或过期，已限制 OKX 增仓"}
                    </small>
                  </div>
                  <span
                    className={`chip ${
                      activeSignal && !activeSignal.approved
                        ? "amber"
                        : state.selectedMarket === "A_SHARE"
                        ? perm?.local_ledger_allowed
                          ? "green"
                          : "red"
                        : events.effectiveOkxAllowed
                        ? "green"
                        : "red"
                    }`}
                  >
                    {activeSignal && !activeSignal.approved
                      ? "策略已拒"
                      : state.selectedMarket === "A_SHARE"
                      ? perm?.local_ledger_allowed
                        ? "允许录单"
                        : "已限制"
                      : events.effectiveOkxAllowed
                      ? "允许"
                      : "已限制"}
                  </span>
                </div>

              </div>

              <details>
                <summary>信号依据、风险与策略差异</summary>
                <p>手工修改止损、杠杆或数量时，需在下单前填写偏离原因。</p>
                {activeSignal ? (
                  <div style={{ display: "grid", gap: 6, marginTop: 6 }}>
                    <p>
                      <strong style={{ color: "var(--text-0)" }}>触发原因：</strong>
                      {activeSignal.reason}
                    </p>
                    <p>
                      <strong style={{ color: "var(--text-0)" }}>离场规则：</strong>
                      {fmtRRDisplay(activeSignal, fw?.exit_mode, fw?.pullback_ma_period)} · 单笔风险预算{" "}
                      {activeSignal.risk_budget_pct ?? "—"}% · 建议数量 {activeSignal.suggested_qty}
                    </p>
                    <p>
                      <strong style={{ color: "var(--text-0)" }}>反面证据：</strong>
                      {activeSignal.breakout_atr != null ? `突破幅度 ${activeSignal.breakout_atr} ATR · ` : ""}
                      {activeSignal.counterpoints?.join(" · ") || "未记录额外警示"}
                    </p>
                    <p>
                      <strong style={{ color: "var(--text-0)" }}>确认时间与边界：</strong>
                      收盘日 {fmtCloseDate(activeSignal.signal_date)}（{MARKET_TF_LABELS[activeSignal.market]}） · 确认时刻{" "}
                      {activeSignal.confirmed_at ? (
                        <TimeText value={activeSignal.confirmed_at} tz={tz} showRawToggle />
                      ) : (
                        "未记录"
                      )}{" "}
                      · 有效期和历史批次未单独记录，请核对扫描任务。
                    </p>
                  </div>
                ) : (
                  <p style={{ marginTop: 6 }}>当前选中标的无活跃信号记录。</p>
                )}
              </details>
            </section>
            )}
          </div>

          {/* Full Candidate & Rejected Signals List (Preserves scroll position in App memory) */}
          <section className="panel signal-list" aria-label="候选与被拒信号列表">
            <div className="between" style={{ marginBottom: 12 }}>
              <div>
                <h2>{state.showBlocked ? "全部信号" : "候选信号"} ({query ? listSignals.length + " / " : ""}{filteredSignals.length})</h2>
                <small>选择标的联动图表与信号复核，切换时清除上一笔报价。</small>
              </div>
              <input id="signal-search" className="control-input signal-search" type="search" aria-label="筛选候选列表"
                value={listSearch} onChange={(e) => setListSearch(e.target.value)} placeholder="搜索代码、简称或市场" />
            </div>

            {!live && !data.has_scan ? (
              <div className="empty-state">尚未执行行情扫描，当前仅展示只读状态快照。</div>
            ) : listSignals.length === 0 ? (
              <div className="empty-state">{query ? "列表中没有匹配的标的，请更改搜索词。" : "当前市场与筛选条件下无触发信号。"}</div>
            ) : (
              <div
                ref={listContainerRef}
                onScroll={(e) => {
                  const top = e.currentTarget.scrollTop;
                  setState((p) => (p.listScrollTop === top ? p : { ...p, listScrollTop: top }));
                }}
                style={{ maxHeight: 480, overflowY: "auto", display: "grid", gap: 8, paddingRight: 2 }}
              >
                {listSignals.map((sig) => {
                  const isSelected =
                    state.selectedMarket === sig.market &&
                    state.selectedSymbol === sig.symbol &&
                    (!state.selectedDirection || state.selectedDirection === sig.direction) &&
                    (!state.selectedSignalDate || state.selectedSignalDate === sig.signal_date);
                  const restricted = isLiveSignal(sig) ? sig.restriction : undefined;
                  const accountBlocked = live ? live.noOpen : sig.market !== "A_SHARE" && !events.effectiveOkxAllowed;
                  return (
                    <div
                      key={`${sig.market}-${sig.symbol}-${sig.signal_date}-${sig.direction}`}
                      className={`record-card ${isSelected ? "active" : ""}`}
                      style={{ cursor: "pointer" }}
                      onClick={() => reviewSignal(sig)}
                    >
                      <div className="between">
                        <div className="row" style={{ gap: 7 }}>
                          <button className="signal-name" type="button" aria-pressed={isSelected}
                            onClick={(e) => { e.stopPropagation(); reviewSignal(sig); }}>
                            {sig.symbol}
                          </button>
                          {sig.symbol_name && <small>{sig.symbol_name}</small>}
                          <span className="chip">{MARKET_LABELS[sig.market]}</span>
                          <span className={`chip ${sig.direction === "LONG" ? "green" : "red"}`}>
                            {displayCode(sig.direction)}
                          </span>
                          <span className={`chip ${sig.approved ? "blue" : "amber"}`}>
                            {isLiveSignal(sig) ? "实盘候选" : sig.approved ? `候选 · ${displayCode(sig.conviction_tier)}` : `被拒: ${sig.block_reason || "风控拦截"}`}
                          </span>
                          {sig.market === "A_SHARE" && sig.strength_score != null && (
                            <span className="chip blue mono">强度 {sig.strength_score.toFixed(2)}</span>
                          )}
                          {restricted && <span className="chip amber">{restricted}</span>}
                          {sig.approved && accountBlocked && <span className="chip red">账户限制增仓</span>}
                        </div>

                        <div className="row" style={{ gap: 8 }}>
                          <span className="mono" style={{ fontSize: 13 }}>
                            参考 {fmtPrice(sig.entry_price)} / 止损 {fmtPrice(sig.stop_price)}
                          </span>
                          <button aria-haspopup="dialog"
                            type="button"
                            className="btn btn-sm"
                            disabled={!sig.approved || live?.busy || live?.noOpen || !!restricted}
                            onClick={(e) => {
                              e.stopPropagation();
                              openOrderFor(sig);
                            }}
                          >
                            预览下单
                          </button>
                        </div>
                      </div>
                      <small>
                        {sig.reason} · 收盘日 <span className="mono">{fmtCloseDate(sig.signal_date)}</span> ·{" "}
                        {isLiveSignal(sig) ? "逐笔确认" : fmtRRDisplay(sig, fw?.exit_mode, fw?.pullback_ma_period)}
                      </small>
                    </div>
                  );
                })}
              </div>
            )}
          </section>

          {/* Collapsible Reference-Only Macro & Policy Intelligence */}
          <section className="panel">
            <div className="between" style={{ marginBottom: state.policyOpen ? 12 : 0 }}>
              <div className="row" style={{ gap: 8 }}>
                <Newspaper size={16} />
                <h2>宏观与政策情报</h2>
                <span className="chip">仅供参考 · 不触发自动下单</span>
              </div>
              <div className="row" style={{ gap: 8 }}>
                {state.policyOpen && (
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => void loadPolicy(true)}
                    disabled={policyLoading}
                  >
                    <RefreshCw size={12} /> {policyLoading ? "检索中..." : "刷新情报"}
                  </button>
                )}
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => setState((p) => ({ ...p, policyOpen: !p.policyOpen }))}
                >
                  {state.policyOpen ? "收起情报" : "展开查看"}
                </button>
              </div>
            </div>

            {state.policyOpen && policyError && (
              <div className="warn-box" role="alert">
                {policyError}{policyIntel ? "，下方保留上次结果。" : "。"}
                <button type="button" className="link-btn" onClick={() => void loadPolicy(false)}>重新读取</button>
              </div>
            )}
            {state.policyOpen &&
              (policyLoading && !policyIntel ? (
                <div className="empty-state">正在加载四市场参考情报...</div>
              ) : policyIntel ? (
                <div className="grid-4">
                  {(["A_SHARE", "US_STOCK", "COMMODITY", "BTC"] as Market[]).map((m) => {
                    const a = policyIntel.assessments?.[m];
                    if (!a) return null;
                    return (
                      <div key={m} className="record-card">
                        <div className="between">
                          <strong>{MARKET_LABELS[m]}</strong>
                          <span
                            className={`chip ${
                              a.polarity === "POSITIVE" ? "green" : a.polarity === "NEGATIVE" ? "red" : ""
                            }`}
                          >
                            {a.polarity_zh} ({a.score.toFixed(2)})
                          </span>
                        </div>
                        <small>{a.summary_reason}</small>
                        <small>
                          抓取时间：<TimeText value={a.fetched_at} tz={tz} />
                        </small>
                        {(a.items || []).slice(0, 3).map((item) => (
                          <div
                            key={item.item_id}
                            style={{ borderTop: "1px dashed var(--line)", paddingTop: 6, fontSize: 12 }}
                          >
                            <a href={item.url} target="_blank" rel="noreferrer">
                              {item.title}
                            </a>
                            <div className="muted" style={{ fontSize: 11 }}>
                              {item.source} · {item.published_at || "未记录"}
                            </div>
                          </div>
                        ))}
                      </div>
                    );
                  })}
                </div>
              ) : (
                <div className="empty-state">暂无缓存情报，点击「刷新情报」检索。</div>
              ))}
          </section>
        </>
      )}
    </div>
  );
}
