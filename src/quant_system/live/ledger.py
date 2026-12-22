"""SQLite-backed persistent ledger for manual positions, policy switches, Profit Vault, and alert logs."""

from __future__ import annotations

import hashlib
import json
import math
from contextlib import nullcontext
import secrets
import sqlite3
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from quant_system.core.config import AppConfig
from quant_system.core.models import ConvictionTier, Direction, Market, PolicyStance, PositionStage
from quant_system.policy.models import MarketPolicyAssessment


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


SCHEMA_VERSION = 5


class PortfolioLedger:
    """Manages persistent live/paper state in SQLite (WAL mode) for manual & automated trading."""

    def __init__(self, db_path: str | Path, config: AppConfig) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.config = config
        self._init_schema()
        self._seed_defaults()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS exchange_closures (
                    event_key TEXT PRIMARY KEY,
                    position_id TEXT NOT NULL UNIQUE,
                    evidence TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS market_accounts (
                    market TEXT PRIMARY KEY,
                    currency TEXT NOT NULL,
                    initial_capital REAL NOT NULL,
                    active_cash REAL NOT NULL,
                    vault_locked REAL NOT NULL DEFAULT 0.0,
                    policy_switch TEXT NOT NULL DEFAULT 'NEUTRAL',
                    policy_mode TEXT NOT NULL DEFAULT 'AUTO',
                    consecutive_losses INTEGER NOT NULL DEFAULT 0,
                    cooldown_until TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS policy_snapshots (
                    market TEXT PRIMARY KEY,
                    assessment_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS positions (
                    position_id TEXT PRIMARY KEY,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    timeframe TEXT NOT NULL DEFAULT '1D',
                    strategy_name TEXT NOT NULL DEFAULT 'manual',
                    conviction_tier TEXT NOT NULL DEFAULT 'MEDIUM',
                    conviction_score REAL NOT NULL DEFAULT 70.0,
                    stage TEXT NOT NULL DEFAULT 'PROBE',
                    entry_time TEXT NOT NULL,
                    avg_entry_price REAL NOT NULL,
                    quantity REAL NOT NULL,
                    initial_quantity REAL NOT NULL,
                    margin_used REAL NOT NULL,
                    leverage REAL NOT NULL DEFAULT 1.0,
                    initial_stop_price REAL NOT NULL,
                    current_stop_price REAL NOT NULL,
                    highest_price REAL NOT NULL,
                    lowest_price REAL NOT NULL,
                    entry_atr REAL NOT NULL DEFAULT 0.0,
                    adds_count INTEGER NOT NULL DEFAULT 0,
                    breakeven_activated INTEGER NOT NULL DEFAULT 0,
                    climax_trimmed INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    exit_time TEXT,
                    exit_price REAL,
                    exit_reason TEXT,
                    realized_pnl REAL NOT NULL DEFAULT 0.0,
                    notes TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    alert_id TEXT PRIMARY KEY,
                    dedup_key TEXT,
                    created_at TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    alert_type TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'INFO',
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}',
                    delivered_channels TEXT NOT NULL DEFAULT '[]',
                    acknowledged INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS app_kv (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS oms_orders (
                    cl_ord_id TEXT PRIMARY KEY,
                    exchange_ord_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    market TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    inst_id TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    order_type TEXT NOT NULL,
                    requested_sz REAL NOT NULL,
                    filled_sz REAL NOT NULL DEFAULT 0.0,
                    avg_fill_price REAL NOT NULL DEFAULT 0.0,
                    stop_loss_price REAL NOT NULL DEFAULT 0.0,
                    leverage REAL NOT NULL DEFAULT 1.0,
                    fee_paid REAL NOT NULL DEFAULT 0.0,
                    state TEXT NOT NULL DEFAULT 'CREATED',
                    simulated INTEGER NOT NULL DEFAULT 1,
                    source TEXT NOT NULL DEFAULT 'MANUAL',
                    error_msg TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS auth_sessions (
                    token_hash TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    pw_fingerprint TEXT NOT NULL,
                    client_ip TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS equity_snapshots (
                    snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recorded_at TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    equity REAL NOT NULL,
                    high_water_mark REAL NOT NULL,
                    drawdown_pct REAL NOT NULL
                );
                """
            )
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(market_accounts)").fetchall()]
            for field in ("loss_since", "loss_bars_left", "manual_until"):
                if field not in cols:
                    kind = "INTEGER" if field == "loss_bars_left" else "TEXT"
                    conn.execute(f"ALTER TABLE market_accounts ADD COLUMN {field} {kind}")
            pos_cols = {r["name"] for r in conn.execute("PRAGMA table_info(positions)")}
            for field in ("plan_json", "review_json", "pending_exit"):
                if field not in pos_cols:
                    conn.execute(f"ALTER TABLE positions ADD COLUMN {field} TEXT")
            if "policy_mode" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN policy_mode TEXT NOT NULL DEFAULT 'AUTO'")
            if "high_water_mark" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN high_water_mark REAL NOT NULL DEFAULT 0.0")
            if "last_equity" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN last_equity REAL NOT NULL DEFAULT 0.0")
            if "drawdown_pct" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN drawdown_pct REAL NOT NULL DEFAULT 0.0")
            if "daily_start_equity" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN daily_start_equity REAL NOT NULL DEFAULT 0.0")
            if "last_equity_update_at" not in cols:
                conn.execute("ALTER TABLE market_accounts ADD COLUMN last_equity_update_at TEXT")
            # Backfill HWM for existing rows where high_water_mark == 0
            conn.execute(
                """
                UPDATE market_accounts
                SET high_water_mark = MAX(initial_capital, active_cash + vault_locked),
                    last_equity = active_cash + vault_locked,
                    daily_start_equity = CASE WHEN daily_start_equity <= 0 THEN active_cash + vault_locked ELSE daily_start_equity END
                WHERE high_water_mark <= 0
                """
            )
            cols_oms = [r["name"] for r in conn.execute("PRAGMA table_info(oms_orders)").fetchall()]
            if "mirror_position_id" not in cols_oms:
                conn.execute("ALTER TABLE oms_orders ADD COLUMN mirror_position_id TEXT")
            if "mirror_entry" not in cols_oms:
                conn.execute("ALTER TABLE oms_orders ADD COLUMN mirror_entry INTEGER NOT NULL DEFAULT 0")
            if "plan_json" not in cols_oms:
                conn.execute("ALTER TABLE oms_orders ADD COLUMN plan_json TEXT")
            if "ref_price" not in cols_oms:
                conn.execute("ALTER TABLE oms_orders ADD COLUMN ref_price REAL NOT NULL DEFAULT 0.0")
            if "ct_val" not in cols_oms:
                conn.execute("ALTER TABLE oms_orders ADD COLUMN ct_val REAL NOT NULL DEFAULT 1.0")
            cols_alerts = [r["name"] for r in conn.execute("PRAGMA table_info(alerts)").fetchall()]
            if "resolved" not in cols_alerts:
                conn.execute("ALTER TABLE alerts ADD COLUMN resolved INTEGER NOT NULL DEFAULT 0")
            if "resolved_at" not in cols_alerts:
                conn.execute("ALTER TABLE alerts ADD COLUMN resolved_at TEXT")
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('schema_version', ?, ?)",
                (json.dumps({"version": SCHEMA_VERSION}), _utc_now_iso()),
            )

    def _seed_defaults(self) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            for m, m_cfg in self.config.markets.items():
                conn.execute(
                    """
                    INSERT OR IGNORE INTO market_accounts
                    (market, currency, initial_capital, active_cash, vault_locked, policy_switch, consecutive_losses, updated_at)
                    VALUES (?, ?, ?, ?, 0.0, ?, 0, ?)
                    """,
                    (m.value, m_cfg.currency, m_cfg.initial_capital, m_cfg.initial_capital, m_cfg.policy_switch.value, now),
                )
            conn.execute(
                """
                INSERT OR IGNORE INTO app_kv (key, value_json, updated_at)
                VALUES ('webhooks', ?, ?)
                """,
                (
                    json.dumps(
                        {
                            "enabled": False,
                            "wecom_url": "",
                            "serverchan_key": "",
                            "pushplus_token": "",
                            "scan_interval_minutes": 60,
                        }
                    ),
                    now,
                ),
            )

    # --- Market Account & Policy Switch ---

    def get_market_accounts(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM market_accounts ORDER BY market").fetchall()
        return [dict(r) for r in rows]

    def advance_cooldown(self, market: Market, completed_utc: list[str]) -> None:
        """Recompute remaining bars from the start, never count scans as bars."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM market_accounts WHERE market=?", (market.value,)).fetchone()
            if not row or not row["cooldown_until"]:
                return
            start, manual = row["loss_since"], row["manual_until"]
            if not start and not manual:
                return  # unversioned legacy locks require explicit review
            if manual and manual <= now:
                manual = None
            count = len({ts for ts in completed_utc if start and start < ts <= now})
            left = max(0, self.config.risk.cooldown_bars - count) if start else 0
            reason = f"连亏冷静期 · 剩余 {left} 根" if left else None
            conn.execute(
                "UPDATE market_accounts SET loss_since=?,loss_bars_left=?,manual_until=?,cooldown_until=? WHERE market=?",
                (start if left else None, left, manual, manual or reason, market.value),
            )

    def get_policy_stance(self, market: Market) -> PolicyStance:
        with self._connect() as conn:
            row = conn.execute("SELECT policy_switch FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        if row and row["policy_switch"]:
            return PolicyStance(row["policy_switch"])
        return self.config.markets[market].policy_switch

    def get_policy_mode(self, market: Market) -> str:
        with self._connect() as conn:
            row = conn.execute("SELECT policy_mode FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return str(row["policy_mode"]) if row and row["policy_mode"] else "AUTO"

    def set_policy_stance(self, market: Market, stance: PolicyStance, mode: str = "MANUAL") -> dict[str, Any]:
        now = _utc_now_iso()
        mode_clean = "AUTO" if mode.upper() == "AUTO" else "MANUAL"
        with self._connect() as conn:
            conn.execute(
                "UPDATE market_accounts SET policy_switch = ?, policy_mode = ?, updated_at = ? WHERE market = ?",
                (stance.value, mode_clean, now, market.value),
            )
            row = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return dict(row)

    def set_policy_mode_auto(self, market: Market) -> dict[str, Any]:
        """Switch market policy back to AUTO and sync stance from latest stored policy assessment."""
        now = _utc_now_iso()
        assessments = self.get_policy_assessments()
        auto_stance = assessments.get(market.value, {}).get("stance", PolicyStance.NEUTRAL.value)
        with self._connect() as conn:
            conn.execute(
                "UPDATE market_accounts SET policy_mode = 'AUTO', policy_switch = ?, updated_at = ? WHERE market = ?",
                (auto_stance, now, market.value),
            )
            row = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return dict(row)

    def save_policy_assessment(self, assessment: MarketPolicyAssessment) -> tuple[str, str, bool]:
        """Persist assessment JSON; if market is in AUTO mode, auto-update policy_switch."""
        now = _utc_now_iso()
        payload = asdict(assessment)
        payload["market"] = assessment.market.value
        payload["polarity"] = assessment.polarity.value
        payload["stance"] = assessment.stance.value
        for it in payload.get("items", []):
            it["market"] = assessment.market.value
            it["polarity"] = it["polarity"].value if hasattr(it["polarity"], "value") else str(it["polarity"])

        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO policy_snapshots (market, assessment_json, updated_at) VALUES (?, ?, ?)",
                (assessment.market.value, json.dumps(payload, ensure_ascii=False), now),
            )
            acct = conn.execute(
                "SELECT policy_switch, policy_mode FROM market_accounts WHERE market = ?",
                (assessment.market.value,),
            ).fetchone()
            prev_stance = str(acct["policy_switch"]) if acct else PolicyStance.NEUTRAL.value
            mode = str(acct["policy_mode"]) if acct and acct["policy_mode"] else "AUTO"
            new_stance = assessment.stance.value
            changed = False
            if mode == "AUTO":
                changed = prev_stance != new_stance
                conn.execute(
                    "UPDATE market_accounts SET policy_switch = ?, updated_at = ? WHERE market = ?",
                    (new_stance, now, assessment.market.value),
                )
        return prev_stance, new_stance, changed

    def get_policy_assessments(self) -> dict[str, dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT market, assessment_json FROM policy_snapshots").fetchall()
        return {str(r["market"]): json.loads(r["assessment_json"]) for r in rows}

    def activate_manual_cooldown(self, market: Market, days: int = 14) -> dict[str, Any]:
        """Old Demon's active cooldown lock (e.g., 3/7/14 days: close-only, no new openings)."""
        if days <= 0 or days > 90:
            raise ValueError("Cooldown days must be between 1 and 90")
        now = _utc_now_iso()
        until_dt = datetime.now(timezone.utc) + timedelta(days=days)
        tag = until_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._connect() as conn:
            conn.execute(
                "UPDATE market_accounts SET cooldown_until = ?, manual_until = ?, updated_at = ? WHERE market = ?",
                (tag, tag, now, market.value),
            )
            row = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return dict(row)

    def reset_cooldown(self, market: Market) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE market_accounts SET consecutive_losses = 0, cooldown_until = NULL, loss_since=NULL, manual_until=NULL, loss_bars_left=NULL, updated_at = ? WHERE market = ?",
                (now, market.value),
            )
            row = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return dict(row)

    def skim_to_vault(self, market: Market, amount: float) -> dict[str, Any]:
        if amount <= 0:
            raise ValueError("Vault skim amount must be positive")
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
            if not row:
                raise KeyError(f"Unknown market {market.value}")
            skim = min(float(amount), float(row["active_cash"]))
            conn.execute(
                "UPDATE market_accounts SET active_cash = active_cash - ?, vault_locked = vault_locked + ?, updated_at = ? WHERE market = ?",
                (skim, skim, now, market.value),
            )
            updated = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
        return dict(updated)

    # --- Manual Position Tracking ---

    def list_positions(self, status: str | None = None, market: Market | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM positions WHERE 1=1"
        params: list[Any] = []
        if status:
            query += " AND status = ?"
            params.append(status.upper())
        if market:
            query += " AND market = ?"
            params.append(market.value)
        query += " ORDER BY entry_time DESC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        positions = []
        for row in rows:
            item = dict(row)
            item["plan"] = json.loads(item.pop("plan_json") or "{}")
            item["review"] = json.loads(item.pop("review_json") or "null")
            positions.append(item)
        return positions

    def last_exits(self) -> dict[tuple[str, str, str], str]:
        with self._connect() as conn:
            return {(m, sym, side): ts for m, sym, side, ts in conn.execute(
                "SELECT market, symbol, direction, MAX(exit_time) FROM positions "
                "WHERE status='CLOSED' AND exit_time IS NOT NULL GROUP BY market, symbol, direction"
            )}

    def flag_exit(self, position_id: str, reason: str) -> None:
        """Keep exit intent visible until the entire position closes, independent of alert acknowledgement."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE positions SET pending_exit=? WHERE position_id=? AND status='OPEN' AND pending_exit IS NULL",
                (reason, position_id),
            )

    def pending_exits(self) -> list[dict[str, str]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT position_id,market,symbol,pending_exit FROM positions WHERE status='OPEN' AND pending_exit IS NOT NULL"
            )]

    def review_closed(self, position_id: str, label: str, lesson: str) -> dict[str, str]:
        entry = {"label": label, "lesson": lesson, "updated_at": _utc_now_iso()}
        with self._connect() as conn:
            cur = conn.execute("UPDATE positions SET review_json=? WHERE position_id=? AND status='CLOSED'",
                               (json.dumps(entry, ensure_ascii=False), position_id))
            if not cur.rowcount:
                raise KeyError("只允许复盘已平仓记录")
        return entry

    def open_manual_position(
        self,
        market: Market,
        symbol: str,
        direction: Direction,
        entry_price: float,
        quantity: float,
        stop_price: float,
        leverage: float = 1.0,
        conviction_tier: ConvictionTier = ConvictionTier.MEDIUM,
        conviction_score: float = 70.0,
        strategy_name: str = "manual",
        timeframe: str = "1D",
        entry_atr: float = 0.0,
        notes: str = "",
        plan: dict[str, str] | None = None,
        _transaction: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        m_cfg = self.config.markets[market]
        if direction == Direction.SHORT and not m_cfg.allow_short:
            raise ValueError(f"{market.value} strictly forbids SHORT positions")
        if leverage > m_cfg.max_leverage:
            raise ValueError(f"Leverage {leverage}x exceeds {market.value} ceiling {m_cfg.max_leverage}x")
        if entry_price <= 0 or quantity <= 0:
            raise ValueError("entry_price and quantity must be positive")
        if direction == Direction.LONG and stop_price >= entry_price:
            raise ValueError("LONG stop_price must be strictly below entry_price")
        if direction == Direction.SHORT and stop_price <= entry_price:
            raise ValueError("SHORT stop_price must be strictly above entry_price")

        notional = entry_price * quantity
        margin_used = notional / max(1.0, leverage)
        pos_id = f"POS-{market.value}-{uuid.uuid4().hex[:8].upper()}"
        now = _utc_now_iso()
        est_atr = entry_atr if entry_atr > 0 else abs(entry_price - stop_price) / 2.0

        with (nullcontext(_transaction) if _transaction else self._connect()) as conn:
            if _transaction is None:
                conn.execute("BEGIN IMMEDIATE")
                self._check_market_slot(conn, market, symbol)
            acct = conn.execute("SELECT * FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
            if acct and float(acct["active_cash"]) < margin_used:
                raise ValueError(
                    f"Insufficient free cash in {market.value}: need {margin_used:,.2f}, have {float(acct['active_cash']):,.2f}"
                )
            conn.execute(
                "UPDATE market_accounts SET active_cash = active_cash - ?, updated_at = ? WHERE market = ?",
                (margin_used, now, market.value),
            )
            conn.execute(
                """
                INSERT INTO positions (
                    position_id, market, symbol, direction, timeframe, strategy_name,
                    conviction_tier, conviction_score, stage, entry_time, avg_entry_price,
                    quantity, initial_quantity, margin_used, leverage,
                    initial_stop_price, current_stop_price, highest_price, lowest_price,
                    entry_atr, adds_count, breakeven_activated, climax_trimmed, status, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 'OPEN', ?)
                """,
                (
                    pos_id,
                    market.value,
                    symbol,
                    direction.value,
                    timeframe,
                    strategy_name,
                    conviction_tier.value,
                    conviction_score,
                    PositionStage.PROBE.value,
                    now,
                    entry_price,
                    quantity,
                    quantity,
                    margin_used,
                    leverage,
                    stop_price,
                    stop_price,
                    entry_price,
                    entry_price,
                    est_atr,
                    notes,
                ),
            )
            snapshot = {
                **(plan or {}), "initial_entry": entry_price, "initial_stop": stop_price,
                "risk_amount": abs(entry_price-stop_price)*quantity,
                "exit_mode": self.config.framework.exit_mode, "version": self.config.framework.rule_version,
            }
            conn.execute("UPDATE positions SET plan_json=? WHERE position_id=?",
                         (json.dumps(snapshot, ensure_ascii=False), pos_id))
            row = conn.execute("SELECT * FROM positions WHERE position_id = ?", (pos_id,)).fetchone()
        return dict(row)

    def pyramid_add_position(
        self,
        position_id: str,
        add_price: float,
        add_quantity: float,
        new_stop_price: float | None = None,
    ) -> dict[str, Any]:
        """Floating-profit pyramiding add-on (constitutional rule: strictly blocks averaging down!)."""
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM positions WHERE position_id = ? AND status = 'OPEN'", (position_id,)).fetchone()
            if not row:
                raise KeyError(f"Open position {position_id} not found")

            direction = Direction(row["direction"])
            avg_entry = float(row["avg_entry_price"])
            in_profit = (add_price > avg_entry) if direction == Direction.LONG else (add_price < avg_entry)
            if not in_profit:
                raise ValueError("Constitutional violation: NEVER add to a losing position (严禁浮亏摊平)")

            adds_count = int(row["adds_count"])
            max_adds, ratios = self.config.framework.pyramiding_rules_for(row["market"])
            if adds_count >= max_adds:
                raise ValueError(f"Tony 正金字塔护栏（{row['market']}）：已达该市场最大加仓次数 ({max_adds} 次封顶)")

            init_qty = float(row["initial_quantity"])
            step_ratio = float(ratios[adds_count]) if adds_count < len(ratios) else float(self.config.risk.pyramiding_max_add_ratio)
            if add_quantity > init_qty * step_ratio + 1e-9:
                raise ValueError(
                    f"Tony 正金字塔护栏（第 {adds_count + 1} 次加仓）：单次加仓数量不得超过首仓的 {step_ratio:.2f}x（当前上限 {init_qty * step_ratio:.4f}）"
                )

            market = Market(row["market"])
            m_cfg = self.config.markets[market]
            cur_qty = float(row["quantity"])
            new_qty = cur_qty + add_quantity
            new_avg = (avg_entry * cur_qty + add_price * add_quantity) / new_qty
            extra_margin = min(
                float(row["margin_used"]),
                (add_price * add_quantity) / max(1.0, min(m_cfg.max_leverage, 3.0)),
            )
            acct = conn.execute("SELECT active_cash FROM market_accounts WHERE market = ?", (market.value,)).fetchone()
            extra_margin = min(extra_margin, max(0.0, float(acct["active_cash"]) * 0.95))
            new_margin = float(row["margin_used"]) + extra_margin
            new_lev = (new_qty * add_price) / max(new_margin, 1e-6)
            if new_lev > m_cfg.max_leverage:
                raise ValueError(f"Resulting leverage {new_lev:.2f}x exceeds market cap {m_cfg.max_leverage}x")

            cur_stop = float(row["current_stop_price"])
            final_stop = cur_stop
            if new_stop_price is not None:
                if direction == Direction.LONG and new_stop_price > cur_stop:
                    final_stop = new_stop_price
                elif direction == Direction.SHORT and new_stop_price < cur_stop:
                    final_stop = new_stop_price

            conn.execute(
                "UPDATE market_accounts SET active_cash = active_cash - ?, updated_at = ? WHERE market = ?",
                (extra_margin, now, market.value),
            )
            conn.execute(
                """
                UPDATE positions
                SET avg_entry_price = ?, quantity = ?, margin_used = ?, leverage = ?,
                    current_stop_price = ?, adds_count = adds_count + 1, stage = 'CONFIRMED'
                WHERE position_id = ?
                """,
                (new_avg, new_qty, new_margin, new_lev, final_stop, position_id),
            )
            updated = conn.execute("SELECT * FROM positions WHERE position_id = ?", (position_id,)).fetchone()
        return dict(updated)

    def update_position_stop(self, position_id: str, new_stop_price: float, mark_breakeven: bool = False) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM positions WHERE position_id = ? AND status = 'OPEN'", (position_id,)).fetchone()
            if not row:
                raise KeyError(f"Open position {position_id} not found")
            direction = Direction(row["direction"])
            cur_stop = float(row["current_stop_price"])
            # Monotonic ratchet guardrail: stop-loss should not widen risk
            if direction == Direction.LONG and new_stop_price < cur_stop:
                raise ValueError("Stop-loss cannot be lowered on a LONG position (动态止损只进不退)")
            if direction == Direction.SHORT and new_stop_price > cur_stop:
                raise ValueError("Stop-loss cannot be raised on a SHORT position (动态止损只进不退)")
            stage = PositionStage.CONFIRMED.value if mark_breakeven else row["stage"]
            be = 1 if (mark_breakeven or int(row["breakeven_activated"]) == 1) else 0
            conn.execute(
                "UPDATE positions SET current_stop_price = ?, breakeven_activated = ?, stage = ? WHERE position_id = ?",
                (new_stop_price, be, stage, position_id),
            )
            updated = conn.execute("SELECT * FROM positions WHERE position_id = ?", (position_id,)).fetchone()
        return dict(updated)

    def linked_entry(self, position_id):
        with self._connect() as conn:
            rows=conn.execute("SELECT * FROM oms_orders WHERE mirror_position_id=? AND mirror_entry=1", (position_id,)).fetchall()
        return dict(rows[0]) if len(rows)==1 else None

    def apply_closure(self, receipt):
        return self.close_manual_position(receipt.position_id,receipt.price,receipt.reason,_receipt=receipt)

    def close_manual_position(
        self,
        position_id: str,
        exit_price: float,
        exit_reason: str = "MANUAL_EXIT",
        close_ratio: float = 1.0,
        *, _receipt=None,
    ) -> dict[str, Any]:
        if exit_price <= 0 or not (0.0 < close_ratio <= 1.0):
            raise ValueError("Invalid exit_price or close_ratio")
        now = _receipt.closed_at if _receipt else _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if _receipt and conn.execute("SELECT 1 FROM exchange_closures WHERE event_key=? OR position_id=?",(_receipt.key,position_id)).fetchone():
                return {}
            row = conn.execute("SELECT * FROM positions WHERE position_id = ? AND status = 'OPEN'", (position_id,)).fetchone()
            if not row:
                raise KeyError(f"Open position {position_id} not found")

            direction = Direction(row["direction"])
            qty = float(row["quantity"])
            avg_entry = float(row["avg_entry_price"])
            margin_used = float(row["margin_used"])
            close_qty = qty * close_ratio
            release_margin = margin_used * close_ratio
            pnl = (exit_price - avg_entry) * close_qty if direction == Direction.LONG else (avg_entry - exit_price) * close_qty
            if _receipt:
                if row["adds_count"] or row["realized_pnl"] or qty != _receipt.quantity:
                    raise ValueError("对账期间仓位已变化")
                conn.execute("INSERT INTO exchange_closures VALUES(?,?,?)",(_receipt.key,position_id,json.dumps(_receipt.evidence())))
                pnl=_receipt.net
            market = row["market"]
            m_cfg = self.config.markets.get(Market(market))
            if m_cfg is not None and m_cfg.t_plus_one and exit_reason != "RISK_HALT":
                entry_day = str(row["entry_time"])[:10]
                today_day = now[:10]
                if entry_day == today_day:
                    raise ValueError(f"A股 T+1 限制：{row['symbol']} 当日 ({entry_day}) 开仓，严禁当日平仓卖出！")

            conn.execute(
                "UPDATE market_accounts SET active_cash = active_cash + ?, updated_at = ? WHERE market = ?",
                (release_margin + pnl, now, market),
            )

            if close_ratio == 1:
                total_realized = float(row["realized_pnl"]) + pnl
                conn.execute(
                    """
                    UPDATE positions
                    SET status = 'CLOSED', pending_exit = NULL, exit_time = ?, exit_price = ?, exit_reason = ?,
                        realized_pnl = ?, quantity = 0.0, margin_used = 0.0
                    WHERE position_id = ?
                    """,
                    (now, exit_price, exit_reason, total_realized, position_id),
                )
                # Update consecutive loss counter & cooldown guardrail
                if total_realized < 0:
                    acct = conn.execute("SELECT consecutive_losses FROM market_accounts WHERE market = ?", (market,)).fetchone()
                    new_losses = int(acct["consecutive_losses"]) + 1
                    if new_losses >= self.config.risk.max_consecutive_losses:
                        conn.execute(
                            "UPDATE market_accounts SET consecutive_losses=0, cooldown_until=?, loss_since=?, loss_bars_left=?, updated_at=? WHERE market=?",
                            (f"连亏冷静期 · 剩余 {self.config.risk.cooldown_bars} 根", now, self.config.risk.cooldown_bars, now, market),
                        )
                    else:
                        conn.execute(
                            "UPDATE market_accounts SET consecutive_losses = ?, updated_at = ? WHERE market = ?",
                            (new_losses, now, market),
                        )
                elif total_realized > 0:
                    conn.execute(
                        "UPDATE market_accounts SET consecutive_losses = 0, updated_at = ? WHERE market = ?",
                        (now, market),
                    )
            else:
                conn.execute(
                    """
                    UPDATE positions
                    SET quantity = ?, margin_used = ?, realized_pnl = realized_pnl + ?,
                        climax_trimmed = 1, stage = 'CLIMAX_TRIMMED'
                    WHERE position_id = ?
                    """,
                    (qty - close_qty, margin_used - release_margin, pnl, position_id),
                )
            updated = conn.execute("SELECT * FROM positions WHERE position_id = ?", (position_id,)).fetchone()
        return dict(updated)

    # --- Alerts & Webhooks ---

    def get_webhook_config(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'webhooks'").fetchone()
        raw = json.loads(row["value_json"]) if row else {}
        return {
            "enabled": bool(raw.get("enabled", False)),
            "wecom_url": str(raw.get("wecom_url", "")),
            "serverchan_key": str(raw.get("serverchan_key", "")),
            "pushplus_token": str(raw.get("pushplus_token", "")),
            "scan_interval_minutes": int(raw.get("scan_interval_minutes", 60)),
        }

    def save_webhook_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now_iso()
        cur = self.get_webhook_config()
        for k in ("enabled", "wecom_url", "serverchan_key", "pushplus_token", "scan_interval_minutes"):
            if k in payload:
                cur[k] = payload[k]
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('webhooks', ?, ?)",
                (json.dumps(cur), now),
            )
        return cur

    def has_alert_dedup(self, dedup_key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 FROM alerts WHERE dedup_key = ? LIMIT 1", (dedup_key,)).fetchone()
        return row is not None

    def record_alert(
        self,
        market: str,
        symbol: str,
        alert_type: str,
        severity: str,
        title: str,
        message: str,
        detail: dict[str, Any] | None = None,
        delivered_channels: list[str] | None = None,
        dedup_key: str | None = None,
    ) -> dict[str, Any]:
        alert_id = f"ALT-{uuid.uuid4().hex[:8].upper()}"
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO alerts (
                    alert_id, dedup_key, created_at, market, symbol, alert_type,
                    severity, title, message, detail_json, delivered_channels, acknowledged
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    alert_id,
                    dedup_key,
                    now,
                    market,
                    symbol,
                    alert_type,
                    severity,
                    title,
                    message,
                    json.dumps(detail or {}, ensure_ascii=False, default=str),
                    json.dumps(delivered_channels or []),
                ),
            )
            row = conn.execute("SELECT * FROM alerts WHERE alert_id = ?", (alert_id,)).fetchone()
        return self._format_alert(row)

    def count_alerts_since(self, date_prefix_utc: str, alert_prefix: str = "OKX_AUTO_") -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS c FROM alerts WHERE created_at >= ? AND alert_type LIKE ?",
                (date_prefix_utc, f"{alert_prefix}%"),
            ).fetchone()
        return int(row["c"]) if row else 0

    def get_okx_auto_config(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'okx_auto'").fetchone()
        raw = json.loads(row["value_json"]) if row else {}
        return {
            "enabled": bool(raw.get("enabled", False)),
            "min_tier": str(raw.get("min_tier", "MEDIUM")),
            "max_positions": int(raw.get("max_positions", 4)),
            "max_daily_orders": int(raw.get("max_daily_orders", 4)),
            "max_leverage": min(15.0, float(raw.get("max_leverage", 15.0))),
            "risk_per_trade_pct": float(raw.get("risk_per_trade_pct", self.config.framework.initial_risk_pct)),
            "auto_pyramiding": bool(raw.get("auto_pyramiding", True)),
            "allowed_markets": list(raw.get("allowed_markets", ["BTC", "US_STOCK"])),
            "last_run_at": raw.get("last_run_at"),
            "last_summary": str(raw.get("last_summary", "")),
        }

    def save_okx_auto_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now_iso()
        cur = self.get_okx_auto_config()
        allowed_keys = {
            "enabled", "min_tier", "max_positions", "max_daily_orders",
            "max_leverage", "risk_per_trade_pct", "auto_pyramiding", "allowed_markets",
            "last_run_at", "last_summary",
        }
        for k in allowed_keys:
            if k in payload and payload[k] is not None:
                cur[k] = payload[k]
        cur["max_leverage"] = min(15.0, max(1.0, float(cur["max_leverage"])))
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('okx_auto', ?, ?)",
                (json.dumps(cur, ensure_ascii=False), now),
            )
        return cur

    # --- Persistent High Water Mark, Safe Mode Version Guard & Two-State Kill Switch ---

    def update_market_equity_hwm(self, market: Market, current_equity: float) -> dict[str, Any]:
        """P0-7: Persist market equity, monotonic High Water Mark, and drawdown across restarts."""
        now = _utc_now_iso()
        today = now[:10]
        with self._connect() as conn:
            row = conn.execute(
                "SELECT initial_capital, high_water_mark, daily_start_equity, last_equity_update_at FROM market_accounts WHERE market = ?",
                (market.value,),
            ).fetchone()
            if not row:
                return {"high_water_mark": current_equity, "drawdown_pct": 0.0}
            old_hwm = max(float(row["high_water_mark"] or 0.0), float(row["initial_capital"] or 0.0))
            new_hwm = max(old_hwm, float(current_equity))
            dd_pct = max(0.0, (1.0 - float(current_equity) / max(new_hwm, 1e-9)) * 100.0)
            last_upd = str(row["last_equity_update_at"] or "")
            daily_start = float(row["daily_start_equity"] or 0.0)
            if daily_start <= 0 or last_upd[:10] != today:
                daily_start = float(current_equity)
            conn.execute(
                """
                UPDATE market_accounts
                SET last_equity = ?, high_water_mark = ?, drawdown_pct = ?,
                    daily_start_equity = ?, last_equity_update_at = ?, updated_at = ?
                WHERE market = ?
                """,
                (float(current_equity), new_hwm, round(dd_pct, 4), daily_start, now, now, market.value),
            )
            conn.execute(
                """
                INSERT INTO equity_snapshots (recorded_at, scope, equity, high_water_mark, drawdown_pct)
                VALUES (?, ?, ?, ?, ?)
                """,
                (now, market.value, round(float(current_equity), 2), round(new_hwm, 2), round(dd_pct, 4)),
            )
        return {"equity": round(current_equity, 2), "high_water_mark": round(new_hwm, 2), "drawdown_pct": round(dd_pct, 4)}

    def update_global_hwm(self, current_global_equity_base: float) -> dict[str, Any]:
        """P0-7: Persist consolidated global High Water Mark in app_kv + equity_snapshots."""
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'global_hwm'").fetchone()
            prev = json.loads(row["value_json"]) if row else {}
            old_hwm = float(prev.get("high_water_mark", 0.0))
            new_hwm = max(old_hwm, float(current_global_equity_base), 1e-9)
            dd_pct = max(0.0, (1.0 - float(current_global_equity_base) / new_hwm) * 100.0)
            payload = {
                "equity": round(float(current_global_equity_base), 2),
                "high_water_mark": round(new_hwm, 2),
                "drawdown_pct": round(dd_pct, 4),
                "updated_at": now,
            }
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('global_hwm', ?, ?)",
                (json.dumps(payload), now),
            )
            conn.execute(
                "INSERT INTO equity_snapshots (recorded_at, scope, equity, high_water_mark, drawdown_pct) VALUES (?, 'GLOBAL', ?, ?, ?)",
                (now, payload["equity"], payload["high_water_mark"], payload["drawdown_pct"]),
            )
        return payload

    def get_global_hwm(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'global_hwm'").fetchone()
        if not row:
            return {"equity": 0.0, "high_water_mark": 0.0, "drawdown_pct": 0.0, "updated_at": None}
        return json.loads(row["value_json"])

    def check_and_record_runtime_version(
        self,
        *,
        rule_version: str,
        config_hash: str,
        deployment_commit: str = "local",
    ) -> dict[str, Any]:
        """P0-1: Detect strategy/config version drift on startup and enter SAFE_MODE_VERSION_MISMATCH if drifted."""
        now = _utc_now_iso()
        current_meta = {
            "rule_version": rule_version,
            "config_hash": config_hash,
            "schema_version": SCHEMA_VERSION,
            "deployment_commit": deployment_commit,
            "environment": self.config.system.environment,
            "updated_at": now,
        }
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'runtime_version'").fetchone()
            open_cnt = int(conn.execute("SELECT COUNT(*) FROM positions WHERE status = 'OPEN'").fetchone()[0])

        if not row:
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('runtime_version', ?, ?)",
                    (json.dumps(current_meta, ensure_ascii=False), now),
                )
            return {"status": "OK", "safe_mode": False, "reason": "", "current": current_meta, "previous": None}

        prev_meta = json.loads(row["value_json"])
        version_drifted = (
            prev_meta.get("rule_version") != rule_version
            or (open_cnt > 0 and prev_meta.get("config_hash") != config_hash)
        )
        if version_drifted:
            reason = (
                f"SAFE_MODE_VERSION_MISMATCH: 检测到策略或配置版本漂移 "
                f"(DB: {prev_meta.get('rule_version')}/{prev_meta.get('config_hash')} -> "
                f"Code: {rule_version}/{config_hash}, 在途持仓={open_cnt})，已自动暂停自动交易，请对账确认后解锁！"
            )
            safe_payload = {
                "status": "SAFE_MODE_VERSION_MISMATCH",
                "safe_mode": True,
                "reason": reason,
                "previous": prev_meta,
                "current": current_meta,
                "updated_at": now,
            }
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('safe_mode', ?, ?)",
                    (json.dumps(safe_payload, ensure_ascii=False), now),
                )
            self.save_okx_auto_config({"enabled": False})
            self.record_alert(
                market="GLOBAL",
                symbol="VERSION_GUARD",
                alert_type="SAFE_MODE_VERSION_MISMATCH",
                severity="CRITICAL",
                title="⚠️ 启动检测到版本漂移，已进入安全模式 (SAFE_MODE_VERSION_MISMATCH)",
                message=reason,
                detail={"previous": prev_meta, "current": current_meta},
            )
            return safe_payload

        # Update commit/hash cleanly when no drift
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('runtime_version', ?, ?)",
                (json.dumps(current_meta, ensure_ascii=False), now),
            )
        return self.get_safe_mode()

    def get_safe_mode(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'safe_mode'").fetchone()
        if not row:
            return {"status": "OK", "safe_mode": False, "reason": ""}
        return json.loads(row["value_json"])

    def acknowledge_safe_mode(self, *, rule_version: str, config_hash: str, deployment_commit: str = "local") -> dict[str, Any]:
        """Explicitly acknowledge version migration after reconciliation and clear SAFE_MODE."""
        now = _utc_now_iso()
        meta = {
            "rule_version": rule_version,
            "config_hash": config_hash,
            "schema_version": SCHEMA_VERSION,
            "deployment_commit": deployment_commit,
            "environment": self.config.system.environment,
            "updated_at": now,
        }
        cleared = {"status": "OK", "safe_mode": False, "reason": "", "acknowledged_at": now, "current": meta}
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('runtime_version', ?, ?)",
                (json.dumps(meta, ensure_ascii=False), now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('safe_mode', ?, ?)",
                (json.dumps(cleared, ensure_ascii=False), now),
            )
        return cleared

    def get_kill_switch(self) -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'kill_switch'").fetchone()
        if not row:
            return {"active": False, "mode": "NONE", "reason": "", "updated_at": None}
        raw = json.loads(row["value_json"])
        raw.setdefault("mode", "BLOCK_NEW_ORDERS" if raw.get("active") else "NONE")
        return raw

    def set_kill_switch(self, active: bool, reason: str = "", mode: str | None = None) -> dict[str, Any]:
        """P0-3: Two-state Kill Switch supporting BLOCK_NEW_ORDERS vs EMERGENCY_FLATTEN."""
        now = _utc_now_iso()
        resolved_mode = mode if mode else ("BLOCK_NEW_ORDERS" if active else "NONE")
        if resolved_mode not in {"NONE", "BLOCK_NEW_ORDERS", "EMERGENCY_FLATTEN"}:
            resolved_mode = "BLOCK_NEW_ORDERS" if active else "NONE"
        payload = {"active": bool(active), "mode": resolved_mode, "reason": reason.strip(), "updated_at": now}
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('kill_switch', ?, ?)",
                (json.dumps(payload, ensure_ascii=False), now),
            )
        if active:
            self.save_okx_auto_config({"enabled": False})
        return payload

    def _check_market_slot(self, conn: sqlite3.Connection, market: Market, symbol: str, inst_id: str = "") -> None:
        """Caller holds a write transaction to serialize local and exchange reservations."""
        pending = conn.execute(
            "SELECT inst_id, symbol, market FROM oms_orders WHERE state IN "
            "('CREATED','SUBMITTED','PARTIALLY_FILLED','PENDING_RECONCILIATION','UNKNOWN_NEED_CHECK')"
        ).fetchall()
        occupied = {r[0].upper() for r in conn.execute(
            "SELECT DISTINCT symbol FROM positions WHERE market=? AND status='OPEN'", (market.value,)
        )}
        for row in pending:
            if inst_id and inst_id.upper() == row["inst_id"].upper():
                raise ValueError("该合约已有待确认委托")
            if row["market"] == market.value:
                if symbol.upper() == row["symbol"].upper():
                    raise ValueError("该标的已有待确认委托")
                occupied.add(row["symbol"].upper())
        if symbol.upper() not in occupied and len(occupied) >= self.config.markets[market].max_open_positions:
            raise ValueError("市场持仓名额已满（含待成交委托）")

    def create_oms_order(
        self,
        cl_ord_id: str,
        market: str,
        symbol: str,
        inst_id: str,
        direction: str,
        order_type: str,
        requested_sz: float,
        stop_loss_price: float,
        leverage: float,
        simulated: bool,
        source: str = "MANUAL",
        ref_price: float = 0.0,
        ct_val: float = 1.0,
        plan: dict[str, str] | None = None,
        mirror_entry: bool = False,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM oms_orders WHERE inst_id=? AND state NOT IN ('FILLED','CANCELED','REJECTED','PARTIALLY_FILLED_CANCELED')", (inst_id,)).fetchone():
                raise ValueError("同一合约已有未完成委托，请先对账")
            self._check_market_slot(conn, Market(market), symbol, inst_id)
            conn.execute(
                """
                INSERT INTO oms_orders (
                    cl_ord_id, created_at, updated_at, market, symbol, inst_id,
                    direction, order_type, requested_sz, stop_loss_price, leverage,
                    state, simulated, source, ref_price, ct_val, plan_json, mirror_entry
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', ?, ?, ?, ?, ?, ?)
                """,
                (
                    cl_ord_id, now, now, market, symbol, inst_id,
                    direction, order_type, requested_sz, stop_loss_price, leverage,
                    1 if simulated else 0, source, float(ref_price or 0.0), float(ct_val or 1.0),
                    json.dumps(plan, ensure_ascii=False) if plan else None, int(mirror_entry),
                ),
            )
            row = conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id = ?", (cl_ord_id,)).fetchone()
        return dict(row)

    def update_oms_order(
        self,
        cl_ord_id: str,
        state: str,
        exchange_ord_id: str | None = None,
        filled_sz: float | None = None,
        avg_fill_price: float | None = None,
        fee_paid: float | None = None,
        error_msg: str | None = None,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id = ?", (cl_ord_id,)).fetchone()
            if not cur:
                raise KeyError(f"OMS order {cl_ord_id} not found")
            if cur["state"] in {"FILLED", "CANCELED", "PARTIALLY_FILLED_CANCELED", "REJECTED"}:
                return dict(cur)
            if cur["filled_sz"] and (state == "SUBMITTED" or (filled_sz is not None and filled_sz < cur["filled_sz"])):
                return dict(cur)
            conn.execute(
                """
                UPDATE oms_orders
                SET state = ?, updated_at = ?,
                    exchange_ord_id = COALESCE(?, exchange_ord_id),
                    filled_sz = COALESCE(?, filled_sz),
                    avg_fill_price = COALESCE(?, avg_fill_price),
                    fee_paid = COALESCE(?, fee_paid),
                    error_msg = COALESCE(?, error_msg)
                WHERE cl_ord_id = ?
                """,
                (state, now, exchange_ord_id, filled_sz, avg_fill_price, fee_paid, error_msg, cl_ord_id),
            )
            row = conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id = ?", (cl_ord_id,)).fetchone()
        return dict(row)

    def settle_entry(self, cl_ord_id: str, state: str, filled: float, price: float, fee: float,
                     *, strategy_name: str = "okx_oms", conviction_tier: ConvictionTier = ConvictionTier.MEDIUM,
                     conviction_score: float = 70.0) -> dict[str, Any]:
        """Apply cumulative exchange fills and ledger updates atomically, including after restart."""
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id=?", (cl_ord_id,)).fetchone()
            if not row or not row["mirror_entry"]:
                raise ValueError("委托未关联首仓")
            if row["state"] in {"FILLED", "CANCELED", "PARTIALLY_FILLED_CANCELED", "REJECTED"}:
                return dict(row)
            if not all(math.isfinite(v) for v in (filled, price, fee)) or not row["filled_sz"] <= filled <= row["requested_sz"]:
                raise ValueError("交易所累计成交量异常")
            if state == "FILLED" and not math.isclose(filled, row["requested_sz"]):
                raise ValueError("成交终态与委托数量不一致")
            pid = row["mirror_position_id"]
            if filled > row["filled_sz"]:
                qty = filled * row["ct_val"]
                if price <= 0 or qty <= 0:
                    raise ValueError("委托成交价或数量无效")
                if not pid:
                    position = self.open_manual_position(
                        Market(row["market"]), row["symbol"], Direction(row["direction"]), price, qty,
                        row["stop_loss_price"], leverage=row["leverage"], strategy_name=strategy_name,
                        conviction_tier=conviction_tier, conviction_score=conviction_score,
                        notes=f"[OMS:{row['source']}] clOrdId={cl_ord_id}", plan=json.loads(row["plan_json"] or "{}"),
                        _transaction=conn,
                    )
                    pid = position["position_id"]
                else:
                    pos = conn.execute("SELECT * FROM positions WHERE position_id=? AND status='OPEN'", (pid,)).fetchone()
                    if not pos or pos["adds_count"] or not math.isclose(pos["quantity"], row["filled_sz"] * row["ct_val"]):
                        raise ValueError("部分成交后本地持仓已变化，请复核")
                    margin = price * qty / row["leverage"]
                    diff = margin - pos["margin_used"]
                    updated = conn.execute(
                        "UPDATE market_accounts SET active_cash=active_cash-? WHERE market=? AND active_cash>=?",
                        (diff, row["market"], diff),
                    )
                    if not updated.rowcount:
                        raise ValueError("本地可用资金不足，请核对成交")
                    plan = json.loads(pos["plan_json"])
                    plan.update(initial_entry=price, risk_amount=qty * abs(price-row["stop_loss_price"]))
                    conn.execute(
                        "UPDATE positions SET quantity=?,initial_quantity=?,avg_entry_price=?,margin_used=?,plan_json=? "
                        "WHERE position_id=?", (qty, qty, price, margin, json.dumps(plan, ensure_ascii=False), pid),
                    )
            elif filled > 0 and not math.isclose(price, row["avg_fill_price"]):
                raise ValueError("相同成交量的均价变化，请复核")
            conn.execute(
                "UPDATE oms_orders SET state=?,filled_sz=?,avg_fill_price=?,fee_paid=?,mirror_position_id=?,updated_at=? "
                "WHERE cl_ord_id=?", (state, filled, price, fee, pid, _utc_now_iso(), cl_ord_id),
            )
            return dict(conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id=?", (cl_ord_id,)).fetchone())

    def get_oms_order(self, cl_ord_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM oms_orders WHERE cl_ord_id = ?", (cl_ord_id,)).fetchone()
        return dict(row) if row else None

    def has_recent_duplicate_oms_order(self, inst_id: str, direction: str, requested_sz: float, window_seconds: int = 60) -> bool:
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=window_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM oms_orders
                WHERE inst_id = ? AND direction = ? AND ABS(requested_sz - ?) < 1e-6
                  AND created_at >= ? AND state IN ('CREATED', 'SUBMITTED', 'PARTIALLY_FILLED', 'FILLED')
                LIMIT 1
                """,
                (inst_id, direction, requested_sz, cutoff),
            ).fetchone()
        return row is not None

    def list_oms_orders(self, limit: int = 40) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM oms_orders ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def list_pending_oms_orders(self) -> list[dict[str, Any]]:
        """P0-4: Return all OMS orders awaiting exchange fill/reconciliation confirmation."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM oms_orders
                WHERE state IN ('CREATED', 'SUBMITTED', 'PARTIALLY_FILLED', 'PENDING_RECONCILIATION', 'UNKNOWN_NEED_CHECK')
                ORDER BY created_at DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def has_pending_reconciliation_order(self, inst_id_or_symbol: str) -> bool:
        """P0-4: True if symbol/inst_id has an unconfirmed order requiring reconciliation before new orders."""
        key = inst_id_or_symbol.strip().upper()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM oms_orders
                WHERE (UPPER(inst_id) = ? OR UPPER(symbol) = ?)
                  AND state IN ('CREATED', 'SUBMITTED', 'PARTIALLY_FILLED', 'PENDING_RECONCILIATION', 'UNKNOWN_NEED_CHECK')
                LIMIT 1
                """,
                (key, key),
            ).fetchone()
        return row is not None

    def save_reconcile_report(self, report: dict[str, Any]) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('last_reconcile', ?, ?)",
                (json.dumps(report, ensure_ascii=False), now),
            )

    def get_last_reconcile_report(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'last_reconcile'").fetchone()
        return json.loads(row["value_json"]) if row else None

    # --- Server-Side Hashed Auth Sessions (Zero Raw Tokens on Disk) ---

    @staticmethod
    def _hash_token(raw_token: str) -> str:
        return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    def create_auth_session(
        self,
        username: str,
        pw_fingerprint: str,
        client_ip: str = "",
        ttl_seconds: int = 43200,
    ) -> str:
        """Create a cryptographically random session token; persist only its SHA-256 hash."""
        raw_token = secrets.token_urlsafe(32)
        token_hash = self._hash_token(raw_token)
        now_ts = datetime.now(timezone.utc).timestamp()
        exp_ts = now_ts + max(300, ttl_seconds)
        with self._connect() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE expires_at <= ?", (now_ts,))
            conn.execute(
                """
                INSERT INTO auth_sessions (token_hash, username, pw_fingerprint, client_ip, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (token_hash, username, pw_fingerprint, client_ip, now_ts, exp_ts),
            )
        return raw_token

    def verify_auth_session(self, raw_token: str, expected_pw_fingerprint: str) -> dict[str, Any] | None:
        if not raw_token or len(raw_token) < 16:
            return None
        token_hash = self._hash_token(raw_token)
        now_ts = datetime.now(timezone.utc).timestamp()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT token_hash, username, pw_fingerprint, expires_at FROM auth_sessions WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if not row:
                return None
            if float(row["expires_at"]) <= now_ts or not secrets.compare_digest(
                str(row["pw_fingerprint"]), expected_pw_fingerprint
            ):
                conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))
                return None
        return {"username": str(row["username"]), "expires_at": float(row["expires_at"])}

    def revoke_auth_session(self, raw_token: str) -> None:
        if not raw_token:
            return
        token_hash = self._hash_token(raw_token)
        with self._connect() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))

    def revoke_all_auth_sessions(self) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM auth_sessions")

    def list_alerts(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM alerts ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._format_alert(r) for r in rows]

    def acknowledge_alert(self, alert_id: str) -> dict[str, Any]:
        with self._connect() as conn:
            conn.execute("UPDATE alerts SET acknowledged = 1 WHERE alert_id = ?", (alert_id,))
            row = conn.execute("SELECT * FROM alerts WHERE alert_id = ?", (alert_id,)).fetchone()
        if not row:
            raise KeyError(f"Alert {alert_id} not found")
        return self._format_alert(row)

    def resolve_alert(self, alert_id: str) -> dict[str, Any]:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE alerts SET acknowledged = 1, resolved = 1, resolved_at = ? WHERE alert_id = ?",
                (now, alert_id),
            )
            row = conn.execute("SELECT * FROM alerts WHERE alert_id = ?", (alert_id,)).fetchone()
        if not row:
            raise KeyError(f"Alert {alert_id} not found")
        return self._format_alert(row)

    def save_flatten_report(self, report: dict[str, Any]) -> dict[str, Any]:
        now = _utc_now_iso()
        payload = {**report, "saved_at": now}
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES ('last_flatten_report', ?, ?)",
                (json.dumps(payload, ensure_ascii=False, default=str), now),
            )
        return payload

    def get_last_flatten_report(self) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value_json FROM app_kv WHERE key = 'last_flatten_report'").fetchone()
        if not row:
            return None
        return json.loads(row["value_json"])

    @staticmethod
    def _format_alert(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["detail"] = json.loads(d.pop("detail_json", "{}"))
        d["delivered_channels"] = json.loads(d.get("delivered_channels", "[]"))
        d["resolved"] = int(d.get("resolved") or 0)
        return d
