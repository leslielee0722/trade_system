import { FLATTEN_STATUS_META, MARKET_LABELS, OMS_STATE_META, RECONCILE_STATUS_META } from "./format";

// Only translate display values. API payloads, IDs and unrecognised codes stay intact.
const labels: Record<string, string> = {
  ...MARKET_LABELS,
  LONG: "多头",
  SHORT: "空头",
  LONG_ONLY: "只做多",
  SHORT_ONLY: "只做空",
  NO_TRADE: "暂停交易",
  BULL: "上行",
  BEAR: "下行",
  CHOP: "震荡",
  HIGH: "高",
  MEDIUM: "中",
  LOW: "低",
  TREND_BREAKOUT: "趋势突破",
  TONY_PYRAMID_ADDON: "顺势加仓",
  BREAKOUT: "突破",
  TAILWIND: "有利",
  NEUTRAL: "中性",
  HEADWIND: "不利",
  demo: "模拟合约",
  okx: "正式合约",
  stock: "股票历史",
  live: "实盘",
  paper: "模拟",
  MA20_TRAILING: "均线跟踪离场",
  FIXED_2R: "固定 2R 止盈",
  CONNECTED_DEMO: "模拟盘已连接",
  CONNECTED_LIVE: "实盘已连接",
  DISCONNECTED: "未连接",
  SYNC_FAILED: "同步失败",
  BLOCK_NEW_ORDERS: "禁止新开仓",
  EMERGENCY_FLATTEN: "紧急全平",
  OPEN: "持仓中",
  CLOSED: "已平仓",
  OPENING: "开仓中",
  CLOSING: "平仓中",
  MARKET: "市价",
  LIMIT: "限价",
  SWAP: "永续合约",
  SPOT: "现货",
  BUY: "买入",
  SELL: "卖出",
  AUTO: "自动",
  MANUAL: "手动",
  SCHEDULED: "定时",
  STARTUP_RECOVERY: "启动补扫",
  PENDING: "等待中",
  WAITING: "等待中",
  RUNNING: "运行中",
  COMPLETED: "已完成",
  PARTIAL: "部分完成",
  FAILED: "失败",
  SKIPPED: "已跳过",
  DISABLED: "未开启",
  DEGRADED: "运行降级",
  HEALTHY: "正常",
  HALTED: "已暂停",
  ENABLED: "已启用",
  UNHEALTHY: "异常",
  NOT_STARTED: "尚未启动",
  UNVERIFIED_EXTERNAL: "尚未核实外部送达",
  VERIFIED: "已核实",
  NEVER_RECONCILED: "尚未对账",
  INVALID_TIMESTAMP: "核对时间无效",
  CONNECTED: "连接正常",
  AUTHENTICATED: "已验证",
  AUTH_FAILED: "验证失败",
  RECONNECTING: "正在重连",
  live_scan: "行情扫描",
  protect: "持仓保护",
  credit_auto: "信用模拟自动任务",
  OK: "正常",
  READY: "就绪",
  PASSED: "通过",
  BLOCKED: "受限",
  UNAVAILABLE: "不可用",
  CRITICAL: "严重",
  ERROR: "错误",
  WARN: "警告",
  WARNING: "警告",
  INFO: "提示",
  MISSING: "缺失",
  INCOMPLETE: "不完整",
  INSUFFICIENT: "不足",
  WARMUP_INSUFFICIENT: "预热不足",
  SIGNAL_APPROVED: "候选通过",
  SIGNAL_BLOCKED: "信号被拒",
  SIGNAL_EXPIRED: "信号过期",
  NO_SIGNAL: "未触发信号",
  OPEN_POSITION: "已有持仓",
  SUSPENDED: "停牌",
  NOT_EVALUATED: "尚未评估",
  BENCHMARK_STALE: "基准行情过期",
  DOWNLOAD_TIMEOUT: "行情下载超时",
  STORAGE_ERROR: "行情存储异常",
  OK_RECOVERY: "补扫完成",
  UNIVERSE_LOAD_FAILED: "标的池加载失败",
  EXHAUSTED: "重试次数已用完",
  INTERRUPTED: "已中断",
  CONTRACT_CLOCK_UNALIGNED: "收盘时间未对齐",
  NON_TRADING_DAY_DIVERGENCE_XNYS_VS_24X7_SWAP: "美股休市日与全天交易的永续合约交易日不一致",
  DUAL_CLOCK_PENDING_OKX_1DUTC_CLOSE: "等待 OKX 按世界时结算日线",
  DATA_GAP: "行情缺口",
  DATA_MISSING: "数据缺失",
  STALE_DATA: "行情过期",
  MISSING_STOP: "缺少止损单",
  POSITION_MISMATCH: "持仓差异",
  SIZE_MISMATCH: "数量差异",
  UNKNOWN_FROZEN: "回报未知，已冻结",
  STOP_LOSS: "触发止损",
  TAKE_PROFIT: "止盈",
  TRAILING_STOP: "跟踪止损",
  MANUAL_CLOSE: "手动平仓",
  MANUAL_EXIT: "手动平仓",
  startup_recovery: "启动补扫",
  FRESH_MATCHED: "近期核对一致",
  PENDING_EXITS: "存在待退出持仓",
  "1D": "日线",
  "1d": "日线",
  "4H": "4 小时",
  "1H": "1 小时",
  "1W": "周线",
};

export function displayCode(value: string | null | undefined, empty = "—"): string {
  if (!value) return empty;
  if (value.startsWith("CONTRACT_CLOCK_UNALIGNED:")) {
    const reason = value.slice("CONTRACT_CLOCK_UNALIGNED:".length);
    return "收盘时间未对齐，" + (Object.hasOwnProperty.call(labels, reason) ? labels[reason] : reason);
  }
  if (/^DATA_GAPS:[0-9]+$/.test(value)) return "行情缺口 " + value.slice(10) + " 项";
  for (const list of [RECONCILE_STATUS_META, FLATTEN_STATUS_META, OMS_STATE_META]) {
    if (Object.hasOwnProperty.call(list, value)) return list[value].label;
  }
  return Object.hasOwnProperty.call(labels, value) ? labels[value] : value;
}

const workerMessages: Record<string, string> = {
  JOB_FAILED: "任务失败",
  JOB_DEGRADED: "任务降级",
  LEASE_CONTENTION_TIMEOUT: "等待执行权超时",
  PROTECTION_INEFFECTIVE: "保护未生效",
  SCAN_COVERAGE_QUERY_FAILED: "扫描覆盖查询失败",
  SCAN_COVERAGE_GAPS: "扫描有缺口",
  NEVER_RECONCILED: "尚未对账",
  STALE_RECONCILE: "对账已过期",
  INCOMPLETE_OR_DEGRADED: "未完整覆盖或已降级",
  NO_JOB: "尚无任务",
  DATA_STALE: "数据已过期",
  HEARTBEAT_STALE: "后台心跳超时",
  CONFIG_OR_MARKETS_MISMATCH: "配置或市场不一致",
  COMMIT_MISMATCH: "版本不一致",
};

// Preserve dates, IDs and unfamiliar diagnostics. The raw report remains available in Settings.
export function workerReason(raw: string): string {
  return raw.replace(/[a-zA-Z_][a-zA-Z_0-9]*/g, (code) =>
    Object.hasOwnProperty.call(workerMessages, code) ? workerMessages[code] : displayCode(code),
  );
}

// Worker gaps are MARKET:YYYY-MM-DD:REASON, where the reason may itself include a colon.
export function scanGapLabel(gap: string): string {
  const [market, date, ...reason] = gap.split(":");
  if (!date || !reason.length) return gap;
  return [displayCode(market), date, displayCode(reason.join(":"))].join(" · ");
}
