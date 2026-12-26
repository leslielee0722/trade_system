"""Real scan, app, permissions, SQLite, order manager. No connections to OKX."""

import time
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from test_paper_e2e import _btc_breakout, _DemoGateway, _worker

from quant_system.api import manual_live
from quant_system.api.server import create_app
from quant_system.core.models import Market
from quant_system.execution.okx_adapter import OKXCredentials
from quant_system.execution.paper_mode import enable_paper_markets

LIVE = "/api/manual-live"
OP = ("operator", "test-operator-key")
READER = ("reader", "test-reader-key")


def bill_fixture(fill, closed, close_id, close_client, *, short=False):
    common = {
        "instId": fill["instId"],
        "instType": "SWAP",
        "ccy": "USDT",
        "mgnMode": "isolated",
        "type": "2",
        "sz": fill["fillSz"],
    }
    return [
        {
            **common,
            "billId": "101",
            "subType": "4" if short else "3",
            "ts": fill["fillTime"],
            "fillTime": fill["fillTime"],
            "ordId": fill["ordId"],
            "tradeId": fill["tradeId"],
            "clOrdId": fill["clOrdId"],
            "fee": fill["fee"],
            "px": fill["fillPx"],
            "pnl": "0",
        },
        {
            **common,
            "billId": "102",
            "type": "8",
            "subType": "173",
            "ts": closed["uTime"],
            "pnl": closed["fundingFee"],
        },
        {
            **common,
            "billId": "103",
            "subType": "6" if short else "5",
            "ts": closed["uTime"],
            "fillTime": closed["uTime"],
            "ordId": close_id,
            "tradeId": "EXIT-1",
            "clOrdId": close_client,
            "fee": closed["fee"] - float(fill["fee"]),
            "px": closed["closeAvgPx"],
            "pnl": closed["pnl"],
        },
    ]


class Exchange(_DemoGateway):
    def __init__(self, price):
        super().__init__(price, True, False)
        self.creds = OKXCredentials(
            "test-real-mode",
            "fake-only",
            "fake-only",
            simulated=False,
            td_mode="isolated",
            max_leverage=1,
        )
        self.closes = []

        self.opened_ms = None
        self.close_client = ""

    def place_confirmed_order(self, **kwargs):
        self.opened_ms = int(time.time() * 1000)
        return super().place_confirmed_order(**kwargs)

    def get_entry_fills(self, inst_id, order_id):
        o = self.placed_orders[0]
        assert o["inst_id"] == inst_id and order_id == "DEMO-1"
        return [
            {
                "instId": inst_id,
                "instType": "SWAP",
                "posSide": "net",
                "side": "buy" if o["direction"].value == "LONG" else "sell",
                "tradeId": "OPEN-1",
                "ordId": order_id,
                "clOrdId": o["cl_ord_id"],
                "fillSz": o["size"],
                "fillTime": self.opened_ms,
                "ts": self.opened_ms + 1000,
                "fillPx": self.price,
                "fee": "-0.0025",
                "feeCcy": "USDT",
            }
        ]

    def simulate_stop_execution(self, open_time):
        super().simulate_stop_execution(pd.Timestamp(self.opened_ms, unit="ms", tz="UTC"))
        fill = self.closure[0][0]
        fill.update(self.get_entry_fills(fill["instId"], fill["ordId"])[0])
        history = self.closure[1][0]
        history.update(
            cTime=self.opened_ms,
            uTime=int(time.time() * 1000),
            mgnMode="isolated",
            instType="SWAP",
            posSide="net",
            fee=-0.0049,
            fundingFee=-0.0001,
            realizedPnl=history["pnl"] - 0.005,
        )
        self.bills = bill_fixture(fill, history, "DEMO-CLOSE-2", self.close_client)

    def get_exit_bills(self, inst_id, opened_ms, closed_ms):
        assert inst_id == self.bills[0]["instId"] and opened_ms == self.opened_ms
        return self.bills

    def get_order_detail(self, inst_id, ord_id=None, cl_ord_id=None):
        o = self.placed_orders[0]
        closing = bool(self.close_client and self.close_client == cl_ord_id)
        if closing:
            done = bool(self.closure and self.closure[1])
            detail = {
                "order_id": "DEMO-CLOSE-2",
                "cl_ord_id": cl_ord_id,
                "state": "filled" if done else "live",
                "avg_px": self.closure[1][0]["closeAvgPx"] if done else 0,
                "fee": 0.0024 if done else 0,
                "acc_fill_sz": o["size"] if done else 0,
            }
        else:
            detail = super().get_order_detail(inst_id, ord_id, cl_ord_id)
            detail["fee"] = 0.0025 if detail["state"] == "filled" else 0
        detail["raw"] = {
            "instId": inst_id,
            "clOrdId": cl_ord_id,
            "ordId": detail["order_id"],
            "tdMode": "isolated",
            "posSide": "net",
            "side": "buy" if (o["direction"].value == "LONG") != closing else "sell",
            "ordType": "market" if closing else "fok",
            "reduceOnly": closing,
            "px": "" if closing else o["limit_price"],
            "sz": o["size"],
            "avgPx": detail["avg_px"],
            "accFillSz": detail["acc_fill_sz"],
            "fee": -detail["fee"],
            "feeCcy": "USDT",
            "state": detail["state"],
        }
        return detail

    def live_entry_terms(self, inst_id, direction, limit):
        return {"max_contracts": 1500.0, "taker_cost": 0.0005}

    def get_live_account(self):
        return {
            "account": "fixture-account",
            "mode": "net_mode",
            "level": "2",
            "role": "0",
            "auto_loan": False,
            "permission": "read_only,trade",
        }

    def all_pending_algos(self, inst_id=None):
        return self.get_pending_algo_orders(inst_id)

    def get_pending_algo_orders(self, inst_id=None, ord_type="conditional"):
        if not self.fill_ready:
            return []
        return [
            {
                **r,
                "slTriggerPxType": "mark",
                "slOrdPx": "-1",
                "algoClOrdId": "SL" + self.placed_orders[0]["cl_ord_id"][:30],
            }
            for r in super().get_pending_algo_orders(inst_id, ord_type)
        ]

    def get_open_positions(self):
        return [
            {
                **p,
                "leverage": 1,
                "venue_position_id": "POS-FIXTURE-1",
                "opened_at_ms": str(self.opened_ms),
            }
            for p in super().get_open_positions()
        ]

    def get_mark_quote(self, inst_id):
        return {"price": self.price, "ts": int(time.time() * 1000)}

    def get_account_balance(self):
        return {
            **super().get_account_balance(),
            "details": [
                {
                    "ccy": "USDT",
                    "avail_bal": 15000,
                    "eq_usd": 20000.0,
                    "eq": 20000.0,
                    "cash_bal": 20000,
                    "liability": 0,
                    "borrow_frozen": 0,
                    "strategy_equity": 0,
                }
            ],
        }

    def get_pending_orders(self, inst_id=None):
        return []

    def get_orderbook_top(self, inst_id, depth=5):
        return {
            **super().get_orderbook_top(inst_id, depth),
            "asks": [(self.price, 10)],
            "bids": [(self.price - 5, 10)],
            "ts": int(time.time() * 1000),
        }

    def get_instrument_spec(self, inst_id):
        return {
            **super().get_instrument_spec(inst_id),
            "tick_sz_str": "0.01",
            "inst_id": inst_id,
            "state": "live",
            "inst_type": "SWAP",
            "ct_type": "linear",
            "settle_ccy": "USDT",
            "ct_val_ccy": inst_id.split("-")[0],
            "ct_mult": "1",
            "category": "1" if inst_id.startswith("BTC-") else "4" if inst_id.startswith("XAU-") else "3",
            "max_market": "10000",
            "max_stop": "10000",
            "max_limit": "10000",
        }

    def close_okx_position(self, inst_id, **kwargs):
        self.closes.append(inst_id)
        self.close_client = kwargs["client_id"]
        return {"data": [{"instId": inst_id, "ordId": "DEMO-CLOSE-2"}]}


@pytest.fixture
def unmonitored_desk(tmp_path, monkeypatch):
    worker, _scan, signal, _now = _btc_breakout(tmp_path)
    fake = Exchange(signal["entry_price"])
    env = tmp_path / ".env"
    env.write_text(
        "OKX_LIVE_API_KEY=test-real-mode\nOKX_LIVE_API_SECRET=fake-only\nOKX_LIVE_PASSPHRASE=fake-only\n"
    )
    for name, val in zip(
        (
            "DASHBOARD_USER",
            "DASHBOARD_PASSWORD",
            "DASHBOARD_READONLY_USER",
            "DASHBOARD_READONLY_PASSWORD",
        ),
        OP + READER,
    ):
        monkeypatch.setenv(name, val)

    def factory(creds):
        assert creds == fake.creds
        return fake

    original = manual_live.build_live_router
    monkeypatch.setattr(
        manual_live,
        "build_live_router",
        lambda *a: original(*a, adapter_factory=factory),
    )
    app = create_app(tmp_path / "paper.json", enable_scheduler=False, env_path=env)
    with TestClient(app, base_url="https://testserver") as c:
        yield c, worker, fake, app


@pytest.fixture
def desk(unmonitored_desk):
    from quant_system.execution.live_supervision import watch_live_account

    c, worker, fake, app = unmonitored_desk
    assert (
        watch_live_account(worker.ledger, worker.env_store, adapter_factory=lambda _: fake)["status"]
        == "MATCHED"
    )
    return c, worker, fake, app


def selection(c):
    info = c.get(LIVE, auth=OP)
    assert info.status_code == 200, info.text
    (s,) = info.json()["signals"]
    return {
        "action": "OPEN",
        **{k: s[k] for k in ("market", "symbol", "direction", "attempt_id")},
    }


def preview(c, body):
    response = c.post(LIVE + "/preview", json=body, auth=OP)
    assert response.status_code == 200, response.text
    return {"ticket": response.json()["ticket"], "confirmation": "确认实盘下单"}


def test_open_and_close_each_require_a_new_confirmation(desk):
    c, worker, fake, _ = desk
    body = selection(c)
    assert not fake.placed_orders
    assert c.get(LIVE).status_code == 401
    assert c.post(LIVE + "/preview", auth=READER, json=body).status_code == 403
    assert c.post(LIVE + "/preview", auth=OP, json={**body, "market": "A_SHARE"}).status_code == 422
    assert c.post(LIVE + "/preview", auth=OP, json={**body, "size": 100000}).status_code == 409
    approval = preview(c, body)
    assert c.post(LIVE + "/confirm", auth=OP, json={"ticket": approval["ticket"]}).status_code == 422
    assert c.post(LIVE + "/confirm", auth=OP, json={**approval, "size": 10}).status_code == 422
    assert c.post(LIVE + "/confirm", auth=READER, json=approval).status_code == 403
    assert not fake.placed_orders
    response = c.post(LIVE + "/confirm", auth=OP, json=approval)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "FILLED", response.text
    assert response.json()["protection"]["state"] == "PROTECTED_OK"
    assert c.post(LIVE + "/confirm", auth=OP, json=approval).status_code == 409
    assert len(fake.placed_orders) == 1
    assert fake.placed_orders[0]["order_type"] == "fok"
    assert fake.placed_orders[0]["leverage"] == 1
    assert not worker.ledger.list_oms_orders() and not worker.ledger.list_positions("OPEN")
    info = c.get(LIVE, auth=OP).json()
    assert info["orders"][0]["simulated"] == 0 and len(info["positions"]) == 1
    close = preview(c, {**body, "action": "CLOSE"})
    other_close = preview(c, {**body, "action": "CLOSE"})
    assert not fake.closes
    reply = c.post(LIVE + "/confirm", auth=OP, json=close)
    assert reply.status_code == 200, reply.text
    assert reply.json()["status"] == "REDUCE_SUBMITTED"
    assert c.post(LIVE + "/confirm", auth=OP, json=close).status_code == 409
    assert c.post(LIVE + "/confirm", auth=OP, json=other_close).status_code == 409
    assert fake.closes == ["BTC-USDT-SWAP"]
    fake.closure = ([], [])
    assert c.post(LIVE + "/reconcile", auth=OP).json()["status"] == "MISMATCH"
    incomplete = c.get(LIVE, auth=OP).json()
    assert incomplete["positions"] and not incomplete["closures"]
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1))
    for _ in range(2):
        assert c.post(LIVE + "/reconcile", auth=OP).json()["status"] == "MATCHED"
        reconciled = c.get(LIVE, auth=OP).json()
        assert not reconciled["positions"] and not reconciled["signals"]
        assert [x["state"] for x in reconciled["confirmations"]].count("CLOSED") == 1
        (closed,) = reconciled["closures"]
        assert closed["realized_pnl"] == pytest.approx(fake.closure[1][0]["realizedPnl"])
    assert not worker.ledger.list_positions("CLOSED")
    assert c.post(LIVE + "/preview", auth=OP, json=body).status_code == 409


@pytest.mark.parametrize("change", ["freeze", "expired", "price", "signal", "account", "old_quote"])
def test_invalidated_preview_never_submits(desk, change, monkeypatch):
    c, worker, fake, _ = desk
    body = selection(c)
    approval = preview(c, body)
    if change == "freeze":
        worker.ledger.set_kill_switch(True, "test")
    elif change == "expired":
        now = time.time()
        monkeypatch.setattr(time, "time", lambda: now + 65)
    elif change == "price":
        fake.price *= 1.03
    elif change == "old_quote":
        old = {
            **fake.get_orderbook_top("BTC-USDT-SWAP"),
            "ts": int((time.time() - 60) * 1000),
        }
        monkeypatch.setattr(fake, "get_orderbook_top", lambda *_, **kw: old)
    elif change == "account":
        worker.env_store.env_path.write_text("")
    else:
        monkeypatch.setattr(manual_live, "candidates", lambda _: [])
    assert c.post(LIVE + "/confirm", auth=OP, json=approval).status_code == 409
    assert not fake.placed_orders


def test_all_simulated_markets_default_and_pause(tmp_path):
    worker, _ = _worker(tmp_path, Market.A_SHARE)
    for m in worker.cfg.markets.values():
        m.enabled = True
    creds = OKXCredentials("demo", "fake", "fake", simulated=True)
    state = enable_paper_markets(worker.ledger, creds)
    assert state["credit"] and state["okx"]
    assert set(worker.ledger.get_okx_auto_config()["allowed_markets"]) == {
        "BTC",
        "US_STOCK",
        "COMMODITY",
    }
    assert (Path(worker.cfg.system.data_dir) / "credit_paper/data/state.json").is_file()
    worker.ledger.save_okx_auto_config({"allowed_markets": ["BTC"], "max_daily_orders": 2})
    enable_paper_markets(worker.ledger, creds)
    updated = worker.ledger.get_okx_auto_config()
    assert set(updated["allowed_markets"]) == {"BTC", "US_STOCK", "COMMODITY"}
    assert updated["max_daily_orders"] == 2
    worker.ledger.set_credit_enabled(False)
    worker.ledger.save_okx_auto_config({"enabled": False})
    paused = enable_paper_markets(worker.ledger, creds)
    assert not paused["credit"] and not paused["okx"]
    resumed = enable_paper_markets(worker.ledger, creds, resume=True)
    assert resumed["credit"] and resumed["okx"]
    worker.ledger.set_kill_switch(True, "test")
    with pytest.raises(ValueError):
        enable_paper_markets(worker.ledger, creds, resume=True)


def test_canceled_ticket_cannot_be_used_and_cannot_cancel_a_sent_order(desk):
    c, _, fake, _ = desk
    body = selection(c)
    approval = preview(c, body)
    cancel = {"ticket": approval["ticket"]}
    assert c.post(LIVE + "/cancel", auth=READER, json=cancel).status_code == 403
    assert c.post(LIVE + "/cancel", auth=OP, json=cancel).status_code == 200
    assert c.post(LIVE + "/confirm", auth=OP, json=approval).status_code == 409
    assert not fake.placed_orders
    fresh = preview(c, body)
    assert c.post(LIVE + "/confirm", auth=OP, json=fresh).status_code == 200
    assert c.post(LIVE + "/cancel", auth=OP, json={"ticket": fresh["ticket"]}).status_code == 409
    assert len(fake.placed_orders) == 1 and not c.get(LIVE, auth=OP).json()["signals"]


def test_live_missing_protection_freezes_live_book_only(desk):
    c, worker, fake, _ = desk
    approval = preview(c, selection(c))
    fake.protected = False
    result = c.post(LIVE + "/confirm", auth=OP, json=approval)
    assert result.json()["protection"]["state"] != "PROTECTED_OK"
    assert c.get(LIVE, auth=OP).json()["blocked"]
    assert not worker.ledger.get_kill_switch()["active"]
    assert len(fake.placed_orders) == 1


def test_delayed_confirmation_is_not_a_fill_and_recovers_only_once(desk):
    c, worker, fake, _ = desk
    approval = preview(c, selection(c))
    fake.fill_ready = False
    result = c.post(LIVE + "/confirm", auth=OP, json=approval)
    assert result.json()["status"] == "PENDING_RECONCILIATION"
    info = c.get(LIVE, auth=OP).json()
    assert not info["positions"] and not info["signals"]
    assert c.post(LIVE + "/reconcile", auth=OP).json()["status"] == "PENDING_RECONCILIATION"
    fake.fill_ready = True
    for _ in range(2):
        assert c.post(LIVE + "/reconcile", auth=OP).json()["status"] == "MATCHED"
        info = c.get(LIVE, auth=OP).json()
        assert len(info["positions"]) == 1
        assert info["confirmations"][0]["state"] == "FILLED"
    assert len(fake.placed_orders) == 1 and not worker.ledger.list_positions("OPEN")


def test_lost_ack_requires_matching_ids_then_settles_and_closes_once(desk, monkeypatch):
    c, worker, fake, _ = desk
    approval = preview(c, selection(c))
    submit = fake.place_confirmed_order

    def lost_response(**params):
        submit(**params)
        raise TimeoutError("Connection lost after exchange acceptance")

    monkeypatch.setattr(fake, "place_confirmed_order", lost_response)
    assert c.post(LIVE + "/confirm", json=approval, auth=OP).status_code == 409
    assert c.post(LIVE + "/confirm", json=approval, auth=OP).status_code == 409
    assert len(fake.placed_orders) == 1
    detail = fake.get_order_detail
    for bad in ({"cl_ord_id": "WRONG"}, {"cl_ord_id": ""}, {"order_id": ""}):
        with monkeypatch.context() as m:
            m.setattr(
                fake,
                "get_order_detail",
                lambda *a, bad=bad, **kw: {**detail(*a, **kw), **bad},
            )
            assert c.post(LIVE + "/reconcile", auth=OP).json()["status"] == "MISMATCH"
            info = c.get(LIVE, auth=OP).json()
            assert not info["positions"] and not info["orders"][0]["exchange_ord_id"]
    for _ in range(2):
        assert c.post(LIVE + "/reconcile", auth=OP).json()["status"] == "MATCHED"
        info = c.get(LIVE, auth=OP).json()
        assert len(info["positions"]) == 1
        assert info["confirmations"][0]["state"] == "FILLED"
        assert info["orders"][0]["exchange_ord_id"] == "DEMO-1"
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1))
    assert c.post(LIVE + "/reconcile", auth=OP).json()["status"] == "MATCHED"
    final = c.get(LIVE, auth=OP).json()
    assert not final["positions"] and len(final["closures"]) == 1
    assert len(fake.placed_orders) == 1 and not worker.ledger.list_positions("OPEN")


def test_browser_live_confirm_with_isolated_gateway(desk, monkeypatch):
    import os

    if os.getenv("QUANT_E2E_CHROME") != "1":
        return
    from paper_ui_check import run_browser_case

    _, worker, fake, app = desk
    submit = fake.close_okx_position

    def settle(*args, **kwargs):
        reply = submit(*args, **kwargs)
        fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1))
        return reply

    monkeypatch.setattr(fake, "close_okx_position", settle)
    run_browser_case(app, OP[1], "manual-live.mjs")
    assert len(fake.placed_orders) == 1 and fake.closes == ["BTC-USDT-SWAP"]
    assert not worker.ledger.list_oms_orders() and not worker.ledger.list_positions("OPEN")


@pytest.mark.parametrize(
    "market,symbol,price,tier",
    [
        (Market.US_STOCK, "NVDA", 100.0, "MEDIUM"),
        (Market.COMMODITY, "XAU", 2500.0, "HIGH"),
        (Market.COMMODITY, "XAU", 2500.0, "LOW"),
    ],
)
def test_equity_and_commodity_paper_then_separate_live_ticket(
    tmp_path, monkeypatch, market, symbol, price, tier
):
    """Full configured universe, synthetic bars, actual scan, worker, separate live confirmation."""
    from test_paper_e2e import _make_daily_bars, _scan

    from quant_system.core.models import Timeframe
    from quant_system.live.market_clock import latest_bar

    worker, config_path = _worker(tmp_path, market)
    ledger = worker.ledger
    # A real XNYS session and the same closed daily bar for both the US and swap clocks.
    now = pd.Timestamp("2026-12-23 16:00", tz="UTC")
    day = str(latest_bar(market, Timeframe.D1, now).date())
    for code in worker.cfg.markets[market].universe.all_symbols:
        bars = _make_daily_bars(280, end=day, base_close=price / 1.05, breakout=code == symbol)
        bars.index = pd.date_range(end=day, periods=len(bars), name="timestamp")
        # Vary only prior trading ranges. Use the same final breakout and production thresholds.
        if tier == "HIGH":
            bars.loc[bars.index[:-60], "high"] *= 1.02
            bars.loc[bars.index[:-60], "low"] *= 0.98
        bars["turnover"] = bars["close"] * bars["volume"]
        bars["bar_source"] = "okx:swap"
        worker.warehouse.save_ohlcv(market, code, bars, Timeframe.D1)
    scan = _scan(worker, market, now)
    assert not scan["data_gaps"]
    (signal,) = [s for s in scan["entry_signals"] if s["approved"]]
    assert (signal["symbol"], signal["signal_date"]) == (symbol, day)
    assert signal["entry_price"] == pytest.approx(price)
    assert signal["conviction_tier"] == tier

    class SessionTime(pd.Timestamp):
        @classmethod
        def now(cls, tz=None):
            return now.tz_convert(tz) if tz else now.tz_localize(None)

    # The ticket is also bounded by the candle epoch. Keep wall and market time in one session.
    actual_time = time.time
    started = actual_time()
    monkeypatch.setattr(pd, "Timestamp", SessionTime)
    monkeypatch.setattr(time, "time", lambda: now.timestamp() + (actual_time() - started))
    from datetime import datetime

    class SessionDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(time.time(), tz=tz)

    for module in ("live.ledger", "execution.live_account", "execution.oms"):
        monkeypatch.setattr(f"quant_system.{module}.datetime", SessionDateTime)
    inst = symbol + "-USDT-SWAP"
    paper = Exchange(price)
    paper.creds = OKXCredentials("paper", "fake", "fake", simulated=True)
    live = Exchange(price)
    for gateway in [paper, live]:
        monkeypatch.setattr(
            gateway,
            "discover_instruments",
            lambda *_: {"mapped_watchlist": [{"symbol": symbol, "swap_inst_id": inst}]},
        )
        monkeypatch.setattr(
            gateway,
            "get_orderbook_top",
            lambda *a, **k: {
                "ask1": price,
                "bid1": price * 0.9999,
                "asks": [(price, 5)],
                "bids": [(price * 0.9999, 5)],
                "spread_bps": 1,
                "ts": int(time.time() * 1000),
            },
        )
        monkeypatch.setattr(gateway, "get_ticker_price", lambda *_: price)
    monkeypatch.setattr(worker.env_store, "load_okx", lambda: paper.creds)
    monkeypatch.setattr(worker, "_make_adapter", lambda _: paper)
    monkeypatch.setattr(worker.ops, "scan", lambda *a, **k: scan)
    enable_paper_markets(ledger, paper.creds)
    worker.run_scheduled_scan()
    if tier == "LOW":
        assert not paper.placed_orders and not live.placed_orders
        assert not list(manual_live.candidates(ledger))
        (skipped,) = ledger.paper_records()
        assert skipped["action"] == "SKIP_ENTRY" and "低于模拟自动交易最低等级" in skipped["reason"]
        return
    assert len(paper.placed_orders) == 1, [(r["action"], r["reason"]) for r in ledger.paper_records()]
    assert not live.placed_orders
    assert ledger.paper_records()[0]["status"] == "FILLED"
    assert ledger.list_oms_orders()[0]["simulated"] == 1
    assert ledger.list_oms_orders()[0]["inst_id"] == inst
    monkeypatch.setenv("DASHBOARD_USER", OP[0])
    monkeypatch.setenv("DASHBOARD_PASSWORD", OP[1])
    from quant_system.execution import live_supervision

    monkeypatch.setattr(live_supervision, "live_credentials", lambda _: live.creds)
    assert (
        live_supervision.watch_live_account(ledger, worker.env_store, adapter_factory=lambda _: live)[
            "status"
        ]
        == "MATCHED"
    )
    monkeypatch.setattr(manual_live, "live_credentials", lambda _: live.creds)
    original = manual_live.build_live_router
    monkeypatch.setattr(
        manual_live,
        "build_live_router",
        lambda *a: original(*a, adapter_factory=lambda _: live),
    )
    app = create_app(config_path, enable_scheduler=False, env_path=tmp_path / ".env")
    with TestClient(app) as c:
        approval = preview(c, selection(c))
        assert not live.placed_orders
        response = c.post(LIVE + "/confirm", auth=OP, json=approval)
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "FILLED"
        assert response.json()["protection"]["state"] == "PROTECTED_OK"
        assert len(live.placed_orders) == 1 and live.placed_orders[0]["inst_id"] == inst
        assert len(paper.placed_orders) == 1
        assert ledger.get_okx_auto_config()["enabled"]


def test_legacy_routes_cannot_send_live_orders_or_swap_keys(desk):
    client, worker, fake, _ = desk
    assert client.put("/api/okx/config", json={"simulated": False}, auth=OP).status_code == 409
    worker.env_store.env_path.write_text("OKX_SIMULATED=false\n")
    payload = {
        "simulated": False,
        "market": "BTC",
        "symbol": "BTC/USDT",
        "direction": "LONG",
        "size": 1,
        "stop_loss_price": 40000,
    }
    assert client.post("/api/okx/order", json=payload, auth=OP).status_code == 409
    assert (
        client.post(
            "/api/okx/close",
            json={"simulated": False, "inst_id": "BTC-USDT-SWAP"},
            auth=OP,
        ).status_code
        == 409
    )
    assert client.post("/api/paper/enable-all", auth=OP).status_code == 409
    assert not fake.placed_orders and not fake.closes


def test_resume_all_paper_requires_matching_demo_account_and_distinct_live_key(desk, monkeypatch):
    from quant_system.live.operations import Operations

    c, worker, fake, _ = desk
    path = worker.env_store.env_path
    path.write_text(
        path.read_text() + "OKX_API_KEY=test-real-mode\nOKX_API_SECRET=dummy\nOKX_PASSPHRASE=dummy\n"
    )
    assert not c.get(LIVE, auth=OP).json()["configured"]
    assert c.post(LIVE + "/preview", auth=OP, json=selection(c)).status_code == 409
    path.write_text(path.read_text().replace("\nOKX_API_KEY=test-real-mode", "\nOKX_API_KEY=test-demo"))
    worker.ledger.save_okx_auto_config({"enabled": False})
    url = "/api/paper/enable-all"

    def watch(self):
        assert self.env.load_okx().simulated and self.env.load_okx().api_key == "test-demo"
        self.monitor = {"state": state}

    monkeypatch.setattr(Operations, "watch", watch)
    state = "MISMATCH"
    assert c.post(url, auth=READER).status_code == 403
    assert c.post(url, auth=OP).status_code == 409
    assert not worker.ledger.get_okx_auto_config()["enabled"]
    state = "MATCHED"
    assert c.post(url, auth=OP).json()["okx"]
    assert worker.ledger.get_okx_auto_config()["enabled"]
    assert not fake.placed_orders and not fake.closes


def test_missing_credentials_and_auth_never_unlock_live(tmp_path):
    worker, config_path = _worker(tmp_path, Market.BTC)
    with TestClient(
        create_app(config_path, enable_scheduler=False, env_path=tmp_path / ".env")
    ) as client:
        info = client.get(LIVE).json()
        assert not info["configured"] and not info["operator"]
        assert (
            client.post(
                LIVE + "/preview",
                json={
                    "action": "OPEN",
                    "market": "BTC",
                    "symbol": "BTC/USDT",
                    "direction": "LONG",
                },
            ).status_code
            == 403
        )
        assert not worker.ledger.list_oms_orders()


AFTER_LEVERAGE = {
    "cash",
    "position",
    "pending",
    "algo",
    "mark",
    "depth",
    "mode",
    "spec",
    "account_timeout",
    "logout_late",
    "pause_late",
    "last_allowed_entry",
    "account_unlisted",
    "fee_increase",
    "fee_mismatch",
    "account_limit",
    "invalid_fee",
    "wrong_group",
    "wrong_account_contract",
    "late_auto_loan",
    "late_leader",
    "late_external_debt",
    "late_borrow_frozen",
    "late_cash",
    "late_robot",
    "late_signal_edit",
}


@pytest.mark.parametrize(
    "fault",
    [
        *sorted(AFTER_LEVERAGE),
        "short_net",
        "short_hedge",
        "close_canceled",
        "close_delayed",
        "rebate",
        "none",
        "pause_after_leverage",
        "timeout_leverage",
        "wrong_leverage",
        "expired_after_leverage",
        "timeout_post",
        "wrong_ack",
        "rejected",
        "duplicate_client",
        "wrong_fee",
        "wrong_side",
        "partial_fok",
        "close_timeout",
        "close_bad_ack",
        "close_grew",
        "reopened_during_close",
        "penalty_during_close",
        "penalty_on_final_receipt",
        "short_wrong_gross",
        "logout_after_leverage",
        "hedge",
    ],
)
def test_real_okx_adapter_to_local_http_boundary(tmp_path, monkeypatch, fault):
    """Exercise actual exchange serialization from an authenticated scan, intercept all HTTP."""
    import json
    from types import SimpleNamespace
    from urllib.parse import urlsplit

    from quant_system.execution import okx_adapter

    short = fault in {"short_net", "short_hedge", "short_wrong_gross"}
    hedge = fault in {"hedge", "short_hedge"}
    pos_side = ("short" if short else "long") if hedge else "net"
    close_side = "buy" if short else "sell"
    worker, _, signal, _ = _btc_breakout(tmp_path, short=short)
    price = signal["entry_price"]
    inst = "BTC-USDT-SWAP"
    monkeypatch.setenv("DASHBOARD_USER", OP[0])
    monkeypatch.setenv("DASHBOARD_PASSWORD", OP[1])
    env = tmp_path / ".env"
    env.write_text(
        "OKX_LIVE_API_KEY=local-test-real\nOKX_LIVE_API_SECRET=dummy\nOKX_LIVE_PASSPHRASE=dummy\n"
    )
    if fault == "last_allowed_entry":
        with env.open("a") as stream:
            stream.write("OKX_LIVE_MAX_DAILY_ENTRIES=1\n")
    writes = []
    order = {}
    opened_at = None
    request_closed = False
    close_started = False
    position_reads = 0
    entry_fee = "0.0001" if fault == "rebate" else "-0.001"

    def transport(*, method, url, headers, data, **kwargs):
        nonlocal position_reads, opened_at
        assert kwargs.get("allow_redirects") is False
        path = urlsplit(url).path.removeprefix("/api/v5/")
        assert "x-simulated-trading" not in headers
        if path.startswith(("trade/", "account/")):
            assert headers["OK-ACCESS-KEY"] == "local-test-real" and headers["OK-ACCESS-SIGN"]
        if method == "POST":
            writes.append((path, json.loads(data)))
            if path == "trade/order" and writes[-1][1]["ordType"] == "fok":
                opened_at = int(time.time() * 1000)
        after_leverage = bool(writes and len(writes) == 1 and method == "GET")
        if path in {"public/instruments", "account/instruments"}:
            rows = [
                {
                    "instId": inst,
                    "instFamily": "BTC-USDT",
                    "groupId": "4",
                    "state": "live",
                    "ctVal": "0.01",
                    "ctValCcy": "BTC",
                    "ctMult": "1",
                    "instCategory": "1",
                    "instType": "SWAP",
                    "ctType": "linear",
                    "settleCcy": "USDT",
                    "maxLmtSz": "5000",
                    "maxMktSz": "2500",
                    "maxStopSz": "2500",
                    "minSz": "0.01",
                    "lotSz": "0.01",
                    "tickSz": "0.01",
                    "lever": "10",
                }
            ]
            if after_leverage and path == "account/instruments":
                if fault == "account_unlisted":
                    rows = []
                if fault == "wrong_group":
                    rows[0]["groupId"] = "8"
                if fault == "wrong_account_contract":
                    rows[0]["ctVal"] = "0.02"
        elif path == "account/trade-fee":
            assert "instType=SWAP" in url and "groupId=4" in url
            tier = {"groupId": "4", "taker": "-0.0005"}
            if after_leverage and fault == "fee_increase":
                tier["taker"] = "-0.05"
            if after_leverage and fault == "invalid_fee":
                tier["taker"] = "NaN"
            if after_leverage and fault == "fee_mismatch":
                tier["groupId"] = "3"
            rows = [{"instType": "SWAP", "feeGroup": [tier]}]
        elif path == "account/max-size":
            assert "leverage=1" in url and "tdMode=isolated" in url and "px=" in url
            rows = [
                {
                    "instId": inst,
                    "maxBuy": "0"
                    if short
                    else "0.001"
                    if after_leverage and fault == "account_limit"
                    else "2",
                    "maxSell": "2" if short else "0",
                }
            ]
        elif path == "account/config":
            rows = [
                {
                    "posMode": "long_short_mode" if hedge else "net_mode",
                    "uid": "fake-uid",
                    "perm": "read_only,trade",
                    "acctLv": "2",
                    "autoLoan": False,
                    "roleType": "0",
                }
            ]
        elif path == "public/mark-price":
            rows = [{"instId": inst, "markPx": price, "ts": str(int(time.time() * 1000))}]
        elif path == "account/balance":
            rows = [
                {
                    "totalEq": "20000",
                    "details": [
                        {
                            "ccy": "USDT",
                            "eq": "20000",
                            "eqUsd": "20000",
                            "availBal": "15000",
                            "cashBal": "20000",
                        }
                    ],
                }
            ]
        elif path == "market/books":
            rows = [
                {
                    "asks": [[price, 5]],
                    "bids": [[price - 1, 5]],
                    "ts": str(int(time.time() * 1000)),
                }
            ]
        elif path == "trade/orders-pending":
            rows = []
        elif path == "account/positions":
            if close_started:
                position_reads += 1
            replaced = fault == "reopened_during_close" and position_reads >= 4
            rows = (
                [
                    {
                        "instId": inst,
                        "posId": "777",
                        "cTime": str(opened_at + 10 if replaced else opened_at),
                        "liqPenalty": "-0.01" if fault == "penalty_during_close" and position_reads >= 4 else "0",
                        "posSide": pos_side,
                        "pos": ("-" if short and not hedge else "") + order["sz"],
                        "lever": "1",
                        "mgnMode": "isolated",
                        "avgPx": price,
                        "markPx": price,
                        "instType": "SWAP",
                    }
                ]
                if order and not request_closed
                else []
            )
        elif path == "trade/orders-algo-pending":
            rows = (
                [
                    {
                        "instId": inst,
                        "algoId": "SL-1",
                        "algoClOrdId": order["attachAlgoOrds"][0]["attachAlgoClOrdId"],
                        "sz": order["sz"],
                        "side": close_side,
                        "posSide": pos_side,
                        "state": "live",
                        "tdMode": "isolated",
                        "ordType": "conditional",
                        "reduceOnly": True,
                        "slTriggerPx": order["attachAlgoOrds"][0]["slTriggerPx"],
                        "slTriggerPxType": "mark",
                        "slOrdPx": "-1",
                    }
                ]
                if order and not request_closed and "ordType=conditional" in url
                else []
            )
        elif path == "account/set-leverage":
            rows = [json.loads(data)]
            if fault == "timeout_leverage":
                raise TimeoutError("example-secret-value")
            if fault == "wrong_leverage":
                rows[0]["lever"] = "2"
            if fault == "pause_after_leverage":
                worker.ledger.set_kill_switch(True, "test")
            if fault == "logout_after_leverage":
                with worker.ledger._connect() as db:
                    db.execute("DELETE FROM auth_sessions")
            if fault == "expired_after_leverage":
                now = time.time()
                monkeypatch.setattr(time, "time", lambda: now + 12)
        elif path == "trade/order" and method == "POST":
            assert 0 < int(headers["expTime"]) - time.time() * 1000 <= 5001
            body = json.loads(data)
            if body["ordType"] == "fok":
                order.update(body)
            rows = [
                {
                    "sCode": "0",
                    "ordId": "123" if body["ordType"] == "fok" else "456",
                    "clOrdId": body["clOrdId"],
                }
            ]
            if fault in {"rejected", "duplicate_client"}:
                order.clear()
                rows[0].update(
                    sCode="51008" if fault == "rejected" else "51016",
                    ordId="",
                    sMsg="example-secret-value",
                )
                return SimpleNamespace(status_code=200, json=lambda: {"code": "1", "data": rows})
            if fault == "timeout_post" or (fault == "close_timeout" and body["ordType"] == "market"):
                raise TimeoutError("example-secret-value")
            if fault == "wrong_ack" or (fault == "close_bad_ack" and body["ordType"] == "market"):
                rows[0]["clOrdId"] = "other-client"
        elif path in {"trade/fills", "trade/fills-history"}:
            assert "ordId=123" in url
            rows = [
                {
                    "instId": inst,
                    "instType": "SWAP",
                    "ordId": "123",
                    "clOrdId": order["clOrdId"],
                    "posSide": pos_side,
                    "side": order["side"],
                    "tradeId": "991",
                    "fillTime": opened_at,
                    "ts": opened_at + 800,
                    "fillSz": order["sz"],
                    "feeCcy": "USDT",
                    "fee": entry_fee,
                    "fillPx": price,
                }
            ]
        elif path == "account/bills-archive":
            assert method == "GET" and "instType=SWAP" in url and f"instId={inst}" in url
            assert "begin=" in url and "end=" in url and "limit=100" in url
            assert request_closed and len(writes) == 3
            rows = bill_fixture(
                {
                    "instId": inst,
                    "fillSz": order["sz"],
                    "fillTime": opened_at,
                    "ordId": "123",
                    "tradeId": "991",
                    "clOrdId": order["clOrdId"],
                    "fee": entry_fee,
                    "fillPx": price,
                },
                {
                    "uTime": int(time.time() * 1000),
                    "closeAvgPx": price + (-10 if short else 10),
                    "fundingFee": -0.0001,
                    "fee": float(entry_fee) - 0.001,
                    "pnl": 10 * float(order["sz"]) * 0.01,
                },
                "456",
                writes[-1][1]["clOrdId"],
                short=short,
            )
        elif path == "account/positions-history":
            gross = 10 * float(order["sz"]) * 0.01
            fee = float(entry_fee) - 0.001
            if fault == "short_wrong_gross":
                gross = -gross
            penalty = -0.002 if fault == "penalty_on_final_receipt" else 0
            rows = [
                {
                    "instType": "SWAP",
                    "instId": inst,
                    "posId": "777",
                    "posSide": pos_side,
                    "mgnMode": "isolated",
                    "direction": "short" if short else "long",
                    "cTime": opened_at,
                    "uTime": int(time.time() * 1000),
                    "openMaxPos": order["sz"],
                    "closeTotalPos": order["sz"],
                    "type": "2",
                    "openAvgPx": price,
                    "closeAvgPx": price + (-10 if short else 10),
                    "fee": fee,
                    "fundingFee": -0.0001,
                    "liqPenalty": str(penalty),
                    "pnl": gross,
                    "realizedPnl": gross + fee - 0.0001 + penalty,
                }
            ]
        elif path == "trade/order" and len(writes) == 3:
            closing = writes[-1][1]
            assert closing["clOrdId"] in url
            rows = [
                {
                    **closing,
                    "posSide": pos_side,
                    "ordId": "456",
                    "state": "filled"
                    if request_closed
                    else "canceled"
                    if fault == "close_canceled"
                    else "live",
                    "feeCcy": "USDT",
                    "fee": "-0.001" if request_closed else "0",
                    "avgPx": price + (-10 if short else 10) if request_closed else "",
                    "accFillSz": closing["sz"] if request_closed else "0",
                }
            ]
        elif path == "trade/order":
            rows = [
                {
                    **order,
                    "posSide": "long" if fault == "wrong_side" else pos_side,
                    "feeCcy": "BTC" if fault == "wrong_fee" else "USDT",
                    "ordId": "123",
                    "clOrdId": order["clOrdId"],
                    "state": "partially_filled" if fault == "partial_fok" else "filled",
                    "avgPx": price,
                    "accFillSz": "0.005" if fault == "partial_fok" else order["sz"],
                    "fee": entry_fee,
                }
            ]
        else:
            pytest.fail(f"unexpected exchange route {method} {path}")
        if after_leverage:
            if path == "account/balance" and fault == "cash":
                rows[0]["details"][0]["availBal"] = "0.0001"
            elif path == "account/config" and fault == "late_auto_loan":
                rows[0]["autoLoan"] = True
            elif path == "account/config" and fault == "late_leader":
                rows[0]["roleType"] = "1"
            elif path == "account/balance" and fault == "late_external_debt":
                rows[0]["details"].append({"ccy": "ETH", "eq": "0", "liab": "-0.1"})
            elif path == "account/balance" and fault == "late_borrow_frozen":
                rows[0]["details"][0]["borrowFroz"] = "0.07"
            elif path == "account/balance" and fault == "late_robot":
                rows[0]["details"][0]["stgyEq"] = "1"
            elif path == "account/balance" and fault == "late_cash":
                rows[0]["details"][0]["cashBal"] = "0.001"
            elif path == "account/positions" and fault == "position":
                rows = [
                    {
                        "instId": inst,
                        "pos": "1",
                        "posSide": "net",
                        "instType": "SWAP",
                        "mgnMode": "isolated",
                        "markPx": price,
                        "avgPx": price,
                        "lever": "1",
                    }
                ]
            elif path == "trade/orders-pending" and fault == "pending":
                rows = [{"ordId": "567", "instId": inst}]
            elif path == "trade/orders-algo-pending" and fault == "algo":
                rows = [{"algoId": "456", "instId": inst}]
            elif path == "public/mark-price" and fault == "mark":
                rows[0]["markPx"] = 1
            elif path == "account/config" and fault == "mode":
                rows[0]["posMode"] = "long_short_mode"
            elif path == "public/instruments" and fault == "spec":
                rows[0]["ctVal"] = "0.015"
            elif path == "account/balance" and fault == "account_timeout":
                raise TimeoutError("example-secret-value")
            elif path == "market/books":
                if fault == "depth":
                    rows[0]["asks"] = [[price, 0.0001]]
                if fault == "logout_late":
                    with worker.ledger._connect() as db:
                        db.execute("DELETE FROM auth_sessions")
                if fault == "pause_late":
                    worker.ledger.set_kill_switch(True, "between_check_and_dispatch")
                if fault == "late_signal_edit":
                    with worker.ledger._connect() as db:
                        db.execute(
                            """UPDATE scan_symbol_results SET
                            signal_json=json_set(signal_json,'$.entry_price',?)
                            WHERE status='SIGNAL_APPROVED'""",
                            (price + 0.01,),
                        )
        return SimpleNamespace(status_code=200, json=lambda: {"code": "0", "data": rows})

    from contextlib import nullcontext

    monkeypatch.setattr(
        okx_adapter.http_client, "request", lambda **kw: pytest.fail("unscoped live request")
    )
    monkeypatch.setattr(
        okx_adapter.http_client, "Session", lambda: nullcontext(SimpleNamespace(request=transport))
    )
    from quant_system.execution.live_supervision import watch_live_account

    assert watch_live_account(worker.ledger, worker.env_store)["status"] == "MATCHED"
    with TestClient(create_app(tmp_path / "paper.json", enable_scheduler=False, env_path=env)) as c:
        if fault in {"logout_after_leverage", "logout_late"}:
            assert (
                c.post("/api/auth/login", json={"username": OP[0], "password": OP[1]}).status_code == 200
            )
        body = selection(c)
        approval = preview(c, body)
        assert not writes
        response = c.post(
            LIVE + "/confirm",
            json=approval,
            auth=None if fault in {"logout_after_leverage", "logout_late"} else OP,
        )
        status = c.get(LIVE, auth=OP)
        assert "example-secret-value" not in response.text + status.text
        desk = status.json()
        if fault in {
            "pause_after_leverage",
            "timeout_leverage",
            "wrong_leverage",
            "expired_after_leverage",
            "logout_after_leverage",
        } | (AFTER_LEVERAGE - {"last_allowed_entry"}):
            assert response.status_code == 409, response.text
            assert [p for p, _ in writes] == ["account/set-leverage"]
            assert desk["confirmations"][0]["state"] == "BLOCKED"
            assert desk["orders"][0]["state"] == "REJECTED"
            assert not desk["positions"] and not order
            assert c.post(LIVE + "/confirm", json=approval, auth=OP).status_code == 409
            assert len(writes) == 1
            return
        if fault in {"timeout_post", "wrong_ack", "duplicate_client", "rejected"}:
            assert response.status_code == 409
            expected = "REJECTED" if fault == "rejected" else "UNKNOWN_NEED_CHECK"
            assert desk["orders"][0]["state"] == expected
            assert not desk["positions"] and len(writes) == 2
            assert c.post(LIVE + "/confirm", json=approval, auth=OP).status_code == 409
            if fault in {"timeout_post", "wrong_ack"}:
                for _ in range(2):
                    assert c.post(LIVE + "/reconcile", auth=OP).json()["status"] == "MATCHED"
                    assert len(c.get(LIVE, auth=OP).json()["positions"]) == 1
            if fault == "rejected":
                preview(c, body)
            if fault == "duplicate_client":
                assert c.post(LIVE + "/preview", auth=OP, json=body).status_code == 409
            assert len(writes) == 2
            return
        if fault in {"wrong_fee", "wrong_side", "partial_fok"}:
            assert response.json()["status"] == "PENDING_RECONCILIATION"
            assert c.post(LIVE + "/reconcile", auth=OP).json()["status"] == "MISMATCH"
            assert not c.get(LIVE, auth=OP).json()["positions"]
            assert len(writes) == 2
            return
        assert response.status_code == 200, response.text
        assert response.json()["protection"]["state"] == "PROTECTED_OK", response.text
        assert [p for p, _ in writes] == ["account/set-leverage", "trade/order"]
        assert writes[0][1] == {
            "instId": inst,
            "mgnMode": "isolated",
            "lever": "1",
            **({"posSide": pos_side} if hedge else {}),
        }
        assert order["instId"] == inst and order["tdMode"] == "isolated"
        assert order["side"] == ("sell" if short else "buy") and order["ordType"] == "fok"
        assert float(order["sz"]) == 0.01
        assert float(order["px"]) <= price - 1 if short else float(order["px"]) >= price
        (stop,) = order["attachAlgoOrds"]
        assert float(stop["slTriggerPx"]) > price if short else 0 < float(stop["slTriggerPx"]) < price
        assert stop["slOrdPx"] == "-1"
        close = preview(c, {**body, "action": "CLOSE"})
        assert len(writes) == 2
        close_started = True
        if fault == "close_grew":
            order["sz"] = "0.03"
        response = c.post(LIVE + "/confirm", json=close, auth=OP)
        if fault in {"close_grew", "reopened_during_close", "penalty_during_close"}:
            if fault == "reopened_during_close":
                assert position_reads == 4
            assert response.status_code == 409 and len(writes) == 2
            assert c.get(LIVE, auth=OP).json()["confirmations"][0]["state"] == "BLOCKED"
            return
        if fault in {"close_timeout", "close_bad_ack"}:
            assert response.status_code == 409 and len(writes) == 3
            assert c.get(LIVE, auth=OP).json()["confirmations"][0]["state"] == "UNKNOWN"
            assert c.post(LIVE + "/confirm", auth=OP, json=close).status_code == 409
            assert c.post(LIVE + "/preview", auth=OP, json={**body, "action": "CLOSE"}).status_code == 409
            assert len(writes) == 3
            request_closed = True
            assert watch_live_account(worker.ledger, worker.env_store)["status"] == "MATCHED"
            recovered = c.get(LIVE, auth=OP).json()
            assert recovered["confirmations"][0]["state"] == "CLOSED"
            assert recovered["confirmations"][0]["exchange_ord_id"] == "456"
            assert len(writes) == 3
            return
        assert response.json()["status"] == "REDUCE_SUBMITTED"
        assert len(writes) == 3
        assert stop["slTriggerPxType"] == "mark"
        assert writes[-1] == (
            "trade/order",
            {
                "instId": inst,
                "tdMode": "isolated",
                "side": close_side,
                "sz": order["sz"],
                "clOrdId": response.json()["cl_ord_id"],
                "ordType": "market",
                **({"posSide": pos_side} if hedge else {"reduceOnly": True}),
            },
        )
        assert response.json()["cl_ord_id"] != order["clOrdId"]
        if fault == "close_canceled":
            assert watch_live_account(worker.ledger, worker.env_store)["status"] == "MATCHED"
            canceled = c.get(LIVE, auth=OP).json()
            assert not canceled["positions"][0]["closing"]
            assert canceled["confirmations"][0]["state"] == "CANCELED"
            preview(c, {**body, "action": "CLOSE"})
            assert len(writes) == 3
            return
        if fault == "close_delayed":
            assert (
                watch_live_account(worker.ledger, worker.env_store)["status"] == "PENDING_RECONCILIATION"
            )
            assert c.get(LIVE, auth=OP).json()["positions"][0]["closing"]
        request_closed = True
        if fault in {"penalty_on_final_receipt", "short_wrong_gross"}:
            for _ in range(2):
                assert watch_live_account(worker.ledger, worker.env_store)["status"] == "MISMATCH"
                state = c.get(LIVE, auth=OP).json()
                assert state["lock"]["active"] and state["blocked"] and len(writes) == 3
                assert state["confirmations"][0]["state"] != "CLOSED"
                if fault == "penalty_on_final_receipt":
                    assert state["closures"][0]["exit_reason"] == "EXCHANGE_LIQUIDATION_PENALTY"
                    assert state["confirmations"][0]["state"] == "CLOSE_UNVERIFIED"
                else:
                    assert not state["closures"] and len(state["positions"]) == 1
            return
        for _ in range(2):
            assert watch_live_account(worker.ledger, worker.env_store)["status"] == "MATCHED"
            closed = c.get(LIVE, auth=OP).json()
            assert not closed["positions"] and not closed["signals"] and len(closed["closures"]) == 1
            assert closed["orders"][0]["fee_paid"] == pytest.approx(-float(entry_fee))
            assert closed["closures"][0]["realized_pnl"] == pytest.approx(float(entry_fee) - 0.0001)
            assert closed["confirmations"][0]["state"] == "CLOSED"
            assert closed["confirmations"][0]["filled_sz"] == 0.01 and len(writes) == 3
            assert closed["closures"][0]["bill_count"] == 3
            assert closed["closures"][0]["exit_order_ids"] == ["456"]
            assert closed["closures"][0]["exit_trade_ids"] == ["EXIT-1"]
