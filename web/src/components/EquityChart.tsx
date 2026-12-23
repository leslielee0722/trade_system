import { useEffect, useRef } from "react";
import { ColorType, createChart, LineStyle } from "lightweight-charts";

interface Point {
  time: string;
  total_wealth: number;
  active_equity?: number;
  gross_leverage?: number;
  net_leverage?: number;
  vault_balance?: number;
}

export function EquityChart({ data, exposure = false }: { data: Point[]; exposure?: boolean }) {
  const height = exposure ? 210 : 300;
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || !data.length) return;

    const chart = createChart(el, {
      width: el.clientWidth,
      height,
      layout: {
        background: { type: ColorType.Solid, color: "#0c1118" },
        textColor: "#a1afc1",
      },
      grid: {
        vertLines: { color: "rgba(38, 49, 63, 0.55)" },
        horzLines: { color: "rgba(38, 49, 63, 0.55)" },
      },
      rightPriceScale: { borderColor: "#26313f" },
      timeScale: { borderColor: "#26313f" },
    });

    const totalSeries = chart.addAreaSeries({
      lineColor: "#53e1c2",
      topColor: "rgba(83, 225, 194, 0.25)",
      bottomColor: "rgba(83, 225, 194, 0.02)",
      lineWidth: 2,
      title: exposure ? "总杠杆 ×" : "全局总财富 (CNY)",
    });
    totalSeries.setData(data.map((p) => ({ time: p.time, value: exposure ? p.gross_leverage! : p.total_wealth })));

    if (exposure || data[0].active_equity !== undefined) {
      const activeSeries = chart.addLineSeries({
        color: "#86baff",
        lineWidth: 1,
        lineStyle: LineStyle.Dashed,
        title: exposure ? "净杠杆 ×" : "活跃净值",
      });
      activeSeries.setData(data.map((p) => ({ time: p.time, value: exposure ? p.net_leverage! : p.active_equity! })));
    }

    if (!exposure && data.some((d) => (d.vault_balance ?? 0) > 0)) {
      const vaultSeries = chart.addLineSeries({
        color: "#ffc46e",
        lineWidth: 2,
        title: "安全金库锁利",
      });
      vaultSeries.setData(data.map((p) => ({ time: p.time, value: p.vault_balance ?? 0 })));
    }

    chart.timeScale().fitContent();

    const onResize = () => {
      if (containerRef.current) chart.applyOptions({ width: containerRef.current.clientWidth });
    };
    window.addEventListener("resize", onResize);
    return () => {
      window.removeEventListener("resize", onResize);
      chart.remove();
    };
  }, [data, exposure, height]);

  return <div ref={containerRef} style={{ width: "100%", height, borderRadius: 8, overflow: "hidden" }} />;
}
