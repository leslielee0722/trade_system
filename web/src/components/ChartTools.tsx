import type { IChartApi, Time } from "lightweight-charts";
import { useEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { Maximize2, Minimize2 } from "lucide-react";
import { useModalFocus } from "./Dialog";

interface FrameProps {
  title: string;
  readout: ReactNode;
  ranges: ReactNode;
  children: ReactNode;
}

// Keep the chart and its time scale mounted while the surrounding panel changes size.
export function ChartFrame({ title, readout, ranges, children }: FrameProps) {
  const frame = useRef<HTMLDivElement>(null);
  const [height, setHeight] = useState<number>();
  const expanded = height !== undefined;
  useModalFocus(frame, expanded, () => setHeight(undefined));
  const action = expanded ? "还原图表" : "放大图表";
  return (
    <div className="chart-slot" style={{ height }}>
      <div
        className={"chart-frame" + (expanded ? " chart-expanded" : "")}
        ref={frame}
        role={expanded ? "dialog" : "group"}
        aria-modal={expanded || undefined}
        aria-label={title}
        tabIndex={expanded ? -1 : undefined}
      >
        <div className="between chart-controls-row">
          <div className="row">
            {expanded && <strong>{title}</strong>}
            {readout}
          </div>
          <div className="row chart-presets">
            {ranges}
            <button
              aria-haspopup="dialog"
              type="button"
              className="btn btn-sm chart-expand"
              data-dialog-focus
              title={action}
              aria-label={action + " · " + title}
              onClick={() => setHeight(expanded ? undefined : frame.current?.getBoundingClientRect().height)}
            >
              {expanded ? <Minimize2 size={16} /> : <Maximize2 size={16} />}
              {expanded && <span>还原</span>}
            </button>
          </div>
        </div>
        {children}
      </div>
    </div>
  );
}

export function showBars(chart: IChartApi, length: number, count: number) {
  if (count >= length) chart.timeScale().fitContent();
  else chart.timeScale().setVisibleLogicalRange({ from: length - count - 0.5, to: length + 1 });
}

interface RangeProps {
  chart: RefObject<IChartApi | null>;
  data: unknown[];
  count: number;
  label: string;
  unit: "根" | "点";
  onChange: (range: number) => void;
}

const candleWindows = [30, 60, 120];
const equityWindows = [30, 90, 250];
export function ChartRanges({ chart, data, count, label, unit, onChange }: RangeProps) {
  const windows = unit === "根" ? candleWindows : equityWindows;
  const [active, setActive] = useState<number>();
  useEffect(() => {
    // Observe the chart, not the last button press. Panning away clears a preset.
    let release: (() => void) | undefined;
    const frame = requestAnimationFrame(() => {
      const scale = chart.current?.timeScale();
      if (!scale) return;
      const update = () => {
        const range = scale.getVisibleLogicalRange();
        if (!range) return;
        const all = range.from <= 0.5 && range.to >= count - 1.5;
        setActive(
          all
            ? count
            : windows.find(
                (n) =>
                  n < count &&
                  Math.abs(range.from - (count - n - 0.5)) < 0.75 &&
                  Math.abs(range.to - (count + 1)) < 0.75,
              ),
        );
      };
      scale.subscribeVisibleLogicalRangeChange(update);
      update();
      release = () => {
        if (chart.current?.timeScale() === scale) scale.unsubscribeVisibleLogicalRangeChange(update);
      };
    });
    return () => {
      cancelAnimationFrame(frame);
      release?.();
    };
  }, [chart, data, windows, count]);
  if (count <= 30) return null;
  return (
    <div className="chart-range" role="group" aria-label={label}>
      {[...windows.filter((n) => n < count), count].map((n) => (
        <button key={n} type="button" aria-pressed={active === n} onClick={() => onChange(n)}>
          {n === count ? "全部" : "近 " + n + " " + unit}
        </button>
      ))}
    </div>
  );
}

// The same data underlies the visible values, spoken values and crosshair.
export function cursorProps(index: number, count: number, text: string, move: (index: number) => void) {
  return {
    min: 1,
    max: count,
    step: 1,
    value: index + 1,
    "aria-valuetext": text,
    title: "拖动或按左右方向键查看，Home / End 跳到首尾",
    onChange: (e: React.ChangeEvent<HTMLInputElement>) => move(e.currentTarget.valueAsNumber - 1),
  };
}

// Lightweight Charts remembers the pointer in pixels. After a resize or pan, convert
// the selected data point back to pixels when the new scales are ready.
export function bindCursor(
  chart: IChartApi,
  selected: { current: number | null },
  move: (index: number) => void,
  hover: (time?: Time) => void,
) {
  selected.current = null;
  let frame = 0;
  const align = () => {
    if (selected.current == null || frame) return;
    frame = requestAnimationFrame(() => {
      frame = 0;
      if (selected.current == null) return;
      revealPoint(chart, selected.current);
      move(selected.current);
    });
  };
  const scale = chart.timeScale();
  scale.subscribeSizeChange(align);
  scale.subscribeVisibleLogicalRangeChange(align);
  chart.subscribeCrosshairMove(({ time }) => {
    if (selected.current == null) hover(time);
    else align();
  });
  return {
    show(index: number) {
      selected.current = index;
      align();
    },
    dispose() {
      cancelAnimationFrame(frame);
      scale.unsubscribeSizeChange(align);
      scale.unsubscribeVisibleLogicalRangeChange(align);
    },
  };
}

function revealPoint(chart: IChartApi, index: number) {
  const scale = chart.timeScale();
  const visible = scale.getVisibleLogicalRange();
  if (!visible || (index >= visible.from && index <= visible.to)) return;
  const delta = index < visible.from ? index - visible.from - 1 : index - visible.to + 1;
  scale.setVisibleLogicalRange({ from: visible.from + delta, to: visible.to + delta });
}
