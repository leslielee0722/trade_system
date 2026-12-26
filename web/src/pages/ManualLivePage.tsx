import { useEffect, useRef, useState, useMemo } from "react";
import { ShieldCheck } from "lucide-react";
import { api, type DashboardPayload, type LiveChoice, type LiveDesk, type LiveTicket } from "../api";
import { Dialog } from "../components/Dialog";
import { isPositive } from "../utils/inputs";
import { amount, liveCandidates, liveStatus, side } from "../utils/account";
import { MARKET_LABELS, matchesSwapInstrument, pendingOrders } from "../utils/format";

type Props = {
  enabled: boolean;
  snapshot: DashboardPayload | null;
  stale: boolean;
  onRetry: () => void;
  onExit: () => void;
};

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

export function useManualLive({ enabled, snapshot, stale, onExit, onRetry }: Props) {
  const [desk, setDesk] = useState<LiveDesk>();
  const [updatedAt, setUpdatedAt] = useState<string | null>(null);
  const [reading, setReading] = useState(false);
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
  const frozen = snapshot?.kill_switch?.active || snapshot?.safe_mode?.safe_mode;
  const environmentChanged = snapshot?.okx_config?.simulated !== true;
  const blocked = desk?.operator !== true || desk.configured !== true || loadError || stale || environmentChanged;
  const invalidSize = !!size && (!/^\d*\.?\d+$/.test(size) || !isPositive(size));
  const changed = selection && selection.source !== targetOf(desk, selection.choice)?.key;
  const pending = useMemo(() => pendingOrders({ oms_orders: desk?.orders }), [desk]);
  const awaiting = !!pending.length || !!desk?.positions.some((p) => p.closing);
  const noOpen = blocked || desk?.blocked || frozen || awaiting;
  const unavailable = blocked || changed || (selected?.action === "OPEN" && noOpen);
  const expires = ticket ? Math.max(0, Math.ceil(ticket.expires - now / 1000)) : 0;
  const section = useRef<HTMLDivElement>(null);
  const resultBox = useRef<HTMLDivElement>(null);
  const signals = useMemo(() => liveCandidates(desk, snapshot), [desk, snapshot]);

  useEffect(() => {
    // Turning the account selector off invalidates old reads and clears the entire order session.
    if (!enabled || stale || environmentChanged) {
      setReading(false);
      setUpdatedAt(null);
      setDesk(undefined);
      setLoadError(false);
      if (!enabled) {
        revision.current++;
        setSelection(undefined);
        setTicket(undefined);
        setAck(false);
        setSize("");
        setMessage("");
        setError("");
      }
      return;
    }
    const controller = new AbortController();
    let active = true;
    setReading(true);
    api
      .liveDesk(controller)
      .then((info) => {
        if (!active) return;
        if (
          ![info?.signals, info?.positions, info?.confirmations, info?.orders, info?.closures].every(
            (rows) => Array.isArray(rows) && rows.every((row) => row && typeof row === "object"),
          ) ||
          info.orders.some((row) => row.simulated !== 0) ||
          (info.reconcile != null &&
            (info.reconcile.simulated !== false ||
              (info.reconcile.coverage != null &&
                (!Array.isArray(info.reconcile.coverage) ||
                  info.reconcile.coverage.some((row) => !row || typeof row.inst_id !== "string"))) ||
              !Array.isArray(info.reconcile.discrepancies))) ||
          ((!info.configured || !info.operator) &&
            (info.positions.length || info.closures.length || info.orders.length || info.confirmations.length)) ||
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
        setUpdatedAt(new Date().toISOString());
        setDesk(info);
        setLoadError(false);
      })
      .catch(() => {
        if (active) {
          setLoadError(true);
          setDesk(undefined);
        }
      })
      .finally(() => {
        if (active) setReading(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [enabled, snapshot, refresh, stale, environmentChanged]);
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
      if (section.current) section.current.scrollTop = 0;
      if (ticket) section.current?.focus({ preventScroll: true });
    }
  }, [selected, ticket]);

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

  function choose(choice?: LiveChoice) {
    if (lock.current || (choice && (blocked || !!ticket || (choice.action === "OPEN" && noOpen)))) return;
    const source = choice && targetOf(desk, choice)?.key;
    revision.current++;
    setSize("");
    setSelection(choice && source ? { choice, source } : undefined);
    setTicket(undefined);
    setAck(false);
    setMessage("");
    setError(choice && !source ? "账户、信号或仓位信息不完整，请刷新后再核对。" : "");
  }
  async function discard(exit = false, edit = false) {
    if (lock.current) return;
    const previous = ticket;
    if (edit) {
      revision.current++;
      setAck(false);
      setTicket(undefined);
      setError("");
    } else choose();
    if (previous && previous.expires * 1000 > Date.now()) {
      lock.current = true;
      setBusy(true);
      try {
        const result = await api.cancelLivePreview(previous.ticket);
        if (result?.status !== "CANCELED") throw new Error("预检作废状态不明");
      } catch {
        setSelection(undefined);
        setSize("");
        setError("无法确认预检是否作废，请先核对实盘记录。未提交新的交易请求。");
        setRefresh((x) => x + 1);
        return;
      } finally {
        lock.current = false;
        setBusy(false);
      }
    }
    if (exit) onExit();
    else if (edit) {
      window.requestAnimationFrame(() => section.current?.querySelector<HTMLInputElement>("input")?.focus());
    }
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
          liveStatus(reply.status) +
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
  if (!enabled) return;
  const retry = () => {
    if (stale || environmentChanged) onRetry();
    else setRefresh((x) => x + 1);
  };
  const readable =
    !stale && !environmentChanged && !loadError && desk?.configured === true && desk.operator === true;
  const accountReason = environmentChanged
    ? "账户环境已变化，请退出并重新核对。"
    : stale || loadError
      ? "状态失联，实盘提交已禁用。"
      : !desk
        ? "正在读取实盘记录…"
        : !desk.operator
          ? "请以操作员身份登录后核对实盘账户。当前仅可查看行情与候选。"
          : !desk.configured
            ? "未配置独立的 OKX 实盘密钥。当前仅可查看行情与候选。"
            : pending.length
              ? "存在待确认的实盘委托，请先核对持仓与保护单。"
              : awaiting
                ? "平仓结果待核对，请先确认持仓与保护单。"
                : noOpen
                  ? "新增实盘仓位已暂停，请核查账户或系统风险锁。"
                  : "";
  const feedback = (reviewPending?: () => void, reviewRisk?: () => void) => (
    <>
      {accountReason && (
        <div
          className={"between account-notice " + (desk || loadError || stale ? "warn-box" : "info-box")}
          role={stale || loadError || environmentChanged ? "alert" : "status"}
        >
          <span>{accountReason}</span>
          {readable &&
            (pending.length
              ? reviewPending && (
                  <button className="link-btn" onClick={reviewPending}>
                    查看未确认委托
                  </button>
                )
              : reviewRisk && (
                  <button className="link-btn" onClick={reviewRisk}>
                    查看风控
                  </button>
                ))}
          {(loadError || stale || environmentChanged) && (
            <button type="button" className="link-btn" onClick={retry}>
              重试读取
            </button>
          )}
        </div>
      )}
      {!selected && (error || message || busy) && (
        <div
          ref={resultBox}
          tabIndex={-1}
          className={"between account-result " + (error ? "warn-box" : "info-box")}
          role={error ? "alert" : "status"}
        >
          <span>{busy ? "处理中，请勿重复提交…" : error || message}</span>
          {!busy && (
            <button
              className="link-btn"
              aria-label="关闭操作结果"
              onClick={() => {
                setMessage("");
                setError("");
              }}
            >
              知道了
            </button>
          )}
        </div>
      )}
    </>
  );

  const signal =
    selected?.action === "OPEN"
      ? desk?.signals.find(
          (s) =>
            s.market === selected.market &&
            s.symbol === selected.symbol &&
            s.attempt_id === selected.attempt_id &&
            s.direction === selected.direction,
        )
      : undefined;
  const dialog = selected && !unavailable && (
    <Dialog
      label="实盘委托确认"
      variant="drawer"
      busy={busy}
      closeOnBackdrop={false}
      onDismiss={() => void discard()}
    >
      <div className="drawer-header">
        <div className="row">
          <span className="chip red">实盘 · 真实资金</span>
          <h2>{ticket ? "确认委托" : "预检委托"}</h2>
        </div>
        <button type="button" className="btn btn-sm" disabled={busy} onClick={() => void discard()}>
          取消
        </button>
      </div>
      <div className="drawer-body live-check" tabIndex={-1} ref={section}>
        <div className="between">
          <h2>
            {selected.symbol} ·{" "}
            {selected.action === "OPEN"
              ? side(selected.direction)
              : "平" + (selected.direction === "LONG" ? "多" : "空") + "仓"}
          </h2>
          <small>{MARKET_LABELS[selected.market]}</small>
        </div>
        <div className="metric-row">
          <span>OKX 实盘账户</span>
          <b className="mono">{desk?.account}</b>
        </div>
        {!ticket ? (
          <>
            {signal ? (
              <>
                <div className="metric-row">
                  计划参考价 / 止损
                  <b>
                    {amount(signal.entry_price)} / {amount(signal.stop_price)}
                  </b>
                </div>
                <small>信号日期 {signal.signal_date} · 实盘报价将在预检时读取</small>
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
                      : "留空按合约最小下单量预检。"}
                  </small>
                </label>
              </>
            ) : (
              <p>预检将从交易所核对本方向的全部仓位与当前报价。</p>
            )}
            <div className="info-box">预检不会提交委托。核对价格和数量后，仍需你逐笔确认。</div>
          </>
        ) : (
          <>
            <div className="between">
              <strong>
                {ticket.inst_id} · {ticket.size} 张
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
                <div className="between">
                  <small>实盘参考价 {ticket.price} · 实际损失可能高于预估。</small>
                  <button className="link-btn" disabled={busy} onClick={() => void discard(false, true)}>
                    修改张数
                  </button>
                </div>
              </>
            ) : (
              <p className="warn-box">参考价 {ticket.price} · 平仓会撤销该仓位关联挂单，请核实实际成交。</p>
            )}
          </>
        )}
        {error && (
          <p role="alert" className="warn-box">
            {error}
          </p>
        )}
        <div className="between review-tools">
          <button type="button" className="link-btn" disabled={busy || reading} onClick={retry}>
            刷新信号
          </button>
          <button type="button" className="link-btn" disabled={busy} onClick={() => void discard(true)}>
            返回模拟盘
          </button>
        </div>
      </div>
      <div className="drawer-footer live-check">
        {!ticket || expires <= 0 ? (
          <button
            className="btn btn-primary"
            disabled={busy || invalidSize || blocked}
            onClick={() => void run("preview")}
          >
            {busy ? "正在处理…" : ticket ? "已过期，重新预检" : "预检实盘委托"}
          </button>
        ) : (
          <>
            <small className={expires <= 10 ? "red" : "muted"}>剩余 {expires} 秒 · 仅本笔有效</small>
            <label className="row">
              <input
                type="checkbox"
                checked={ack}
                disabled={busy}
                autoComplete="off"
                onChange={(e) => setAck(e.target.checked)}
              />
              我已核对合约、方向和数量，同意使用真实资金
            </label>
            <button
              className="btn btn-danger-solid"
              disabled={!ack || busy || blocked || (selected.action === "OPEN" && noOpen)}
              onClick={() => void run("confirm")}
            >
              <ShieldCheck size={16} aria-hidden="true" />
              确认实盘下单
            </button>
          </>
        )}
      </div>
    </Dialog>
  );

  return {
    desk: stale || environmentChanged || loadError ? undefined : desk,
    stale,
    readable,
    blocked,
    noOpen: !!noOpen,
    busy,
    reading,
    refresh: retry,
    updatedAt,
    feedback,
    dialog,
    pending: readable ? pending : [],
    signals: stale || environmentChanged || loadError ? [] : signals,
    choose,
    discard,
    reconcile: () => void run("reconcile"),
  };
}

export type LiveAccount = NonNullable<ReturnType<typeof useManualLive>>;
