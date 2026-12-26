import type { Market } from "../api";
import type { LiveAccount } from "../hooks/useManualLive";
import type { CrossPageContext, PrimaryPage, SignalsPageState } from "../types/navigation";
import { amount, side, type ReviewSignal } from "../utils/account";
import { fmtCloseDate, matchesSwapInstrument } from "../utils/format";

interface Props {
  state: SignalsPageState;
  live?: LiveAccount;
  signals: ReviewSignal[];
  select: (signal: ReviewSignal) => void;
  navigate: (page: PrimaryPage, context: CrossPageContext) => void;
}

// Keep the chart while the two accounts have different candidates. Never turn a
// newly arrived signal, position or order into an implicit selection for trading.
export function ChartAccountStatus({ live, state, signals, select, navigate }: Props) {
  const { selectedSymbol: symbol, selectedMarket: market } = state;
  const matches = (row: { symbol: string; market: Market }) => row.symbol === symbol && row.market === market;
  const desk = live?.desk;
  if (live && market === "A_SHARE")
    return <p className="empty-state">A 股仅支持模拟交易，当前可查看行情。</p>;
  if (live && !desk)
    return <p className="empty-state">{live.stale ? "实盘状态暂时无法核实。" : "正在核对实盘候选。"}</p>;

  const held = live?.readable ? desk?.positions.find(matches) : undefined;
  const pending =
    live?.pending.filter(
      (o) =>
        matchesSwapInstrument(market, symbol, o.inst_id) &&
        desk?.confirmations.some((c) => matches(c) && c.client_id === o.cl_ord_id && c.inst_id === o.inst_id),
    ) ?? [];
  if (held || pending.length) {
    const order = pending.length === 1 ? pending[0] : null;
    return (
      <>
        {held && (
          <div className="metric-row">
            <span>实盘持仓 · {side(held.direction)}</span>
            <strong>
              {held.closing
                ? "平仓待核对"
                : held.contracts && Number.isFinite(held.contracts) && held.contracts > 0
                  ? amount(held.contracts) + " 张"
                  : "张数待核对"}
            </strong>
          </div>
        )}
        {!!pending.length && (
          <button
            type="button"
            className="link-btn"
            onClick={() =>
              navigate(
                "orders",
                order
                  ? { section: "oms", clOrdId: order.cl_ord_id, instId: order.inst_id }
                  : { section: "oms", pendingOnly: true },
              )
            }
          >
            {order ? "核对这笔实盘委托" : "核对待确认的实盘委托"}
          </button>
        )}
        {held && (
          <button
            type="button"
            className="link-btn"
            onClick={() =>
              navigate("positions", {
                market,
                symbol,
                direction: held.direction,
                instId: held.inst_id,
              })
            }
          >
            查看当前持仓
          </button>
        )}
      </>
    );
  }

  const replacements = signals.filter(matches);
  if (replacements.length === 1) {
    const next = replacements[0];
    return (
      <div className="between">
        <span>
          当前{live ? "实盘" : "模拟盘"}信号 · {side(next.direction)} · {fmtCloseDate(next.signal_date)}
        </span>
        <button type="button" className="link-btn" onClick={() => select(next)}>
          查看当前信号
        </button>
      </div>
    );
  }
  if (replacements.length > 1) return <p>该标的有多条信号，请在候选列表中选择方向。</p>;
  return (
    <>
      <p className="muted">
        {live ? "当前标的没有可开仓的实盘候选。" : "模拟盘暂无对应信号，可继续查看行情。"}
      </p>
      {(!live || (live.readable && desk?.confirmations.some(matches))) && (
        <button type="button" className="link-btn" onClick={() => navigate("activity", { market, symbol })}>
          {live ? "查看同标的实盘记录" : "查看同标的模拟记录"}
        </button>
      )}
    </>
  );
}
