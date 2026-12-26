import { useEffect, useRef, useState } from "react";
import { createChart, LineStyle } from "lightweight-charts";
import { fmtNum } from "../utils/format";
import { chartColors, chartDate, chartOptions } from "./chartTheme";

interface Point {
  time: string;
  total_wealth: number;
  active_equity?: number;
  gross_leverage?: number;
  net_leverage?: number;
  vault_balance?: number;
}

export function EquityChart({ data, exposure = false }: { data: Point[]; exposure?: boolean }) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const [date, setDate] = useState<string | null>(null);
  const hasActive = data.some((p) => (exposure ? p.net_leverage : p.active_equity) != null);
  const hasVault = !exposure && data.some((p) => (p.vault_balance ?? 0) > 0);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || !data.length) return;
    const chart = createChart(el, chartOptions);
    const totalSeries = chart.addAreaSeries({
      lineColor: chartColors.blue,
      topColor: "#d5e6ff",
      bottomColor: "#ffffff00",
      lineWidth: 2,
      priceLineVisible: false,
    });
    const values = (field: keyof Omit<Point, "time">) =>
      data.map((p) => {
        const value = p[field];
        return value == null ? { time: p.time } : { time: p.time, value };
      });
    totalSeries.setData(values(exposure ? "gross_leverage" : "total_wealth"));
    if (hasActive) {
      const series = chart.addLineSeries({
        color: chartColors.up,
        lineWidth: 2,
        lineStyle: LineStyle.Dashed,
        priceLineVisible: false,
        lastValueVisible: false,
      });
      series.setData(values(exposure ? "net_leverage" : "active_equity"));
    }
    if (hasVault) {
      const series = chart.addLineSeries({
        color: chartColors.gold,
        lineWidth: 2,
        priceLineVisible: false,
        lastValueVisible: false,
      });
      series.setData(values("vault_balance"));
    }
    chart.subscribeCrosshairMove(({ time }) => setDate(time == null ? null : chartDate(time)));
    chart.timeScale().fitContent();
    return () => chart.remove();
  }, [data, exposure, hasActive, hasVault]);

  const point = data.find((p) => p.time === date) ?? data[data.length - 1];
  if (!point) return <div className="empty-state">暂无曲线数据</div>;
  return (
    <div className="chart-frame">
      <div className="chart-readout">
        <strong>{point.time}</strong>
        <span className="blue">
          {exposure ? "总杠杆 " + fmtNum(point.gross_leverage) + " 倍" : "总权益 ¥" + fmtNum(point.total_wealth)}
        </span>
        {hasActive && (
          <span className="green">
            {exposure
              ? "净杠杆 " + fmtNum(point.net_leverage) + " 倍"
              : "活跃净值 ¥" + fmtNum(point.active_equity)}
          </span>
        )}
        {hasVault && <span className="amber">锁定收益 ¥{fmtNum(point.vault_balance)}</span>}
      </div>
      <div
        ref={containerRef}
        className={exposure ? "exposure-canvas" : "equity-canvas"}
        aria-label={exposure ? "杠杆变化" : "组合净值变化"}
      />
    </div>
  );
}
