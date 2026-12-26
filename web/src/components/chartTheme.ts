import { ColorType, type DeepPartial, type ChartOptions, type Time } from "lightweight-charts";

export const chartColors = {
  up: "#008367",
  down: "#cc364c",
  blue: "#195bd1",
  gold: "#a85a00",
  purple: "#7750b8",
  muted: "#53657c",
  line: "#dce3ed",
};

export const chartOptions: DeepPartial<ChartOptions> = {
  autoSize: true,
  layout: {
    background: { type: ColorType.Solid, color: "#ffffff" },
    textColor: chartColors.muted,
    fontFamily: "-apple-system, BlinkMacSystemFont, PingFang SC, Microsoft YaHei, sans-serif",
    fontSize: 12,
  },
  localization: { locale: "zh-CN", dateFormat: "yyyy-MM-dd" },
  grid: {
    vertLines: { color: "#f0f3f8" },
    horzLines: { color: "#e7ecf3" },
  },
  rightPriceScale: { borderColor: chartColors.line, entireTextOnly: true },
  timeScale: { borderColor: chartColors.line, lockVisibleTimeRangeOnResize: true },
  crosshair: {
    mode: 0,
    vertLine: { color: "#8595af", labelBackgroundColor: "#324e74" },
    horzLine: { color: "#8595af", labelBackgroundColor: "#324e74" },
  },
  handleScroll: { vertTouchDrag: false },
};

// Preserve calendar dates for daily bars. Intraday chart times are Unix seconds (UTC).
export function chartDate(time: Time): string {
  if (typeof time === "string") return time;
  if (typeof time === "number") return new Date(time * 1000).toISOString().slice(0, 16).replace("T", " ") + " UTC";
  return [time.year, String(time.month).padStart(2, "0"), String(time.day).padStart(2, "0")].join("-");
}
