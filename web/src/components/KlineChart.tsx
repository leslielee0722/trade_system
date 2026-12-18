import { useEffect, useRef } from "react";
import { ColorType, createChart, LineStyle, type Time } from "lightweight-charts";
import type { ChartPayload } from "../api";

interface Props {
  data: ChartPayload;
  showMA: boolean;
  showKAMA: boolean;
  showVegas: boolean;
  showMarkers: boolean;
}

export function KlineChart({ data, showMA, showKAMA, showVegas, showMarkers }: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || !data.candles.length) return;

    const chart = createChart(el, {
      width: el.clientWidth,
      height: 470,
      layout: {
        background: { type: ColorType.Solid, color: "#0b1120" },
        textColor: "#94a3b8",
      },
      grid: {
        vertLines: { color: "rgba(37, 50, 74, 0.35)" },
        horzLines: { color: "rgba(37, 50, 74, 0.35)" },
      },
      rightPriceScale: {
        borderColor: "#25324a",
      },
      timeScale: {
        borderColor: "#25324a",
        timeVisible: true,
      },
      crosshair: {
        mode: 0,
      },
    });

    const candleSeries = chart.addCandlestickSeries({
      upColor: "#10b981",
      downColor: "#ef4444",
      borderUpColor: "#10b981",
      borderDownColor: "#ef4444",
      wickUpColor: "#10b981",
      wickDownColor: "#ef4444",
    });

    candleSeries.setData(
      data.candles.map((c) => ({
        time: c.time as Time,
        open: c.open,
        high: c.high,
        low: c.low,
        close: c.close,
      }))
    );

    if (showMarkers && data.markers.length > 0) {
      candleSeries.setMarkers(
        data.markers.map((m) => ({
          time: m.time as Time,
          position: m.position,
          color: m.color,
          shape: m.shape,
          text: m.text,
        }))
      );
    }

    for (const pl of data.price_lines) {
      candleSeries.createPriceLine({
        price: pl.price,
        color: pl.color,
        lineWidth: 2,
        lineStyle: LineStyle.Dashed,
        axisLabelVisible: true,
        title: pl.title,
      });
    }

    // Volume histogram at bottom 18%
    const volSeries = chart.addHistogramSeries({
      priceFormat: { type: "volume" },
      priceScaleId: "",
    });
    volSeries.priceScale().applyOptions({
      scaleMargins: { top: 0.82, bottom: 0 },
    });
    volSeries.setData(
      data.candles.map((c) => ({
        time: c.time as Time,
        value: c.volume,
        color: c.close >= c.open ? "rgba(16, 185, 129, 0.25)" : "rgba(239, 68, 68, 0.25)",
      }))
    );

    if (showMA) {
      const ma20Series = chart.addLineSeries({ color: "#38bdf8", lineWidth: 2, title: "执行MA20" });
      ma20Series.setData(
        data.indicators.filter((d) => d.ma20 !== null).map((d) => ({ time: d.time as Time, value: d.ma20 as number }))
      );
      const ma60Series = chart.addLineSeries({ color: "#f59e0b", lineWidth: 2, title: "日线MA60" });
      ma60Series.setData(
        data.indicators.filter((d) => d.ma60 !== null).map((d) => ({ time: d.time as Time, value: d.ma60 as number }))
      );
    }

    if (showKAMA) {
      const kamaSeries = chart.addLineSeries({ color: "#a78bfa", lineWidth: 2, title: "KAMA" });
      kamaSeries.setData(
        data.indicators.filter((d) => d.kama !== null).map((d) => ({ time: d.time as Time, value: d.kama as number }))
      );
    }

    if (showVegas) {
      const vf = chart.addLineSeries({ color: "#14b8a6", lineWidth: 1, lineStyle: LineStyle.Dotted, title: "EMA144" });
      vf.setData(
        data.indicators.filter((d) => d.vegas_fast !== null).map((d) => ({ time: d.time as Time, value: d.vegas_fast as number }))
      );
      const vs = chart.addLineSeries({ color: "#0d9488", lineWidth: 1, lineStyle: LineStyle.Dotted, title: "EMA169" });
      vs.setData(
        data.indicators.filter((d) => d.vegas_slow !== null).map((d) => ({ time: d.time as Time, value: d.vegas_slow as number }))
      );
    }

    chart.timeScale().fitContent();

    const onResize = () => {
      if (containerRef.current) {
        chart.applyOptions({ width: containerRef.current.clientWidth });
      }
    };
    window.addEventListener("resize", onResize);
    return () => {
      window.removeEventListener("resize", onResize);
      chart.remove();
    };
  }, [data, showMA, showKAMA, showVegas, showMarkers]);

  return <div ref={containerRef} style={{ width: "100%", height: 470 }} />;
}
