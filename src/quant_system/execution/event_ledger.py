"""Replayable Order, Fill, Fee & Position-Cycle Ledger (T04).

Separates strategy intents, orders, fills, late-arriving fees/funding, position cycles,
and discrepancy records using exact Decimal arithmetic in original currency.

Guarantees:
- Stable deterministic client order IDs persisted BEFORE sending.
- Deduplication strictly by (environment, account_id, exchange_event_id).
- Timeout/unknown order freezes the same intent (never re-issues fresh clOrdId).
- Supports partial fills, interleaved cancel+fill, pyramid add-ons, partial exits, and late fees.
- Replaying any out-of-order / duplicate event stream N times produces identical state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from typing import Any
import uuid

from quant_system.live.ledger import PortfolioLedger


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dec(val: Any) -> Decimal:
    try:
        d = Decimal(str(val))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")
    return d if d.is_finite() else Decimal("0")


class IntentFrozenError(RuntimeError):
    """Raised when attempting to resend an intent whose previous order is UNKNOWN/TIMEOUT."""


@dataclass(frozen=True)
class ReplaySummary:
    intents_count: int
    fills_count: int
    fee_events_count: int
    cycles: dict[str, dict[str, str]]
    discrepancies_count: int


class ReplayableExecutionLedger:
    """Deterministic, idempotent execution event ledger backed by PortfolioLedger SQLite."""

    def __init__(self, ledger: PortfolioLedger, *, rounding_tolerance: Decimal = Decimal("0.0001")) -> None:
        self.ledger = ledger
        self.rounding_tolerance = _dec(rounding_tolerance)

    @staticmethod
    def deterministic_cl_ord_id(environment: str, account_id: str, intent_id: str) -> str:
        digest = hashlib.sha256(f"{environment}:{account_id}:{intent_id}".encode("utf-8")).hexdigest()[:20].upper()
        return f"QSI{digest}"

    def prepare_intent(
        self,
        *,
        intent_id: str,
        environment: str,
        account_id: str,
        market: str,
        symbol: str,
        inst_id: str,
        direction: str,
        action_type: str = "OPEN",
        now_iso: str | None = None,
    ) -> dict[str, Any]:
        """Persist stable intent & clOrdId BEFORE any network send. Blocks resend if frozen/unknown."""
        ts = now_iso or _utc_now()
        cl_ord_id = self.deterministic_cl_ord_id(environment, account_id, intent_id)
        conn = self.ledger._connect_immediate()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM strategy_intents WHERE intent_id = ?", (intent_id,)).fetchone()
            if row is not None:
                st = str(row["state"])
                if st in {"UNKNOWN_FROZEN", "TIMEOUT_QUERY_FIRST"}:
                    conn.rollback()
                    raise IntentFrozenError(
                        f"意图 {intent_id} ({row['cl_ord_id']}) 处于 {st} 冻结态，必须先查询原委托，严禁换标识重发"
                    )
                conn.commit()
                return dict(row)
            conn.execute(
                """
                INSERT INTO strategy_intents (
                    intent_id, environment, account_id, market, symbol, inst_id,
                    direction, action_type, cl_ord_id, state, frozen_reason, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', '', ?, ?)
                """,
                (intent_id, environment, account_id, market, symbol, inst_id, direction.upper(), action_type.upper(), cl_ord_id, ts, ts),
            )
            created = conn.execute("SELECT * FROM strategy_intents WHERE intent_id = ?", (intent_id,)).fetchone()
            conn.commit()
            return dict(created)
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def mark_intent_state(self, intent_id: str, state: str, *, reason: str = "", now_iso: str | None = None) -> dict[str, Any]:
        ts = now_iso or _utc_now()
        conn = self.ledger._connect_immediate()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE strategy_intents SET state = ?, frozen_reason = ?, updated_at = ? WHERE intent_id = ?",
                (state, reason, ts, intent_id),
            )
            row = conn.execute("SELECT * FROM strategy_intents WHERE intent_id = ?", (intent_id,)).fetchone()
            conn.commit()
            if not row:
                raise KeyError(f"Intent {intent_id} not found")
            return dict(row)
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def record_fill_event(
        self,
        *,
        environment: str,
        account_id: str,
        exchange_event_id: str,
        market: str,
        symbol: str,
        inst_id: str,
        cycle_id: str,
        direction: str,
        side: str,
        qty: Any,
        price: Any,
        fee: Any = "0",
        currency: str = "USDT",
        event_time_utc: str,
        intent_id: str | None = None,
        cl_ord_id: str | None = None,
        exchange_ord_id: str | None = None,
        ct_val: Any = "1",
    ) -> bool:
        """Idempotently record a fill event (deduped by environment+account+exchange_event_id) and rebuild cycle."""
        now = _utc_now()
        fill_id = f"fill_{uuid.uuid4().hex[:14]}"
        conn = self.ledger._connect_immediate()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO order_fills (
                    fill_id, environment, account_id, exchange_event_id, intent_id, cycle_id,
                    cl_ord_id, exchange_ord_id, inst_id, side, qty_dec, price_dec, fee_dec,
                    currency, event_time_utc, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fill_id, environment, account_id, str(exchange_event_id), intent_id, cycle_id,
                    cl_ord_id, exchange_ord_id, inst_id, side.lower(), str(_dec(qty)), str(_dec(price)),
                    str(_dec(fee)), currency, event_time_utc, now,
                ),
            )
            inserted = cur.rowcount == 1
            self._recompute_cycle_with_conn(
                conn,
                cycle_id=cycle_id,
                environment=environment,
                account_id=account_id,
                market=market,
                symbol=symbol,
                inst_id=inst_id,
                direction=direction.upper(),
                currency=currency,
                ct_val=_dec(ct_val),
                now_iso=now,
            )
            conn.commit()
            return inserted
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def record_fee_event(
        self,
        *,
        environment: str,
        account_id: str,
        exchange_event_id: str,
        market: str,
        symbol: str,
        inst_id: str,
        cycle_id: str,
        direction: str,
        fee_type: str,
        amount: Any,
        currency: str = "USDT",
        event_time_utc: str,
        ct_val: Any = "1",
    ) -> bool:
        """Idempotently record late-arriving funding or adjustment fees and rebuild cycle."""
        now = _utc_now()
        fee_id = f"fee_{uuid.uuid4().hex[:14]}"
        conn = self.ledger._connect_immediate()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO fee_events (
                    fee_id, environment, account_id, exchange_event_id, cycle_id,
                    inst_id, fee_type, amount_dec, currency, event_time_utc, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fee_id, environment, account_id, str(exchange_event_id), cycle_id,
                    inst_id, fee_type.upper(), str(_dec(amount)), currency, event_time_utc, now,
                ),
            )
            inserted = cur.rowcount == 1
            self._recompute_cycle_with_conn(
                conn,
                cycle_id=cycle_id,
                environment=environment,
                account_id=account_id,
                market=market,
                symbol=symbol,
                inst_id=inst_id,
                direction=direction.upper(),
                currency=currency,
                ct_val=_dec(ct_val),
                now_iso=now,
            )
            conn.commit()
            return inserted
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def _recompute_cycle_with_conn(
        self,
        conn,
        *,
        cycle_id: str,
        environment: str,
        account_id: str,
        market: str,
        symbol: str,
        inst_id: str,
        direction: str,
        currency: str,
        ct_val: Decimal,
        now_iso: str,
    ) -> dict[str, Any]:
        """Deterministically rebuild cycle position, avg entry, realized PnL & fees from ordered event log."""
        fills = conn.execute(
            """
            SELECT * FROM order_fills
            WHERE cycle_id = ? AND environment = ? AND account_id = ?
            ORDER BY event_time_utc ASC, exchange_event_id ASC
            """,
            (cycle_id, environment, account_id),
        ).fetchall()
        fees = conn.execute(
            """
            SELECT * FROM fee_events
            WHERE cycle_id = ? AND environment = ? AND account_id = ?
            ORDER BY event_time_utc ASC, exchange_event_id ASC
            """,
            (cycle_id, environment, account_id),
        ).fetchall()

        open_side = "buy" if direction == "LONG" else "sell"
        open_qty = Decimal("0")
        max_qty = Decimal("0")
        avg_entry = Decimal("0")
        realized = Decimal("0")
        total_fees = Decimal("0")
        total_funding = Decimal("0")
        opened_at = now_iso
        closed_at: str | None = None

        for idx, f in enumerate(fills):
            if idx == 0:
                opened_at = str(f["event_time_utc"])
            q = _dec(f["qty_dec"])
            px = _dec(f["price_dec"])
            fee_v = _dec(f["fee_dec"])
            total_fees += fee_v  # OKX convention: negative for fee paid
            if str(f["side"]).lower() == open_side:
                new_qty = open_qty + q
                if new_qty > 0:
                    avg_entry = (open_qty * avg_entry + q * px) / new_qty
                open_qty = new_qty
                if open_qty > max_qty:
                    max_qty = open_qty
                closed_at = None
            else:
                close_q = min(open_qty, q)
                if direction == "LONG":
                    gross = (px - avg_entry) * close_q * ct_val
                else:
                    gross = (avg_entry - px) * close_q * ct_val
                realized += gross
                open_qty = max(Decimal("0"), open_qty - close_q)
                if open_qty == 0:
                    closed_at = str(f["event_time_utc"])

        for fe in fees:
            amt = _dec(fe["amount_dec"])
            if str(fe["fee_type"]).upper() == "FUNDING":
                total_funding += amt
            else:
                total_fees += amt

        net_pnl = realized + total_fees + total_funding
        status = "CLOSED" if (fills and open_qty == 0) else "OPEN"
        conn.execute(
            """
            INSERT OR REPLACE INTO position_cycles (
                cycle_id, environment, account_id, market, symbol, inst_id, direction, status,
                open_qty_dec, max_qty_dec, avg_entry_dec, realized_pnl_dec, total_fees_dec,
                total_funding_dec, currency, opened_at, closed_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cycle_id, environment, account_id, market, symbol, inst_id, direction, status,
                str(open_qty), str(max_qty), str(avg_entry), str(net_pnl), str(total_fees),
                str(total_funding), currency, opened_at, closed_at, now_iso,
            ),
        )
        return {
            "cycle_id": cycle_id,
            "status": status,
            "open_qty": str(open_qty),
            "avg_entry": str(avg_entry),
            "net_pnl": str(net_pnl),
            "total_fees": str(total_fees),
            "total_funding": str(total_funding),
            "currency": currency,
        }

    def check_exchange_net_discrepancy(
        self,
        *,
        cycle_id: str,
        exchange_net_pnl: Any,
        tolerance: Any | None = None,
    ) -> dict[str, Any] | None:
        """Compare cycle net PnL against exchange settlement; enqueue discrepancy if outside tolerance."""
        tol = _dec(tolerance) if tolerance is not None else self.rounding_tolerance
        conn = self.ledger._connect_immediate()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM position_cycles WHERE cycle_id = ?", (cycle_id,)).fetchone()
            if not row:
                conn.rollback()
                raise KeyError(f"Cycle {cycle_id} not found")
            ledger_net = _dec(row["realized_pnl_dec"])
            ex_net = _dec(exchange_net_pnl)
            diff = ledger_net - ex_net
            if abs(diff) <= tol:
                conn.commit()
                return None
            disc_id = f"disc_{uuid.uuid4().hex[:14]}"
            now = _utc_now()
            detail = {
                "cycle_id": cycle_id,
                "ledger_net": str(ledger_net),
                "exchange_net": str(ex_net),
                "diff": str(diff),
                "tolerance": str(tol),
            }
            conn.execute(
                """
                INSERT INTO reconciliation_discrepancies (
                    disc_id, created_at, environment, account_id, cycle_id, symbol,
                    currency, expected_amount, actual_amount, diff_amount, tolerance, status, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN', ?)
                """,
                (
                    disc_id, now, row["environment"], row["account_id"], cycle_id, row["symbol"],
                    row["currency"], str(ex_net), str(ledger_net), str(diff), str(tol),
                    json.dumps(detail, ensure_ascii=False),
                ),
            )
            conn.commit()
            return {"disc_id": disc_id, **detail}
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def replay_events(self, events: list[dict[str, Any]]) -> ReplaySummary:
        """Replay an arbitrary stream of fills & fee events deterministically (safe under duplicates/reordering)."""
        for ev in events:
            kind = str(ev.get("kind", "FILL")).upper()
            if kind == "FILL":
                self.record_fill_event(
                    environment=ev["environment"],
                    account_id=ev["account_id"],
                    exchange_event_id=ev["exchange_event_id"],
                    market=ev["market"],
                    symbol=ev["symbol"],
                    inst_id=ev["inst_id"],
                    cycle_id=ev["cycle_id"],
                    direction=ev["direction"],
                    side=ev["side"],
                    qty=ev["qty"],
                    price=ev["price"],
                    fee=ev.get("fee", "0"),
                    currency=ev.get("currency", "USDT"),
                    event_time_utc=ev["event_time_utc"],
                    intent_id=ev.get("intent_id"),
                    cl_ord_id=ev.get("cl_ord_id"),
                    exchange_ord_id=ev.get("exchange_ord_id"),
                    ct_val=ev.get("ct_val", "1"),
                )
            elif kind == "FEE":
                self.record_fee_event(
                    environment=ev["environment"],
                    account_id=ev["account_id"],
                    exchange_event_id=ev["exchange_event_id"],
                    market=ev["market"],
                    symbol=ev["symbol"],
                    inst_id=ev["inst_id"],
                    cycle_id=ev["cycle_id"],
                    direction=ev["direction"],
                    fee_type=ev.get("fee_type", "FUNDING"),
                    amount=ev["amount"],
                    currency=ev.get("currency", "USDT"),
                    event_time_utc=ev["event_time_utc"],
                    ct_val=ev.get("ct_val", "1"),
                )
        return self.snapshot_summary()

    def snapshot_summary(self) -> ReplaySummary:
        with self.ledger._connect() as conn:
            intents_n = int(conn.execute("SELECT COUNT(*) FROM strategy_intents").fetchone()[0])
            fills_n = int(conn.execute("SELECT COUNT(*) FROM order_fills").fetchone()[0])
            fees_n = int(conn.execute("SELECT COUNT(*) FROM fee_events").fetchone()[0])
            disc_n = int(conn.execute("SELECT COUNT(*) FROM reconciliation_discrepancies WHERE status = 'OPEN'").fetchone()[0])
            cycles = {
                str(r["cycle_id"]): {
                    "status": str(r["status"]),
                    "open_qty": str(r["open_qty_dec"]),
                    "avg_entry": str(r["avg_entry_dec"]),
                    "realized_pnl": str(r["realized_pnl_dec"]),
                    "total_fees": str(r["total_fees_dec"]),
                    "total_funding": str(r["total_funding_dec"]),
                    "currency": str(r["currency"]),
                }
                for r in conn.execute("SELECT * FROM position_cycles ORDER BY cycle_id").fetchall()
            }
        return ReplaySummary(
            intents_count=intents_n,
            fills_count=fills_n,
            fee_events_count=fees_n,
            cycles=cycles,
            discrepancies_count=disc_n,
        )

    def list_discrepancies(self, status: str | None = None) -> list[dict[str, Any]]:
        with self.ledger._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM reconciliation_discrepancies WHERE status = ? ORDER BY created_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM reconciliation_discrepancies ORDER BY created_at DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d.pop("detail_json", "{}"))
            out.append(d)
        return out
