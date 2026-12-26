import { useEffect, useRef, useState } from "react";
import { ArrowLeft, ShieldOff } from "lucide-react";
import { api, type DashboardPayload, type LiveChoice, type LiveDesk, type LiveTicket } from "../api";
import type { DisplayTimezone } from "../types/navigation";
import { TimeText } from "../components/TimeText";
import { isPositive } from "../utils/inputs";
import { MARKET_LABELS, matchesSwapInstrument, OMS_STATE_META } from "../utils/format";

type Props = {
  tz: DisplayTimezone;
  snapshot: DashboardPayload;
  stale: boolean;
  onRetry: () => void;
  onExit: () => void;
  onFreeze: () => void;
};
const side = (d: string) => (d === "LONG" ? "做多" : d === "SHORT" ? "做空" : "方向待核验");
const netAmount = new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 8 });
const states: Record<string, string> = {
  BLOCKED: "已阻断",
  SENDING: "正在提交，请勿重复",
  UNKNOWN: "结果待核实",
  REDUCE_SUBMITTED: "平仓已提交，待对账",
  IDEMPOTENT_REPLAY: "重复确认已拦截",
  CLOSED: "仓位已核实关闭",
};
const status = (value: string) => states[value] || OMS_STATE_META[value]?.label || "待核验";

const price = new Intl.NumberFormat("zh-CN", { maximumSignificantDigits: 14 });
const amount = (n: number) => (Number.isFinite(n) ? price.format(n) : "待核验");

const positive = (n: unknown): n is number => typeof n === "number" && Number.isFinite(n) && n > 0;

function targetOf(desk: LiveDesk | undefined, choice: LiveChoice) {
  if (!desk?.account) return;
  const matches = (row: Omit<LiveChoice, "action">) =>
    row.symbol === choice.symbol && row.market === choice.market && row.direction === choice.direction;
  if (choice.action === "OPEN") {
    const signal = desk.signals.find((row) => matches(row) && row.attempt_id === choice.attempt_id);
    if (!signal?.signal_date || !signal.attempt_id || !positive(signal.stop_price)) return;
    return {
      key: JSON.stringify([
        desk.account,
        signal.attempt_id,
        signal.signal_date,
        signal.stop_price,
        signal.entry_price,
        signal.confirmed_at,
      ]),
      signalDate: signal.signal_date,
    };
  }
  const positions = desk.positions.filter(matches);
  const position = positions[0];
  if (positions.length !== 1 || !position?.position_id || position.closing || !positive(position.quantity)) return;
  return {
    key: JSON.stringify([desk.account, position.position_id, position.quantity, position.avg_entry_price]),
    positionId: position.position_id,
  };
}

function validTicket(reply: LiveTicket, choice: LiveChoice, size: string, desk?: LiveDesk) {
  const target = targetOf(desk, choice);
  if (
    !target ||
    reply?.action !== choice.action ||
    reply.market !== choice.market ||
    reply.symbol !== choice.symbol ||
    reply.direction !== choice.direction ||
    typeof reply.inst_id !== "string" ||
    !matchesSwapInstrument(choice.market, choice.symbol, reply.inst_id) ||
    typeof reply.ticket !== "string" ||
    !reply.ticket.trim() ||
    !positive(reply.size) ||
    !positive(reply.price) ||
    !Number.isFinite(reply.expires) ||
    reply.expires * 1000 <= Date.now()
  )
    return false;
  // Exchange size is in contracts. Match the ledger by ID, never by comparing contracts with asset units.
  if (reply.action === "CLOSE") return !!target.positionId && reply.position_id === target.positionId;
  if (
    !target.signalDate ||
    reply.signal_date !== target.signalDate ||
    (size && reply.size !== Number(size)) ||
    !positive(reply.stop) ||
    !positive(reply.limit) ||
    !positive(reply.notional) ||
    !Number.isFinite(reply.loss) ||
    reply.loss == null ||
    reply.loss < 0
  )
    return false;
  return reply.direction === "LONG"
    ? reply.stop < reply.price && reply.price <= reply.limit
    : reply.stop > reply.price && reply.price >= reply.limit;
}

export function ManualLivePage({ snapshot, tz, stale, onExit, onFreeze, onRetry }: Props) {
  const [desk, setDesk] = useState<LiveDesk>();
  const [selection, setSelection] = useState<{ choice: LiveChoice; source: string }>();
  const selected = selection?.choice;
  const revision = useRef(0);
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
  const blocked =
    desk?.operator !== true ||
    desk.configured !== true ||
    loadError ||
    stale ||
    snapshot.okx_config?.simulated !== true;
  const invalidSize = !!size && (!/^\d*\.?\d+$/.test(size) || !isPositive(size));
  const changed = selection && selection.source !== targetOf(desk, selection.choice)?.key;
  const noOpen = blocked || desk?.blocked || frozen;
  const unavailable = blocked || changed || (selected?.action === "OPEN" && noOpen);
  const expires = ticket ? Math.max(0, Math.ceil(ticket.expires - now / 1000)) : 0;
  const section = useRef<HTMLElement>(null);

  useEffect(() => {
    let active = true;
    api
      .liveDesk()
      .then((info) => {
        if (!active) return;
        if (
          ![info?.signals, info?.positions, info?.confirmations, info?.orders, info?.closures].every(
            (rows) => Array.isArray(rows) && rows.every((row) => row && typeof row === "object"),
          ) ||
          typeof info.configured !== "boolean" ||
          typeof info.operator !== "boolean" ||
          (info.configured && info.operator && (typeof info.blocked !== "boolean" || !info.account)) ||
          [...info.signals, ...info.positions].some(
            (row) =>
              typeof row.symbol !== "string" ||
              !row.symbol.trim() ||
              !["BTC", "COMMODITY", "US_STOCK"].includes(row.market) ||
              !["LONG", "SHORT"].includes(row.direction),
          )
        )
          throw new Error("实盘数据缺失");
        setDesk(info);
        setLoadError(false);
      })
      .catch(() => {
        if (active) {
          setLoadError(true);
          setDesk(undefined);
        }
      });
    return () => {
      active = false;
    };
  }, [snapshot, refresh]);
  useEffect(() => {
    if (!ticket) return;
    const timer = window.setInterval(() => setNow(Date.now()), 500);
    return () => window.clearInterval(timer);
  }, [ticket]);
  useEffect(() => {
    if (selected && unavailable) {
      revision.current++;
      setSelection(undefined);
      setAck(false);
      setTicket(undefined);
      setSize("");
      setError("账户、信号或仓位已变化，本次预检已失效。请重新核对。");
    }
  }, [unavailable, selected]);
  useEffect(() => {
    if (selected) {
      section.current?.scrollIntoView({ block: "center" });
      section.current?.focus({ preventScroll: true });
    }
  }, [selected, ticket]);

  function choose(choice?: LiveChoice) {
    if (lock.current) return;
    const source = choice && targetOf(desk, choice)?.key;
    revision.current++;
    setSize("");
    setSelection(choice && source ? { choice, source } : undefined);
    setTicket(undefined);
    setAck(false);
    setMessage("");
    setError(choice && !source ? "账户、信号或仓位信息不完整，请刷新后再核对。" : "");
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
        setRefresh((x) => x + 1);
        return;
      } finally {
        lock.current = false;
        setBusy(false);
      }
    }
    if (exit) onExit();
  }
  async function run(action: "preview" | "confirm" | "reconcile") {
    if (lock.current || blocked || (action !== "reconcile" && (!selected || unavailable || invalidSize))) return;
    const current = revision.current;
    lock.current = true;
    setBusy(true);
    setError("");
    setMessage("");
    try {
      if (action === "reconcile") {
        const result = await api.reconcileLive();
        setMessage(
          result.status === "MATCHED"
            ? "实盘持仓与止损核对一致"
            : result.status === "PENDING_RECONCILIATION"
              ? "仍有实盘委托待核对，请勿重复提交。"
              : "实盘对账未通过，请在 OKX 核对持仓与保护单。",
        );
      } else if (action === "preview" && selected) {
        setTicket(undefined);
        setAck(false);
        const result = await api.livePreview({ ...selected, size: size ? Number(size) : undefined });
        if (current !== revision.current) return;
        if (!validTicket(result, selected, size, desk)) {
          throw new Error("预检回执不完整、已过期或与所选委托不符，无法确认实盘下单。");
        }
        setNow(Date.now());
        setTicket(result);
      } else if (action === "confirm" && ticket && ack && ticket.expires * 1000 > Date.now()) {
        setTicket(undefined);
        setAck(false);
        setSelection(undefined);
        const reply = await api.liveConfirm(ticket.ticket);
        const protection = reply.protection?.state;
        setMessage(
          status(reply.status) +
            (protection === "PROTECTED_OK" ? " · 止损保护已核验" : " · 请核对最终成交与保护状态"),
        );
        if (protection && protection !== "PROTECTED_OK") setError("保护未通过，请立即到 OKX 核查持仓与保护单。");
      }
    } catch (e) {
      setError(
        (e instanceof Error ? e.message : "实盘请求异常") +
          (action === "confirm" ? " · 请先核对实盘委托，切勿重复提交。" : ""),
      );
    } finally {
      lock.current = false;
      setBusy(false);
      if (action !== "preview") setRefresh((x) => x + 1);
    }
  }
  return (
    <div className="app-shell live-desk">
      <header className="top-header">
        <div className="wrap top-header-inner between">
          <button className="btn btn-sm" disabled={busy} onClick={() => void discard(true)}>
            <ArrowLeft size={15} />
            返回模拟盘
          </button>
          <strong className="red">OKX 实盘</strong>
          <button className="btn btn-sm btn-danger" disabled={snapshot.kill_switch?.active} onClick={onFreeze}>
            <ShieldOff size={14} />
            {snapshot.kill_switch?.active ? "已禁开仓" : "禁止新开仓"}
          </button>
        </div>
      </header>
      <main className="wrap main-wrap">
        <div className="between">
          <h1>实盘待确认</h1>
          <span className="chip red">真实资金 · 手工下单</span>
        </div>
        <p className="muted">BTC、美股和商品永续合约。A 股仅模拟。切换页面不影响后台模拟交易。</p>
        {snapshot.okx_config?.simulated !== true && (
          <p role="alert" className="warn-box">
            账户环境已变化，请退出并重新核对。
          </p>
        )}
        {(stale || loadError) && (
          <p role="alert" className="warn-box">
            状态失联，实盘提交已禁用。
            <button
              className="link-btn"
              onClick={() => {
                if (stale) onRetry();
                setRefresh((x) => x + 1);
              }}
            >
              重试读取
            </button>
          </p>
        )}
        {!desk && !loadError && <p role="status">正在读取实盘记录…</p>}
        {desk && (
          <>
            {desk.account && <small>实盘账户密钥标识　{desk.account}</small>}
            {!desk.operator ? (
              <p className="warn-box">需以操作员身份登录后才能预检和确认实盘委托。</p>
            ) : !desk.configured ? (
              <p className="warn-box">未配置独立的 OKX 实盘密钥。仅展示信号，不能下单。</p>
            ) : (
              noOpen && <p className="warn-box">新增实盘仓位已暂停，请核查账户或系统风险锁。</p>
            )}
            {busy && <p role="status">处理中，请勿重复提交…</p>}
            {message && (
              <p role="status" className="info-box">
                {message}
              </p>
            )}
            {error && (
              <p role="alert" className="warn-box">
                {error}
              </p>
            )}
            {selected && !unavailable && (
              <section className="panel live-check" tabIndex={-1} ref={section} aria-label="实盘委托确认">
                <div className="between">
                  <h2>
                    {selected.symbol} · {selected.action === "OPEN" ? side(selected.direction) : "全部平仓"}
                  </h2>
                  <button className="btn btn-sm" disabled={busy} onClick={() => void discard()}>
                    取消
                  </button>
                </div>
                {!ticket ? (
                  <>
                    {selected.action === "OPEN" && (
                      <label>
                        合约张数
                        <input
                          aria-label="实盘合约张数"
                          type="text"
                          inputMode="decimal"
                          autoComplete="off"
                          aria-invalid={invalidSize}
                          aria-describedby="live-size-help"
                          placeholder="留空取最小下单量"
                          value={size}
                          disabled={busy}
                          onChange={(e) => setSize(e.target.value)}
                        />
                        <small id="live-size-help" className={invalidSize ? "red" : "muted"}>
                          {invalidSize
                            ? "请输入大于 0 的合约张数，或清空后按最小下单量预检。"
                            : "留空按合约最小下单量预检，预检不会提交委托。"}
                        </small>
                      </label>
                    )}
                    <button
                      className="btn btn-primary"
                      disabled={busy || invalidSize}
                      onClick={() => void run("preview")}
                    >
                      预检实盘委托
                    </button>
                  </>
                ) : (
                  <>
                    <div className="between">
                      <strong>
                        {ticket.inst_id} · {ticket.size} 张 · {side(ticket.direction)}
                      </strong>
                      <span className="chip red">
                        {ticket.action === "OPEN" ? "实盘开仓 · 逐仓 1 倍" : "实盘全部市价平仓"}
                      </span>
                    </div>
                    {ticket.action === "OPEN" ? (
                      <>
                        <dl className="live-values">
                          <div>
                            <dt>委托限价</dt>
                            <dd>{ticket.limit}</dd>
                          </div>
                          <div>
                            <dt>随单止损</dt>
                            <dd>{ticket.stop}</dd>
                          </div>
                          <div>
                            <dt>名义金额约（USDT）</dt>
                            <dd>{ticket.notional}</dd>
                          </div>
                          <div>
                            <dt>预计止损损失（USDT）</dt>
                            <dd className="red">{ticket.loss}</dd>
                          </div>
                        </dl>
                        <small>实际损失可能高于预估。请核对下方实盘记录及交易所回报。</small>
                      </>
                    ) : (
                      <p>参考价 {ticket.price} · 平仓会撤销该仓位关联挂单，请核实实际成交。</p>
                    )}
                    {expires > 0 ? (
                      <>
                        <label className="row">
                          <input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} />
                          我已核对合约、方向和数量，同意使用真实资金
                        </label>
                        <button
                          className="btn btn-danger-solid"
                          disabled={!ack || busy || blocked || (selected.action === "OPEN" && noOpen)}
                          onClick={() => void run("confirm")}
                        >
                          确认实盘下单
                        </button>
                        <small>剩余 {expires} 秒 · 仅本笔有效</small>
                      </>
                    ) : (
                      <button className="btn" disabled={busy} onClick={() => void run("preview")}>
                        已过期，重新预检
                      </button>
                    )}
                  </>
                )}
              </section>
            )}
            <section className="panel">
              <div className="between">
                <h2>策略信号 · {desk.signals.length}</h2>
                <button className="link-btn" disabled={busy} onClick={() => setRefresh((x) => x + 1)}>
                  刷新信号
                </button>
              </div>
              {!desk.signals.length && <p className="muted">暂无符合条件的实盘候选</p>}
              {desk.signals.map((s) => (
                <article className="between" key={s.attempt_id + s.symbol + s.direction}>
                  <div>
                    <strong>
                      {s.symbol} · {side(s.direction)}
                    </strong>
                    <p>
                      {MARKET_LABELS[s.market]} · {s.signal_date} · 止损 {amount(s.stop_price)}
                    </p>
                    <small>{s.reason}</small>
                  </div>
                  <button
                    className="btn btn-sm"
                    disabled={noOpen || busy || !!ticket}
                    onClick={() =>
                      choose({
                        action: "OPEN",
                        symbol: s.symbol,
                        market: s.market,
                        direction: s.direction,
                        attempt_id: s.attempt_id,
                      })
                    }
                  >
                    核对开仓
                  </button>
                </article>
              ))}
            </section>
            {desk.operator && desk.configured && (
              <>
                <section className="panel">
                  <div className="between">
                    <h2>实盘账本持仓</h2>
                    <button
                      className="btn btn-sm"
                      disabled={blocked || busy}
                      onClick={() => void run("reconcile")}
                    >
                      核对实盘与保护单
                    </button>
                  </div>
                  <p className="muted">
                    {desk.reconcile?.checked_at ? (
                      <>
                        上次对账 <TimeText value={desk.reconcile.checked_at} tz={tz} compact={false} />
                      </>
                    ) : (
                      "尚未对账"
                    )}{" "}
                    · 以 OKX 最新回报为准
                  </p>
                  {!desk.positions.length && <p>账本暂无持仓记录</p>}
                  {desk.positions.map((p) => (
                    <article key={p.position_id} className="between">
                      <strong>
                        {p.symbol} · {side(p.direction)} · 均价 {amount(p.avg_entry_price)}
                      </strong>
                      <button
                        className="btn btn-sm"
                        disabled={busy || blocked || !!ticket || p.closing}
                        onClick={() =>
                          choose({ action: "CLOSE", symbol: p.symbol, market: p.market, direction: p.direction })
                        }
                      >
                        {p.closing ? "平仓待核对" : "核对平仓"}
                      </button>
                    </article>
                  ))}
                </section>
                <section className="panel">
                  <h2>实盘记录</h2>
                  {!desk.confirmations.length && !desk.orders.length && !desk.closures.length && (
                    <p>暂无实盘记录</p>
                  )}
                  {desk.closures.map((p, i) => (
                    <article key={p.exit_time + i}>
                      <strong>
                        {p.symbol} · {side(p.direction)} ·{" "}
                        {p.exit_reason === "EXCHANGE_LIQUIDATION"
                          ? "强平"
                          : p.exit_reason === "EXCHANGE_ADL"
                            ? "自动减仓"
                            : "已平仓"}
                      </strong>
                      <p>
                        平仓均价 {amount(p.exit_price)} · 净损益 {netAmount.format(p.realized_pnl)} USDT
                      </p>
                      <small>
                        <TimeText value={p.exit_time} tz={tz} compact={false} />
                      </small>
                    </article>
                  ))}
                  {desk.confirmations.map((r, i) => (
                    <article key={i}>
                      {r.inst_id} · {r.action === "CLOSE" ? "平仓" : side(r.direction)} {r.size} 张 ·{" "}
                      {status(r.state)}
                      {r.confirmed_at != null && Number.isFinite(new Date(r.confirmed_at * 1000).getTime()) && (
                        <div>
                          <small>
                            确认于{" "}
                            <TimeText
                              value={new Date(r.confirmed_at * 1000).toISOString()}
                              tz={tz}
                              compact={false}
                            />
                          </small>
                        </div>
                      )}
                    </article>
                  ))}
                  {!!desk.orders.length && (
                    <details>
                      <summary>查看委托回报</summary>
                      {desk.orders.map((o) => (
                        <p key={o.cl_ord_id}>
                          {o.cl_ord_id} · {status(o.state)} · 成交 {o.filled_sz} / {o.requested_sz} 张
                        </p>
                      ))}
                    </details>
                  )}
                </section>
              </>
            )}
          </>
        )}
      </main>
    </div>
  );
}
