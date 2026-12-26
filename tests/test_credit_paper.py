"""Actual ptrade engine and disk storage, synthetic market data only."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from quant_system._vendor.ptrade.datasource import DataSource
from quant_system.api import credit_paper as paper

BASE = "/api/credit-paper"
TODAY = datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()
NEXT = (date.fromisoformat(TODAY) + timedelta(days=1)).isoformat()


class Clock:
    day = TODAY

    @classmethod
    def now(cls, tz):
        return datetime.fromisoformat(cls.day).replace(tzinfo=tz)


class Quotes:
    stale = False

    def prepare(self, symbols):
        pass

    def trade_dates(self):
        return [TODAY, NEXT]

    def next_trade_date(self, day):
        return NEXT

    def latest_trade_date(self):
        return Clock.day

    def is_trade_date(self, day):
        return day in self.trade_dates()

    def spot(self, codes=None):
        return pd.DataFrame([self.quote("600036", TODAY)])

    def quote(self, code, day):
        return {
            "code": code,
            "name": "模拟标的",
            "last": 10,
            "prev_close": 10,
            "limit_up": 11,
            "limit_down": 9,
            "float_mv": 1e10,
            "float_shares": 1e9,
            "suspended": False,
        }

    def live_quote(self, code, require_today=True):
        return {
            "quote": self.quote(code, TODAY),
            "asof": Clock.day,
            "fetched_at": TODAY,
            "stale": self.stale,
        }

    def is_margin_target(self, code, day):
        return True

    def is_short_target(self, code, day):
        return True


@pytest.fixture
def desk(tmp_path, monkeypatch):
    monkeypatch.setattr(paper, "datetime", Clock)
    monkeypatch.setattr(Clock, "day", TODAY)
    ks = {"active": False}
    quotes = Quotes()
    monkeypatch.setattr(paper, "CreditQuotes", lambda *args, **kwargs: quotes)
    app = FastAPI()
    app.include_router(paper.build_credit_router(tmp_path, 200000, lambda: ks))
    with TestClient(app) as client:
        yield client, quotes, ks


def order(client, side, revision, **extra):
    return client.post(
        BASE + "/order",
        json=dict(side=side, revision=revision, code="600036", qty=100, **extra),
    )


@pytest.mark.parametrize("side", ["short_sell", "margin_buy", "buy"])
def test_fills_and_replay(desk, side):
    c, _, _ = desk
    assert c.get(BASE).json() == {"initialized": False, "cash": 200000}
    initial = c.post(BASE + "/init").json()
    assert c.post(BASE + "/init").status_code == 409
    assert order(c, side, initial["revision"], price=1).status_code == 422
    result = order(c, side, initial["revision"])
    assert result.status_code == 200, result.text
    state = result.json()
    assert state["orders"][0]["status"] == "filled", state["orders"][0]
    assert state["positions"][0]["long_available"] == 0
    assert order(c, side, initial["revision"]).status_code == 409
    assert c.get(BASE).json() == state
    close_side = {
        "buy": "sell",
        "short_sell": "buy_to_cover",
        "margin_buy": "repay_margin",
    }[side]
    assert state["financing_debt"] == (1000 if side == "margin_buy" else 0)
    assert state["short_market_value"] == (1000 if side == "short_sell" else 0)
    rejected = order(c, close_side, state["revision"]).json()
    assert rejected["orders"][0]["status"] == "rejected"
    Clock.day = NEXT
    settled = c.post(BASE + "/settle", json={"revision": rejected["revision"]}).json()
    assert settled["trade_date"] == NEXT
    assert (settled["interest_accrued"] > 0) == (side != "buy")
    closed = order(c, close_side, settled["revision"]).json()
    assert closed["orders"][0]["status"] == "filled", str(closed["orders"][0])
    assert closed["short_market_value"] == closed["financing_debt"] == 0


def test_guards(desk, tmp_path):
    c, quotes, ks = desk
    rev = c.post(BASE + "/init").json()["revision"]
    quotes.stale = True
    assert order(c, "buy", rev).status_code == 409
    quotes.stale = False
    ks["active"] = True
    assert order(c, "short_sell", rev).status_code == 409
    assert c.get(BASE).json()["orders"] == []
    assert (
        c.post(BASE + "/settle", json={"revision": rev}).json()["trade_date"] == TODAY
    )
    (tmp_path / "credit_paper/data/ledger.jsonl").write_text("{}\n")
    assert c.get(BASE).status_code == 409
    assert c.post(BASE + "/init").status_code == 409


def test_dashboard_protects_credit_account(tmp_path, monkeypatch):
    from quant_system.api.server import create_app

    monkeypatch.setenv("DASHBOARD_USER", "operator")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "operator-test")
    monkeypatch.setenv("DASHBOARD_READONLY_USER", "reader")
    monkeypatch.setenv("DASHBOARD_READONLY_PASSWORD", "reader-test")
    app = create_app(enable_scheduler=False, env_path=tmp_path / ".env")
    with TestClient(app) as c:
        assert c.get(BASE).status_code == 401
        assert c.get(BASE + "/automation?venue=OKX&q=BTC").status_code == 401
        assert c.post(BASE + "/init", auth=("reader", "reader-test")).status_code == 403
        operator = ("operator", "operator-test")
        assert (
            c.post(
                BASE + "/init",
                auth=operator,
                headers={"origin": "https://other.invalid"},
            ).status_code
            == 403
        )
        assert c.post(BASE + "/init", auth=operator).status_code == 200
        assert c.get(BASE, auth=operator).json()["initialized"]
        path = BASE + "/automation"
        assert not c.get(path, auth=operator).json()["enabled"]
        assert (
            c.put(
                path, json={"enabled": True}, auth=("reader", "reader-test")
            ).status_code
            == 403
        )
        assert c.put(path, json={"enabled": True}, auth=operator).json()["enabled"]
        assert not c.put(path, json={"enabled": False}, auth=operator).json()["enabled"]
        assert (tmp_path / "data_store/credit_paper/data/state.json").is_file()


def test_no_float_value_blocks_short(desk, monkeypatch):
    c, quotes, _ = desk
    rev = c.post(BASE + "/init").json()["revision"]
    monkeypatch.setattr(
        quotes, "spot", lambda codes: pd.DataFrame([{"float_mv": float("nan")}])
    )
    assert order(c, "short_sell", rev).status_code == 409
    assert c.get(BASE).json()["orders"] == []


def test_locked_lookup_uses_prewarmed_float_value(tmp_path, monkeypatch):
    cfg = paper.load_config(str(tmp_path))
    ds = paper.CreditQuotes(cfg, offline=False)

    def get_spot(self, codes):
        assert not paper.store.in_critical_section()
        return pd.DataFrame([{"float_mv": 1e10}])

    monkeypatch.setattr(DataSource, "spot", get_spot)
    ds.spot(["600036"])
    with paper.store.state_lock(cfg):
        assert ds.spot(["600036"]).iloc[0]["float_mv"] == 1e10


@pytest.fixture
def automatic(tmp_path, monkeypatch):
    from quant_system.core.config import load_config
    from quant_system.execution.credit_auto import CreditAuto
    from quant_system.live.ledger import PortfolioLedger

    cfg = load_config()
    cfg.system.data_dir = str(tmp_path)
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    ledger.set_credit_enabled(True)
    monkeypatch.setattr(Clock, "day", "2026-12-24")
    monkeypatch.setattr(
        "quant_system.live.ledger._utc_now_iso", lambda: Clock.day + "T01:31:00Z"
    )
    monkeypatch.setitem(globals(), "TODAY", Clock.day)
    monkeypatch.setitem(globals(), "NEXT", "2026-12-25")
    auto = CreditAuto(
        ledger, lambda: pd.Timestamp(Clock.day + " 09:31", tz="Asia/Shanghai")
    )
    auto.ds = Quotes()
    paper.store.save_state(auto.paper, paper.core.new_state(auto.paper), source="test")
    job = {
        "target_close_date": "2026-12-23",
        "status": "COMPLETED",
        "is_complete_coverage": True,
        "recovery_only": False,
        "trigger_type": "POST_CLOSE",
        "config_hash": cfg.config_hash(),
        "rule_version": cfg.framework.rule_version,
        "latest_attempt_id": "test",
    }
    sig = {
        "approved": True,
        "market": "A_SHARE",
        "symbol": "600036.SH",
        "direction": "LONG",
        "signal_date": "2026-12-23",
        "timeframe": "1D",
        "entry_price": 10,
        "signal_atr": 0.5,
        "stop_price": 9,
        "suggested_qty": 500,
        "conviction_tier": "MEDIUM",
        "conviction_score": 70,
        "strategy": "breakout",
        "reason": "合成突破信号",
    }
    monkeypatch.setattr(ledger, "list_scan_jobs", lambda **kw: [job])
    monkeypatch.setattr(
        ledger,
        "list_scan_symbol_results",
        lambda attempt: [
            {"status": "SIGNAL_APPROVED", "symbol": sig["symbol"], "signal": sig}
        ],
    )
    return auto, job, sig


def test_as01_automatic_roundtrip(automatic):
    auto, _job, _sig = automatic
    ledger = auto.ledger
    auto.run()
    auto.run()
    assert len(ledger.paper_records()) == 1
    assert ledger.paper_records()[0]["status"] == "filled", ledger.paper_records()[0][
        "reason"
    ]
    (p,) = ledger.list_positions("OPEN")
    assert p["quantity"] == 500 and p["plan"]["credit_order_id"]
    ledger.flag_exit(p["position_id"], "测试均线离场")
    auto.run()
    assert ledger.paper_records()[0]["status"] == "skipped"
    Clock.day = NEXT
    auto.run()
    auto.run()
    assert not ledger.list_positions("OPEN")
    assert [r["action"] for r in ledger.paper_records()] == ["sell", "sell", "buy"]
    assert ledger.paper_records()[0]["detail"]["exit_reason"] == "测试均线离场"
    assert len(paper.service.read_ledger_rows(auto.paper)) == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("recovery_only", True),
        ("is_complete_coverage", False),
        ("status", "DEGRADED"),
        ("trigger_type", "MANUAL"),
        ("target_close_date", "2026-12-22"),
        ("config_hash", "stale"),
    ],
)
def test_auto_skip_unsafe_scan(automatic, field, value):
    auto, job, _ = automatic
    job[field] = value
    assert auto.run() == "NO_ACTION"
    assert not auto.ledger.paper_records()


def test_auto_guards(automatic):
    auto, _, sig = automatic
    auto.ledger.set_credit_enabled(False)
    assert auto.run() == "DISABLED"
    auto.ledger.set_credit_enabled(True)
    auto.cfg.system.environment = "live"
    assert auto.run() == "DISABLED"
    auto.cfg.system.environment = "paper"
    sig["approved"] = False
    assert auto.run() == "NO_ACTION"
    sig["approved"] = True
    auto.ledger.set_kill_switch(True, "test")
    auto.run()
    assert auto.ledger.paper_records()[0]["status"] == "skipped"
    assert not paper.service.read_ledger_rows(auto.paper)


def test_uncertain_storage_never_reissues(automatic, monkeypatch):
    auto, _, _ = automatic

    def fail(*args, **kwargs):
        raise OSError("synthetic write loss")

    monkeypatch.setattr(auto.ledger, "open_manual_position", fail)
    with pytest.raises(OSError):
        auto.run()
    with pytest.raises(RuntimeError, match="禁止重发"):
        auto.run()
    assert auto.ledger.credit_in_doubt()
    assert len(paper.service.read_ledger_rows(auto.paper)) == 1


def test_okx_demo_audit_and_no_recovery(automatic, monkeypatch):
    from types import SimpleNamespace

    from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader

    auto, _, _ = automatic
    trader = OKXDemoAutoTrader(
        auto.cfg,
        None,
        auto.ledger,
        None,
        SimpleNamespace(creds=SimpleNamespace(simulated=True)),
    )
    result = {
        "status": "EXECUTED_OK",
        "orders_sent": 1,
        "actions": [
            {
                "action": "AUTO_ENTRY_OCO",
                "inst_id": "BTC-USDT-SWAP",
                "status": "FILLED",
                "cl_ord_id": "test-cl-1",
                "size": 2,
            }
        ],
    }
    monkeypatch.setattr(trader, "_run_cycle", lambda *args: result)
    assert trader.run_cycle({"recovery_only": True})["orders_sent"] == 0
    assert not auto.ledger.paper_records()
    trader.run_cycle({"recovery_only": False})
    (event,) = auto.ledger.paper_records()
    assert event["venue"] == "OKX" and event["detail"]["cl_ord_id"] == "test-cl-1"


def test_auto_no_chasing(automatic):
    auto, _, sig = automatic
    sig["entry_price"] = 9.5
    auto.run()
    assert auto.ledger.paper_records()[0]["reason"] == "超过策略追价上限"
    assert not paper.service.read_ledger_rows(auto.paper)


def test_auto_breakeven(automatic):
    auto, _, _ = automatic
    auto.run()
    (p,) = auto.ledger.list_positions("OPEN")
    scan = {
        "persisted_jobs": {
            "A_SHARE": {"status": "COMPLETED", "is_complete_coverage": True}
        },
        "position_monitors": [
            {
                **p,
                "status_flags": ["BREAKEVEN_READY"],
                "suggested_breakeven_stop": 10.1,
                "mark_price": 14,
            }
        ],
    }
    auto.protect(dict(scan, recovery_only=True))
    assert auto.ledger.get_position(p["position_id"])["current_stop_price"] == 9
    auto.protect(scan)
    assert auto.ledger.get_position(p["position_id"])["current_stop_price"] == 10.1


def test_session_quotes_freshness_and_stream(automatic, monkeypatch):
    from types import SimpleNamespace

    import requests

    from quant_system._vendor.ptrade.datasource import DataUnavailable
    from quant_system.execution.credit_quotes import SessionQuotes

    auto, _, _ = automatic
    fields = ["模拟", "10", "10", "10", "10", "10", "10", "10", "10000"] + ["0"] * 21
    line = (
        'var hq_str_sh600036="'
        + ",".join(fields + [Clock.day, "09:30:55", "00"])
        + '";'
    )

    def fetch(url, **kwargs):
        assert not paper.store.in_critical_section()
        assert url.endswith("sh600036")
        return SimpleNamespace(
            content=line.encode("gbk"), raise_for_status=lambda: None
        )

    monkeypatch.setattr(requests, "get", fetch)
    auto.ds = SessionQuotes(auto.paper, auto.clock)
    auto.run()
    (event,) = auto.ledger.paper_records()
    assert event["status"] == "filled"
    assert event["detail"]["order"]["price_fetched_at"].endswith("09:30:55+08:00")
    auto.ds.clock = lambda: pd.Timestamp(Clock.day + " 09:32", tz="Asia/Shanghai")
    with pytest.raises(DataUnavailable):
        auto.ds.live_quote("600036")
    with pytest.raises(DataUnavailable):
        auto.ds.live_quote("000001")
