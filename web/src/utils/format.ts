/* Unified status dictionary, formatting helpers & alert deduplication */

import type { AlertItem, EntrySignal, FrameworkConfig, Market } from "../api";

export const MARKET_LABELS: Record<Market, string> = {
  A_SHARE: "A 股",
  US_STOCK: "美股科技",
  BTC: "BTC 永续",
};

export const MARKET_TF_LABELS: Record<Market, string> = {
  A_SHARE: "日线 1D (Asia/Shanghai)",
  US_STOCK: "日线 1D (America/New_York)",
  BTC: "日线 1D (UTC)",
};

export interface StatusMeta {
  label: string;
  badgeClass: string;
  description: string;
  nextAction: string;
}

export const RECONCILE_STATUS_META: Record<string, StatusMeta> = {
  MATCHED: {
    label: "对账一致 (MATCHED)",
    badgeClass: "badge-ok",
    description: "交易所仓位与保护止损单均与本地账本一致",
    nextAction: "可结合其他交易条件正常操作",
  },
  MISMATCH: {
    label: "存在差异 (MISMATCH)",
    badgeClass: "badge-danger",
    description: "发现持仓数量差异或缺少交易所保护止损单",
    nextAction: "已禁止向该账户增仓；请核查成交与止损单并重新对账",
  },
  UNKNOWN: {
    label: "核验未知 (UNKNOWN)",
    badgeClass: "badge-warn",
    description: "查询交易所保护单或持仓超时/失败，无法确认保护覆盖",
    nextAction: "已暂停自动交易并限制增仓；请重查对账",
  },
  STALE: {
    label: "对账过期 (STALE)",
    badgeClass: "badge-warn",
    description: "距离上次成功对账超过 5 分钟",
    nextAction: "请先执行一次对账刷新状态后再提交新委托",
  },
  NEVER_RUN: {
    label: "尚未对账 (NEVER_RUN)",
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
    description: "已复查交易所仓位为 0，系统已保持冻结 (BLOCK_NEW_ORDERS)",
    nextAction: "请复核残余挂单与本地账本差异，人工确认后再解除冻结",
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

export const DD_TIER_META: Record<string, { label: string; badgeClass: string }> = {
  NORMAL: { label: "常态风控 (1.0x)", badgeClass: "badge-ok" },
  TIER1_DEFENSE: { label: "一档降仓防守", badgeClass: "badge-warn" },
  TIER2_DEFENSE: { label: "二档受限试仓", badgeClass: "badge-danger" },
  HALT: { label: "触发回撤停机线", badgeClass: "badge-danger" },
};

export const OMS_STATE_META: Record<string, { label: string; badgeClass: string }> = {
  FILLED: { label: "全部成交", badgeClass: "badge-ok" },
  PARTIALLY_FILLED: { label: "部分成交", badgeClass: "badge-accent" },
  PARTIALLY_FILLED_CANCELED: { label: "部成已撤余量", badgeClass: "badge-warn" },
  PENDING_RECONCILIATION: { label: "待确认对账", badgeClass: "badge-warn" },
  SUBMITTED: { label: "已提交待回报", badgeClass: "badge-warn" },
  REJECTED: { label: "已拒绝", badgeClass: "badge-danger" },
  CANCELED: { label: "已撤单", badgeClass: "badge-neutral" },
};

export function fmtNum(val: number | null | undefined, digits = 2): string {
  if (val === null || val === undefined || Number.isNaN(val)) return "—";
  return val.toLocaleString("zh-CN", {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function fmtPrice(val: number | null | undefined): string {
  if (val === null || val === undefined || Number.isNaN(val)) return "—";
  const abs = Math.abs(val);
  const d = abs >= 1000 ? 2 : abs >= 10 ? 3 : 4;
  return fmtNum(val, d);
}

export function fmtPct(val: number | null | undefined, signed = true): string {
  if (val === null || val === undefined || Number.isNaN(val)) return "—";
  const prefix = signed && val > 0 ? "+" : "";
  return `${prefix}${val.toFixed(2)}%`;
}

export function fmtTimeShort(iso: string | null | undefined): string {
  if (!iso) return "—";
  return String(iso).replace("T", " ").replace("Z", " UTC").slice(0, 23);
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
  if (market === "BTC") return "BTC-USDT-SWAP";
  if (market === "US_STOCK") return `${symbol.replace(/\..*$/, "").toUpperCase()}-USDT-SWAP`;
  return symbol;
}
