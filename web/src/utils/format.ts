/* Unified status dictionary, Beijing-first time formatting, close-date preservation & alert deduplication */

import type { AlertItem, DashboardPayload, EntrySignal, FrameworkConfig, Market } from "../api";
import type { DisplayTimezone } from "../types/navigation";

export const MARKET_LABELS: Record<Market, string> = {
  A_SHARE: "A 股",
  US_STOCK: "美股合约",
  COMMODITY: "大宗商品合约",
  BTC: "BTC 合约",
};

export const MARKET_TF_LABELS: Record<Market, string> = {
  A_SHARE: "日线 1D · 上海收盘日",
  US_STOCK: "日线 1D · OKX 永续 / 纽约收盘日",
  COMMODITY: "日线 1D · OKX 24x7 UTC",
  BTC: "日线 1D · OKX 24x7 UTC",
};

export const MARKET_CALENDAR_META: Record<Market, { tzName: string; closeLabel: string }> = {
  A_SHARE: { tzName: "上海时间", closeLabel: "上海市场日历" },
  US_STOCK: { tzName: "纽约时间", closeLabel: "纽约市场日历" },
  COMMODITY: { tzName: "UTC", closeLabel: "OKX 24x7 UTC 日历" },
  BTC: { tzName: "UTC", closeLabel: "OKX 24x7 UTC 日历" },
};

export const COMMODITY_BASES = new Set(["XAU", "XAG", "XPT", "XPD", "XCU", "CL", "BZ", "NG"]);

export interface StatusMeta {
  label: string;
  badgeClass: string;
  description: string;
  nextAction: string;
}

export const RECONCILE_STATUS_META: Record<string, StatusMeta> = {
  MATCHED: {
    label: "核对一致",
    badgeClass: "badge-ok",
    description: "交易所仓位与保护止损单均与本地账本一致",
    nextAction: "可结合单笔预检结果正常操作",
  },
  MISMATCH: {
    label: "核对有差异",
    badgeClass: "badge-danger",
    description: "发现持仓数量差异或缺少交易所保护止损单",
    nextAction: "已限制 OKX 增仓；请核查成交与止损单并重新对账",
  },
  UNKNOWN: {
    label: "核验待确认",
    badgeClass: "badge-warn",
    description: "查询交易所保护单或持仓超时/失败，无法确认保护覆盖",
    nextAction: "已暂停自动交易并限制增仓；请重查对账",
  },
  STALE: {
    label: "对账已过期",
    badgeClass: "badge-warn",
    description: "距离上次成功对账已超过 5 分钟",
    nextAction: "请先执行重新对账刷新状态后再提交新委托",
  },
  NEVER_RUN: {
    label: "尚未对账",
    badgeClass: "badge-warn",
    description: "当前尚未运行本地账本与交易所的核对",
    nextAction: "请在风控与对账页执行首次对账",
  },
  SKIPPED_NOT_CONFIGURED: {
    label: "未接入交易所",
    badgeClass: "badge-neutral",
    description: "未配置 OKX API 密钥，仅维护本地账本",
    nextAction: "如需交易 OKX 请前往设置页配置密钥",
  },
};

export const FLATTEN_STATUS_META: Record<string, StatusMeta> = {
  FLATTEN_CONFIRMED: {
    label: "全平已确认",
    badgeClass: "badge-warn",
    description: "已复查交易所仓位为 0，系统已保持禁止新开仓 (BLOCK_NEW_ORDERS)",
    nextAction: "请复核残余挂单与本地账本差异，人工确认后再解除限制",
  },
  EMERGENCY_FLATTEN_SKIPPED: {
    label: "未执行全平",
    badgeClass: "badge-warn",
    description: "模拟盘未连接",
    nextAction: "请人工核对委托和仓位",
  },
  FLATTEN_FAILED: {
    label: "全平未确认",
    badgeClass: "badge-danger",
    description: "紧急平仓请求存在失败或交易所仍有残留持仓",
    nextAction: "保持紧急冻结与升级告警，请立即登录 OKX 人工处置或重试强平",
  },
};

export const DD_TIER_META: Record<string, { label: string; shortLabel: string; badgeClass: string }> = {
  NORMAL: { label: "常态风控 (1.0x)", shortLabel: "常规档", badgeClass: "badge-neutral" },
  TIER1_DEFENSE: { label: "一档降仓防守", shortLabel: "一档防守", badgeClass: "badge-warn" },
  TIER2_DEFENSE: { label: "二档受限试仓", shortLabel: "二档受限", badgeClass: "badge-danger" },
  HALT: { label: "触发回撤停机线", shortLabel: "停机熔断", badgeClass: "badge-danger" },
};

export function orderEnvironment(value: number) {
  return value === 1 ? "模拟盘" : value === 0 ? "实盘" : "环境待核实";
}

// Recent orders are bounded. The separate pending list can contain older rows
// and is read later by the server. Prefer its version of a matching order.
export function snapshotOrders(data: DashboardPayload) {
  // Scope to the visible account first. The same client ID can exist in both environments.
  const current=Number(data.okx_config?.simulated);
  const pending = (data.pending_oms ?? []).filter(o=>o.simulated===current);
  const ids = new Set(pending.map(o => o.cl_ord_id));
  return [...pending, ...(data.oms_orders ?? []).filter(o => o.simulated===current && !ids.has(o.cl_ord_id))];
}

const pendingStates = new Set(["CREATED", "UNKNOWN_NEED_CHECK", "PENDING_RECONCILIATION", "SUBMITTED", "PARTIALLY_FILLED"]);

export function pendingOrders<T extends { cl_ord_id: string; state: string }>(data: {
  pending_oms?: T[];
  oms_orders?: T[];
}) {
  const pending = data.pending_oms ?? [];
  const ids = new Set(pending.map(o => o.cl_ord_id));
  return [...pending, ...(data.oms_orders ?? []).filter(o => !ids.has(o.cl_ord_id) && pendingStates.has(o.state))];
}

export const OMS_STATE_META: Record<string, { label: string; badgeClass: string }> = {
  FILLED: { label: "全部成交", badgeClass: "badge-ok" },
  PARTIALLY_FILLED: { label: "部分成交", badgeClass: "badge-accent" },
  PARTIALLY_FILLED_CANCELED: { label: "部分成交已撤余", badgeClass: "badge-warn" },
  PENDING_RECONCILIATION: { label: "待确认对账", badgeClass: "badge-warn" },
  UNKNOWN_NEED_CHECK: { label: "回报未知待核对", badgeClass: "badge-warn" },
  CREATED: { label: "已创建待发送", badgeClass: "badge-warn" },
  SUBMITTED: { label: "已受理待回报", badgeClass: "badge-warn" },
  REJECTED: { label: "已拒绝", badgeClass: "badge-danger" },
  CANCELED: { label: "已撤单", badgeClass: "badge-neutral" },
};

export function fmtNum(val: number | null | undefined, digits = 2): string {
  if (val == null || !Number.isFinite(val)) return "—";
  return val.toLocaleString("zh-CN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function fmtSignedNum(val: number | null | undefined, digits = 2): string {
  if (val == null || !Number.isFinite(val)) return "—";
  const absStr = Math.abs(val).toLocaleString("zh-CN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
  if (val > 0) return `+${absStr}`;
  if (val < 0) return `−${absStr}`;
  return absStr;
}

export function fmtPrice(val: number | null | undefined): string {
  if (val == null || !Number.isFinite(val)) return "—";
  const abs = Math.abs(val);
  const d = abs >= 1000 ? 2 : abs >= 10 ? 3 : 4;
  return fmtNum(val, d);
}

export function fmtPct(val: number | null | undefined, signed = true): string {
  if (val == null || !Number.isFinite(val)) return "—";
  if (!signed) return `${val.toFixed(2)}%`;
  if (val > 0) return `+${val.toFixed(2)}%`;
  if (val < 0) return `−${Math.abs(val).toFixed(2)}%`;
  return `0.00%`;
}

const PURE_DATE_RE = /^(\d{4})-(\d{2})-(\d{2})$/;
const EXPLICIT_TZ_RE = /(Z|[+-]\d{2}:?\d{2})$/i;

export interface ParsedOperationalTime {
  valid: boolean;
  isPureDate: boolean;
  unverified: boolean;
  hasExplicitTz: boolean;
  epochMs: number | null;
  fullDisplay: string;
  shortDisplay: string;
  timeOnlyDisplay: string;
  tzLabel: string;
  raw: string;
}

function formatEpochInZone(epochMs: number, tz: DisplayTimezone): {
  yyyy: string;
  mm: string;
  dd: string;
  hh: string;
  mi: string;
  ss: string;
  tzLabel: string;
} {
  const tzLabel = tz === "Asia/Shanghai" ? "北京时间" : "UTC";
  const dtf = new Intl.DateTimeFormat("en-CA", {
    timeZone: tz,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
  const parts = dtf.formatToParts(new Date(epochMs));
  const get = (type: string) => parts.find((p) => p.type === type)?.value || "00";
  const hhRaw = get("hour");
  return {
    yyyy: get("year"),
    mm: get("month"),
    dd: get("day"),
    hh: hhRaw === "24" ? "00" : hhRaw,
    mi: get("minute"),
    ss: get("second"),
    tzLabel,
  };
}

/**
 * Strictly parses operational timestamps:
 * - Pure YYYY-MM-DD market close dates NEVER undergo cross-timezone conversion.
 * - Explicit offset timestamps (Z / +HH:MM) convert to active timezone (default Asia/Shanghai = 北京时间).
 * - Offset-less timestamps without agreed UTC contract are explicitly labeled "待核验".
 */
export function parseOperationalTime(
  rawInput: string | null | undefined,
  options?: { tz?: DisplayTimezone; assumeUtc?: boolean; emptyLabel?: string }
): ParsedOperationalTime {
  const tz = options?.tz || "Asia/Shanghai";
  const tzLabel = tz === "Asia/Shanghai" ? "北京时间" : "UTC";
  const emptyLabel = options?.emptyLabel ?? "待核验";
  if (!rawInput || !String(rawInput).trim()) {
    return {
      valid: false,
      isPureDate: false,
      unverified: true,
      hasExplicitTz: false,
      epochMs: null,
      fullDisplay: emptyLabel,
      shortDisplay: emptyLabel,
      timeOnlyDisplay: emptyLabel,
      tzLabel,
      raw: "",
    };
  }
  const s = String(rawInput).trim();
  const dateMatch = PURE_DATE_RE.exec(s);
  if (dateMatch) {
    return {
      valid: true,
      isPureDate: true,
      unverified: false,
      hasExplicitTz: true,
      epochMs: null,
      fullDisplay: s,
      shortDisplay: `${dateMatch[2]}-${dateMatch[3]}`,
      timeOnlyDisplay: `${dateMatch[2]}-${dateMatch[3]}`,
      tzLabel: "市场收盘日",
      raw: s,
    };
  }

  const hasExplicitTz = EXPLICIT_TZ_RE.test(s);
  if (!hasExplicitTz && !options?.assumeUtc) {
    return {
      valid: false,
      isPureDate: false,
      unverified: true,
      hasExplicitTz: false,
      epochMs: null,
      fullDisplay: `${s}（缺时区·待核验）`,
      shortDisplay: `${s} 待核验`,
      timeOnlyDisplay: "待核验",
      tzLabel,
      raw: s,
    };
  }

  const normalized = hasExplicitTz ? s.replace(" ", "T") : `${s.replace(" ", "T")}Z`;
  const ms = Date.parse(normalized);
  if (Number.isNaN(ms)) {
    return {
      valid: false,
      isPureDate: false,
      unverified: true,
      hasExplicitTz: false,
      epochMs: null,
      fullDisplay: "时间格式异常·待核验",
      shortDisplay: "待核验",
      timeOnlyDisplay: "待核验",
      tzLabel,
      raw: s,
    };
  }

  const f = formatEpochInZone(ms, tz);
  return {
    valid: true,
    isPureDate: false,
    unverified: false,
    hasExplicitTz: true,
    epochMs: ms,
    fullDisplay: `${f.yyyy}-${f.mm}-${f.dd} ${f.hh}:${f.mi}:${f.ss} ${f.tzLabel}`,
    shortDisplay: `${f.mm}-${f.dd} ${f.hh}:${f.mi}:${f.ss} ${f.tzLabel}`,
    timeOnlyDisplay: `${f.hh}:${f.mi}:${f.ss} ${f.tzLabel}`,
    tzLabel: f.tzLabel,
    raw: s,
  };
}

/** Pure close date formatter: NEVER passes YYYY-MM-DD through Date timezone conversion! */
export function fmtCloseDate(dateStr: string | null | undefined, compact = false, emptyLabel = "—"): string {
  if (!dateStr || !String(dateStr).trim()) return emptyLabel;
  const s = String(dateStr).trim();
  const m = PURE_DATE_RE.exec(s);
  if (m) {
    return compact ? `${m[2]}-${m[3]}` : s;
  }
  return s;
}

export function fmtTimeShort(
  iso: string | null | undefined,
  tz: DisplayTimezone = "Asia/Shanghai",
  options?: { assumeUtc?: boolean; emptyLabel?: string }
): string {
  const emptyLabel = options?.emptyLabel ?? "—";
  if (!iso) return emptyLabel;
  return parseOperationalTime(iso, { tz, assumeUtc: options?.assumeUtc, emptyLabel }).shortDisplay;
}

export function fmtTimeFull(
  iso: string | null | undefined,
  tz: DisplayTimezone = "Asia/Shanghai",
  options?: { assumeUtc?: boolean; emptyLabel?: string }
): string {
  const emptyLabel = options?.emptyLabel ?? "—";
  if (!iso) return emptyLabel;
  return parseOperationalTime(iso, { tz, assumeUtc: options?.assumeUtc, emptyLabel }).fullDisplay;
}

export interface FreshnessResult {
  status: "FRESH" | "STALE" | "UNVERIFIED";
  stale: boolean;
  unverified: boolean;
  ageMinutes: number | null;
  ageSeconds: number | null;
}

/**
 * Evaluates verification timestamp freshness independently of when /api/snapshot was received.
 * Default threshold: 5 minutes (300,000 ms).
 */
export function evaluateFreshness(
  iso: string | null | undefined,
  maxAgeMs = 300_000,
  nowMs = Date.now()
): FreshnessResult {
  const parsed = parseOperationalTime(iso);
  if (!parsed.valid || parsed.epochMs === null) {
    return { status: "UNVERIFIED", stale: true, unverified: true, ageMinutes: null, ageSeconds: null };
  }
  const diffMs = nowMs - parsed.epochMs;
  if (diffMs < -60_000) {
    return { status: "UNVERIFIED", stale: true, unverified: true, ageMinutes: null, ageSeconds: null };
  }
  const ageSec = Math.max(0, Math.floor(diffMs / 1000));
  const ageMin = Math.max(0, Math.floor(diffMs / 60_000));
  if (diffMs > maxAgeMs) {
    return { status: "STALE", stale: true, unverified: false, ageMinutes: ageMin, ageSeconds: ageSec };
  }
  return { status: "FRESH", stale: false, unverified: false, ageMinutes: ageMin, ageSeconds: ageSec };
}

export function fmtRRDisplay(sig: EntrySignal, exitMode?: string, trailMaPeriod = 30): string {
  if (exitMode === "MA20_TRAILING" || !sig.expected_rr || sig.expected_rr <= 0 || sig.target_price === null) {
    return `MA${trailMaPeriod} 跟踪，目标浮动`;
  }
  return `${sig.expected_rr.toFixed(2)}R · 目标 ${fmtPrice(sig.target_price)}`;
}

export function getPyramidingRuleForMarket(
  market: Market | string,
  fw?: FrameworkConfig
): { maxAdds: number; ratios: number[] } {
  const mKey = String(market).toUpperCase();
  const override = fw?.market_pyramiding?.[mKey];
  const maxAdds = override?.max_adds ?? fw?.max_adds ?? 2;
  const ratios = override?.ratios ?? fw?.pyramid_qty_ratios ?? [0.5, 0.25];
  return { maxAdds, ratios };
}

export function getPyramidingProgressText(
  market: Market | string,
  addsCount: number,
  fw?: FrameworkConfig
): { text: string; reachedCap: boolean; nextRatio: number | null; maxAdds: number } {
  const { maxAdds, ratios } = getPyramidingRuleForMarket(market, fw);
  if (maxAdds <= 0) {
    return { text: "该市场已关闭加仓 (0/0)", reachedCap: true, nextRatio: null, maxAdds };
  }
  if (addsCount >= maxAdds) {
    return { text: `已加 ${addsCount}/${maxAdds}，已达上限`, reachedCap: true, nextRatio: null, maxAdds };
  }
  const nextRatio = ratios[addsCount] ?? 0.25;
  return {
    text: `已加 ${addsCount}/${maxAdds}，下次最多首仓 ${Math.round(nextRatio * 100)}%`,
    reachedCap: false,
    nextRatio,
    maxAdds,
  };
}

export interface MergedAlertGroup {
  key: string;
  latest: AlertItem;
  count: number;
  allIds: string[];
  unresolvedCount: number;
  unreadCount: number;
}

/** Merge duplicate alerts by (market, symbol, alert_type) so notification center stays noise-free. */
export function mergeAlertsByEvent(alerts: AlertItem[]): MergedAlertGroup[] {
  const map = new Map<string, MergedAlertGroup>();
  for (const a of alerts) {
    const key = `${a.market}|${a.symbol}|${a.alert_type}`;
    const existing = map.get(key);
    const isResolved = Number(a.resolved ?? 0) === 1;
    const isAck = Number(a.acknowledged ?? 0) === 1;
    if (!existing) {
      map.set(key, {
        key,
        latest: a,
        count: 1,
        allIds: [a.alert_id],
        unresolvedCount: isResolved ? 0 : 1,
        unreadCount: isAck ? 0 : 1,
      });
    } else {
      existing.count += 1;
      existing.allIds.push(a.alert_id);
      if (!isResolved) existing.unresolvedCount += 1;
      if (!isAck) existing.unreadCount += 1;
    }
  }
  return Array.from(map.values());
}

export function resolveDefaultInstId(market: Market, symbol: string): string {
  if (market === "A_SHARE") return symbol;
  const raw = symbol.trim().toUpperCase();
  if (raw.endsWith("-SWAP")) return raw;
  const base = raw.replace(/(\/USDT?|-USDT)$/, "").replace(/\.US$/, "");
  return base ? base + "-USDT-SWAP" : "";
}

// The server resolves US share swaps against its instrument list, including the X-prefixed alias.
export function matchesSwapInstrument(market: Market, symbol: string, instrument: string): boolean {
  if (market === "A_SHARE" || !symbol || !instrument || !instrument.endsWith("-USDT-SWAP")) return false;
  const expected = resolveDefaultInstId(market, symbol);
  if (!expected || (market === "BTC" && expected !== "BTC-USDT-SWAP")) return false;
  return instrument === expected ||
    (market === "US_STOCK" && !symbol.toUpperCase().endsWith("-SWAP") && instrument === "X" + expected);
}

export function instIdToMarketSymbol(instId: string, data?: DashboardPayload | null): { market: Market; symbol: string } {
  const upper = String(instId || "").toUpperCase();
  if (upper.startsWith("BTC-")) {
    return { market: "BTC", symbol: "BTC/USDT" };
  }
  if (upper.endsWith("-SWAP") || upper.endsWith("-USDT")) {
    const rawBase = upper.split("-")[0];
    if (COMMODITY_BASES.has(rawBase)) {
      return { market: "COMMODITY", symbol: rawBase };
    }
    // X can be part of a ticker (XOM, XLE). Only strip an alias confirmed by this account's orders.
    if (data && rawBase.startsWith("X") && typeof data.okx_config?.simulated === "boolean") {
      const matching = snapshotOrders(data).filter(o =>
        o.market === "US_STOCK" && o.inst_id === upper && o.simulated === Number(data.okx_config?.simulated) &&
        typeof o.symbol === "string" && matchesSwapInstrument("US_STOCK", o.symbol, upper)
      );
      const symbols = new Set(matching.map(o => resolveDefaultInstId("US_STOCK", o.symbol).split("-")[0]));
      if (symbols.size === 1 && symbols.has(rawBase.slice(1))) {
        return { market: "US_STOCK", symbol: rawBase.slice(1) };
      }
    }
    return { market: "US_STOCK", symbol: rawBase };
  }
  return { market: "A_SHARE", symbol: upper };
}
