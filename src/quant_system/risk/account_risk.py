"""Post-Fill Protection Verification, Unified Risk Decision Matrix & Account Cashflow Continuity (T05).

Separates:
- Protection status: PROTECTED_OK / PROTECTION_MISSING / PROTECTION_OVER / PROTECTION_STALE / PROTECTION_UNAVAILABLE
- Risk-increasing actions (OPEN / ADD_ON) vs risk-reducing actions (REDUCE / EMERGENCY_FLATTEN)
- Account identity + API key version + deposit/withdrawal cashflow vs strategy PnL
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
import hashlib
import json
from typing import Any
import uuid

from quant_system.execution.protection import positive, protected_contracts
from quant_system.live.ledger import PortfolioLedger


class ProtectionState(str, Enum):
    PROTECTED_OK = "PROTECTED_OK"
    PROTECTION_MISSING = "PROTECTION_MISSING"
    PROTECTION_OVER = "PROTECTION_OVER"
    PROTECTION_STALE = "PROTECTION_STALE"
    PROTECTION_UNAVAILABLE = "PROTECTION_UNAVAILABLE"


@dataclass(frozen=True)
class ProtectionAuditResult:
    state: ProtectionState
    inst_id: str
    direction: str
    required_contracts: Decimal
    covered_contracts: Decimal
    raw_active_contracts: Decimal
    age_seconds: float | None
    detail: str


@dataclass(frozen=True)
class RiskMatrixDecision:
    allowed: bool
    action: str  # OPEN | ADD_ON | REDUCE | EMERGENCY_FLATTEN
    added_exposure_allowed: bool
    blocking_reasons: list[str]
    readonly_monitoring_active: bool = True


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        s = str(ts).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def verify_post_fill_protection(
    *,
    position: dict[str, Any],
    orders: list[dict[str, Any]] | None,
    planned_stop: float,
    checked_at_utc: str | None = None,
    now_utc: datetime | None = None,
    max_age_seconds: float = 300.0,
    query_failed: bool = False,
) -> ProtectionAuditResult:
    """Inspect active protective orders after initial fill, pyramid add-on, or partial exit.

    Explicitly separates missing, over-protected (excess closing size), stale (>5 min), and unavailable.
    Deduplicates mutually exclusive OCO / conditional orders by algoId.
    """
    inst_id = str(position.get("inst_id", ""))
    direction = str(position.get("direction", "LONG")).upper()
    required = positive(position.get("contracts", position.get("quantity", 0)))

    if query_failed or orders is None:
        return ProtectionAuditResult(
            state=ProtectionState.PROTECTION_UNAVAILABLE,
            inst_id=inst_id,
            direction=direction,
            required_contracts=required,
            covered_contracts=Decimal(0),
            raw_active_contracts=Decimal(0),
            age_seconds=None,
            detail="无法查询交易所保护单（网络或接口异常）",
        )

    now_dt = now_utc or datetime.now(timezone.utc)
    age_sec: float | None = None
    if checked_at_utc:
        chk_dt = _parse_iso(checked_at_utc)
        if chk_dt is not None:
            age_sec = (now_dt - chk_dt).total_seconds()
            if age_sec > max_age_seconds or age_sec < -30:
                return ProtectionAuditResult(
                    state=ProtectionState.PROTECTION_STALE,
                    inst_id=inst_id,
                    direction=direction,
                    required_contracts=required,
                    covered_contracts=Decimal(0),
                    raw_active_contracts=Decimal(0),
                    age_seconds=round(age_sec, 1),
                    detail=f"保护核验数据已过期 ({age_sec:.0f}s > {max_age_seconds:.0f}s)",
                )

    # Raw sum of active closing SL contracts (distinct algoIds) to detect OVER-protection!
    is_long = direction == "LONG"
    close_side = "sell" if is_long else "buy"
    pos_side = position.get("pos_side", "net")
    seen: set[str] = set()
    raw_active = Decimal(0)
    for o in orders:
        oid = o.get("algoId")
        if not oid or oid in seen or o.get("instId") != inst_id:
            continue
        if o.get("side") != close_side or o.get("posSide", "net") != pos_side:
            continue
        if position.get("mgn_mode") and o.get("tdMode") != position["mgn_mode"]:
            continue
        if o.get("state") != "live" or o.get("ordType") not in {"conditional", "oco"}:
            continue
        if positive(o.get("slTriggerPx")) <= 0:
            continue
        seen.add(str(oid))
        if positive(o.get("closeFraction")) == 1:
            raw_active += required
        else:
            raw_active += positive(o.get("sz"))

    pos_norm = {**position, "contracts": required}
    covered = protected_contracts(pos_norm, orders, planned_stop)

    if required <= 0:
        if raw_active > 0:
            return ProtectionAuditResult(
                state=ProtectionState.PROTECTION_OVER,
                inst_id=inst_id,
                direction=direction,
                required_contracts=required,
                covered_contracts=Decimal(0),
                raw_active_contracts=raw_active,
                age_seconds=age_sec,
                detail=f"无持仓但存在残留保护单 {raw_active} 张（保护过量）",
            )
        return ProtectionAuditResult(
            state=ProtectionState.PROTECTED_OK,
            inst_id=inst_id,
            direction=direction,
            required_contracts=required,
            covered_contracts=Decimal(0),
            raw_active_contracts=Decimal(0),
            age_seconds=age_sec,
            detail="无在途持仓",
        )

    if covered < required:
        return ProtectionAuditResult(
            state=ProtectionState.PROTECTION_MISSING,
            inst_id=inst_id,
            direction=direction,
            required_contracts=required,
            covered_contracts=covered,
            raw_active_contracts=raw_active,
            age_seconds=age_sec,
            detail=f"有效保护不足: 已覆盖 {covered} / 需覆盖 {required} 张",
        )
    if raw_active > required:
        return ProtectionAuditResult(
            state=ProtectionState.PROTECTION_OVER,
            inst_id=inst_id,
            direction=direction,
            required_contracts=required,
            covered_contracts=covered,
            raw_active_contracts=raw_active,
            age_seconds=age_sec,
            detail=f"保护过量: 活跃止损挂单 {raw_active} 张 > 持仓 {required} 张（部分平仓后未缩减保护单）",
        )

    return ProtectionAuditResult(
        state=ProtectionState.PROTECTED_OK,
        inst_id=inst_id,
        direction=direction,
        required_contracts=required,
        covered_contracts=covered,
        raw_active_contracts=raw_active,
        age_seconds=age_sec,
        detail=f"保护完整 ({covered}/{required} 张)",
    )


def evaluate_risk_matrix(
    *,
    action: str,  # OPEN | ADD_ON | REDUCE | EMERGENCY_FLATTEN
    source: str,  # MANUAL | AUTO
    balance_confirmed: bool,
    positions_confirmed: bool,
    protection_state: ProtectionState,
    reconcile_status: str,
    safe_mode_active: bool,
    kill_switch_active: bool,
    margin_params_confirmed: bool,
    account_continuity_verified: bool = True,
    requested_qty: float = 0.0,
    open_qty: float = 0.0,
    reduce_direction_matches: bool = True,
    operator_authorized: bool = True,
) -> RiskMatrixDecision:
    """Unified manual & automated risk gate matrix (T05).

    - Risk-increasing actions (OPEN / ADD_ON) require ALL confirmations.
    - Risk-reducing actions (REDUCE / EMERGENCY_FLATTEN) are evaluated separately on authority,
      direction, and size <= open_qty, remaining usable even while safe_mode/kill_switch block new opens.
    """
    act = action.upper()
    reasons: list[str] = []

    if not operator_authorized:
        reasons.append("操作权限不足（只读或未授权角色）")

    if act in {"REDUCE", "EMERGENCY_FLATTEN"}:
        if act == "REDUCE":
            if open_qty <= 0:
                reasons.append("ZERO_POSITION_REDUCE（当前无在途持仓，禁止零仓减仓或反向开仓）")
            if not reduce_direction_matches:
                reasons.append("减仓方向与当前持仓方向不匹配")
            if requested_qty <= 0 or (open_qty > 0 and requested_qty > open_qty + 1e-9):
                reasons.append(f"减仓数量 ({requested_qty}) 超出当前持仓 ({open_qty})")
        return RiskMatrixDecision(
            allowed=len(reasons) == 0,
            action=act,
            added_exposure_allowed=False,
            blocking_reasons=reasons,
            readonly_monitoring_active=True,
        )

    # Risk-increasing actions (OPEN / ADD_ON) — identical checks for MANUAL and AUTO!
    if safe_mode_active:
        reasons.append("SAFE_MODE_ACTIVE（版本或旧仓安全锁生效）")
    if kill_switch_active:
        reasons.append("KILL_SWITCH_ACTIVE（全局禁止新开仓/加仓）")
    if not balance_confirmed:
        reasons.append("BALANCE_UNCONFIRMED（余额失联或不可确认）")
    if not positions_confirmed:
        reasons.append("POSITIONS_UNCONFIRMED（持仓不可确认）")
    if not margin_params_confirmed:
        reasons.append("MARGIN_PARAMS_UNCONFIRMED（保证金/合约规格或账户模式变化未确认）")
    if not account_continuity_verified:
        reasons.append("ACCOUNT_CONTINUITY_UNVERIFIED（换密钥或资金变动后连续性未核实）")
    if reconcile_status != "MATCHED":
        reasons.append(f"RECONCILE_NOT_MATCHED ({reconcile_status})")
    if protection_state != ProtectionState.PROTECTED_OK:
        reasons.append(f"PROTECTION_{protection_state.value}")

    return RiskMatrixDecision(
        allowed=len(reasons) == 0,
        action=act,
        added_exposure_allowed=len(reasons) == 0,
        blocking_reasons=reasons,
        readonly_monitoring_active=True,
    )


def key_version_fingerprint(api_key: str) -> str:
    return hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()[:12]


def record_account_cashflow(
    ledger: PortfolioLedger,
    *,
    environment: str,
    account_id: str,
    api_key: str,
    event_type: str,  # DEPOSIT | WITHDRAWAL | TRANSFER | KEY_ROTATION
    amount: Any,
    currency: str = "USDT",
    continuity_verified: bool = True,
    note: str = "",
) -> dict[str, Any]:
    """Record deposit/withdrawal/transfer/key-rotation separately from strategy PnL.

    If continuity_verified is False (e.g. unverified key rotation), preserves historical HWM
    and freezes new risk via a persistent continuity lock!
    """
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    cf_id = f"cf_{uuid.uuid4().hex[:14]}"
    kv = key_version_fingerprint(api_key)
    amt_dec = str(Decimal(str(amount)))
    ev = event_type.upper()

    conn = ledger._connect_immediate()
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO account_cashflows (
                cf_id, recorded_at, environment, account_id, key_version,
                event_type, amount_dec, currency, continuity_verified, note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cf_id, now, environment, account_id, kv, ev, amt_dec, currency, int(continuity_verified), note),
        )
        if not continuity_verified:
            lock_key = f"account_continuity:{environment}:{account_id}"
            conn.execute(
                "INSERT OR REPLACE INTO app_kv (key, value_json, updated_at) VALUES (?, ?, ?)",
                (
                    lock_key,
                    json.dumps(
                        {
                            "verified": False,
                            "key_version": kv,
                            "reason": note or f"{ev} 后无法证明新旧账户连续性，保留峰值历史并冻结新增风险",
                            "frozen_at": now,
                        },
                        ensure_ascii=False,
                    ),
                    now,
                ),
            )
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()

    return {
        "cf_id": cf_id,
        "recorded_at": now,
        "environment": environment,
        "account_id": account_id,
        "key_version": kv,
        "event_type": ev,
        "amount": amt_dec,
        "currency": currency,
        "continuity_verified": continuity_verified,
        "note": note,
    }


def is_account_continuity_verified(ledger: PortfolioLedger, *, environment: str, account_id: str) -> tuple[bool, str]:
    lock_key = f"account_continuity:{environment}:{account_id}"
    with ledger._connect() as conn:
        row = conn.execute("SELECT value_json FROM app_kv WHERE key = ?", (lock_key,)).fetchone()
    if not row:
        return True, ""
    data = json.loads(row["value_json"])
    return bool(data.get("verified", True)), str(data.get("reason", ""))


def compute_cashflow_adjusted_strategy_pnl(
    ledger: PortfolioLedger,
    *,
    environment: str,
    account_id: str,
    start_equity: Any,
    end_equity: Any,
) -> dict[str, str]:
    """Separate external deposits/withdrawals from genuine strategy PnL."""
    start_d = Decimal(str(start_equity))
    end_d = Decimal(str(end_equity))
    net_cf = Decimal("0")
    with ledger._connect() as conn:
        rows = conn.execute(
            """
            SELECT event_type, amount_dec FROM account_cashflows
            WHERE environment = ? AND account_id = ?
            """,
            (environment, account_id),
        ).fetchall()
    for r in rows:
        ev = str(r["event_type"]).upper()
        amt = Decimal(str(r["amount_dec"]))
        if ev == "DEPOSIT":
            net_cf += abs(amt)
        elif ev == "WITHDRAWAL":
            net_cf -= abs(amt)
        elif ev == "TRANSFER":
            net_cf += amt
    strategy_pnl = (end_d - start_d) - net_cf
    return {
        "start_equity": str(start_d),
        "end_equity": str(end_d),
        "net_external_cashflow": str(net_cf),
        "strategy_pnl": str(strategy_pnl),
    }
