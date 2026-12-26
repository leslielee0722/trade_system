import { useEffect, useRef } from "react";
import { ListFilter } from "lucide-react";
import type { EntrySignal } from "../api";
import { fmtPrice, MARKET_LABELS } from "../utils/format";
import { displayCode } from "../utils/labels";

interface Props {
  candidates: EntrySignal[];
  active: EntrySignal | null;
  total: number;
  query: string;
  onSearch: (term: string) => void;
  onSelect: (signal: EntrySignal) => void;
}

// Use one list at all widths. Arrow keys move focus, Enter selects without issuing requests on every key.
export function CandidateList({ candidates, active, total, query, onSearch, onSelect }: Props) {
  const container = useRef<HTMLDivElement>(null);
  const index = active ? candidates.indexOf(active) : -1;
  useEffect(() => {
    const list = container.current;
    if (!list) return;
    const item = list.children[index] as HTMLElement | undefined;
    if (item) {
      const box = item.getBoundingClientRect();
      const parent = list.getBoundingClientRect();
      if (box.left < parent.left || box.right > parent.right) list.scrollLeft += box.left - parent.left;
      if (box.top < parent.top || box.bottom > parent.bottom) list.scrollTop += box.top - parent.top;
    }
  }, [index, query]);
  const showDetails = () => {
    const input = document.getElementById("signal-search");
    input?.scrollIntoView({ block: "center" });
    input?.focus({ preventScroll: true });
  };

  return (
    <aside className="candidates" aria-label="标的速览">
      <div className="candidate-heading">
        <div className="between">
          <h2>标的速览</h2>
          <small>
            {query ? candidates.length + " / " : ""}
            {total} 项
          </small>
        </div>
        <input
          type="search"
          className="control-input"
          value={query}
          onChange={(e) => onSearch(e.target.value)}
          placeholder="代码、简称或市场"
          aria-label="快速筛选标的"
        />
      </div>
      <div
        className="candidate-items"
        role="group"
        aria-label="快速切换候选标的"
        ref={container}
        onKeyDown={(e) => {
          if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || e.nativeEvent.isComposing) return;
          const delta = ["ArrowDown", "ArrowRight"].includes(e.key)
            ? 1
            : ["ArrowUp", "ArrowLeft"].includes(e.key)
              ? -1
              : 0;
          if (!delta) return;
          const buttons = Array.from(e.currentTarget.querySelectorAll("button"));
          const current = buttons.indexOf(e.target as HTMLButtonElement);
          if (current < 0) return;
          e.preventDefault();
          buttons[(current + delta + buttons.length) % buttons.length].focus();
        }}
      >
        {candidates.map((s, i) => (
          <button
            key={[s.market, s.symbol, s.direction, s.signal_date].join(":")}
            type="button"
            aria-pressed={i === index}
            onClick={() => onSelect(s)}
            tabIndex={i === Math.max(index, 0) ? 0 : -1}
            title={[
              s.symbol_name || s.symbol,
              MARKET_LABELS[s.market],
              displayCode(s.direction),
              s.signal_date,
            ].join(" · ")}
          >
            <span className="candidate-line">
              <strong>{s.symbol}</strong>
              <span className={!s.approved ? "amber" : s.direction === "LONG" ? "green" : "red"}>
                {s.approved ? displayCode(s.direction) : "拦截"}
              </span>
            </span>
            <small>{s.symbol_name || MARKET_LABELS[s.market]}</small>
            <span className="candidate-line candidate-figures">
              <span className="mono">{fmtPrice(s.entry_price)}</span>
              <span>{Number.isFinite(s.conviction_score) ? s.conviction_score + " 分" : "—"}</span>
            </span>
          </button>
        ))}
      </div>
      {!candidates.length && <small className="candidate-empty">没有匹配标的</small>}
      <button type="button" className="link-btn candidate-more" onClick={showDetails} aria-label="定位详细列表">
        <ListFilter size={15} />
        <span>详细列表</span>
      </button>
    </aside>
  );
}
