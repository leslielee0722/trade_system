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

    def get_account_balance(self):
        return {
            **super().get_account_balance(),
            "details": [{"ccy": "USDT", "avail_bal": 15000}],
        }

    def get_pending_orders(self, inst_id=None):
        return []

    def get_orderbook_top(self, inst_id, depth=5):
        return {
            **super().get_orderbook_top(inst_id, depth),
            "ts": int(time.time() * 1000),
        }

    def get_instrument_spec(self, inst_id):
        return {**super().get_instrument_spec(inst_id), "tick_sz_str": "0.01"}

    def close_okx_position(self, inst_id, **kwargs):
        self.closes.append(inst_id)
        return {"data": [{"instId": inst_id}]}


@pytest.fixture
def desk(tmp_path, monkeypatch):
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
    with TestClient(app) as c:
        yield c, worker, fake, app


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
    assert (
        c.post(
            LIVE + "/preview", auth=OP, json={**body, "market": "A_SHARE"}
        ).status_code
        == 422
    )
    assert (
        c.post(LIVE + "/preview", auth=OP, json={**body, "size": 100000}).status_code
        == 409
    )
    approval = preview(c, body)
    assert (
        c.post(
            LIVE + "/confirm", auth=OP, json={"ticket": approval["ticket"]}
        ).status_code
        == 422
    )
    assert (
        c.post(LIVE + "/confirm", auth=OP, json={**approval, "size": 10}).status_code
        == 422
    )
    assert c.post(LIVE + "/confirm", auth=READER, json=approval).status_code == 403
    assert not fake.placed_orders
    response = c.post(LIVE + "/confirm", auth=OP, json=approval)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "FILLED", response.text
    assert response.json()["protection"]["state"] == "PROTECTED_OK"
    assert c.post(LIVE + "/confirm", auth=OP, json=approval).status_code == 409
    assert len(fake.placed_orders) == 1
    assert fake.placed_orders[0]["order_type"] == "limit"
    assert fake.placed_orders[0]["leverage"] == 1
    assert not worker.ledger.list_oms_orders() and not worker.ledger.list_positions(
        "OPEN"
    )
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
        assert closed["realized_pnl"] == pytest.approx(
            fake.closure[1][0]["realizedPnl"]
        )
    assert not worker.ledger.list_positions("CLOSED")
    assert c.post(LIVE + "/preview", auth=OP, json=body).status_code == 409


@pytest.mark.parametrize(
    "change", ["freeze", "expired", "price", "signal", "account", "old_quote"]
)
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
    worker.ledger.save_okx_auto_config(
        {"allowed_markets": ["BTC"], "max_daily_orders": 2}
    )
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
    assert (
        c.post(LIVE + "/cancel", auth=OP, json={"ticket": fresh["ticket"]}).status_code
        == 409
    )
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
    assert (
        c.post(LIVE + "/reconcile", auth=OP).json()["status"]
        == "PENDING_RECONCILIATION"
    )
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
        fake.simulate_stop_execution(
            pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1)
        )
        return reply

    monkeypatch.setattr(fake, "close_okx_position", settle)
    run_browser_case(app, OP[1], "manual-live.mjs")
    assert len(fake.placed_orders) == 1 and fake.closes == ["BTC-USDT-SWAP"]
    assert not worker.ledger.list_oms_orders() and not worker.ledger.list_positions(
        "OPEN"
    )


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
        bars = _make_daily_bars(
            280, end=day, base_close=price / 1.05, breakout=code == symbol
        )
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

    monkeypatch.setattr(pd, "Timestamp", SessionTime)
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
        assert (
            skipped["action"] == "SKIP_ENTRY"
            and "低于模拟自动交易最低等级" in skipped["reason"]
        )
        return
    assert len(paper.placed_orders) == 1, [
        (r["action"], r["reason"]) for r in ledger.paper_records()
    ]
    assert not live.placed_orders
    assert ledger.paper_records()[0]["status"] == "FILLED"
    assert ledger.list_oms_orders()[0]["simulated"] == 1
    assert ledger.list_oms_orders()[0]["inst_id"] == inst
    monkeypatch.setenv("DASHBOARD_USER", OP[0])
    monkeypatch.setenv("DASHBOARD_PASSWORD", OP[1])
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
    assert (
        client.put("/api/okx/config", json={"simulated": False}, auth=OP).status_code
        == 409
    )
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


def test_resume_all_paper_requires_matching_demo_account_and_distinct_live_key(
    desk, monkeypatch
):
    from quant_system.live.operations import Operations

    c, worker, fake, _ = desk
    path = worker.env_store.env_path
    path.write_text(
        path.read_text()
        + "OKX_API_KEY=test-real-mode\nOKX_API_SECRET=dummy\nOKX_PASSPHRASE=dummy\n"
    )
    assert not c.get(LIVE, auth=OP).json()["configured"]
    assert c.post(LIVE + "/preview", auth=OP, json=selection(c)).status_code == 409
    path.write_text(
        path.read_text().replace(
            "\nOKX_API_KEY=test-real-mode", "\nOKX_API_KEY=test-demo"
        )
    )
    worker.ledger.save_okx_auto_config({"enabled": False})
    url = "/api/paper/enable-all"

    def watch(self):
        assert (
            self.env.load_okx().simulated and self.env.load_okx().api_key == "test-demo"
        )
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


def test_real_okx_adapter_to_local_http_boundary(tmp_path, monkeypatch):
    """Exercise actual exchange serialization from an authenticated scan, intercept all HTTP."""
    import json
    from types import SimpleNamespace
    from urllib.parse import urlsplit

    from quant_system.execution import okx_adapter

    _, _, signal, _ = _btc_breakout(tmp_path)
    price = signal["entry_price"]
    inst = "BTC-USDT-SWAP"
    monkeypatch.setenv("DASHBOARD_USER", OP[0])
    monkeypatch.setenv("DASHBOARD_PASSWORD", OP[1])
    env = tmp_path / ".env"
    env.write_text(
        "OKX_LIVE_API_KEY=local-test-real\nOKX_LIVE_API_SECRET=dummy\nOKX_LIVE_PASSPHRASE=dummy\n"
    )
    writes = []
    order = {}

    def transport(*, method, url, headers, data, **kwargs):
        path = urlsplit(url).path.removeprefix("/api/v5/")
        assert "x-simulated-trading" not in headers
        if path.startswith(("trade/", "account/")):
            assert (
                headers["OK-ACCESS-KEY"] == "local-test-real"
                and headers["OK-ACCESS-SIGN"]
            )
        if method == "POST":
            writes.append((path, json.loads(data)))
        if path == "public/instruments":
            rows = [
                {
                    "instId": inst,
                    "state": "live",
                    "ctVal": "0.01",
                    "minSz": "0.01",
                    "lotSz": "0.01",
                    "tickSz": "0.01",
                    "lever": "10",
                }
            ]
        elif path == "account/config":
            rows = [{"posMode": "net_mode"}]
        elif path == "account/balance":
            rows = [
                {
                    "totalEq": "20000",
                    "details": [{"ccy": "USDT", "eq": "20000", "availBal": "15000"}],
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
            rows = (
                [
                    {
                        "instId": inst,
                        "posSide": "net",
                        "pos": order["sz"],
                        "mgnMode": "isolated",
                        "avgPx": price,
                        "markPx": price,
                        "instType": "SWAP",
                    }
                ]
                if order
                else []
            )
        elif path == "trade/orders-algo-pending":
            rows = (
                [
                    {
                        "instId": inst,
                        "algoId": "SL-1",
                        "sz": order["sz"],
                        "side": "sell",
                        "posSide": "net",
                        "state": "live",
                        "tdMode": "isolated",
                        "ordType": "conditional",
                        "reduceOnly": True,
                        "slTriggerPx": order["attachAlgoOrds"][0]["slTriggerPx"],
                    }
                ]
                if order and "ordType=conditional" in url
                else []
            )
        elif path in ("account/set-leverage", "trade/close-position"):
            rows = [{"instId": inst}]
        elif path == "trade/order" and method == "POST":
            order.update(json.loads(data))
            rows = [{"sCode": "0", "ordId": "123"}]
        elif path == "trade/order":
            rows = [
                {
                    "ordId": "123",
                    "clOrdId": order["clOrdId"],
                    "state": "filled",
                    "avgPx": price,
                    "accFillSz": order["sz"],
                    "fee": "-0.001",
                }
            ]
        else:
            pytest.fail(f"unexpected exchange route {method} {path}")
        return SimpleNamespace(
            status_code=200, json=lambda: {"code": "0", "data": rows}
        )

    monkeypatch.setattr(okx_adapter.http_client, "request", transport)
    with TestClient(
        create_app(tmp_path / "paper.json", enable_scheduler=False, env_path=env)
    ) as c:
        body = selection(c)
        approval = preview(c, body)
        assert not writes
        response = c.post(LIVE + "/confirm", json=approval, auth=OP)
        assert response.status_code == 200, response.text
        assert response.json()["protection"]["state"] == "PROTECTED_OK", response.text
        assert [p for p, _ in writes] == ["account/set-leverage", "trade/order"]
        assert writes[0][1] == {"instId": inst, "mgnMode": "isolated", "lever": "1"}
        assert order["instId"] == inst and order["tdMode"] == "isolated"
        assert order["side"] == "buy" and order["ordType"] == "limit"
        assert float(order["sz"]) == 0.01 and float(order["px"]) >= price
        (stop,) = order["attachAlgoOrds"]
        assert 0 < float(stop["slTriggerPx"]) < price and stop["slOrdPx"] == "-1"
        close = preview(c, {**body, "action": "CLOSE"})
        assert len(writes) == 2
        response = c.post(LIVE + "/confirm", json=close, auth=OP)
        assert response.json()["status"] == "REDUCE_SUBMITTED"
        assert len(writes) == 3
        assert writes[-1] == (
            "trade/close-position",
            {"instId": inst, "mgnMode": "isolated", "autoCxl": True},
        )
