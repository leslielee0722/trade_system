import { useEffect, useMemo, useRef, useState } from "react";
import { CirclePause } from "lucide-react";
import { DecisionDialog } from "../components/DecisionDialog";
import { pendingOrders } from "../utils/format";
import { liveOrders, liveCandidates } from "../utils/account";
import { api, type DashboardPayload, type LiveChoice, type LiveDesk } from "../api";
import type { CrossPageContext } from "../types/navigation";

import { isPositive } from "../utils/inputs";

import {
  sourceKey,
  clockSample,
  elapsed,
  remaining,
  status,
  stillAvailable,
  validDesk,
  validTicket,
  type Review,
} from "../utils/manualLiveState";

type Props = {
  enabled: boolean;
  onRetry: () => void;
  snapshot: DashboardPayload | null;
  stale: boolean;
  onExit: () => void;
};
type Operation = "preview" | "confirm" | "reconcile" | "resume";
type Notice = {
  text: string;
  alarm?: boolean;
  verified?: boolean;
  receipt?: { account: string; instId: string; clOrdId: string };
};

type Destination = {
  page: "positions" | "orders" | "activity";
  context: CrossPageContext;
  label: string;
};

function receiptDestination(
  notice: Notice | undefined,
  desk: LiveDesk | undefined,
  orders: ReturnType<typeof liveOrders>,
): Destination | undefined {
  const receipt = notice?.receipt;
  if (!receipt || !desk || receipt.account !== desk.account) return;
  const { clOrdId, instId } = receipt;
  const execution = desk.confirmations.find((c) => c.client_id === clOrdId && c.inst_id === instId);
  const order = orders.find((o) => o.cl_ord_id === clOrdId && o.inst_id === instId);
  // Reduce-only requests can have an execution record before there is any OMS row.
  if (execution && (execution.action === "CLOSE" || !order)) {
    return {
      page: "activity",
      context: { market: execution.market, clOrdId },
      label: execution.action === "CLOSE" ? "查看平仓进度" : "查看执行记录",
    };
  }
  if (!order) return;
  const position = notice.verified && execution && desk.positions.find(
    (p) => p.inst_id === instId && p.market === execution.market &&
      p.symbol === execution.symbol && p.direction === execution.direction && !p.closing,
  );
  if (position) {
    return { page: "positions", context: { instId, direction: position.direction }, label: "查看持仓与止损" };
  }
  return { page: "orders", context: { section: "oms", clOrdId, instId }, label: "查看本笔委托" };
}

export function useManualLive({ enabled, snapshot, stale, onExit, onRetry }: Props) {
  const [updatedAt, setUpdatedAt] = useState<string | null>(null);
  const [reading, setReading] = useState(false);
  const resultBox = useRef<HTMLDivElement>(null);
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
  const section = useRef<HTMLDivElement>(null);
  const allowed = desk?.operator && desk.configured;
  const now = (desk?.server_time || 0) + elapsed(asOf);
  const old = !!desk && elapsed(asOf) > 35;
  const unavailable = stale || loadError || old;
  const environmentChanged = snapshot?.okx_config?.simulated !== true;
  const blocked = !allowed || unavailable || environmentChanged;
  const watched =
    !!desk?.monitor_fresh &&
    desk.monitor?.status === "MATCHED" &&
    !!desk.monitor.at &&
    now >= desk.monitor.at &&
    now - desk.monitor.at <= 120;
  const orders = useMemo(() => liveOrders(desk), [desk]);
  const pending = useMemo(() => pendingOrders({ oms_orders: orders }), [orders]);
  const awaiting = !!pending.length || !!desk?.positions.some((p) => p.closing);
  const rawSignals = useMemo(() => liveCandidates(desk, snapshot), [desk, snapshot]);
  const expiredThrough = rawSignals.reduce(
    (last, s) => s.signal_deadline <= now ? Math.max(last, s.signal_deadline) : last,
    0,
  );
  const signals = useMemo(
    () => rawSignals.map((s) =>
      s.signal_deadline <= expiredThrough ? { ...s, restriction: "信号已过期" } : s
    ),
    [rawSignals, expiredThrough],
  );
  const frozen = desk?.lock?.active;
  const noOpen =
    blocked ||
    awaiting ||
    !!desk?.blockers.length ||
    !!desk?.reconcile?.discrepancies.length ||
    pausePending ||
    pausing ||
    desk?.blocked ||
    frozen ||
    snapshot?.kill_switch?.active ||
    snapshot?.safe_mode?.safe_mode ||
    !desk?.limits ||
    (!!desk.monitor_required && !watched);
  const expires = review ? remaining(review) : 0;
  const checked = desk?.reconcile?.checked_at ? Date.parse(desk.reconcile.checked_at) / 1000 : 0;
  const evidenceCurrent =
    !unavailable &&
    desk?.reconcile?.status === "MATCHED" &&
    !desk.reconcile.discrepancies.length &&
    now - checked >= 0 &&
    now - checked < 120 &&
    (!desk.monitor_required || watched);
  const issues = desk?.reconcile?.discrepancies || [];
  const activeLock = !!resumeId && resumeId === desk?.lock?.lock_id && frozen;
  const invalid = !!(
    selected &&
    desk &&
    (sourceKey(desk, selected) !== original.current || !stillAvailable(desk, selected, review?.ticket) ||
      (selected.action === "OPEN" && !signals.some((s) => !s.restriction &&
        s.attempt_id === selected.attempt_id && s.symbol === selected.symbol &&
        s.direction === selected.direction && s.market === selected.market)))
  );

  useEffect(() => {
    if (!enabled || stale || environmentChanged) {
      setReading(false);
      setUpdatedAt(null);
      setDesk(undefined);
      setLoadError(false);
      setResumeId("");
      if (!enabled) {
        generation.current++;
        clearChoice();
        setNotice(undefined);
      }
      return;
    }
    let active = true;
    const controller = new AbortController();
    let inflight = false;
    const load = async () => {
      if (inflight) return;
      inflight = true;
      const start = clockSample();
      setReading(true);
      try {
        const info = await api.liveDesk(controller);
        if (!active) return;
        if (!validDesk(info)) throw new Error("实盘数据缺失");
        setDesk(info);
        setNotice((prev) => prev?.receipt && prev.receipt.account !== info.account ? undefined : prev);
        setUpdatedAt(new Date(info.server_time * 1000).toISOString());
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
        if (active) setReading(false);
        inflight = false;
      }
    };
    void load();
    const timer = window.setInterval(() => {
      if (!document.hidden) void load();
    }, 10000);
    const visible = () => {
      if (document.hidden) {
        setAck(false);
        setResumeId("");
      } else void load();
    };
    document.addEventListener("visibilitychange", visible);
    return () => {
      active = false;
      controller.abort();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [enabled, refresh, snapshot, stale, environmentChanged]);

  useEffect(() => {
    if (!enabled) return;
    const id = window.setInterval(() => tick((n) => n + 1), review ? 250 : 2000);
    return () => window.clearInterval(id);
  }, [enabled, review]);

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
      if (section.current) section.current.scrollTop = 0;
      if (review) section.current?.focus({ preventScroll: true });
    }
  }, [selected, review]);
  useEffect(() => {
    if (!expires) setAck(false);
  }, [expires]);

  const error = notice?.alarm ? notice.text : "";
  const message = !notice?.alarm ? notice?.text : "";

  // The opener may be several screens below the result on a phone. Bring only
  // a new response into view, never move focus on a background account poll.
  useEffect(() => {
    if (!enabled || busy || selected || !(error || message)) return;
    const frame = requestAnimationFrame(() => {
      if (document.querySelector('[aria-modal="true"]')) return;
      const box = resultBox.current;
      if (!box) return;
      box.focus({ preventScroll: true });
      const bounds = box.getBoundingClientRect();
      const top = document.querySelector(".top-header")?.getBoundingClientRect().bottom ?? 0;
      if (bounds.top < top || bounds.bottom > window.innerHeight - 75) box.scrollIntoView({ block: "center" });
    });
    return () => cancelAnimationFrame(frame);
  }, [enabled, busy, selected, error, message]);

  function choose(choice: LiveChoice) {
    if (lock.current || !desk || blocked || document.hidden || !!review || (choice.action === "OPEN" && noOpen))
      return;
    if (!stillAvailable(desk, choice)) {
      setNotice({ alarm: true, text: "账户、信号或仓位信息不完整，请刷新后再核对。" });
      return;
    }
    generation.current++;
    original.current = sourceKey(desk, choice);
    clearChoice();
    setSelected(choice);
    setResumeId("");
    setNotice(undefined);
  }

  async function discard(exit = false, edit = false) {
    if (lock.current || stop.current) return;
    const prior = review;
    generation.current++;
    if (edit) {
      setAck(false);
      setReview(undefined);
    } else clearChoice();
    setNotice(undefined);
    if (prior && remaining(prior) > 0) {
      lock.current = true;
      setBusy(true);
      try {
        const result = await api.cancelLivePreview(prior.ticket.ticket);
        if (result?.status !== "CANCELED") throw new Error("预检作废状态不明");
      } catch {
        clearChoice();
        setNotice({ alarm: true, text: "无法确认预检是否作废，请先核对实盘记录。未提交新的交易请求。" });
        setRefresh((x) => x + 1);
        return;
      } finally {
        lock.current = false;
        setBusy(false);
      }
    }
    if (exit) onExit();
    else if (edit)
      window.requestAnimationFrame(() => section.current?.querySelector<HTMLInputElement>("input")?.focus());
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

  const invalidSize = !!size && (!/^\d*\.?\d+$/.test(size) || !isPositive(size));
  async function run(action: Operation) {
    if (lock.current || blocked || !desk || document.hidden) return;
    if (
      (action === "preview" || action === "confirm") &&
      (!selected || invalid || invalidSize || (selected.action === "OPEN" && noOpen))
    )
      return;
    const version = generation.current;
    lock.current = true;
    setBusy(true);
    setNotice(undefined);
    try {
      if (action === "resume" && activeLock && !stop.current) {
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
        if (typeof reply.cl_ord_id !== "string" || !reply.cl_ord_id.trim() || !reply.status)
          throw new Error("委托回报不完整");
        // Only the returned order ID is navigable. Never put a submit token in history or notices.
        const receipt = { account: ticket.account, instId: ticket.inst_id, clOrdId: reply.cl_ord_id };
        const protectedFill =
          ticket.action === "OPEN" && reply.status === "FILLED" && reply.protection?.state === "PROTECTED_OK";
        const result: Notice = protectedFill
          ? { text: "已成交 · 本笔止损保护已核验", verified: true }
          : reply.status === "REDUCE_SUBMITTED"
            ? { text: "平仓已提交，正在等待成交和持仓核对。" }
            : reply.status === "CANCELED"
              ? { text: "委托已取消，未成交。" }
              : {
                  alarm: true,
                  text: status(reply.status) + " · 请立即核对 OKX 的成交和止损状态，切勿重复提交。",
                };
        setNotice({ ...result, receipt });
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
      !allowed ||
      environmentChanged ||
      !!issues.length ||
      (!!desk?.monitor_required && !watched) ||
      (!!checked && now - checked >= 120));
  if (!enabled) return;
  const readable = !blocked;
  const pauseButton =
    allowed && !environmentChanged ? (
      <button
        type="button"
        className="btn btn-sm btn-danger"
        disabled={pausing || frozen}
        title="只暂停实盘新开仓，保留已有持仓和在途委托，模拟盘不受影响"
        onClick={() => void pause()}
      >
        <CirclePause size={14} aria-hidden="true" />
        {frozen ? "开仓已暂停" : pausing ? "正在暂停" : "暂停开仓"}
      </button>
    ) : (
      <span className="chip">仅查看</span>
    );
  const retry = () => {
    if (stale || environmentChanged) onRetry();
    else setRefresh((x) => x + 1);
  };
  function explainStatus() {
    if (environmentChanged) return "账户环境已变化，请退出并重新核对。";
    if (unavailable) return "状态失联，实盘提交已禁用。";
    if (!desk) return "正在读取实盘记录…";
    if (!desk.operator) return "请以操作员身份登录后核对实盘账户。当前仅可查看行情与候选。";
    if (!desk.configured) return "未配置独立的 OKX 实盘密钥。当前仅可查看行情与候选。";
    if (pending.length) return pending.length + " 笔实盘委托待确认";
    if (awaiting) return "平仓结果待核对，请先确认持仓与保护单。";
    if (frozen) return "已暂停实盘新开仓";
    if (!watched) return "巡检未通过或已过期，暂停实盘新开仓。";
    if (warnings.length) return warnings[0];
    return noOpen ? "新增实盘仓位已暂停，请核查账户或系统风险锁。" : "";
  }
  const accountReason = explainStatus();
  const destination = readable ? receiptDestination(notice, desk, orders) : undefined;
  const feedback = (
    reviewPending: (() => void) | undefined,
    reviewRisk: (() => void) | undefined,
    navigate: (page: Destination["page"], context: CrossPageContext) => void,
  ) => (
    <>
      {accountReason && (
        <div
          className={"between account-notice " + (desk || unavailable ? "warn-box" : "info-box")}
          role={unavailable || environmentChanged ? "alert" : "status"}
        >
          <span>{accountReason}</span>
          {readable && frozen && desk?.lock?.lock_id && (
            <button
              className="link-btn"
              disabled={busy || !!selected || pausing}
              aria-haspopup="dialog"
              onClick={() => setResumeId(desk.lock?.lock_id || "")}
            >
              核对并恢复
            </button>
          )}
          {readable &&
            (pending.length
              ? reviewPending && (
                  <button className="link-btn" onClick={reviewPending}>
                    查看未确认委托
                  </button>
                )
              : (!frozen || !desk?.lock?.lock_id) &&
                reviewRisk && (
                  <button className="link-btn" onClick={reviewRisk}>
                    查看风控
                  </button>
                ))}
          {(unavailable || environmentChanged) && (
            <button type="button" className="link-btn" onClick={retry}>
              重试读取
            </button>
          )}
        </div>
      )}
      {activeLock && readable && (
        <DecisionDialog
          onClose={() => setResumeId("")}
          decision={{
            title: "恢复实盘开仓？",
            detail: "将重新核查账户、持仓和保护单。恢复后仍需逐笔确认，不会自动开仓。",
            cancel: "保留暂停",
            action: "恢复实盘开仓",
            approve: () => void run("resume"),
          }}
        />
      )}
      {!selected && (error || message || busy) && (
        <div
          ref={resultBox}
          tabIndex={-1}
          className={"between account-result " + (error ? "warn-box" : "info-box")}
          role={error ? "alert" : "status"}
        >
          <span>
            {busy
              ? "处理中，请勿重复提交…"
              : successInvalid
                ? "上次核验结果已失效，请刷新实盘状态。"
                : error || message}
          </span>
          {!busy && <div className="receipt-actions">
            {destination && (
              <button
                type="button"
                className="link-btn"
                onClick={() => {
                  setNotice(undefined);
                  navigate(destination.page, destination.context);
                }}
              >
                {destination.label}
              </button>
            )}
            <button type="button" className="link-btn" aria-label="关闭操作结果" onClick={() => setNotice(undefined)}>
              知道了
            </button>
          </div>}
        </div>
      )}
    </>
  );

  const confirmation =
    selected && !blocked && !invalid && !(selected.action === "OPEN" && noOpen)
      ? {
          selected,
          review,
          ack,
          expires,
          busy,
          reading,
          pausing,
          pauseButton,
          section,
          error,
          size,
          setSize,
          invalidSize,
          setAck,
          run,
          retry,
          discard,
          desk,
        }
      : undefined;

  return {
    desk: unavailable || environmentChanged ? undefined : desk,
    watched,
    evidenceCurrent,
    warnings,
    pauseButton,
    pausing,
    orders: readable ? orders : [],
    stale: unavailable,
    readable,
    blocked,
    noOpen: !!noOpen,
    busy: busy || pausing,
    reading,
    refresh: retry,
    updatedAt: unavailable || environmentChanged ? null : updatedAt,
    feedback,
    confirmation,
    pending: readable ? pending : [],
    signals: unavailable || environmentChanged ? [] : signals,
    choose,
    discard,
    reconcile: () => void run("reconcile"),
  };
}

export type LiveAccount = NonNullable<ReturnType<typeof useManualLive>>;
