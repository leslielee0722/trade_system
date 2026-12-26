import { useRef, useState } from "react";
import type { DisplayTimezone } from "../types/navigation";
import { TimeText } from "./TimeText";
import { displayCode } from "../utils/labels";
import { api, type CreditPaper, type PaperAutomation, type EntrySignal, type PaperSide } from "../api";

const sides: Record<PaperSide, string> = {
  buy: "普通买入", sell: "普通卖出", margin_buy: "融资买入",
  repay_margin: "卖券还款", short_sell: "融券卖出", buy_to_cover: "买券还券",
};
const money = (n: number) => n.toLocaleString("zh-CN", {minimumFractionDigits: 2, maximumFractionDigits: 2});

export function CreditPaperPanel({ signals, tz }: { signals: EntrySignal[]; tz: DisplayTimezone }) {
  const actionLock = useRef(false);
  const [auto, setAuto] = useState<PaperAutomation>();
  const [account, setAccount] = useState<CreditPaper>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [code, setCode] = useState("");
  const [qty, setQty] = useState("");
  const [side, setSide] = useState<PaperSide>("buy");
  const approved = signals.filter(s => s.market === "A_SHARE" && s.approved);
  const records = auto?.records?.filter(r => r.venue === "AS01");
  const opening = ["buy", "margin_buy", "short_sell"].includes(side);

  async function run(action: "toggle" | "refresh" | "init" | "settle" | "order") {
    if (busy || actionLock.current) return;
    if (action === "toggle" && !window.confirm(auto?.enabled
      ? "确认暂停 A 股自动模拟？自动开仓和退出都将暂停。"
      : "确认开启 A 股自动模拟？后续符合条件的模拟成交将同步至本地账本，无需逐笔确认。")) return;
    if (action === "settle" && !window.confirm("确认将独立模拟账本结算至最近收盘日？将更新估值和利息。")) return;
    if (action === "init" && !window.confirm("确认创建 A 股两融模拟账户？该账户仅供模拟使用。")) return;
    if (action === "order" && !window.confirm("仅模拟 · " + sides[side] + " " + code + " × " + qty + " 股，按当日行情快照撮合。确认提交？")) return;
    actionLock.current = true;
    setBusy(true);
    setError("");
    try {
      if (action === "toggle" || action === "refresh") {
        setAuto(action === "toggle" ? await api.setPaperAutomation(!auto?.enabled) : await api.paperRecords("AS01"));
      }
      const revision = account?.initialized ? account.revision : undefined;
      const next = action === "refresh" || action === "toggle" ? await api.creditPaper() : await api.paperAction(action,
        action === "order" ? {revision, code, side, qty: Number(qty)} : {revision});
      setAccount(next);
      if (action === "order") setQty("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "读取失败，请刷新核对模拟流水");
      setAuto(undefined);
      setAccount(undefined);
    } finally {
      actionLock.current = false;
      setBusy(false);
    }
  }

  return <details className="panel credit-paper" onToggle={e => {
    if (e.currentTarget.open) void run("refresh");
  }}>
    <summary>A 股两融模拟盘 <small>独立账本 · 仅模拟</small></summary>
    <p>AS01 只用现金做多。策略成交同步至本地持仓供扫描和风控使用，两处显示同一笔仓位。手工两融独立管理，触及强平线只提示。</p>
    <div className="credit-actions">
      {account?.initialized && auto && <button className="btn btn-sm" disabled={busy} onClick={() => run("toggle")}>
        {auto.enabled ? "暂停 A 股自动模拟" : "开启 A 股自动模拟"}
      </button>}
      <button className="btn btn-sm" disabled={busy} onClick={() => run("refresh")}>刷新账本</button>
      {busy && <span role="status">处理中，请等待结果…</span>}
      {account?.initialized === false && <button className="btn btn-primary" disabled={busy}
        onClick={() => run("init")}>创建模拟账户 · ¥{money(account.cash)}</button>}
      {account?.initialized && <button className="btn btn-sm" disabled={busy} onClick={() => run("settle")}>结算至最近收盘日</button>}
    </div>
    {auto && <p>A 股自动模拟 · {auto.enabled ? "已开启，次日开盘按策略执行，无需逐笔确认" : "已关闭，自动开仓和退出均暂停"}</p>}
    {auto && <details>
      <summary>A 股自动执行记录{auto.has_more && " · 最近 60 条"}</summary>
      {!records?.length && <p>近期暂无 A 股自动执行记录。</p>}
      {records?.map(r => <p key={r.event_key}>
        <TimeText value={r.created_at} tz={tz} />　{r.venue}　{r.symbol}　
        {sides[r.action as PaperSide] || displayCode(r.action)}　{r.status === "filled" ? "成交" : r.status === "rejected" ? "拒单" : r.status === "skipped" ? "跳过" : displayCode(r.status)}
        {r.detail.order && " · " + r.detail.order.qty + " 股 @ " + r.detail.order.price}
        {r.detail.size && " · " + r.detail.size + " 张"}
        {r.detail.avg_fill_price && " @ " + r.detail.avg_fill_price}
        {" · " + (r.detail.exit_reason || r.reason || r.detail.cl_ord_id || "见委托记录")}
      </p>)}
    </details>}
    {error && <p role="alert">{error}</p>}
    {account?.initialized && <>
      <p>账本日期 {account.trade_date || "尚未结算"} · 金额单位为元 · 估值随交易或跨日结算更新</p>
      {account.blocked && <p role="alert">系统熔断中，禁止新增风险。</p>}
      {(account.margin_call || account.forced_liquidation) && <p role="alert">{account.forced_liquidation ? "已触及强平线" : "已触及追保线"}，请检查负债。</p>}
      <div className="credit-stats">
        {Object.entries({"净资产": money(account.net_assets), "累计盈亏": money(account.total_pnl),
          "可用现金": money(account.available_cash), "可用保证金": money(account.margin_available),
          "融资负债": money(account.financing_debt), "融券市值": money(account.short_market_value),
          "累计利息": money(account.interest_accrued), "维持担保比例": account.maintenance_ratio === null ? "无负债" : (account.maintenance_ratio * 100).toFixed(1) + "%",
        }).map(([label,value]) => <div key={label}><small>{label}</small><strong>{value}</strong></div>)}
      </div>
      <h3>手工模拟委托</h3>
      {approved.length > 0 && <div className="credit-actions">带入已通过的信号
        {approved.map(s => <button className="btn btn-sm" disabled={busy} key={s.symbol + s.signal_date + s.direction}
          onClick={() => {setCode(s.symbol.split(".")[0]); setQty(String(s.suggested_qty)); setSide(s.direction === "LONG" ? "buy" : "short_sell");}}>
          {s.symbol} · {s.signal_date}</button>)}
      </div>}
      <form className="credit-actions" onSubmit={e => {e.preventDefault(); void run("order");}}>
        <input disabled={busy} inputMode="numeric" placeholder="沪深六位代码" aria-label="模拟证券代码" pattern="[01356][0-9]{5}" required maxLength={6} value={code} onChange={e => setCode(e.target.value)} />
        <select disabled={busy} aria-label="模拟交易方向" value={side} onChange={e => setSide(e.target.value as PaperSide)}>
          {Object.entries(sides).map(([k,v]) => <option key={k} value={k}>{v}</option>)}
        </select>
        <input disabled={busy} inputMode="numeric" placeholder="股数" aria-label="模拟股数" required type="number" min={1} max={10000000} value={qty} onChange={e => setQty(e.target.value)} />
        <button className="btn btn-primary" disabled={busy || (account.blocked && opening) || !/^[01356][0-9]{5}$/.test(code) ||
          !Number.isInteger(Number(qty)) || Number(qty) < 1 || Number(qty) > 10000000}>按快照价模拟</button>
      </form>
      {(code || qty) && (!/^[01356][0-9]{5}$/.test(code) || !Number.isInteger(Number(qty)) ||
        Number(qty)<1 || Number(qty)>10000000) && <small role="status">请填写沪深六位证券代码和 1 至 1000 万之间的整数股数。</small>}
      <h3>模拟持仓 · {account.positions.length}</h3>
      {account.positions.map(p => <p key={p.code}>{p.code} {p.name}　持有 {p.long_qty} 股　可卖 {p.long_available} 股　融券 {p.short_qty} 股　估值价 {p.last_price}</p>)}
      <h3>最近委托</h3>
      {!account.orders.length && <small>尚无模拟委托</small>}
      {account.orders.map(o => <p key={o.order_id}>{o.trade_date}　{o.code}　{sides[o.side]} {o.qty} 股　{o.status === "filled" ? "成交 ¥" + o.price : "拒单 · " + o.reason}</p>)}
    </>}
  </details>;
}
