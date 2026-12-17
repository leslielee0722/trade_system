import { useEffect, useRef } from "react";
import { ColorType, createChart, LineStyle } from "lightweight-charts";

interface Point {
  time: string;
  total_wealth: number;
  active_equity?: number;
  vault_balance?: number;
}

export function EquityChart({ data }: { data: Point[] }) {
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || !data.length) return;

    const chart = createChart(el, {
      width: el.clientWidth,
      height: 320,
      layout: {
        background: { type: ColorType.Solid, color: "#0b1120" },
        textColor: "#94a3b8",
      },
      grid: {
        vertLines: { color: "rgba(37, 50, 74, 0.35)" },
        horzLines: { color: "rgba(37, 50, 74, 0.35)" },
      },
      rightPriceScale: { borderColor: "#25324a" },
      timeScale: { borderColor: "#25324a" },
    });

    const totalSeries = chart.addAreaSeries({
      lineColor: "#10b981",
      topColor: "rgba(16, 185, 129, 0.28)",
      bottomColor: "rgba(16, 185, 129, 0.02)",
      lineWidth: 2,
      title: "全局总财富 (CNY)",
    });
    totalSeries.setData(data.map((p) => ({ time: p.time, value: p.total_wealth })));

    if (data[0].active_equity !== undefined) {
      const activeSeries = chart.addLineSeries({
        color: "#38bdf8",
        lineWidth: 1,
        lineStyle: LineStyle.Dashed,
        title: "活跃净值",
      });
      activeSeries.setData(data.map((p) => ({ time: p.time, value: p.active_equity as number })));
    }

    if (data.some((d) => (d.vault_balance ?? 0) > 0)) {
      const vaultSeries = chart.addLineSeries({
        color: "#f59e0b",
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
  }, [data]);

  return <div ref={containerRef} style={{ width: "100%", height: 320 }} />;
}
