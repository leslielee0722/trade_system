import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowUpRight, Briefcase, CandlestickChart, LayoutGrid, Search } from "lucide-react";
import type { DashboardPayload } from "../api";
import { PAGE_LABELS, type CrossPageContext, type PrimaryPage } from "../types/navigation";
import type { LiveAccount } from "../hooks/useManualLive";
import { MARKET_LABELS, resolveDefaultInstId } from "../utils/format";
import { displayCode } from "../utils/labels";
import { Dialog } from "./Dialog";

interface Destination {
  id: string;
  title: string;
  detail: string;
  keywords?: string;
  page: PrimaryPage;
  ctx?: CrossPageContext;
}

const shortcuts: Partial<Record<PrimaryPage, string>> = {
  workbench: "账户 市场 工作台 今日",
  signals: "行情 K线 扫描 候选",
  positions: "持仓 账本",
  orders: "委托 成交",
  activity: "自动模拟执行",
  budget: "运行与风险额度",
  watch: "观察池",
  risk: "保护 止损 执行许可 对账",
  research: "净值 归因 交易样本",
  settings: "连接 通知 时区 自动交易",
};
const normalize = (text: string) =>
  text
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[\s./_-]+/g, "");

function destinations(data: DashboardPayload, live?: LiveAccount): Destination[] {
  const pages = (Object.keys(shortcuts) as PrimaryPage[]).map((page) => ({
    id: page,
    title: live && page === "activity" ? "实盘执行记录" : PAGE_LABELS[page].full,
    detail: "页面",
    keywords: live && page === "activity" ? "实盘 逐笔 人工 确认" : shortcuts[page],
    page,
  }));
  const holdings = live
    ? (live.desk?.positions ?? []).map((p) => ({
        inst_id: p.inst_id || resolveDefaultInstId(p.market, p.symbol),
        direction: p.direction,
      }))
    : (data.global.okx_positions ?? []);
  const positions: Destination[] = holdings.map((p) => ({
    id: `pos:${p.inst_id}:${p.direction}`,
    page: "positions",
    title: p.inst_id,
    detail: "持仓 · " + displayCode(p.direction),
    ctx: { instId: p.inst_id, direction: p.direction, expectedRecordKey: `pos:${p.inst_id}:${p.direction}` },
  }));
  const signals: Destination[] = (live?.signals ?? data.entry_signals ?? [])
    .filter((s) => s.approved)
    .map((s) => {
      const id = `sig:${s.market}:${s.symbol}:${s.direction}:${s.signal_date}`;
      return {
        id,
        title: [s.symbol, s.symbol_name].filter(Boolean).join("  "),
        detail: [MARKET_LABELS[s.market], displayCode(s.direction), s.signal_date].join(" · "),
        page: "signals",
        keywords: s.market + " 候选 信号",
        ctx: {
          section: "signals",
          market: s.market,
          symbol: s.symbol,
          direction: s.direction,
          signalDate: s.signal_date,
          expectedRecordKey: id,
        },
      };
    });
  const approved = new Set(signals.map((i) => i.ctx?.market + ":" + i.ctx?.symbol));
  const watch: Destination[] = (data.watchlist ?? [])
    .filter((w) => !approved.has(w.market + ":" + w.symbol))
    .map((w) => ({
      id: `watch:${w.market}:${w.symbol}`,
      page: "signals",
      title: [w.symbol, w.symbol_name].filter(Boolean).join("  "),
      detail: MARKET_LABELS[w.market] + " · 观察中",
      keywords: w.market + " 观察",
      ctx: { section: "signals", market: w.market, symbol: w.symbol },
    }));
  return Array.from(
    new Map([...pages, ...positions, ...signals, ...watch].map((item) => [item.id, item])).values(),
  );
}

interface Props {
  live?: LiveAccount;
  data: DashboardPayload;
  onClose: () => void;
  onNavigate: (page: PrimaryPage, ctx?: CrossPageContext) => void;
}

export function QuickFinder({ live, data, onClose, onNavigate }: Props) {
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState("");
  const list = useRef<HTMLDivElement>(null);
  const items = useMemo(() => destinations(data, live), [data, live]);
  const results = useMemo(() => {
    const terms = query.trim().split(/\s+/).map(normalize).filter(Boolean);
    if (!terms.length) return items;
    return items
      .filter((i) => {
        const text = normalize([i.title, i.detail, i.keywords].join(" "));
        return terms.every((term) => text.includes(term));
      })
      .sort(
        (a, b) =>
          Number(normalize(b.title).startsWith(terms[0])) - Number(normalize(a.title).startsWith(terms[0])),
      );
  }, [items, query]);
  const active = selected ? results.findIndex((i) => i.id === selected) : results.length ? 0 : -1;
  const go = (item: Destination) => {
    onClose();
    onNavigate(item.page, item.ctx);
  };

  useEffect(() => {
    if (active >= 0) list.current?.children[active]?.scrollIntoView({ block: "nearest" });
  }, [active, query]);

  return (
    <Dialog label="快速查找" variant="search" onDismiss={onClose}>
      <div className="finder-input">
        <Search size={20} aria-hidden="true" />
        <input
          data-dialog-focus
          type="search"
          role="combobox"
          value={query}
          placeholder="输入标的代码、简称或页面"
          autoComplete="off"
          spellCheck={false}
          aria-label="查找标的或页面"
          aria-controls="finder-results"
          aria-expanded="true"
          aria-autocomplete="list"
          aria-activedescendant={active >= 0 ? "finder-" + active : undefined}
          onChange={(e) => {
            setQuery(e.target.value);
            setSelected("");
          }}
          onKeyDown={(e) => {
            if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
            if (e.key === "Enter" && results[active]) {
              e.preventDefault();
              go(results[active]);
            } else if (results.length && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
              e.preventDefault();
              const direction = e.key === "ArrowDown" ? 1 : -1;
              const next =
                active < 0
                  ? direction > 0
                    ? 0
                    : results.length - 1
                  : (active + direction + results.length) % results.length;
              setSelected(results[next].id);
            }
          }}
        />
        <button className="btn btn-sm" onClick={onClose} aria-label="取消查找">
          取消
        </button>
      </div>
      <div className="finder-results" role="listbox" ref={list} id="finder-results" aria-label="查找结果">
        {results.map((item, i) => {
          const Icon = !item.ctx ? LayoutGrid : item.page === "positions" ? Briefcase : CandlestickChart;
          return (
            <div
              role="option"
              key={item.id}
              id={"finder-" + i}
              aria-selected={i === active}
              onClick={() => go(item)}
              onMouseDown={(e) => e.preventDefault()}
            >
              <Icon size={16} aria-hidden="true" />
              <span>
                <strong>{item.title}</strong>
                <small>{item.detail}</small>
              </span>
              <ArrowUpRight size={15} aria-hidden="true" />
            </div>
          );
        })}
      </div>
      {!results.length && <p className="empty-state">没有匹配的页面、持仓、候选或观察标的</p>}
      <div className="finder-help">
        <span role="status">{results.length} 项</span>
        <span>↑ ↓ 选择　回车打开　Esc 关闭</span>
      </div>
    </Dialog>
  );
}
