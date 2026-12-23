import { useEffect, useRef } from "react";
import { ColorType, createChart, LineStyle, type Time } from "lightweight-charts";
import type { ChartPayload } from "../api";

interface Props {
  data: ChartPayload;
  showMA: boolean;
  showMarkers: boolean;
}

export function KlineChart({ data, showMA, showMarkers }: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const el = containerRef.current;
    if (!el || !data.candles.length) return;

    const chart = createChart(el, {
      width: el.clientWidth,
      height: 430,
      layout: {
        background: { type: ColorType.Solid, color: "#0c1118" },
        textColor: "#a1afc1",
      },
      grid: {
        vertLines: { color: "rgba(38, 49, 63, 0.55)" },
        horzLines: { color: "rgba(38, 49, 63, 0.55)" },
      },
      rightPriceScale: {
        borderColor: "#26313f",
      },
      timeScale: {
        borderColor: "#26313f",
        timeVisible: true,
      },
      crosshair: {
        mode: 0,
      },
    });

    const candleSeries = chart.addCandlestickSeries({
      upColor: "#53e1c2",
      downColor: "#ff9186",
      borderUpColor: "#53e1c2",
      borderDownColor: "#ff9186",
      wickUpColor: "#53e1c2",
      wickDownColor: "#ff9186",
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
        lineStyle: pl.style === "solid" ? LineStyle.Solid : LineStyle.Dashed,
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
        color: c.close >= c.open ? "rgba(83, 225, 194, 0.24)" : "rgba(255, 145, 134, 0.24)",
      }))
    );

    if (showMA) {
      const ma20Series = chart.addLineSeries({
        color: "#86baff",
        lineWidth: 2,
        title: `执行MA${data.trail_ma_period || 30}`,
      });
      ma20Series.setData(
        data.indicators
          .filter((d) => d.ma20 !== null)
          .map((d) => ({ time: d.time as Time, value: d.ma20 as number }))
      );
      const ma60Series = chart.addLineSeries({ color: "#ffc46e", lineWidth: 2, title: "日线MA60" });
      ma60Series.setData(
        data.indicators
          .filter((d) => d.ma60 !== null)
          .map((d) => ({ time: d.time as Time, value: d.ma60 as number }))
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
  }, [data, showMA, showMarkers]);

  return <div ref={containerRef} style={{ width: "100%", height: 430, borderRadius: 8, overflow: "hidden" }} />;
}
