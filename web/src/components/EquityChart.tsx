import type { ResearchPayload } from "../api";
import { useEffect, useRef, useState } from "react";
import { ChartFrame, ChartRanges, cursorProps, bindCursor, showBars } from "./ChartTools";
import { createChart, LineStyle, type IChartApi } from "lightweight-charts";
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
  // Async redraws also emit crosshair events. A keyboard or slider selection
  // owns the readout until the user interacts with the plot again.
  const pinned = useRef<number | null>(null);
  const followPointer = () => {
    pinned.current = null;
  };
  const chartRef = useRef<IChartApi | null>(null);
  const cursor = useRef<((index: number) => void) | null>(null);
  const [date, setDate] = useState<string | null>(null);
  const hasActive = data.some((p) => (exposure ? p.net_leverage : p.active_equity) != null);
  const hasVault = !exposure && data.some((p) => (p.vault_balance ?? 0) > 0);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || !data.length) return;
    const chart = createChart(el, chartOptions);
    chartRef.current = chart;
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
        return value == null || !Number.isFinite(value) ? { time: p.time } : { time: p.time, value };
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
    const tracking = bindCursor(
      chart,
      pinned,
      (i) => {
        const point = data[i];
        const value = exposure ? point.gross_leverage : point.total_wealth;
        if (value != null && Number.isFinite(value)) chart.setCrosshairPosition(value, point.time, totalSeries);
        else chart.clearCrosshairPosition();
      },
      (time) => setDate(time == null ? null : chartDate(time)),
    );
    cursor.current = (i) => {
      tracking.show(i);
      setDate(data[i].time);
    };
    chart.timeScale().fitContent();
    return () => {
      chartRef.current = null;
      tracking.dispose();
      cursor.current = null;
      chart.remove();
    };
  }, [data, exposure, hasActive, hasVault]);

  const selected = date ? data.findIndex((p) => p.time === date) : -1;
  const index = selected < 0 ? data.length - 1 : selected;
  const point = data[index];
  if (!point) return <div className="empty-state">暂无曲线数据</div>;
  return (
    <ChartFrame
      title={exposure ? "组合杠杆变化" : "组合净值"}
      readout={<strong className="chart-readout">{point.time}</strong>}
      ranges={
        <ChartRanges
          chart={chartRef} data={data}
          count={data.length}
          label={exposure ? "杠杆显示范围" : "净值显示范围"}
          unit="点"
          onChange={(count) => {
            pinned.current = null;
            chartRef.current?.clearCrosshairPosition();
            setDate(null);
            if (chartRef.current) showBars(chartRef.current, data.length, count);
          }}
        />
      }
    >
      <div className="chart-readout">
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
        onWheelCapture={followPointer}
        onPointerDownCapture={followPointer}
        onPointerMoveCapture={followPointer}
        ref={containerRef}
        className={exposure ? "exposure-canvas" : "equity-canvas"}
      />
      <div className="chart-cursor">
        <span>逐点查看</span>
        <input
          type="range"
          aria-label={exposure ? "杠杆变化" : "组合净值变化"}
          {...cursorProps(
            index,
            data.length,
            [
              point.time,
              exposure ? "总杠杆 " + fmtNum(point.gross_leverage) : "总权益 " + fmtNum(point.total_wealth),
              ...(hasActive
                ? [exposure ? "净杠杆 " + fmtNum(point.net_leverage) : "活跃净值 " + fmtNum(point.active_equity)]
                : []),
              ...(hasVault ? ["锁定收益 " + fmtNum(point.vault_balance)] : []),
            ].join("，"),
            (i) => cursor.current?.(i),
          )}
        />
        <span className="mono">
          {index + 1} / {data.length}
        </span>
      </div>
    </ChartFrame>
  );
}

export function ExposureHistory({ research }: { research: ResearchPayload }) {
  const { global_summary: gs, global_equity_curve: data } = research;
  if (!data?.length || data.some((p) => p.gross_leverage == null || p.net_leverage == null)) return null;
  return (
    <section className="card">
      <div className="card-header">
        <div>
          <div className="card-title">组合杠杆变化</div>
          <div className="card-subtitle">日末名义敞口 ÷ 组合权益 · 总杠杆按绝对值相加，净杠杆保留多空方向</div>
        </div>
        <div className="card-subtitle">
          总杠杆峰值日 {gs.peak_gross_date ?? "—"} · 净杠杆绝对值峰值 {gs.peak_abs_net ?? "—"}×
        </div>
      </div>
      <EquityChart data={data} exposure />
    </section>
  );
}
