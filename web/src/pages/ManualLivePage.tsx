import { useEffect, useRef, useState } from "react";
import { ArrowLeft, ShieldOff } from "lucide-react";
import { api, type DashboardPayload, type LiveChoice, type LiveDesk, type LiveTicket } from "../api";
import { MARKET_LABELS, OMS_STATE_META } from "../utils/format";

type Props = {snapshot: DashboardPayload; stale:boolean; onExit:()=>void; onFreeze:()=>void};
const side = (d: string) => d === "LONG" ? "做多" : "做空";
const beijing = (timestamp: number | string) =>
  new Date(timestamp).toLocaleString("zh-CN", {timeZone: "Asia/Shanghai"}) + " 北京时间";
const netAmount = new Intl.NumberFormat("zh-CN",{minimumFractionDigits:2, maximumFractionDigits:8});
const states: Record<string,string> = {
  BLOCKED: "已阻断", SENDING: "正在提交，请勿重复", UNKNOWN: "结果待核实",
  REDUCE_SUBMITTED: "平仓已提交，待对账", IDEMPOTENT_REPLAY: "重复确认已拦截",
  CLOSED: "仓位已核实关闭",
};
const status = (value: string) => states[value] || OMS_STATE_META[value]?.label || "待核验";

export function ManualLivePage({snapshot, stale, onExit, onFreeze}: Props) {
  const [desk, setDesk] = useState<LiveDesk>();
  const [selected, setSelected] = useState<LiveChoice>();
  const [size, setSize] = useState("");
  const [ticket, setTicket] = useState<LiveTicket>();
  const [ack, setAck] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [loadError, setLoadError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [now, setNow] = useState(Date.now);
  const lock = useRef(false);
  const frozen = snapshot.kill_switch?.active || snapshot.safe_mode?.safe_mode;
  const blocked = !desk?.operator || !desk.configured || loadError || stale;
  const noOpen = blocked || desk?.blocked || frozen;
  const expires = ticket ? Math.max(0,Math.ceil(ticket.expires - now / 1000)) : 0;
  const section = useRef<HTMLElement>(null);

  useEffect(() => {
    let active = true;
    api.liveDesk().then(info => {
      if (!active) return;
      if (![info?.signals,info?.positions,info?.confirmations,info?.orders,info?.closures].every(Array.isArray))
        throw new Error("实盘数据缺失");
      setDesk(info);
      setLoadError(false);
    }).catch(() => { if (active) { setLoadError(true); setDesk(undefined); } });
    return () => { active = false; };
  }, [snapshot, refresh]);
  useEffect(() => {
    if (!ticket) return;
    const timer = window.setInterval(() => setNow(Date.now()), 500);
    return () => window.clearInterval(timer);
  }, [ticket]);
  useEffect(() => {
    if (blocked || (selected?.action === "OPEN" && noOpen)) {
      setAck(false);
      setTicket(undefined);
    }
  }, [blocked, noOpen, selected]);
  useEffect(() => { if (selected) section.current?.scrollIntoView({block:"center"}); }, [selected,ticket]);

  function choose(choice?: LiveChoice) {
    if (lock.current) return;
    setSize(""); setSelected(choice); setTicket(undefined);
    setAck(false); setMessage(""); setError("");
  }
  async function discard(exit = false) {
    if (lock.current) return;
    const previous = ticket;
    choose();
    if (previous && previous.expires * 1000 > Date.now()) {
      lock.current = true;
      setBusy(true);
      try {
        await api.cancelLivePreview(previous.ticket);
      } catch {
        setError("无法确认预检是否作废，请先核对实盘记录。未提交新的交易请求。");
        setRefresh(x=>x+1);
        return;
      } finally {
        lock.current = false;
        setBusy(false);
      }
    }
    if (exit) onExit();
  }
  async function run(action: "preview"|"confirm"|"reconcile") {
    if (lock.current || blocked || (action !== "reconcile" && (!selected || (selected.action === "OPEN" && noOpen)))) return;
    lock.current = true;
    setBusy(true); setError(""); setMessage("");
    try {
      if (action === "reconcile") {
        const result = await api.reconcileLive();
        setMessage(result.status === "MATCHED" ? "实盘持仓与止损核对一致" :
          result.status === "PENDING_RECONCILIATION" ? "仍有实盘委托待核对，请勿重复提交。" : "实盘对账未通过，请在 OKX 核对持仓与保护单。");
      } else if (action === "preview" && selected) {
        setTicket(undefined); setAck(false);
        const result = await api.livePreview({...selected, size: size ? Number(size) : undefined});
        setNow(Date.now()); setTicket(result);
      } else if (action === "confirm" && ticket && ack && ticket.expires * 1000 > Date.now()) {
        setTicket(undefined); setAck(false); setSelected(undefined);
        const reply = await api.liveConfirm(ticket.ticket);
        const protection = reply.protection?.state;
        setMessage(status(reply.status) + (protection === "PROTECTED_OK" ? " · 止损保护已核验" : " · 请核对最终成交与保护状态"));
        if (protection && protection !== "PROTECTED_OK") setError("保护未通过，请立即到 OKX 核查持仓与保护单。");
      }
    } catch (e) {
      setError((e instanceof Error ? e.message : "实盘请求异常") +
        (action === "confirm" ? " · 请先核对实盘委托，切勿重复提交。" : ""));
    } finally {
      lock.current = false; setBusy(false);
      if (action !== "preview") setRefresh(x=>x+1);
    }
  }
  return <div className="app-shell live-desk">
    <header className="top-header"><div className="wrap top-header-inner between">
      <button className="btn btn-sm" disabled={busy} onClick={()=>void discard(true)}><ArrowLeft size={15}/>返回模拟盘</button>
      <strong className="red">OKX 实盘</strong>
      <button className="btn btn-sm btn-danger" disabled={snapshot.kill_switch?.active} onClick={onFreeze}>
        <ShieldOff size={14}/>{snapshot.kill_switch?.active ? "已禁开仓" : "禁止新开仓"}
      </button>
    </div></header>
    <main className="wrap main-wrap">
      <div className="between"><h1>实盘待确认</h1><span className="chip red">真实资金 · 手工下单</span></div>
      <p className="muted">BTC、美股和商品永续合约。A 股仅模拟。切换页面不影响后台模拟交易。</p>
      {(stale || loadError) && <p role="alert" className="warn-box">状态失联，实盘提交已禁用。
        <button className="link-btn" onClick={()=>setRefresh(x=>x+1)}>重试读取</button></p>}
      {!desk && !loadError && <p role="status">正在读取实盘记录…</p>}
      {desk && <>
        {desk.account && <small>实盘账户密钥标识　{desk.account}</small>}
        {!desk.operator ? <p className="warn-box">需以操作员身份登录后才能预检和确认实盘委托。</p>
          : !desk.configured ? <p className="warn-box">未配置独立的 OKX 实盘密钥。仅展示信号，不能下单。</p>
          : noOpen && <p className="warn-box">新增实盘仓位已暂停，请核查账户或系统风险锁。</p>}
        {busy && <p role="status">处理中，请勿重复提交…</p>}
        {message && <p role="status" className="info-box">{message}</p>}
        {error && <p role="alert" className="warn-box">{error}</p>}
        {selected && <section className="panel live-check" ref={section} aria-label="实盘委托确认">
          <div className="between"><h2>{selected.symbol} · {selected.action==="OPEN" ? side(selected.direction) : "全部平仓"}</h2>
            <button className="btn btn-sm" disabled={busy} onClick={()=>void discard()}>取消</button></div>
          {!ticket ? <>
            {selected.action==="OPEN" && <label>合约张数
              <input aria-label="实盘合约张数" type="number" min="0" step="any" inputMode="decimal"
                placeholder="留空取最小下单量" value={size} disabled={busy} onChange={e=>setSize(e.target.value)}/>
            </label>}
            <button className="btn btn-primary" disabled={busy || blocked || (selected.action==="OPEN" && noOpen)}
              onClick={()=>void run("preview")}>预检实盘委托</button>
          </> : <>
            <strong>{ticket.inst_id} · {ticket.size} 张 · {side(ticket.direction)}{ticket.action==="CLOSE" && "仓位全部市价平仓"}</strong>
            {ticket.action==="OPEN" ? <p>逐仓 1 倍 · 限价 {ticket.limit} · 随单止损 {ticket.stop}<br/>
              名义金额约 {ticket.notional} USDT · 止损预计损失 {ticket.loss} USDT，实际可能更高。</p>
              : <p>参考价 {ticket.price} · 平仓会撤销该仓位关联挂单，请核实实际成交。</p>}
            {expires>0 ? <>
              <label className="row"><input type="checkbox" checked={ack} onChange={e=>setAck(e.target.checked)}/>
                我已核对合约、方向和数量，同意使用真实资金</label>
              <button className="btn btn-danger-solid" disabled={!ack || busy || blocked || (selected.action==="OPEN" && noOpen)}
                onClick={()=>void run("confirm")}>确认实盘下单</button>
              <small>剩余 {expires} 秒 · 仅本笔有效</small>
            </> : <button className="btn" onClick={()=>void run("preview")}>已过期，重新预检</button>}
          </>}
        </section>}
        <section className="panel">
          <div className="between"><h2>策略信号 · {desk.signals.length}</h2>
            <button className="link-btn" disabled={busy} onClick={()=>setRefresh(x=>x+1)}>刷新信号</button></div>
          {!desk.signals.length && <p className="muted">暂无符合条件的实盘候选</p>}
          {desk.signals.map(s=><article className="between" key={s.attempt_id+s.symbol+s.direction}>
            <div><strong>{s.symbol} · {side(s.direction)}</strong>
              <p>{MARKET_LABELS[s.market]} · {s.signal_date} · 止损 {s.stop_price}</p><small>{s.reason}</small></div>
            <button className="btn btn-sm" disabled={noOpen || busy || !!ticket} onClick={()=>choose({action:"OPEN",symbol:s.symbol,
              market:s.market,direction:s.direction,attempt_id:s.attempt_id})}>核对开仓</button>
          </article>)}
        </section>
        {desk.operator && desk.configured && <>
          <section className="panel">
            <div className="between"><h2>实盘账本持仓</h2>
              <button className="btn btn-sm" disabled={blocked || busy} onClick={()=>void run("reconcile")}>核对实盘与保护单</button></div>
            <p className="muted">{desk.reconcile?.checked_at ? "上次对账 " + beijing(desk.reconcile.checked_at) : "尚未对账"} · 以 OKX 最新回报为准</p>
            {!desk.positions.length && <p>账本暂无持仓记录</p>}
            {desk.positions.map(p=><article key={p.position_id} className="between"><strong>{p.symbol} · {side(p.direction)} · 均价 {p.avg_entry_price}</strong>
              <button className="btn btn-sm" disabled={busy || blocked || !!ticket || p.closing} onClick={()=>choose({action:"CLOSE",symbol:p.symbol,
                market:p.market,direction:p.direction})}>{p.closing ? "平仓待核对" : "核对平仓"}</button></article>)}
          </section>
          <section className="panel"><h2>实盘记录</h2>
            {!desk.confirmations.length && !desk.orders.length && !desk.closures.length && <p>暂无实盘记录</p>}
            {desk.closures.map((p,i)=><article key={p.exit_time+i}>
              <strong>{p.symbol} · {side(p.direction)} · {p.exit_reason==="EXCHANGE_LIQUIDATION" ? "强平" :
                p.exit_reason==="EXCHANGE_ADL" ? "自动减仓" : "已平仓"}</strong>
              <p>平仓均价 {p.exit_price} · 净损益 {netAmount.format(p.realized_pnl)} USDT</p>
              <small>{beijing(p.exit_time)}</small>
            </article>)}
            {desk.confirmations.map((r,i)=><article key={i}>{r.inst_id} · {r.action==="CLOSE"?"平仓":side(r.direction)} {r.size} 张 · {status(r.state)}
              {r.confirmed_at && <div><small>确认于 {beijing(r.confirmed_at*1000)}</small></div>}
            </article>)}
            {!!desk.orders.length && <details><summary>查看委托回报</summary>
              {desk.orders.map(o=><p key={o.cl_ord_id}>{o.cl_ord_id} · {status(o.state)} · 成交 {o.filled_sz} / {o.requested_sz} 张</p>)}
            </details>}
          </section>
        </>}
      </>}
    </main>
  </div>;
}
