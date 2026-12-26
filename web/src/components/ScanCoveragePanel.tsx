import { MarketBoard } from "./MarketBoard";
import { ArrowRight, Radar } from "lucide-react";
import type { DashboardPayload, Market } from "../api";
import type { CrossPageContext, PrimaryPage } from "../types/navigation";
import type { ScanCoverageRow } from "../utils/events";

interface Props {
  scanDates?:boolean;
  onScanDates?:(value:boolean)=>void;
  accountSignals?: readonly Pick<DashboardPayload["entry_signals"][number], "market"|"approved">[] | null;
  rows: ScanCoverageRow[];
  snapshot?: DashboardPayload;
  scanCoverage?: DashboardPayload["scan_coverage"];
  dataGaps?: string[];
  isLost?: boolean;
  currentPage: PrimaryPage;
  showReturnToWorkbench?: boolean;
  onNavigate: (page: PrimaryPage, ctx?: CrossPageContext) => void;
  onSelectMarketJob?: (market: Market, jobId: string | null) => void;
}

export function ScanCoveragePanel({
  rows,
  snapshot,
  accountSignals,scanDates,onScanDates,
  scanCoverage,
  dataGaps,
  isLost = false,
  currentPage,
  showReturnToWorkbench = false,
  onNavigate,
  onSelectMarketJob,
}: Props) {
  const drainActive = Boolean(scanCoverage?.drain?.active);

  const handleInspectRow = (row: ScanCoverageRow) => {
    if (onSelectMarketJob) {
      onSelectMarketJob(row.market, row.jobId);
      return;
    }
    onNavigate("signals", {
      section: "scan_job",
      market: row.market,
      jobId: row.jobId || undefined,
      closeDate: row.expectedCloseFull !== "—" ? row.expectedCloseFull : undefined,
      expectedRecordKey: row.jobId ? `job:${row.jobId}` : undefined,
    });
  };

  const compact = currentPage === "workbench" && snapshot && !isLost;
  return (
    <section className="panel scan-panel" aria-label="四市场扫描覆盖">
      <div className="between" style={{ marginBottom: 12 }}>
        <div className="row" style={{ gap: 8 }}>
          <h2 className="row"><Radar size={17} />四市场扫描</h2>
          {drainActive && (
            <span className="chip amber">发布维护中 · {scanCoverage?.drain?.reason || "维护中"}</span>
          )}
        </div>
        {currentPage === "signals" ? (
          showReturnToWorkbench ? (
            <button type="button" className="link-btn" onClick={() => onNavigate("workbench")}>
              返回工作台 <ArrowRight size={14} />
            </button>
          ) : null
        ) : (
          <button
            type="button"
            className="link-btn"
            onClick={() => onNavigate("signals", { section: "signals" })}
          >
            查看信号 <ArrowRight size={14} />
          </button>
        )}
      </div>

      {compact ? (
        <MarketBoard showDates={scanDates??false} setShowDates={onScanDates} accountSignals={accountSignals} rows={rows} snapshot={snapshot} onInspect={handleInspectRow}
          onSignals={(row) => onNavigate("signals", { section: "signals", market: row.market })} />
      ) : (
        <details open>
          <summary>查看覆盖数量与交易日</summary>
        <table className="resp-table">
          <thead>
            <tr>
              <th>市场</th>
              <th>应跑收盘日</th>
              <th>最近完整日</th>
              <th>分类 / 总数</th>
              <th style={{ textAlign: "right" }}>状态</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr
                key={r.market}
                style={{ cursor: isLost ? "default" : "pointer" }}
                onClick={() => {
                  if (!isLost) handleInspectRow(r);
                }}
                title={isLost ? undefined : `点击核查 ${r.marketLabel} 扫描任务详情`}
              >
                <td>
                  <button
                    type="button"
                    className="link-btn"
                    style={{ color: "var(--text-0)", fontWeight: 600, padding: 0, minHeight: "unset" }}
                    disabled={isLost}
                    onClick={(e) => {
                      e.stopPropagation();
                      if (!isLost) handleInspectRow(r);
                    }}
                  >
                    {r.marketLabel}
                  </button>
                </td>
                <td className="mono" data-label="应跑收盘日" title={r.expectedCloseFull}>
                  {r.expectedCloseShort}
                </td>
                <td className="mono" data-label="最近完整日" title={r.lastCompleteFull}>
                  {r.lastCompleteShort}
                </td>
                <td className="mono" data-label="分类 / 总数">
                  {r.ratioText}
                </td>
                <td style={{ textAlign: "right" }}>
                  <span className={`chip ${r.tone === "neutral" ? "" : r.tone}`}>{r.statusLabel}</span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        </details>
      )}

      <details>
        <summary>查看收盘日口径与任务详情</summary>
        <div style={{ display: "grid", gap: 6, marginTop: 6 }}>
          <p>
            按上海（A 股）、纽约（美股科技）和 UTC（商品和 BTC 永续）各自市场日历计算应跑收盘日，纯收盘日期不做跨时区换算。缺少市场范围或任务记录时，覆盖状态待核验。
          </p>
          {isLost ? (
            <p className="amber">快照已失联，无法获取最新任务批次明细。</p>
          ) : (
            rows.map((r) => (
              <div key={r.market} style={{ fontSize: 12.5 }}>
                <strong style={{ color: "var(--text-0)" }}>{r.marketLabel}：</strong>
                <span>{r.detailText}</span>
                {r.unfinishedCount > 0 && (
                  <span className="amber">（另有 {r.unfinishedCount} 个未完结历史任务）</span>
                )}
              </div>
            ))
          )}
          {!isLost && Boolean(dataGaps?.length) && (
            <div className="warn-box" style={{ marginTop: 4 }}>
              <strong>最近扫描记录的行情缺口（前 10 项）：</strong>
              {dataGaps!.slice(0, 10).map((g, idx) => (
                <div key={idx} className="mono" style={{ fontSize: 12 }}>
                  • {g}
                </div>
              ))}
            </div>
          )}
        </div>
      </details>
    </section>
  );
}
