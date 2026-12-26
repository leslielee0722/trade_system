import { ArrowRight, ChevronRight, LineChart } from "lucide-react";
import type { DashboardPayload } from "../api";
import type { ScanCoverageRow } from "../utils/events";
import { fmtPct, fmtNum } from "../utils/format";
import { displayCode } from "../utils/labels";

interface Props {
  showDates: boolean;
  setShowDates?: (value: boolean) => void;
  accountSignals?: readonly Pick<DashboardPayload["entry_signals"][number], "market" | "approved">[] | null;
  rows: ScanCoverageRow[];
  snapshot: DashboardPayload;
  onInspect: (row: ScanCoverageRow) => void;
  onSignals: (row: ScanCoverageRow) => void;
}

export function MarketBoard({
  rows,
  snapshot,
  onInspect,
  onSignals,
  showDates,
  setShowDates,
  accountSignals = snapshot.entry_signals,
}: Props) {
  const directionPeriod = snapshot.framework_config?.direction_ma_period ?? 60;
  const markets = rows.map((row) => {
    const regime = snapshot.regimes?.[row.market];
    const price = regime?.benchmark_close;
    const average = regime?.daily_ma60;
    const deviation = price != null && average != null && average > 0 ? (price / average - 1) * 100 : null;
    const count =
      snapshot.has_scan || accountSignals?.length
        ? accountSignals?.filter((s) => s.approved && s.market === row.market).length
        : null;
    return { row, regime, price, average, deviation, count };
  });
  const scale = Math.max(1, ...markets.map(({ deviation }) => Math.abs(deviation ?? 0)));
  return (
    <div className="market-summary">
      <div className="between market-toolbar">
        <div className="segment" role="group" aria-label="四市场数据视图">
          <button aria-pressed={!showDates} onClick={() => setShowDates?.(false)}>
            行情概览
          </button>
          <button aria-pressed={showDates} onClick={() => setShowDates?.(true)}>
            扫描进度
          </button>
        </div>
        <small>{showDates ? "按市场收盘日核对" : "最近一次扫描 · 日线"}</small>
      </div>
      <table className="market-board" aria-label={showDates ? "各市场扫描进度" : "各市场行情与候选"}>
        <thead>
          <tr>
            <th>市场</th>
            {showDates ? (
              <>
                <th>应扫日期</th>
                <th>最近完整日</th>
                <th>分类 / 总数</th>
              </>
            ) : (
              <>
                <th>基准收盘</th>
                <th>偏离 {directionPeriod} 日均线</th>
                <th>方向</th>
              </>
            )}
            <th>候选</th>
            <th>扫描状态</th>
          </tr>
        </thead>
        <tbody>
          {markets.map(({ row, regime, price, average, deviation, count }) => (
            <tr key={row.market}>
              <th scope="row">
                <button
                  className="market-name"
                  onClick={() => onSignals(row)}
                  title={"查看" + row.marketLabel + "信号"}
                >
                  {row.marketLabel}
                  <ArrowRight size={13} />
                </button>
                {regime && !showDates && <small>{regime.benchmark}</small>}
              </th>
              {showDates ? (
                <>
                  <td data-label="应扫日期" title={row.expectedCloseFull}>
                    {row.expectedCloseShort}
                  </td>
                  <td data-label="最近完整日" title={row.lastCompleteFull}>
                    {row.lastCompleteShort}
                  </td>
                  <td data-label="分类 / 总数">{row.ratioText}</td>
                </>
              ) : (
                <>
                  <td data-label="基准收盘">
                    {fmtNum(price, price != null && price < 10 ? 4 : 2)}
                    {regime?.as_of && <small>{regime.as_of.slice(0, 10)}</small>}
                  </td>
                  <td data-label="偏离均线" title={directionPeriod + " 日均线 " + fmtNum(average)}>
                    <span className={deviation == null || deviation === 0 ? "" : deviation > 0 ? "green" : "red"}>
                      {fmtPct(deviation)}
                    </span>
                    {deviation != null && (
                      <div className="deviation" aria-hidden="true">
                        <i
                          style={{
                            width: (Math.abs(deviation) / scale) * 50 + "%",
                            [deviation < 0 ? "right" : "left"]: "50%",
                            background: deviation < 0 ? "var(--red)" : "var(--green)",
                          }}
                        />
                      </div>
                    )}
                  </td>
                  <td data-label="方向">{displayCode(regime?.direction_state || regime?.regime, "待核验")}</td>
                </>
              )}
              <td data-label="候选">
                <button
                  className="link-btn"
                  aria-label={row.marketLabel + "候选信号 " + (count ?? "—")}
                  onClick={() => onSignals(row)}
                >
                  {count ?? "—"}
                </button>
              </td>
              <td>
                <button
                  className={"scan-status " + row.tone}
                  title={row.detailText}
                  onClick={() => onInspect(row)}
                  aria-label={row.marketLabel + "扫描任务 · " + row.statusLabel}
                >
                  <i className="dot" />
                  {row.statusLabel}
                  <ChevronRight size={13} />
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      {!showDates && (
        <small className="market-caption">
          <LineChart size={14} />
          偏离按基准收盘价与 {directionPeriod} 日均线计算，横线中点为零。
        </small>
      )}
    </div>
  );
}
