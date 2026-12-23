"""P1-1 (T31 / T32) & P1-2 (T36 / T37) Verification Suite:
- Unknown/timeout order state CANNOT be bypassed by swapping to a fresh intent_id (both OMS & PreTradeRiskGate!)
- Same-intent retry after timeout raises IntentFrozenError (0 extra exchange sends)
- Restart recovery (`recover_frozen_intents`) queries original clOrdId and cleanly unfreezes once confirmed
- Partial-fill cumulative receipts (2 -> 5 -> duplicate 5 -> late 2) + post-fill protection shortfall freeze
- Fixed-interval factor separation study (`run_separated_factor_study`) isolating version, pool, and cost effects
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from quant_system.backtest.v3_repro import run_separated_factor_study
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.execution.event_ledger import IntentFrozenError
from quant_system.execution.okx_adapter import OKXCredentials, OrderAck
from quant_system.execution.oms import OrderManagementSystem
from quant_system.live.ledger import PortfolioLedger
from quant_system.risk.pre_trade import PreTradeRiskGate


class _TimeoutThenFillAdapter:
    """Stub exchange adapter simulating network timeout on first send, then confirmed fill on query."""

    def __init__(self, *, cover_full_protection: bool = True) -> None:
        self.creds = OKXCredentials(api_key="test_k", api_secret="test_s", passphrase="test_p", simulated=True)
        self.placed: list[dict] = []
        self.fail_next_send = True
        self.recovered_filled_qty = 5.0
        self.cover_full_protection = cover_full_protection
        self.open_contracts = 0.0

    def get_account_balance(self) -> dict:
        return {"connected": True, "total_eq_usd": 20000.0, "avail_eq_usd": 20000.0}

    def get_open_positions(self) -> list[dict]:
        if self.open_contracts <= 0:
            return []
        return [
            {
                "inst_id": "BTC-USDT-SWAP",
                "direction": "LONG",
                "contracts": self.open_contracts,
                "avg_px": 100.0,
                "mark_px": 100.0,
                "mark_price": 100.0,
            }
        ]

    def get_instrument_spec(self, inst_id: str) -> dict:
        return {
            "inst_id": inst_id,
            "inst_type": "SWAP",
            "ct_val": 0.01,
            "lot_sz": 0.01,
            "min_sz": 0.01,
            "tick_sz": 0.1,
            "tick_sz_str": "0.1",
            "max_lever": 15.0,
        }

    def get_ticker(self, inst_id: str) -> dict:
        return {"last": 100.0, "mark": 100.0, "bid": 99.9, "ask": 100.1}

    def get_ticker_price(self, inst_id: str) -> float:
        return 100.0

    def set_leverage(self, inst_id: str, leverage: float, mgn_mode: str = "cross") -> None:
        return None

    def place_confirmed_order(self, **kwargs) -> OrderAck:
        self.placed.append(dict(kwargs))
        if self.fail_next_send:
            self.fail_next_send = False
            raise TimeoutError("simulated gateway timeout after exchange accepted order")
        self.open_contracts += float(kwargs["size"])
        return OrderAck(
            order_id=f"ORD-{len(self.placed)}",
            cl_ord_id=kwargs["cl_ord_id"],
            inst_id=kwargs["inst_id"],
            status="SUBMITTED",
            raw={},
        )

    def get_order_detail(self, inst_id: str, ord_id=None, cl_ord_id=None) -> dict:
        return {
            "order_id": ord_id or "ORD-1",
            "cl_ord_id": cl_ord_id or "",
            "state": "filled",
            "avg_px": 100.0,
            "acc_fill_sz": self.recovered_filled_qty,
            "fee": 0.10,
        }

    def get_pending_algo_orders(self, inst_id=None) -> list[dict]:
        if self.open_contracts <= 0:
            return []
        prot_sz = self.open_contracts if self.cover_full_protection else max(1.0, self.open_contracts - 2.0)
        return [
            {
                "inst_id": "BTC-USDT-SWAP",
                "instId": "BTC-USDT-SWAP",
                "algo_id": "SL-1",
                "algoId": "SL-1",
                "size": prot_sz,
                "sz": str(prot_sz),
                "side": "sell",
                "pos_side": "net",
                "posSide": "net",
                "tdMode": "cross",
                "state": "live",
                "ord_type": "conditional",
                "ordType": "conditional",
                "reduce_only": True,
                "reduceOnly": True,
                "sl_trigger_px": 95.0,
                "slTriggerPx": "95.0",
            }
        ]


def test_p1_1_unknown_frozen_intent_cannot_be_bypassed_by_swapping_intent_id(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ledger.save_reconcile_report({"status": "MATCHED", "checked_at": now_iso, "diffs": []})

    adapter = _TimeoutThenFillAdapter(cover_full_protection=True)
    oms = OrderManagementSystem(cfg, ledger, adapter)

    # 1. First order times out in flight -> intent becomes UNKNOWN_FROZEN (exchange called ONCE)
    with pytest.raises(Exception):
        oms.submit_okx_order(
            market=Market.BTC,
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG,
            size=5.0,
            stop_loss_price=95.0,
            leverage=1.0,
            intent_id="ui_intent_timeout_1",
            verify_live_risk_and_protection=True,
        )
    assert len(adapter.placed) == 1

    # 2. Retry SAME intent_id -> frozen! ZERO extra exchange sends!
    with pytest.raises(IntentFrozenError):
        oms.submit_okx_order(
            market=Market.BTC,
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG,
            size=5.0,
            stop_loss_price=95.0,
            leverage=1.0,
            intent_id="ui_intent_timeout_1",
            verify_live_risk_and_protection=True,
        )
    assert len(adapter.placed) == 1

    # 3. Attempt to BYPASS unknown state by minting a BRAND-NEW intent_id -> HARD BLOCKED!
    with pytest.raises(IntentFrozenError):
        oms.submit_okx_order(
            market=Market.BTC,
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            direction=Direction.LONG,
            size=5.0,
            stop_loss_price=95.0,
            leverage=1.0,
            intent_id="ui_intent_bypass_NEW",
            verify_live_risk_and_protection=True,
        )
    assert len(adapter.placed) == 1

    # 4. PreTradeRiskGate independently blocks new risk on that instrument while frozen!
    gate = PreTradeRiskGate(cfg, ledger)
    g_res = gate.check_order(
        market=Market.BTC,
        inst_id="BTC-USDT-SWAP",
        symbol="BTC/USDT",
        direction=Direction.LONG,
        size=1.0,
        leverage=1.0,
        stop_loss_price=95.0,
        ref_price=100.0,
    )
    assert g_res.passed is False
    assert "UNKNOWN_FROZEN" in g_res.reason or "PENDING_RECONCILIATION" in g_res.reason

    # 5. Restart recovery queries exchange by original clOrdId and cleanly resolves the frozen intent!
    rec = oms.recover_frozen_intents()
    assert len(rec) == 1 and rec[0]["state"] == "FILLED" and rec[0]["filled_sz"] == 5.0
    assert oms.event_ledger.list_frozen_intents(inst_id="BTC-USDT-SWAP") == []


def test_p1_1_partial_fill_cumulative_dedup_and_post_fill_protection_gap_freeze(tmp_path: Path) -> None:
    cfg = load_config("config/default.yaml")
    cfg.system.data_dir = str(tmp_path / "data_store")
    ledger = PortfolioLedger(tmp_path / "data_store" / "ledger.db", cfg)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ledger.save_reconcile_report({"status": "MATCHED", "checked_at": now_iso, "diffs": []})

    # Partial protection: open_contracts=5, but SL only covers 3 -> UNDERPROTECTED must freeze auto-trading!
    adapter = _TimeoutThenFillAdapter(cover_full_protection=False)
    adapter.fail_next_send = False
    adapter.open_contracts = 5.0
    oms = OrderManagementSystem(cfg, ledger, adapter)

    # Cumulative receipt sequence: 2 -> 5 -> duplicate 5 -> late out-of-order 2 -> exact total MUST stay 5!
    env_id, acct_id = oms._account_env_id()
    for cum in (2.0, 5.0, 5.0, 2.0):
        oms.event_ledger.record_cumulative_fill_snapshot(
            environment=env_id,
            account_id=acct_id,
            market="BTC",
            symbol="BTC/USDT",
            inst_id="BTC-USDT-SWAP",
            cycle_id="CYC-PARTIAL-1",
            direction="LONG",
            side="buy",
            cum_qty=cum,
            avg_price=100.0,
            cum_fee=0.05 * cum,
            event_time_utc=now_iso,
            intent_id="intent_partial_5",
            cl_ord_id="QSIPARTIAL5",
            exchange_ord_id="ORD-PARTIAL-5",
        )
    summary = oms.event_ledger.snapshot_summary()
    assert float(summary.cycles["CYC-PARTIAL-1"]["open_qty"]) == pytest.approx(5.0)

    # Post-fill protection check on 5 contracts when SL only covers 3 -> UNDERPROTECTED & freezes new risk!
    prot = oms.verify_and_guard_post_fill_protection(
        inst_id="BTC-USDT-SWAP",
        direction=Direction.LONG,
        remaining_contracts=5.0,
        planned_stop=95.0,
        pos_side="net",
    )
    assert prot["state"] == "PROTECTION_MISSING"
    assert prot["required_contracts"] == 5.0
    assert prot["covered_contracts"] == 3.0
    assert ledger.get_okx_auto_config()["enabled"] is False


def test_p1_2_separated_factor_study_isolates_version_pool_and_cost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEPLOYMENT_COMMIT", "09548f324496")
    syn_root = tmp_path / "study_root"
    (syn_root / "config").mkdir(parents=True)
    cfg = load_config("config/default.yaml")
    (syn_root / "config" / "default.yaml").write_text(yaml.safe_dump(cfg.model_dump(mode="json")), encoding="utf-8")
    a_dir = syn_root / "data_store" / "a_share" / "1d"
    btc_dir = syn_root / "data_store" / "btc" / "1d"
    a_dir.mkdir(parents=True)
    btc_dir.mkdir(parents=True)

    dates = pd.bdate_range(end="2026-06-30", periods=320)
    t = np.arange(320, dtype=float)
    close = 100.0 + t * 0.2 + np.sin(t / 10.0) * 3.0
    df = pd.DataFrame(
        {"open": close * 0.998, "high": close * 1.01, "low": close * 0.99, "close": close, "volume": 1e6, "turnover": close * 1e6},
        index=dates,
    )
    df.to_parquet(a_dir / "000300_SH.parquet")
    for sym in cfg.markets[Market.A_SHARE].universe.all_symbols:
        df.to_parquet(a_dir / f"{sym.replace('.', '_')}.parquet")
    # Extra dynamic symbol beyond static 10 pool
    df.to_parquet(a_dir / "000049_SZ.parquet")
    df_b = pd.DataFrame(
        {"open": close * 600.0, "high": close * 606.0, "low": close * 594.0, "close": close * 600.0, "volume": 1e5, "turnover": close * 6e7},
        index=pd.date_range(end="2026-06-30", periods=320, freq="D"),
    )
    df_b.to_parquet(btc_dir / "BTC_USDT.parquet")

    out = tmp_path / "factor_out"
    res = run_separated_factor_study(
        root_dir=syn_root,
        output_dir=out,
        eval_start="2025-06-01",
        eval_end="2026-06-30",
        seed=42,
        include_dynamic_pool=True,
    )
    assert res["git_commit"] == "09548f324496"
    assert res["static_bundle_verified"] is True
    assert res["pool_effect"]["executed"] is True
    assert res["pool_effect"]["bundle_verified"] is True
    assert (out / "factor_separation.md").exists()
    assert (out / "factor_separation.json").exists()
    md_text = (out / "factor_separation.md").read_text(encoding="utf-8")
    assert "幸存者偏差" in md_text and "BTC 当前研究裁决维持暂停推进" in md_text
