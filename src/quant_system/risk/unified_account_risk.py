"""Unified Per-Market Sub-Account Halt & Shared-Margin Account Risk Evaluator (F30 / T31 / T32 / T35).

Single deterministic risk decision function shared identically across:
- Backtest / Shared Decision Kernel (`decide_bar_portfolio`)
- Live Signal Scanner (`LiveSignalScanner`)
- Pre-Trade Order Gate (`PreTradeRiskGate`, covering manual API + OMS + Auto-Trader)
- OKX Account Risk Check (`exchange.check_account` & `OKXDemoAutoTrader`)

Explicitly separates:
1. Per-market sub-account drawdown halt (`MARKET_RISK_HALT`) — halts ONLY the market whose own sub-account
   breaches `drawdown_halt_pct` when `per_market_independent_sizing=True`.
2. Shared OKX margin account constraints (`SHARED_OKX_MARGIN`) — honestly reports that OKX markets share one
   OKX margin pool unless distinct sub-account credentials are configured, enforcing:
   - Account-level total OKX equity drawdown halt (`OKX_ACCOUNT_RISK_HALT`)
   - Shared OKX account total open-risk cap (`SHARED_OKX_ACCOUNT_RISK_CAP`)
   - Shared OKX free-margin floor (`SHARED_MARGIN_INSUFFICIENT`)
3. Portfolio-wide drawdown halt (`PORTFOLIO_RISK_HALT`) when `per_market_independent_sizing=False` or when an
   explicit `account_halt_drawdown_pct` global stop is configured.
4. Risk-reducing actions (`REDUCE`, `EMERGENCY_FLATTEN`, `EMERGENCY_FLATTEN_MARKET`) — NEVER blocked by
   drawdown halts, safe mode, kill switch, or low free margin.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from quant_system.core.config import AppConfig
from quant_system.core.models import Market, is_okx_swap_market


@dataclass(frozen=True)
class UnifiedRiskVerdict:
    allowed: bool
    action: str
    market: str
    block_code: str
    block_reason: str
    scope: str  # NONE | MARKET | SHARED_OKX_ACCOUNT | PORTFOLIO | SYSTEM
    margin_isolation_mode: str  # SHARED_OKX_MARGIN | ISOLATED_SUBACCOUNTS | SINGLE_OKX_MARKET | LOCAL_CASH_LEDGER
    dd_throttle_mult: float
    allow_heavy: bool
    require_high_conviction_only: bool


def detect_okx_margin_isolation_mode(
    config: AppConfig,
    *,
    subaccount_keys_by_market: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Honestly disclose whether OKX swap markets have isolated sub-accounts or share one OKX margin pool."""
    enabled_okx = sorted(
        m.value
        for m, mc in config.markets.items()
        if mc.enabled and is_okx_swap_market(m)
    )
    independent_cash = sorted(
        m.value
        for m, mc in config.markets.items()
        if mc.enabled and not is_okx_swap_market(m)
    )
    distinct_verified = False
    if len(enabled_okx) <= 1:
        mode = "SINGLE_OKX_MARKET" if len(enabled_okx) == 1 else "NO_OKX_MARKET"
        distinct_verified = True
    else:
        keys = {
            m: str((subaccount_keys_by_market or {}).get(m) or "").strip()
            for m in enabled_okx
        }
        if all(keys.values()) and len(set(keys.values())) == len(enabled_okx):
            mode = "ISOLATED_SUBACCOUNTS"
            distinct_verified = True
        else:
            mode = "SHARED_OKX_MARGIN"
            distinct_verified = False

    fw = config.framework
    eff_shared_cap = (
        min(fw.max_portfolio_risk_pct, fw.shared_okx_account_max_risk_pct)
        if mode == "SHARED_OKX_MARGIN"
        else fw.max_portfolio_risk_pct
    )
    return {
        "mode": mode,
        "real_exchange_margin_isolated": distinct_verified,
        "subaccount_sizing_independent": bool(fw.per_market_independent_sizing),
        "shared_margin_markets": enabled_okx if mode == "SHARED_OKX_MARGIN" else [],
        "enabled_okx_markets": enabled_okx,
        "independent_cash_markets": independent_cash,
        "shared_okx_account_risk_cap_pct": round(eff_shared_cap, 4),
        "shared_okx_min_free_margin_pct": round(fw.shared_okx_min_free_margin_pct, 4),
    }


def evaluate_unified_account_and_market_risk(
    *,
    config: AppConfig,
    market: Market,
    action: str = "OPEN",  # OPEN | ADD_ON | REDUCE | EMERGENCY_FLATTEN | EMERGENCY_FLATTEN_MARKET
    market_dd_ratio: float = 0.0,
    global_dd_ratio: float = 0.0,
    okx_account_dd_ratio: float | None = None,
    market_halt_active: bool = False,
    market_halt_reason: str = "",
    account_kill_switch_active: bool = False,
    account_kill_switch_reason: str = "",
    safe_mode_active: bool = False,
    safe_mode_reason: str = "",
    shared_okx_equity_usd: float | None = None,
    shared_okx_free_margin_usd: float | None = None,
    shared_okx_open_risk_usd: float = 0.0,
    added_risk_usd: float = 0.0,
    subaccount_keys_by_market: dict[str, str] | None = None,
) -> UnifiedRiskVerdict:
    """Evaluate per-market drawdown, portfolio/account drawdown, and shared OKX margin constraints."""
    fw = config.framework
    act = action.upper()
    iso = detect_okx_margin_isolation_mode(config, subaccount_keys_by_market=subaccount_keys_by_market)
    m_iso_mode = "LOCAL_CASH_LEDGER" if not is_okx_swap_market(market) else str(iso["mode"])

    eff_dd = market_dd_ratio if fw.per_market_dd_throttle else global_dd_ratio
    dd_mult = 1.0
    allow_heavy = True
    require_high_only = False
    if fw.enable_tiered_dd_throttle:
        if eff_dd >= fw.dd_tier2_pct:
            dd_mult = fw.dd_tier2_mult
            allow_heavy = False
            require_high_only = bool(fw.enable_conviction_sizing)
        elif eff_dd >= fw.dd_tier1_pct:
            dd_mult = fw.dd_tier1_mult
            allow_heavy = False

    # Risk-reducing actions MUST NEVER be blocked by safe mode, kill switch, drawdown halts, or low free margin
    if act in {"REDUCE", "EMERGENCY_FLATTEN", "EMERGENCY_FLATTEN_MARKET"}:
        return UnifiedRiskVerdict(
            allowed=True,
            action=act,
            market=market.value,
            block_code="",
            block_reason="",
            scope="NONE",
            margin_isolation_mode=m_iso_mode,
            dd_throttle_mult=dd_mult,
            allow_heavy=False,
            require_high_conviction_only=False,
        )

    # 1. System migration safe mode
    if safe_mode_active:
        return UnifiedRiskVerdict(
            allowed=False,
            action=act,
            market=market.value,
            block_code="SAFE_MODE_VERSION_MISMATCH",
            block_reason=safe_mode_reason or "安全模式拦截 (SAFE_MODE_VERSION_MISMATCH): 请先完成对账并确认版本迁移",
            scope="SYSTEM",
            margin_isolation_mode=m_iso_mode,
            dd_throttle_mult=0.0,
            allow_heavy=False,
            require_high_conviction_only=False,
        )

    # 2. Global / Account kill switch
    if account_kill_switch_active:
        return UnifiedRiskVerdict(
            allowed=False,
            action=act,
            market=market.value,
            block_code="KILL_SWITCH_OR_RISK_HALT",
            block_reason=account_kill_switch_reason or "全局急停开关已开启，禁止新增风险",
            scope="PORTFOLIO",
            margin_isolation_mode=m_iso_mode,
            dd_throttle_mult=0.0,
            allow_heavy=False,
            require_high_conviction_only=False,
        )

    halt_pct = fw.tony_account_halt_drawdown_pct if fw.tony_canonical_mode else fw.drawdown_halt_pct
    acct_halt_pct = fw.effective_account_halt_pct()

    # 3. Per-market sub-account halt vs portfolio halt
    if fw.per_market_independent_sizing:
        if market_halt_active or market_dd_ratio >= halt_pct:
            rsn = market_halt_reason or (
                f"{market.value} 独立子账户回撤达到熔断线 ({market_dd_ratio * 100:.2f}% >= {halt_pct * 100:.0f}%)，仅暂停该市场新增风险"
            )
            return UnifiedRiskVerdict(
                allowed=False,
                action=act,
                market=market.value,
                block_code="MARKET_RISK_HALT",
                block_reason=rsn,
                scope="MARKET",
                margin_isolation_mode=m_iso_mode,
                dd_throttle_mult=0.0,
                allow_heavy=False,
                require_high_conviction_only=False,
            )
        if fw.account_halt_drawdown_pct > 0 and global_dd_ratio >= fw.account_halt_drawdown_pct:
            return UnifiedRiskVerdict(
                allowed=False,
                action=act,
                market=market.value,
                block_code="PORTFOLIO_RISK_HALT",
                block_reason=f"组合级账户总回撤达到急停线 ({global_dd_ratio * 100:.2f}% >= {fw.account_halt_drawdown_pct * 100:.0f}%)",
                scope="PORTFOLIO",
                margin_isolation_mode=m_iso_mode,
                dd_throttle_mult=0.0,
                allow_heavy=False,
                require_high_conviction_only=False,
            )
    else:
        if market_halt_active:
            return UnifiedRiskVerdict(
                allowed=False,
                action=act,
                market=market.value,
                block_code="MARKET_RISK_HALT",
                block_reason=market_halt_reason or f"{market.value} 单市场熔断已开启",
                scope="MARKET",
                margin_isolation_mode=m_iso_mode,
                dd_throttle_mult=0.0,
                allow_heavy=False,
                require_high_conviction_only=False,
            )
        if global_dd_ratio >= halt_pct or market_dd_ratio >= halt_pct:
            return UnifiedRiskVerdict(
                allowed=False,
                action=act,
                market=market.value,
                block_code="PORTFOLIO_RISK_HALT",
                block_reason=f"组合回撤达到暂停线 ({max(global_dd_ratio, market_dd_ratio) * 100:.2f}% >= {halt_pct * 100:.0f}%)",
                scope="PORTFOLIO",
                margin_isolation_mode=m_iso_mode,
                dd_throttle_mult=0.0,
                allow_heavy=False,
                require_high_conviction_only=False,
            )

    # 4. Shared OKX account drawdown, total shared account risk cap & free-margin floor
    if is_okx_swap_market(market):
        if okx_account_dd_ratio is not None and okx_account_dd_ratio >= acct_halt_pct:
            return UnifiedRiskVerdict(
                allowed=False,
                action=act,
                market=market.value,
                block_code="OKX_ACCOUNT_RISK_HALT",
                block_reason=f"OKX 账户独立回撤达到暂停线 ({okx_account_dd_ratio * 100:.2f}% >= {acct_halt_pct * 100:.0f}%)，禁止新增风险",
                scope="SHARED_OKX_ACCOUNT",
                margin_isolation_mode=m_iso_mode,
                dd_throttle_mult=0.0,
                allow_heavy=False,
                require_high_conviction_only=False,
            )
        if shared_okx_equity_usd is not None and shared_okx_equity_usd > 0:
            eff_shared_cap_pct = float(iso["shared_okx_account_risk_cap_pct"])
            if (shared_okx_open_risk_usd + added_risk_usd) > shared_okx_equity_usd * eff_shared_cap_pct + 1e-9:
                return UnifiedRiskVerdict(
                    allowed=False,
                    action=act,
                    market=market.value,
                    block_code="SHARED_OKX_ACCOUNT_RISK_CAP",
                    block_reason=(
                        f"超过 OKX 账户累计风险上限 ({shared_okx_open_risk_usd + added_risk_usd:.2f} > "
                        f"{shared_okx_equity_usd * eff_shared_cap_pct:.2f} USD · 模式 {m_iso_mode})"
                    ),
                    scope="SHARED_OKX_ACCOUNT",
                    margin_isolation_mode=m_iso_mode,
                    dd_throttle_mult=dd_mult,
                    allow_heavy=allow_heavy,
                    require_high_conviction_only=require_high_only,
                )
            if shared_okx_free_margin_usd is not None:
                free_ratio = shared_okx_free_margin_usd / shared_okx_equity_usd
                if free_ratio < fw.shared_okx_min_free_margin_pct - 1e-9:
                    return UnifiedRiskVerdict(
                        allowed=False,
                        action=act,
                        market=market.value,
                        block_code="SHARED_MARGIN_INSUFFICIENT",
                        block_reason=(
                            f"OKX 共享保证金可用率不足 ({free_ratio * 100:.1f}% < {fw.shared_okx_min_free_margin_pct * 100:.0f}%)，禁止新增风险"
                        ),
                        scope="SHARED_OKX_ACCOUNT",
                        margin_isolation_mode=m_iso_mode,
                        dd_throttle_mult=dd_mult,
                        allow_heavy=False,
                        require_high_conviction_only=require_high_only,
                    )

    return UnifiedRiskVerdict(
        allowed=True,
        action=act,
        market=market.value,
        block_code="",
        block_reason="",
        scope="NONE",
        margin_isolation_mode=m_iso_mode,
        dd_throttle_mult=dd_mult,
        allow_heavy=allow_heavy,
        require_high_conviction_only=require_high_only,
    )
