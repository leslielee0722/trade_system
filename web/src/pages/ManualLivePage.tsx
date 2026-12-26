import { useEffect, useRef, useState } from "react";
import { ArrowLeft, CirclePause, RefreshCw, ShieldCheck, ShieldAlert } from "lucide-react";
import { api, type DashboardPayload, type LiveChoice, type LiveDesk } from "../api";
import { MARKET_LABELS } from "../utils/format";
import type { DisplayTimezone } from "../types/navigation";
import { isPositive } from "../utils/inputs";
import { LiveHolding, LiveLimitsSummary, LiveRecords } from "./LiveRecords";
import {
  amount,
  timeLabel,
  sourceKey,
  clockSample,
  elapsed,
  remaining,
  side,
  status,
  stillAvailable,
  validDesk,
  validTicket,
  type Review,
} from "./manualLiveState";

type Props = {
  tz: DisplayTimezone;
  onRetry: () => void;
  snapshot: DashboardPayload;
  stale: boolean;
  onExit: () => void;
};
type Operation = "preview" | "confirm" | "reconcile" | "resume";
type Notice = { text: string; alarm?: boolean; verified?: boolean };

function TicketSummary({ review }: { review: Review }) {
  const t = review.ticket;
  const opening = t.action === "OPEN";
  return (
    <>
      <div className="live-contract">
        <div className="between">
          <strong>
            {t.inst_id} · {amount(t.size)} 张
          </strong>
          <span>{t.account}</span>
        </div>
        <p>
          {opening
            ? side(t.direction) + " · 逐仓 1 倍 · 限价全部成交或取消"
            : (t.direction === "LONG" ? "平多" : "平空") + " · 市价全部平仓 · 只减仓"}
        </p>
        <dl className="live-stats">
          <div>
            <dt>{opening ? "开仓限价" : "参考标记价"}</dt>
            <dd>{amount(opening ? t.limit : t.price)}</dd>
          </div>
          <div>
            <dt>名义金额约</dt>
            <dd>{amount(t.notional)} USDT</dd>
          </div>
          {opening && (
            <>
              <div>
                <dt>标记价触发止损</dt>
                <dd>{amount(t.stop)}</dd>
              </div>
              <div>
                <dt>止损预计损失</dt>
                <dd className="red">{amount(t.loss)} USDT</dd>
              </div>
            </>
          )}
        </dl>
        {opening ? (
          <details>
            <summary>查看估算依据</summary>
            <p>
              预检标记价 {amount(t.mark)} · 对手价 {amount(t.price)} · 限价内深度 {amount(t.depth)} 张
            </p>
            <p>
              每张面值 {amount(t.ct)} · 最少 {amount(t.min_size)} 张 · 张数步长 {amount(t.lot)}
            </p>
            {t.fee_rate != null && (
              <p>
                单边手续费按 {amount(t.fee_rate * 100)}% 估算 · OKX 此方向最多 {amount(t.max_contracts)} 张
              </p>
            )}
            <p>
              预计往返成本 {amount(t.friction)} USDT · 本笔预计损失上限 {amount(t.loss_cap)} USDT
            </p>
            {t.risk_fx_usd != null && <p>权益预算按每 USDT {amount(t.risk_fx_usd)} 美元折算</p>}
            <p>已持仓名义敞口 {amount(t.exposure)} USDT · 本笔尚未计入</p>
          </details>
        ) : null}
      </div>
      <p className="live-disclosure">
        {opening
          ? "随单止损触发后按市价执行。跳空、资金费和滑点可能让实际损失超过估算。"
          : "市价平仓可能出现滑点。提交后需核实实际成交和剩余保护单，切勿重复提交。"}
      </p>
    </>
  );
}

export function ManualLivePage({ snapshot, tz, stale, onExit, onRetry }: Props) {
  const displayTime = timeLabel(tz);
  const original = useRef<string>();
  const [desk, setDesk] = useState<LiveDesk>();
  const [asOf, setAsOf] = useState(clockSample);
  const [selected, setSelected] = useState<LiveChoice>();
  const [size, setSize] = useState("");
  const [review, setReview] = useState<Review>();
  const [ack, setAck] = useState(false);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<Notice>();
  const [loadError, setLoadError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [resumeId, setResumeId] = useState("");
  const [pausing, setPausing] = useState(false);
  const [pausePending, setPausePending] = useState(false);
  const [, tick] = useState(0);
  const lock = useRef(false);
  const stop = useRef(false);
  const generation = useRef(0);
  const section = useRef<HTMLElement>(null);
  const allowed = desk?.operator && desk.configured;
  const now = (desk?.server_time || 0) + elapsed(asOf);
  const old = !!desk && elapsed(asOf) > 35;
  const unavailable = stale || loadError || old;
  const environmentChanged = snapshot.okx_config?.simulated !== true;
  const blocked = !allowed || unavailable || environmentChanged;
  const watched =
    !!desk?.monitor_fresh &&
    desk.monitor?.status === "MATCHED" &&
    !!desk.monitor.at &&
    now >= desk.monitor.at &&
    now - desk.monitor.at <= 120;
  const frozen = desk?.lock?.active;
  const noOpen =
    blocked ||
    pausePending ||
    pausing ||
    desk?.blocked ||
    frozen ||
    snapshot.kill_switch?.active ||
    snapshot.safe_mode?.safe_mode ||
    !desk?.limits ||
    (!!desk.monitor_required && !watched);
  const expires = review ? remaining(review) : 0;
  const checked = desk?.reconcile?.checked_at ? Date.parse(desk.reconcile.checked_at) / 1000 : 0;
  const evidenceCurrent =
    !unavailable &&
    desk?.reconcile?.status === "MATCHED" &&
    now - checked >= 0 &&
    now - checked < 120 &&
    (!desk.monitor_required || watched);
  const issues = desk?.reconcile?.discrepancies || [];
  const activeLock = !!resumeId && resumeId === desk?.lock?.lock_id && frozen;
  const invalid = !!(
    selected &&
    desk &&
    (sourceKey(desk, selected) !== original.current || !stillAvailable(desk, selected, review?.ticket))
  );

  useEffect(() => {
    let active = true;
    let inflight = false;
    const load = async () => {
      if (inflight) return;
      inflight = true;
      const start = clockSample();
      try {
        const info = await api.liveDesk();
        if (!active) return;
        if (!validDesk(info)) throw new Error("实盘数据缺失");
        setDesk(info);
        setAsOf(start);
        setLoadError(false);
        if (info.lock?.active) setPausePending(false);
        setResumeId((id) => (info.lock?.active && info.lock.lock_id === id ? id : ""));
      } catch {
        if (active) {
          setLoadError(true);
          setDesk(undefined);
          setResumeId("");
        }
      } finally {
        inflight = false;
      }
    };
    void load();
    const timer = window.setInterval(() => void load(), 10000);
    const visible = () => {
      if (document.hidden) {
        setAck(false);
        setResumeId("");
      } else void load();
    };
    document.addEventListener("visibilitychange", visible);
    return () => {
      active = false;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [refresh, snapshot]);

  useEffect(() => {
    const id = window.setInterval(() => tick((n) => n + 1), review ? 250 : 2000);
    return () => window.clearInterval(id);
  }, [review]);

  function clearChoice() {
    setSize("");
    setSelected(undefined);
    setReview(undefined);
    setAck(false);
  }
  useEffect(() => {
    if (selected && (blocked || invalid || (selected.action === "OPEN" && noOpen))) {
      generation.current++;
      clearChoice();
      if (!pausing && !pausePending)
        setNotice({ alarm: true, text: "账户、信号或仓位已变化，本次预检已失效。请重新核对。" });
    }
  }, [blocked, invalid, noOpen, selected, pausing, pausePending]);
  useEffect(() => {
    if (selected) {
      section.current?.scrollIntoView({ block: "center" });
      section.current?.focus({ preventScroll: true });
    }
  }, [selected, review]);
  useEffect(() => {
    if (!expires) setAck(false);
  }, [expires]);

  function choose(choice: LiveChoice) {
    if (lock.current || !desk || !stillAvailable(desk, choice) || blocked || (choice.action === "OPEN" && noOpen))
      return;
    original.current = sourceKey(desk, choice);
    clearChoice();
    setSelected(choice);
    setResumeId("");
    setNotice(undefined);
  }

  async function discard(exit = false) {
    if (lock.current) return;
    const prior = review;
    clearChoice();
    setNotice(undefined);
    if (prior && remaining(prior) > 0) {
      lock.current = true;
      setBusy(true);
      try {
        await api.cancelLivePreview(prior.ticket.ticket);
      } catch {
        setNotice({ alarm: true, text: "未能确认预检是否作废。请核对实盘记录，本次取消没有发出委托。" });
        setRefresh((x) => x + 1);
        return;
      } finally {
        lock.current = false;
        setBusy(false);
      }
    }
    if (exit) onExit();
  }

  async function pause() {
    // Must remain available while another request awaits the exchange.
    if (!allowed || frozen || stop.current) return;
    stop.current = true;
    setPausing(true);
    setPausePending(true);
    setResumeId("");
    if (selected?.action === "OPEN") {
      generation.current++;
      clearChoice();
    }
    try {
      const result = await api.pauseLive();
      if (result.status !== "PAUSED") throw new Error();
      setNotice({ text: "已暂停实盘新开仓。已发出的委托和已有仓位仍需核对，模拟盘不受影响。" });
    } catch {
      setNotice({ alarm: true, text: "未能核实暂停结果，请重试并在 OKX 检查在途委托。" });
    } finally {
      stop.current = false;
      setPausing(false);
      setRefresh((x) => x + 1);
    }
  }

  const sizeInvalid = !!size && (!/^\d*\.?\d+$/.test(size) || !isPositive(size));
  async function run(action: Operation) {
    if (lock.current || blocked || !desk) return;
    if (
      (action === "preview" || action === "confirm") &&
      (!selected || invalid || sizeInvalid || (selected.action === "OPEN" && noOpen))
    )
      return;
    const version = generation.current;
    lock.current = true;
    setBusy(true);
    setNotice(undefined);
    try {
      if (action === "resume" && activeLock) {
        setResumeId("");
        const result = await api.resumeLive(resumeId);
        if (result.status !== "RESUMED") throw new Error("解除结果待核实");
        setNotice({ text: "已解除暂停。每笔实盘委托仍需预检和手工确认。" });
      } else if (action === "reconcile") {
        const result = await api.reconcileLive();
        setNotice(
          result.status === "MATCHED"
            ? { text: "实盘持仓与止损核对一致", verified: true }
            : {
                alarm: true,
                text:
                  result.status === "PENDING_RECONCILIATION"
                    ? "仍有实盘委托待核对，请勿重复提交。"
                    : "实盘核对未通过，请在 OKX 检查持仓和保护单。",
              },
        );
      } else if (action === "preview" && selected) {
        setReview(undefined);
        setAck(false);
        const choice = { ...selected, size: size ? Number(size) : undefined };
        const start = clockSample();
        const ticket = await api.livePreview(choice);
        if (version !== generation.current) return;
        if (!validTicket(desk, choice, ticket))
          throw new Error("预检回执不完整、已过期或与所选委托不符，无法确认实盘下单。");
        setReview({ ticket, start });
        setRefresh((x) => x + 1);
      } else if (action === "confirm" && review && ack && remaining(review) > 0) {
        const ticket = review.ticket;
        clearChoice();
        const reply = await api.liveConfirm(ticket.ticket);
        if (!reply.cl_ord_id || !reply.status) throw new Error("委托回报不完整");
        const protectedFill =
          ticket.action === "OPEN" && reply.status === "FILLED" && reply.protection?.state === "PROTECTED_OK";
        setNotice(
          protectedFill
            ? { text: "已成交 · 止损保护已核验", verified: true }
            : reply.status === "REDUCE_SUBMITTED"
              ? { text: "平仓已提交，正在等待成交和持仓核对。" }
              : reply.status === "CANCELED"
                ? { text: "委托已取消，未成交。" }
                : {
                    alarm: true,
                    text: status(reply.status) + " · 请立即核对 OKX 的成交和止损状态，切勿重复提交。",
                  },
        );
      }
    } catch (e) {
      setNotice({
        alarm: true,
        text:
          (e instanceof Error ? e.message : "实盘请求异常") +
          (action === "confirm" ? " · 请先核对实盘委托，切勿重复提交。" : ""),
      });
      setRefresh((x) => x + 1);
    } finally {
      lock.current = false;
      setBusy(false);
      if (action !== "preview") setRefresh((x) => x + 1);
    }
  }

  const warnings = Array.from(
    new Set([
      ...(desk?.blockers || []),
      ...issues.map((e) => (e.symbol ? e.symbol + " · " : "") + status(e.type)),
    ]),
  );
  const successInvalid =
    notice?.verified &&
    (unavailable ||
      !!issues.length ||
      (!!desk?.monitor_required && !watched) ||
      (!!checked && now - checked >= 120));
  const showChecks = allowed && !review;
  return (
    <div className="app-shell live-desk">
      <header className="top-header">
        <div className="wrap top-header-inner">
          <button className="btn btn-sm" disabled={busy} onClick={() => void discard(true)}>
            <ArrowLeft size={15} />
            返回模拟盘
          </button>
          <strong className="red">OKX 实盘</strong>
          {allowed ? (
            <button
              type="button"
              className="btn btn-sm btn-danger"
              disabled={pausing || frozen}
              onClick={() => void pause()}
            >
              <CirclePause size={15} />
              {frozen ? "开仓已暂停" : pausing ? "正在暂停" : "暂停开仓"}
            </button>
          ) : (
            <span className="muted">仅查看</span>
          )}
        </div>
      </header>
      <main className="wrap main-wrap">
        <div className="live-title">
          <div className="between">
            <h1>实盘待确认</h1>
            <span className="live-funds">真实资金 · 逐笔确认</span>
          </div>
          <p className="muted">BTC、美股和商品永续合约。A 股仅模拟，模拟盘照常运行。</p>
        </div>
        {environmentChanged && (
          <p role="alert" className="warn-box">
            账户环境已变化，请退出并重新核对。
          </p>
        )}
        {unavailable && (
          <div role="alert" className="warn-box between">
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
          </div>
        )}
        {!desk && !loadError && <p role="status">正在读取实盘记录…</p>}
        {desk && (
          <>
            {!desk.operator ? (
              <p className="warn-box">需以操作员身份登录后才能预检和确认实盘委托。</p>
            ) : !desk.configured ? (
              <div className="warn-box">
                <strong>未配置独立的 OKX 实盘密钥</strong>
                <p>目前只能查看信号。实盘账户需在服务器单独配置，模拟盘密钥不会用于实盘。</p>
              </div>
            ) : (
              <div className="live-account between">
                <div>
                  <strong>账户标识　{desk.account}</strong>
                  <small>
                    {desk.monitor?.at ? "上次巡检 " + displayTime(desk.monitor.at) : "尚无后台巡检记录"}
                  </small>
                </div>
                {watched && !unavailable && !issues.length ? (
                  <span className="live-safe">
                    <ShieldCheck size={16} />
                    巡检已核对
                  </span>
                ) : (
                  <span className="live-risk">
                    <ShieldAlert size={16} />
                    {desk.monitor?.at ? "核对已过期或异常" : "后台待巡检"}
                  </span>
                )}
              </div>
            )}
            {allowed && (noOpen || warnings.length > 0) && (
              <section className="warn-box" aria-label="开仓限制">
                <div className="between">
                  <strong>暂停新增实盘仓位</strong>
                  {frozen && desk.lock?.lock_id && !activeLock && (
                    <button
                      className="link-btn"
                      disabled={busy || blocked || !!selected}
                      onClick={() => setResumeId(desk.lock?.lock_id || "")}
                    >
                      核对并恢复
                    </button>
                  )}
                </div>
                {warnings.length ? warnings.map((w) => <p key={w}>{w}</p>) : <p>请检查巡检状态和系统风险锁。</p>}
                {activeLock && (
                  <div className="live-resume">
                    <p>将重新核查账户、持仓和保护单。恢复后仍需逐笔确认，不会自动开仓。</p>
                    <div className="row">
                      <button
                        className="btn btn-danger"
                        disabled={busy || blocked}
                        onClick={() => void run("resume")}
                      >
                        恢复实盘开仓
                      </button>
                      <button className="btn" onClick={() => setResumeId("")}>
                        保留暂停
                      </button>
                    </div>
                  </div>
                )}
              </section>
            )}
            {busy && (
              <p role="status" className="muted">
                处理中，请勿重复提交…
              </p>
            )}
            {notice && !successInvalid && (
              <p role={notice.alarm ? "alert" : "status"} className={notice.alarm ? "warn-box" : "info-box"}>
                {notice.text}
              </p>
            )}
            {selected && (
              <section className="panel live-check" tabIndex={-1} ref={section} aria-label="实盘委托确认">
                <div className="between">
                  <h2>
                    {selected.symbol} · {selected.action === "OPEN" ? side(selected.direction) : "全部平仓"}
                  </h2>
                  <button className="btn btn-sm" disabled={busy} onClick={() => void discard()}>
                    取消
                  </button>
                </div>
                {!review ? (
                  <>
                    {selected.action === "OPEN" ? (
                      <label>
                        合约张数
                        <input
                          aria-label="实盘合约张数"
                          aria-invalid={sizeInvalid}
                          type="text"
                          inputMode="decimal"
                          placeholder="留空取交易所最小张数"
                          autoComplete="off"
                          value={size}
                          disabled={busy}
                          onChange={(e) => setSize(e.target.value)}
                        />
                        {sizeInvalid && <small className="red">请输入大于零的张数。</small>}
                      </label>
                    ) : (
                      <p>核对当前整笔持仓后，需再次确认才会发送市价平仓单。</p>
                    )}
                    <button
                      className="btn btn-primary"
                      disabled={
                        busy || blocked || sizeInvalid || invalid || (selected.action === "OPEN" && noOpen)
                      }
                      onClick={() => void run("preview")}
                    >
                      预检实盘委托
                    </button>
                  </>
                ) : (
                  <>
                    <TicketSummary review={review} />
                    {expires > 0 ? (
                      <>
                        <label className="row live-consent">
                          <input type="checkbox" checked={ack} onChange={(e) => setAck(e.target.checked)} />
                          我已核对账户、合约、方向和数量，同意使用真实资金
                        </label>
                        <div className="between live-submit">
                          <small>剩余 {expires} 秒 · 仅本笔有效</small>
                          <button
                            className="btn btn-danger-solid"
                            disabled={!ack || busy || blocked || invalid || (selected.action === "OPEN" && noOpen)}
                            onClick={() => void run("confirm")}
                          >
                            确认实盘下单
                          </button>
                        </div>
                      </>
                    ) : (
                      <button className="btn" disabled={busy || blocked} onClick={() => void run("preview")}>
                        已过期，重新预检
                      </button>
                    )}
                  </>
                )}
              </section>
            )}
            {allowed && !selected && <LiveLimitsSummary desk={desk} tz={tz} />}
            {allowed && (
              <section className="panel live-book">
                <div className="between">
                  <h2>实盘账本持仓 · {desk.positions.length}</h2>
                  <button
                    className="btn btn-sm"
                    disabled={!showChecks || blocked || busy}
                    onClick={() => void run("reconcile")}
                  >
                    <RefreshCw size={13} />
                    核对实盘与保护单
                  </button>
                </div>
                <small>
                  {desk.reconcile?.checked_at ? "上次对账 " + displayTime(desk.reconcile.checked_at) : "尚未对账"}{" "}
                  · 以 OKX 最新回报为准
                </small>
                {!desk.positions.length && <p className="muted">账本暂无持仓记录</p>}
                {desk.positions.map((p) => (
                  <LiveHolding
                    position={p}
                    current={evidenceCurrent}
                    key={p.position_id}
                    disabled={busy || blocked || !!review}
                    onClose={() =>
                      choose({ action: "CLOSE", symbol: p.symbol, market: p.market, direction: p.direction })
                    }
                  />
                ))}
              </section>
            )}
            <section className="panel live-signals">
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
                      {MARKET_LABELS[s.market]} · {s.signal_date} · 策略止损 {amount(s.stop_price)}
                    </p>
                    {s.reason && (
                      <details>
                        <summary>信号依据</summary>
                        <p>{s.reason}</p>
                      </details>
                    )}
                  </div>
                  <button
                    className="btn btn-sm"
                    disabled={noOpen || busy || !!review}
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
            {allowed && <LiveRecords desk={desk} tz={tz} />}
          </>
        )}
      </main>
    </div>
  );
}
