import { useEffect, useState } from "react";
import { ArrowUpRight, ChevronDown, RefreshCw } from "lucide-react";
import { api, type Pool74Book, type Pools74Status } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { fmtNum, fmtPct, MARKET_LABELS } from "../utils/format";
import { displayCode } from "../utils/labels";
import { TimeText } from "./TimeText";
import "./Pools74Panel.css";

const statuses = {
  ready: ["已更新", "green"],
  waiting: ["等待数据", "amber"],
  partial: ["数据不全", "amber"],
  stale: ["数据已过期", "amber"],
  error: ["模拟异常", "red"],
};

const plans = {
  cn: "低波动近高点",
  wait: "10 日试仓，40 日确认",
  once: "40 日突破，追加一次",
  reference: "40 日突破，追加两次",
};

function actionLabel(action: string) {
  switch (action.toUpperCase()) {
    case "OPEN": case "ENTRY": return "开仓";
    case "ADD": case "ADDON": return "追加";
    case "EXIT": case "CLOSE": return "平仓";
    case "TRIM": case "CUT": case "REDUCE": return "减仓";
    case "WATCH": return "观察";
    case "BLOCKED": return "已拦截";
    case "PROBE": return "试仓";
    case "STOP": return "止损";
    default: return displayCode(action);
  }
}

function Book({ book, tz }: { book: Pool74Book; tz: DisplayTimezone }) {
  const gain = book.equity == null ? null : 100 * (book.equity / book.initial - 1);
  const drop = book.drawdown_pct == null ? null : -Math.abs(book.drawdown_pct);
  return (
    <details className="pool74-book">
      <summary>
        <span className="pool74-name">
          <strong>{plans[book.id]}</strong>
          {book.id === "wait" && !book.halted && <span className="chip blue">候选</span>}
          {book.halted && <span className="chip red">已停机</span>}
        </span>
        <span><small>模拟权益 · {book.currency}</small>{fmtNum(book.equity)}</span>
        <span className={!gain ? "" : gain < 0 ? "red" : "green"}><small>累计收益</small>{fmtPct(gain)}</span>
        <span className={drop ? "red" : ""}><small>回撤</small>{fmtPct(drop)}</span>
        <span><small>名义仓位</small>{fmtPct(book.gross_pct, false)}</span>
        <span><small>持仓数</small>{book.positions ?? "—"}</span>
        <span className="pool74-count">信号 {book.signals.length} <ChevronDown aria-hidden size={15} /></span>
      </summary>
      <div className="pool74-detail">
        <div className="between">
          <span>初始资金 {fmtNum(book.initial, 0)} {book.currency}</span>
          <span>数据截至 <TimeText value={book.as_of} tz={tz} compact={false} emptyLabel="待更新" /></span>
        </div>
        {book.notice && <p>{book.notice}</p>}
        {book.signals.length ? (
          <ul>
            {book.signals.map((s, i) => (
              <li key={i}>
                <span>{MARKET_LABELS[s.market]} · <strong>{s.symbol}</strong></span>
                <span>{s.side === "LONG" ? "多头" : "空头"} · {actionLabel(s.action)}</span>
                <span>{s.reason || "未记录原因"}</span>
              </li>
            ))}
          </ul>
        ) : <p>本次记录中没有模拟信号。</p>}
      </div>
    </details>
  );
}

export function Pools74Panel({ tz }: { tz: DisplayTimezone }) {
  const [snapshot, setSnapshot] = useState<Pools74Status | null>(null);
  const [failed, setFailed] = useState(false);
  const [loading, setLoading] = useState(true);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    let closed = false;
    let current: AbortController | null = null;
    const refresh = async () => {
      if (current) return;
      current = new AbortController();
      setLoading(true);
      try {
        const next = await api.getPools74(current);
        if (!closed) {
          setSnapshot(next);
          setFailed(false);
        }
      } catch {
        if (!closed) {
          setSnapshot(null);
          setFailed(true);
        }
      } finally {
        if (!closed) setLoading(false);
        current = null;
      }
    };
    void refresh();
    const visible = () => { if (!document.hidden) void refresh(); };
    const timer = window.setInterval(visible, 60_000);
    document.addEventListener("visibilitychange", visible);
    return () => {
      closed = true;
      current?.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [retry]);

  const books = snapshot?.books ?? [];
  const cn = books.find(b => b.id === "cn");
  const rest = (["wait", "once", "reference"] as const).map(id => books.find(b => b.id === id));
  const [label, tone] = snapshot ? statuses[snapshot.status] :
    failed ? ["读取失败", "red"] : ["正在读取", ""];
  return (
    <section className="panel pool74" aria-label="双池前向模拟 7.4">
      <div className="between">
        <div className="row">
          <h2>双池前向模拟 · 7.4</h2>
          <span className={"chip " + tone} role="status">{label}</span>
        </div>
        <div className="row pool74-tools">
          <button type="button" className="btn btn-sm" disabled={loading} onClick={() => setRetry(n => n + 1)}>
            <RefreshCw size={14} aria-hidden /> 刷新模拟
          </button>
          <a className="btn btn-sm btn-primary" href="/api/strategy/pools74/report" target="_blank" rel="noopener noreferrer">
            历史回测看板 <ArrowUpRight size={16} aria-hidden />
          </a>
        </div>
      </div>
      <div className="between pool74-info">
        <span>仅作观察，不发送委托。{snapshot?.execution_version && <>当前执行版本 <span className="pool74-version">{snapshot.execution_version}</span></>}</span>
        {snapshot?.as_of && <span>更新于 <TimeText value={snapshot.as_of} tz={tz} compact={false} /></span>}
      </div>
      {failed && <p className="red">暂时无法读取双池模拟，可刷新重试或单独打开历史回测看板。</p>}
      {snapshot?.message && <p className={tone === "green" ? "muted" : tone}>{snapshot.message}</p>}
      {snapshot && snapshot.status !== "error" && <>
        {!books.length && !snapshot.message && <p className="muted">等待首份前向模拟记录。</p>}
        {cn && <>
          <h3>沪深独立资金 <span>缺券时不开空</span></h3>
          <Book book={cn} tz={tz} />
        </>}
        {rest.some(Boolean) && <>
          <h3>境外共池 <span>BTC、商品和美股共用资金。仅比较三种 BTC 方案，权益不可相加。</span></h3>
          {rest.map(b => b && <Book key={b.id} book={b} tz={tz} />)}
        </>}
      </>}
    </section>
  );
}
