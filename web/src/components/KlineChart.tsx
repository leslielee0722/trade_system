import { useLayoutEffect, useEffect, useMemo, useRef, useState } from "react";
import { createChart, LineStyle, type IChartApi, type Time } from "lightweight-charts";
import type { ChartPayload } from "../api";
import { fmtNum, fmtPct, fmtPrice } from "../utils/format";
import { ChartFrame, ChartRanges, cursorProps, bindCursor, showBars } from "./ChartTools";
import { chartColors, chartDate, chartOptions } from "./chartTheme";

const noIndicators: NonNullable<ChartPayload["indicators"]> = [];
const noMarkers: ChartPayload["markers"] = [];
const noLines: ChartPayload["price_lines"] = [];
// Volatile chart state contains only market data. Never persist account overlays or orders.
interface Viewport {
  from: number;
  to: number;
  lastBar: string | number;
  selected?: string | number;
}
const recentViews = new Map<string, Viewport>();
interface Props {
  data: ChartPayload;
  showMA: boolean;
  showMarkers: boolean;
  directionPeriod?: number;
}

export function KlineChart({ data, showMA, showMarkers, directionPeriod = 60 }: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const cursor = useRef<((index: number) => void) | null>(null);
  // Async redraws also emit crosshair events. A keyboard or slider selection
  // owns the readout until the user interacts with the plot again.
  const pinned = useRef<number | null>(null);
  const followPointer = () => {
    pinned.current = null;
  };
  const chartRef = useRef<IChartApi | null>(null);
  const updatePriceLines = useRef<((lines: ChartPayload["price_lines"]) => void) | null>(null);
  const setOverlays = useRef<((averages: boolean, signals: boolean) => void) | null>(null);
  const [hoverTime, setHoverTime] = useState<string | null>(null);
  const { candles, indicators = noIndicators, markers = noMarkers, price_lines = noLines } = data;
  const barByTime = useMemo(
    () => new Map(candles.map((bar, index) => [chartDate(bar.time as Time), index])),
    [candles],
  );
  const indicatorByTime = useMemo(() => new Map(indicators.map((d) => [d.time, d])), [indicators]);

  useLayoutEffect(() => {
    const el = containerRef.current;
    if (!el || !candles.length) return;
    const chart = createChart(el, {
      ...chartOptions,
      timeScale: { ...chartOptions.timeScale, timeVisible: typeof candles[0].time === "number" },
      rightPriceScale: { ...chartOptions.rightPriceScale, scaleMargins: { top: 0.1, bottom: 0.23 } },
    });
    chartRef.current = chart;
    const precision = candles.some((c) => c.low < 10) ? 4 : candles.some((c) => c.low < 1000) ? 3 : 2;
    const series = chart.addCandlestickSeries({
      upColor: chartColors.up,
      downColor: chartColors.down,
      borderUpColor: chartColors.up,
      borderDownColor: chartColors.down,
      wickUpColor: chartColors.up,
      wickDownColor: chartColors.down,
      priceFormat: { type: "price", precision, minMove: 10 ** -precision },
    });
    series.setData(candles.map((c) => ({ ...c, time: c.time as Time })));
    const signals = markers.map((m) => ({
      time: m.time as Time,
      position: m.position,
      shape: m.shape,
      text: m.text,
      color: m.shape === "arrowUp" ? chartColors.up : chartColors.down,
    }));
    // Changing an account must remove the previous ledger's levels before paint
    // while keeping the visible candle range, crosshair and user-selected overlays.
    let levels: ReturnType<typeof series.createPriceLine>[] = [];
    updatePriceLines.current = (lines) => {
      for (const level of levels) series.removePriceLine(level);
      levels = lines.map((line) =>
        series.createPriceLine({
          price: line.price,
          color: line.title.includes("止损")
            ? chartColors.down
            : line.kind === "confirmed"
              ? chartColors.blue
              : chartColors.muted,
          lineWidth: 1,
          lineStyle: line.style === "solid" ? LineStyle.Solid : LineStyle.Dashed,
          axisLabelVisible: true,
          title: line.title.replace("LONG", "多头").replace("SHORT", "空头"),
        }),
      );
    };

    const volume = chart.addHistogramSeries({
      priceFormat: { type: "volume" },
      priceScaleId: "",
      lastValueVisible: false,
      priceLineVisible: false,
    });
    volume.priceScale().applyOptions({ scaleMargins: { top: 0.84, bottom: 0 } });
    volume.setData(
      candles.map((c) => ({
        time: c.time as Time,
        value: c.volume,
        color: c.close >= c.open ? "#87cbb9" : "#f3a9b2",
      })),
    );

    const averages = (["ma20", "ma60"] as const).map((key) => {
      const ma = chart.addLineSeries({
        color: key === "ma20" ? chartColors.blue : chartColors.gold,
        lineWidth: 2,
        priceLineVisible: false,
        lastValueVisible: false,
      });
      ma.setData(
        indicators.map((d) =>
          d[key] == null ? { time: d.time as Time } : { time: d.time as Time, value: d[key] },
        ),
      );
      return ma;
    });
    // Toggle layers in place so a zoomed-in view does not jump back to the latest 120 bars.
    setOverlays.current = (visible, showSignals) => {
      for (const ma of averages) ma.applyOptions({ visible });
      series.setMarkers(showSignals ? signals : []);
    };
    const tracking = bindCursor(
      chart,
      pinned,
      (i) => {
        const bar = candles[i];
        chart.setCrosshairPosition(bar.close, bar.time as Time, series);
      },
      (time) => setHoverTime(time == null ? null : chartDate(time)),
    );
    cursor.current = (i) => {
      tracking.show(i);
      setHoverTime(chartDate(candles[i].time as Time));
    };
    const key = [data.market, data.symbol, data.timeframe].join("/");
    const lastBar = candles[candles.length - 1].time;
    const view = recentViews.get(key);
    if (view && view.lastBar === lastBar && view.from < view.to && view.to >= 0 && view.from < candles.length) {
      chart.timeScale().setVisibleLogicalRange({ from: view.from, to: view.to });
      if (view.selected != null) {
        const index = candles.findIndex((c) => c.time === view.selected);
        if (index >= 0) cursor.current(index);
      }
    } else {
      showBars(chart, candles.length, 120);
      setHoverTime(null);
    }
    return () => {
      const range = chart.timeScale().getVisibleLogicalRange();
      if (range && Number.isFinite(range.from) && Number.isFinite(range.to)) {
        recentViews.delete(key);
        recentViews.set(key, {
          ...range,
          lastBar,
          selected: pinned.current == null ? undefined : candles[pinned.current]?.time,
        });
        if (recentViews.size > 24) recentViews.delete(recentViews.keys().next().value!);
      }
      updatePriceLines.current = null;
      setOverlays.current = null;
      tracking.dispose();
      cursor.current = null;
      chartRef.current = null;
      chart.remove();
    };
  }, [candles, indicators, markers, data.market, data.symbol, data.timeframe]);

  useLayoutEffect(() => {
    updatePriceLines.current?.(price_lines);
  }, [candles, indicators, markers, price_lines]);

  useEffect(() => {
    setOverlays.current?.(showMA, showMarkers);
  }, [candles, indicators, markers, showMA, showMarkers]);

  if (!candles.length) return <div className="empty-state">尚无可展示的 K 线记录</div>;
  const index = barByTime.get(hoverTime ?? "") ?? candles.length - 1;
  const bar = candles[index];
  const prev = candles[index - 1]?.close;
  const change = prev > 0 ? (bar.close / prev - 1) * 100 : null;
  const averages = indicatorByTime.get(bar.time);

  return (
    <ChartFrame
      title={data.symbol + " · K 线与成交量"}
      readout={
        <div className="chart-readout" aria-label="当前 K 线数据">
          <strong>{chartDate(bar.time as Time)}</strong>
          {change != null && (
            <strong className={change === 0 ? "" : change > 0 ? "green" : "red"}>{fmtPct(change)}</strong>
          )}
        </div>
      }
      ranges={
        <ChartRanges
          chart={chartRef}
          data={candles}
          count={candles.length}
          unit="根"
          label="K 线显示范围"
          onChange={(n) => {
            pinned.current = null;
            chartRef.current?.clearCrosshairPosition();
            setHoverTime(null);
            if (chartRef.current) showBars(chartRef.current, candles.length, n);
          }}
        />
      }
    >
      <div className="chart-readout">
        <span>
          开 <b>{fmtPrice(bar.open)}</b>
        </span>
        <span>
          高 <b>{fmtPrice(bar.high)}</b>
        </span>
        <span>
          低 <b>{fmtPrice(bar.low)}</b>
        </span>
        <span>
          收 <b>{fmtPrice(bar.close)}</b>
        </span>
        <span>
          成交量 <b>{fmtNum(bar.volume, 2)}</b>
        </span>
      </div>
      {showMA && (
        <div className="chart-readout">
          <span className="blue">
            执行均线 {data.trail_ma_period || 30}　{fmtPrice(averages?.ma20)}
          </span>
          <span className="amber">
            日均线 {directionPeriod}　{fmtPrice(averages?.ma60)}
          </span>
        </div>
      )}
      <div
        className="price-canvas"
        onWheelCapture={followPointer}
        onPointerDownCapture={followPointer}
        onPointerMoveCapture={followPointer}
        ref={containerRef}
      />
      <div className="chart-cursor">
        <span>逐点查看</span>
        <input
          type="range"
          aria-label={data.symbol + " 价格走势与成交量"}
          {...cursorProps(
            index,
            candles.length,
            [
              chartDate(bar.time as Time),
              "开 " + fmtPrice(bar.open),
              "高 " + fmtPrice(bar.high),
              "低 " + fmtPrice(bar.low),
              "收 " + fmtPrice(bar.close),
              "成交量 " + fmtNum(bar.volume),
            ].join("，"),
            (i) => cursor.current?.(i),
          )}
        />
        <span className="mono">
          {index + 1} / {candles.length}
        </span>
      </div>
    </ChartFrame>
  );
}
