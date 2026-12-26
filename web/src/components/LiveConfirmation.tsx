import { ShieldCheck } from "lucide-react";
import { Dialog } from "./Dialog";
import { MARKET_LABELS } from "../utils/format";
import { amount, side, type Review } from "../utils/manualLiveState";
import type { LiveAccount } from "../hooks/useManualLive";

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
            <p>自有可用资金 {amount(t.available)} USDT · 计入风险预算的权益 {amount(t.risk_equity)} 美元</p>
            <p>权益预算按每 USDT {amount(t.risk_fx_usd)} 美元折算</p>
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

export function LiveConfirmation({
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
}: NonNullable<LiveAccount["confirmation"]>) {
  const ticket = review?.ticket;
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
  return (
    <Dialog
      label="实盘委托确认"
      variant="drawer"
      busy={busy || pausing}
      closeOnBackdrop={false}
      onDismiss={() => void discard()}
    >
      <div className="drawer-header">
        <div className="row">
          <span className="chip red">真实资金</span>
          <h2>{ticket ? "实盘确认" : "实盘预检"}</h2>
        </div>
        {pauseButton}
        <button type="button" className="btn btn-sm" disabled={busy || pausing} onClick={() => void discard()}>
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
        {!review && (
          <div className="metric-row">
            <span>OKX 实盘账户</span>
            <b className="mono">{desk?.account}</b>
          </div>
        )}
        {!review ? (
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
            <TicketSummary review={review} />
            {review.ticket.action === "OPEN" && (
              <button className="link-btn" disabled={busy || pausing} onClick={() => void discard(false, true)}>
                修改张数
              </button>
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
          <button type="button" className="link-btn" disabled={busy || pausing} onClick={() => void discard(true)}>
            返回模拟盘
          </button>
        </div>
      </div>
      <div className="drawer-footer live-check">
        {!ticket || expires <= 0 ? (
          <button className="btn btn-primary" disabled={busy || invalidSize} onClick={() => void run("preview")}>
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
            <button className="btn btn-danger-solid" disabled={!ack || busy} onClick={() => void run("confirm")}>
              <ShieldCheck size={16} aria-hidden="true" />
              确认实盘下单
            </button>
          </>
        )}
      </div>
    </Dialog>
  );
}
