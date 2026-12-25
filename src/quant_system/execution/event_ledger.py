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
import sqlite3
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


class IntentPayloadConflictError(ValueError):
    """Raised when reusing an intent_id with conflicting critical fields (symbol/direction/qty/stop)."""


class IntentAlreadyClaimedError(RuntimeError):
    """Raised when a concurrent worker/double-click tries to claim an intent already claimed or sent."""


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

    @staticmethod
    def payload_fingerprint(
        *,
        market: str,
        symbol: str,
        inst_id: str,
        direction: str,
        action_type: str,
        size: float,
        stop_loss_price: float,
    ) -> str:
        raw = json.dumps(
            {
                "market": str(market).upper(),
                "symbol": str(symbol).upper(),
                "inst_id": str(inst_id).upper(),
                "direction": str(direction).upper(),
                "action_type": str(action_type).upper(),
                "size": f"{float(size):.8f}",
                "stop_loss_price": f"{float(stop_loss_price):.6f}",
            },
            sort_keys=True,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _ensure_payload_hash_column(self, conn) -> None:
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(strategy_intents)").fetchall()}
        if "payload_hash" not in cols:
            conn.execute("ALTER TABLE strategy_intents ADD COLUMN payload_hash TEXT NOT NULL DEFAULT ''")

    def list_frozen_intents(
        self,
        *,
        environment: str | None = None,
        account_id: str | None = None,
        inst_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses = ["state IN ('UNKNOWN_FROZEN', 'TIMEOUT_QUERY_FIRST', 'SENDING')"]
        params: list[Any] = []
        if environment:
            clauses.append("environment = ?")
            params.append(environment)
        if account_id:
            clauses.append("account_id = ?")
            params.append(account_id)
        if inst_id:
            clauses.append("inst_id = ?")
            params.append(inst_id)
        with self.ledger._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM strategy_intents WHERE {' AND '.join(clauses)} ORDER BY created_at ASC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def claim_intent_for_send(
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
        size: float = 0.0,
        stop_loss_price: float = 0.0,
        now_iso: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        """Atomically persist & claim exclusive send right in SQLite BEFORE any network call (T20).

        - Rejects same intent_id with conflicting critical fields (`IntentPayloadConflictError`)
        - Rejects ANY new intent for the same (env, account, inst_id) while an existing intent is frozen (`IntentFrozenError`)
        - Guarantees at most ONE concurrent caller obtains `claimed=True`; duplicates receive `(False, existing_row)`.
        """
        ts = now_iso or _utc_now()
        cl_ord_id = self.deterministic_cl_ord_id(environment, account_id, intent_id)
        p_hash = self.payload_fingerprint(
            market=market, symbol=symbol, inst_id=inst_id, direction=direction,
            action_type=action_type, size=size, stop_loss_price=stop_loss_price,
        )
        conn = self.ledger._connect_immediate()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._ensure_payload_hash_column(conn)
            # 1. Check for ANY frozen/unknown intent on the same instrument (blocks bypassing freeze with a new ID!)
            frozen_other = conn.execute(
                """
                SELECT * FROM strategy_intents
                WHERE environment = ? AND account_id = ? AND inst_id = ?
                  AND state IN ('UNKNOWN_FROZEN', 'TIMEOUT_QUERY_FIRST')
                LIMIT 1
                """,
                (environment, account_id, inst_id),
            ).fetchone()
            if frozen_other is not None:
                conn.rollback()
                raise IntentFrozenError(
                    f"标的 {inst_id} 存在未决冻结意图 {frozen_other['intent_id']} ({frozen_other['cl_ord_id']} · {frozen_other['state']})，"
                    "必须先按原编号查询核对回执，严禁换编号或重复发单"
                )

            # 2. Check existing row for this intent_id
            row = conn.execute("SELECT * FROM strategy_intents WHERE intent_id = ?", (intent_id,)).fetchone()
            if row is not None:
                existing_hash = str(row["payload_hash"] or "")
                if existing_hash and existing_hash != p_hash:
                    conn.rollback()
                    self.record_discrepancy(
                        environment=environment,
                        account_id=account_id,
                        market=market,
                        symbol=symbol,
                        discrepancy_type="INTENT_PAYLOAD_CONFLICT",
                        detail=f"重复意图 {intent_id} 的关键字段与已落库委托不一致 (old={existing_hash}, new={p_hash})",
                    )
                    raise IntentPayloadConflictError(
                        f"意图 {intent_id} 关键字段冲突（数量/方向/标的/止损不一致），已拒绝发送并留痕"
                    )
                st = str(row["state"])
                if st in {"UNKNOWN_FROZEN", "TIMEOUT_QUERY_FIRST"}:
                    conn.rollback()
                    raise IntentFrozenError(
                        f"意图 {intent_id} ({row['cl_ord_id']}) 处于 {st} 冻结态，必须先查询原委托"
                    )
                if st == "CREATED":
                    conn.execute(
                        "UPDATE strategy_intents SET state = 'SENDING', payload_hash = ?, updated_at = ? WHERE intent_id = ?",
                        (p_hash, ts, intent_id),
                    )
                    claimed_row = conn.execute("SELECT * FROM strategy_intents WHERE intent_id = ?", (intent_id,)).fetchone()
                    conn.commit()
                    return True, dict(claimed_row)
                # Already SENDING / SUBMITTED / FILLED / CANCELED / REJECTED -> do NOT double-send!
                conn.commit()
                return False, dict(row)

            # 3. Fresh insert directly into SENDING (atomic single-winner claim)
            conn.execute(
                """
                INSERT INTO strategy_intents (
                    intent_id, environment, account_id, market, symbol, inst_id,
                    direction, action_type, cl_ord_id, state, frozen_reason, payload_hash, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'SENDING', '', ?, ?, ?)
                """,
                (intent_id, environment, account_id, market, symbol, inst_id, direction.upper(), action_type.upper(), cl_ord_id, p_hash, ts, ts),
            )
            created = conn.execute("SELECT * FROM strategy_intents WHERE intent_id = ?", (intent_id,)).fetchone()
            conn.commit()
            return True, dict(created)
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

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

    def _ensure_fill_cursor_table(self, conn) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS order_fill_cursors (
                environment TEXT NOT NULL,
                account_id TEXT NOT NULL,
                cl_ord_id TEXT NOT NULL,
                last_cum_qty_dec TEXT NOT NULL DEFAULT '0',
                last_cum_fee_dec TEXT NOT NULL DEFAULT '0',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (environment, account_id, cl_ord_id)
            )
            """
        )

    def record_cumulative_fill_snapshot(
        self,
        *,
        environment: str,
        account_id: str,
        market: str,
        symbol: str,
        inst_id: str,
        cycle_id: str,
        direction: str,
        side: str,
        cum_qty: Any,
        avg_price: Any,
        cum_fee: Any = "0",
        currency: str = "USDT",
        event_time_utc: str,
        intent_id: str | None = None,
        cl_ord_id: str,
        exchange_ord_id: str | None = None,
        ct_val: Any = "1",
        _transaction: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        """Convert cumulative exchange `accFillSz` snapshots (e.g. 2 -> 5 -> 5 -> late 2) into
        strictly monotonic positive fill deltas (+2, +3, +0, +0) so out-of-order or repeated
        cumulative snapshots NEVER double-count or shrink confirmed position size (T31)."""
        now = _utc_now()
        new_cum = _dec(cum_qty)
        new_fee = _dec(cum_fee)
        px = _dec(avg_price)
        if new_cum <= Decimal("0") or px <= Decimal("0"):
            return {"inserted": False, "delta_qty": "0", "cum_qty": str(new_cum)}

        conn = _transaction if _transaction is not None else self.ledger._connect_immediate()
        try:
            if _transaction is None:
                conn.execute("BEGIN IMMEDIATE")
            self._ensure_fill_cursor_table(conn)
            cur_row = conn.execute(
                """
                SELECT last_cum_qty_dec, last_cum_fee_dec
                FROM order_fill_cursors
                WHERE environment = ? AND account_id = ? AND cl_ord_id = ?
                """,
                (environment, account_id, cl_ord_id),
            ).fetchone()
            prev_cum = _dec(cur_row["last_cum_qty_dec"]) if cur_row is not None else Decimal("0")
            prev_fee = _dec(cur_row["last_cum_fee_dec"]) if cur_row is not None else Decimal("0")
            delta_qty = new_cum - prev_cum
            if delta_qty <= Decimal("0"):
                # Duplicate or out-of-order stale cumulative snapshot -> ignore safely!
                if _transaction is None:
                    conn.commit()
                return {"inserted": False, "delta_qty": "0", "cum_qty": str(prev_cum)}

            # avgPx describes the whole order. Subtract the previously booked
            # notional before pricing the new contracts, including after restart.
            if prev_cum:
                prior = conn.execute(
                    """SELECT qty_dec, price_dec FROM order_fills
                       WHERE environment=? AND account_id=? AND cl_ord_id=?""",
                    (environment, account_id, cl_ord_id),
                ).fetchall()
                if sum(_dec(r["qty_dec"]) for r in prior) != prev_cum:
                    raise ValueError("累计成交量与历史流水不一致，需核对")
                booked = sum(_dec(r["qty_dec"]) * _dec(r["price_dec"]) for r in prior)
                px = (new_cum * px - booked) / delta_qty
                if px <= 0:
                    raise ValueError("累计成交金额异常，需核对")
            delta_fee = new_fee - prev_fee
            ev_id = f"{exchange_ord_id or cl_ord_id}:cum:{prev_cum}->{new_cum}"
            fill_id = f"fill_{uuid.uuid4().hex[:14]}"
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO order_fills (
                    fill_id, environment, account_id, exchange_event_id, intent_id, cycle_id,
                    cl_ord_id, exchange_ord_id, inst_id, side, qty_dec, price_dec, fee_dec,
                    currency, event_time_utc, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fill_id, environment, account_id, ev_id, intent_id, cycle_id,
                    cl_ord_id, exchange_ord_id, inst_id, side.lower(), str(delta_qty), str(px),
                    str(delta_fee), currency, event_time_utc, now,
                ),
            )
            inserted = cur.rowcount == 1
            conn.execute(
                """
                INSERT OR REPLACE INTO order_fill_cursors (
                    environment, account_id, cl_ord_id, last_cum_qty_dec, last_cum_fee_dec, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (environment, account_id, cl_ord_id, str(new_cum), str(new_fee), now),
            )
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
            if _transaction is None:
                conn.commit()
            return {"inserted": inserted, "delta_qty": str(delta_qty), "cum_qty": str(new_cum)}
        except Exception:
            if _transaction is None and conn.in_transaction:
                conn.rollback()
            raise
        finally:
            if _transaction is None:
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

    def record_discrepancy(
        self,
        *,
        environment: str,
        account_id: str,
        market: str,
        symbol: str,
        discrepancy_type: str,
        detail: str,
        cycle_id: str | None = None,
    ) -> dict[str, Any]:
        did = f"disc_{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        payload = {"discrepancy_type": discrepancy_type, "market": market, "detail": detail}
        with self.ledger._connect() as conn:
            conn.execute(
                """
                INSERT INTO reconciliation_discrepancies (
                    disc_id, created_at, environment, account_id, cycle_id, symbol,
                    currency, expected_amount, actual_amount, diff_amount, tolerance, status, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, 'USDT', '0', '0', '0', '0', 'OPEN', ?)
                """,
                (did, now, environment, account_id, cycle_id or "", symbol, json.dumps(payload, ensure_ascii=False)),
            )
            conn.commit()
        return {"disc_id": did, "discrepancy_type": discrepancy_type, "status": "OPEN", "detail": detail}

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
