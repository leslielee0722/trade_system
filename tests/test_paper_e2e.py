"""Run real scans and execution ledgers against isolated market data and exchange fixtures."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
import requests
from fastapi.testclient import TestClient
from test_a_share_universe import _make_daily_bars
from test_okx import _FakeOKXAdapter

from quant_system._vendor.ptrade import service, store
from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.core.models import Market, Timeframe
from quant_system.data.a_share_universe import SINA_HQ_BATCH_URL
from quant_system.execution.credit_auto import CreditAuto
from quant_system.execution.event_ledger import ReplayableExecutionLedger
from quant_system.execution.okx_adapter import OKXCredentials
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.oms import PositionReconciler
from quant_system.live.worker import QuantBackgroundWorker

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / "config/default.yaml"
A_STOCK = "600036.SH"
A_SCAN = pd.Timestamp("2026-12-23 15:20", tz="Asia/Shanghai")


def _worker(tmp_path, market):
    cfg = load_config(DEFAULT_CONFIG)
    cfg.system.data_dir = str(tmp_path / "data")
    cfg.system.reports_dir = str(tmp_path / "reports")
    for name, settings in cfg.markets.items():
        settings.enabled = name == market
    if market == Market.A_SHARE:
        universe = cfg.markets[market].universe
        universe.dynamic_full_market = False
        universe.etfs = []
        universe.watchlist = [A_STOCK]
    config_path = tmp_path / "paper.json"
    config_path.write_text(cfg.model_dump_json())
    return QuantBackgroundWorker(
        config_path=config_path, env_path=tmp_path / ".env"
    ), config_path


def _scan(worker, market, when):
    scan = worker.scan_coordinator.run_scan(
        trigger_type="SCHEDULED",
        as_of=when,
        markets=[market],
        lookback_days=260,
        refresh=False,
        push_webhooks=False,
    )
    job = scan["persisted_jobs"][market.value]
    assert job["status"] == "COMPLETED", (job["end_reason"], scan["data_gaps"])
    assert job["is_complete_coverage"]
    assert not job["recovery_only"]
    return scan


def _as01_clock(worker, config_path, tmp_path, monkeypatch, px, *, quote_age_seconds=1):
    moment = [pd.Timestamp("2026-12-24 09:31", tz="Asia/Shanghai")]

    def _quote(url, **_kwargs):
        assert url == SINA_HQ_BATCH_URL + "sh600036"
        assert not store.in_critical_section()
        time = moment[0] - pd.Timedelta(seconds=quote_age_seconds)
        fields = [
            "合成标的",
            "42",
            "42",
            str(px[0]),
            "43",
            "37",
            "0",
            "0",
            "500000",
        ] + ["0"] * 21
        fields.extend([str(time.date()), time.strftime("%H:%M:%S"), "00"])
        body = f'var hq_str_sh600036="{",".join(fields)}";'
        return SimpleNamespace(
            content=body.encode("gb18030"), raise_for_status=lambda: None
        )

    monkeypatch.setattr(requests, "get", _quote)
    monkeypatch.setattr(
        "quant_system.live.ledger._utc_now_iso",
        lambda: moment[0].tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    auto = CreditAuto(worker.ledger, lambda: moment[0])
    app = create_app(config_path, enable_scheduler=False, env_path=tmp_path / ".env")
    with TestClient(app) as client:
        assert client.post("/api/credit-paper/init").json()["initial_cash"] == 200_000
        assert client.put(
            "/api/credit-paper/automation", json={"enabled": True}
        ).json()["enabled"]
    return auto, moment


def _seed_a_share(worker, bullish=True):
    stock = _make_daily_bars(280, end="2026-12-23", base_close=40, breakout=True)
    stock.loc[stock.index[-1], "turnover"] = (
        stock["close"].iloc[-1] * stock["volume"].iloc[-1]
    )
    benchmark = _make_daily_bars(280, end="2026-12-23", base_close=4000)
    if not bullish:
        close = np.linspace(4500, 3200, len(benchmark))
        benchmark = benchmark.assign(
            open=close, high=close * 1.005, low=close * 0.995, close=close
        )
    worker.warehouse.save_ohlcv(Market.A_SHARE, A_STOCK, stock, Timeframe.D1)
    worker.warehouse.save_ohlcv(Market.A_SHARE, "000300.SH", benchmark, Timeframe.D1)


def test_as01_signal_to_t1_exit_and_records(tmp_path, monkeypatch):
    worker, config_path = _worker(tmp_path, Market.A_SHARE)
    _seed_a_share(worker)
    px = [42.0]
    auto, moment = _as01_clock(worker, config_path, tmp_path, monkeypatch, px)
    scan = _scan(worker, Market.A_SHARE, A_SCAN)
    candidates = [s for s in scan["entry_signals"] if s["approved"]]
    assert [s["symbol"] for s in candidates] == [A_STOCK], scan["entry_signals"]
    signal = candidates[0]
    assert signal["signal_date"] == "2026-12-23"
    assert not worker.ledger.list_positions("OPEN")
    assert auto.run() == "CHECKED"
    assert auto.run() == "CHECKED"
    (p,) = worker.ledger.list_positions("OPEN")
    (entry,) = worker.ledger.paper_records()
    assert (entry["action"], entry["status"]) == ("buy", "filled"), entry
    assert entry["detail"]["signal"]["attempt_id"] == scan["attempt_ids"]["A_SHARE"]
    assert entry["detail"]["order"]["qty"] == p["quantity"]
    assert entry["detail"]["order"]["price"] == px[0]
    px[0] = p["current_stop_price"] - 0.01
    assert 42.0 * 0.9 < px[0] < 42
    moment[0] += pd.Timedelta(minutes=5)
    assert auto.run() == "CHECKED"
    assert worker.ledger.get_position(p["position_id"])["pending_exit"]
    assert len(service.read_ledger_rows(auto.paper)) == 1
    assert "T+1" in worker.ledger.paper_records()[0]["reason"]
    moment[0] += pd.Timedelta(days=1)
    assert auto.run() == "CHECKED"
    assert auto.run() == "NO_ACTION"
    assert not worker.ledger.list_positions("OPEN")
    buy, sell = service.read_ledger_rows(auto.paper)
    assert (buy["side"], sell["side"]) == ("buy", "sell")
    assert buy["qty"] == sell["qty"]
    state = store.read_state(auto.paper)
    assert state.positions[A_STOCK.split(".")[0]].long_qty == 0
    buy_fees = buy["fee"] + buy["tax"] + buy["transfer_fee"]
    sell_fees = sell["fee"] + sell["tax"] + sell["transfer_fee"]
    assert state.available_cash == pytest.approx(
        200_000 - buy["qty"] * buy["price"] - buy_fees, abs=0.005, rel=0
    )
    assert state.frozen_t1 == pytest.approx(
        sell["qty"] * sell["price"] - sell_fees, abs=0.005, rel=0
    )
    assert state.net_assets == pytest.approx(
        200_000 + sell["qty"] * (sell["price"] - buy["price"]) - buy_fees - sell_fees,
        abs=0.005,
        rel=0,
    )
    exit_event = worker.ledger.paper_records()[0]
    assert exit_event["detail"]["exit_reason"] == "触及保护止损"
    assert exit_event["detail"]["order"]["price"] == px[0]

    from paper_ui_check import check_paper_ui

    # Newer checks in another market must never hide the two trades on the AS01 pages.
    for index in range(65):
        worker.ledger.paper_record(
            f"demo-{index}", "OKX", "BTC-USDT-SWAP", "SKIP_ENTRY", "skipped", "测试跳过", {}
        )
    assert {row["venue"] for row in worker.ledger.paper_records()} == {"OKX"}
    check_paper_ui(config_path, tmp_path, monkeypatch)


def test_execution_history_filters_before_limit_and_matches_signal_contracts(tmp_path):
    worker, config_path = _worker(tmp_path, Market.BTC)
    ledger = worker.ledger
    for symbol, detail in [
        ("XNVDA-USDT-SWAP", {"market": "US_STOCK", "signal_symbol": "NVDA"}),
        ("XNVDA-USDT-SWAP", {"market": "US_STOCK", "signal_symbol": "XNVDA"}),
        ("NVDA-USDT-SWAP", {"market": "COMMODITY"}),
        ("NVDA-USDT-SWAP", {}), ("NVDA", {}), ("NVDAX-USDT-SWAP", {}),
    ]:
        ledger.paper_record(
            f"{symbol}-{detail}", "OKX", symbol, "SKIP_ENTRY", "skipped", "test", detail,
        )
    ledger.paper_record("stock", "AS01", A_STOCK, "buy", "filled", "", {})
    for i in range(65):
        ledger.paper_record(f"btc-{i}", "OKX", "BTC-USDT-SWAP", "SKIP_ENTRY", "skipped", "", {})
    app = create_app(config_path, enable_scheduler=False, env_path=tmp_path / ".env")
    with TestClient(app) as client:
        url = "/api/credit-paper/automation"

        def read(**params):
            result = client.get(url, params=params)
            assert result.status_code == 200, result.text
            return result.json()

        recent = read()
        assert recent["has_more"] and len(recent["records"]) == 60
        assert recent["records"][0]["event_key"] == "btc-64"
        assert [r["event_key"] for r in read(venue="AS01")["records"]] == ["stock"]
        assert read(q="600036")["records"][0]["symbol"] == A_STOCK
        assert len(read(q=" nvda ")["records"]) == 6
        exact = read(q="nvda", market="US_STOCK", venue="OKX")
        assert not exact["has_more"]
        assert [r["symbol"] for r in exact["records"]] == ["NVDA", "NVDA-USDT-SWAP", "XNVDA-USDT-SWAP"]
        assert exact["records"][-1]["detail"]["signal_symbol"] == "NVDA"
        assert read(q="BTC/USDT", market="BTC")["has_more"]
        for term in ("%", "_", "' OR 1=1 --"):
            assert read(q=term)["records"] == []
        for params in ({"venue": "LIVE"}, {"q": "A" * 65}, {"market": "BTC"},
                       {"q": "BTC", "market": "BTC", "venue": "AS01"}):
            assert client.get(url, params=params).status_code == 422
        assert read() == recent


def test_as01_bearish_benchmark_blocks_breakout(tmp_path, monkeypatch):
    worker, config_path = _worker(tmp_path, Market.A_SHARE)
    _seed_a_share(worker, bullish=False)
    auto, _ = _as01_clock(worker, config_path, tmp_path, monkeypatch, [42.0])
    scan = _scan(worker, Market.A_SHARE, A_SCAN)
    (signal,) = [s for s in scan["entry_signals"] if s["symbol"] == A_STOCK]
    assert signal["block_code"] == "A_SHARE_BENCHMARK_GATE"
    assert not signal["approved"]
    assert auto.run() == "NO_ACTION"
    assert not worker.ledger.paper_records()
    assert not service.read_ledger_rows(auto.paper)


class _DemoGateway(_FakeOKXAdapter):
    """Synthetic exchange boundary for the real OMS, protection checks and SQLite ledger."""

    def __init__(self, price, protected, delayed):
        super().__init__(
            OKXCredentials("synthetic-demo", "dummy", "dummy", simulated=True)
        )
        self.price = price
        self.protected = protected
        self.closure = None
        self.fill_ready = not delayed
        self.query_ids = []

    def _request(self, *args, **kwargs):
        raise AssertionError("Unexpected external OKX request")

    def get_orderbook_top(self, inst_id, depth=5):
        assert inst_id == "BTC-USDT-SWAP"
        return {"ask1": self.price, "bid1": self.price - 5, "spread_bps": 1.0}

    def get_order_detail(self, inst_id, ord_id=None, cl_ord_id=None):
        self.query_ids.append(cl_ord_id)
        if not self.fill_ready:
            return {
                **super().get_order_detail(inst_id, ord_id, cl_ord_id),
                "state": "live",
                "avg_px": 0.0,
                "acc_fill_sz": 0.0,
                "fee": 0.0,
            }
        return {
            **super().get_order_detail(inst_id, ord_id, cl_ord_id),
            "avg_px": self.price,
        }

    def get_pending_algo_orders(self, inst_id=None, ord_type="conditional"):
        if not self.protected or self.closure:
            return []
        return [
            {**algo, "posSide": "net"}
            for algo in super().get_pending_algo_orders(inst_id, ord_type)
        ]

    def get_open_positions(self):
        if self.closure or not self.fill_ready:
            return []
        return [
            {
                "inst_id": o["inst_id"],
                "inst_type": "SWAP",
                "direction": o["direction"].value,
                "quantity": o["size"],
                "avg_price": self.price,
                "mark_price": self.price,
                "pos_side": "net",
                "mgn_mode": self.creds.td_mode,
                "unrealized_pnl": 0.0,
            }
            for o in self.placed_orders
        ]

    def simulate_stop_execution(self, open_time):
        (order,) = self.placed_orders
        inst = order["inst_id"]
        size = order["size"]
        opened = int(open_time.timestamp() * 1000)
        price = order["stop_loss_price"]
        pnl = (price - self.price) * size * 0.01
        fee, funding = -0.8, -0.12
        self.closure = (
            [
                {
                    "instId": inst,
                    "ordId": "DEMO-1",
                    "tradeId": "OPEN-1",
                    "side": "buy",
                    "fillSz": size,
                    "ts": opened,
                }
            ],
            [
                {
                    "instId": inst,
                    "direction": "long",
                    "cTime": opened,
                    "uTime": opened + 60_000,
                    "posId": "POS-FIXTURE-1",
                    "type": "2",
                    "openMaxPos": size,
                    "closeTotalPos": size,
                    "openAvgPx": self.price,
                    "closeAvgPx": price,
                    "pnl": pnl,
                    "realizedPnl": pnl + fee + funding,
                    "fee": fee,
                    "fundingFee": funding,
                    "liqPenalty": 0,
                }
            ],
        )

    def get_exit_evidence(self, inst_id, order_id):
        assert inst_id == "BTC-USDT-SWAP"
        assert order_id == "DEMO-1"
        return self.closure


def _intent_state(ledger, client_order_id):
    with ledger._connect() as conn:
        row = conn.execute(
            "SELECT state FROM strategy_intents WHERE cl_ord_id=?", (client_order_id,)
        ).fetchone()
    return row["state"]


def _btc_breakout(tmp_path, *, short=False):
    worker, _ = _worker(tmp_path, Market.BTC)
    now = pd.Timestamp.now(tz="UTC")
    last_bar = str((now.normalize() - pd.Timedelta(days=1)).date())
    bars = _make_daily_bars(
        280, end="2026-12-23", base_close=50000 / 1.05, breakout=True
    )
    bars.index = pd.date_range(end=last_bar, periods=len(bars), name="timestamp")
    if short:
        # Mirror OHLC to produce a bearish breakdown, including the inverse high/low.
        bars[["open", "high", "low", "close"]] = 100000 - bars[["open", "low", "high", "close"]].values
    bars["turnover"] = bars["close"] * bars["volume"]
    bars["bar_source"] = "okx:swap"
    worker.warehouse.save_ohlcv(Market.BTC, "BTC/USDT", bars, Timeframe.D1)
    scan = _scan(worker, Market.BTC, now)
    (signal,) = [s for s in scan["entry_signals"] if s["approved"]]
    assert signal["symbol"] == "BTC/USDT"
    assert signal["signal_date"] == last_bar
    assert signal["direction"] == ("SHORT" if short else "LONG")

    return worker, scan, signal, now


@pytest.mark.parametrize(
    ("protected", "delayed", "write_failure"),
    [
        (True, False, False),
        (False, False, False),
        (True, True, False),
        (True, True, True),
    ],
    ids=["protected", "missing-stop", "delayed-fill", "delayed-fill-write-rollback"],
)
def test_btc_scan_to_okx_accept_fill_protect_and_deduplicate(
    tmp_path, monkeypatch, protected, delayed, write_failure
):
    worker, scan, signal, now = _btc_breakout(tmp_path)
    adapter = _DemoGateway(signal["entry_price"], protected, delayed)
    worker.ledger.save_okx_auto_config({"enabled": True, "allowed_markets": ["BTC"]})
    trader = OKXDemoAutoTrader(
        worker.cfg, worker.warehouse, worker.ledger, worker.scanner, adapter
    )
    first = trader.run_cycle(scan_result=scan, push_webhooks=False)
    assert first["orders_sent"] == 1, first
    (sent,) = adapter.placed_orders
    assert sent["stop_loss_price"] == signal["stop_price"]
    (order,) = worker.ledger.list_oms_orders()
    if delayed:
        assert order["state"] == "PENDING_RECONCILIATION"
        assert not worker.ledger.list_positions("OPEN")
        assert (
            ReplayableExecutionLedger(worker.ledger).snapshot_summary().fills_count == 0
        )
        assert (
            trader.run_cycle(scan_result=scan, push_webhooks=False)["orders_sent"] == 0
        )
        assert len(adapter.placed_orders) == 1
        adapter.fill_ready = True
        if write_failure:
            before = worker.ledger.get_market_accounts()
            assert _intent_state(worker.ledger, order["cl_ord_id"]) == "SUBMITTED"
            write_fill = ReplayableExecutionLedger.record_cumulative_fill_snapshot
            attempts = []

            def fail_after_insert(event_ledger, **snapshot):
                assert write_fill(event_ledger, **snapshot)["inserted"]
                attempts.append(snapshot["cl_ord_id"])
                raise OSError("synthetic storage interruption after the fill insert")

            with monkeypatch.context() as fault:
                fault.setattr(
                    ReplayableExecutionLedger,
                    "record_cumulative_fill_snapshot",
                    fail_after_insert,
                )
                PositionReconciler(
                    worker.cfg, worker.ledger, adapter
                ).recover_pending_entries()
            assert attempts == [order["cl_ord_id"]]
            assert (
                worker.ledger.get_oms_order(order["cl_ord_id"])["state"]
                == "PENDING_RECONCILIATION"
            )
            assert _intent_state(worker.ledger, order["cl_ord_id"]) == "SUBMITTED"
            assert not worker.ledger.list_positions("OPEN")
            assert worker.ledger.get_market_accounts() == before
            assert (
                ReplayableExecutionLedger(worker.ledger).snapshot_summary().fills_count
                == 0
            )
        trader = OKXDemoAutoTrader(
            worker.cfg, worker.warehouse, worker.ledger, worker.scanner, adapter
        )
        assert (
            trader.run_cycle(scan_result=scan, push_webhooks=False)["orders_sent"] == 0
        )
        assert len(adapter.placed_orders) == 1
        assert set(adapter.query_ids) == {order["cl_ord_id"]}
    (mirror,) = worker.ledger.list_positions("OPEN")
    assert mirror["quantity"] == pytest.approx(sent["size"] * 0.01)
    (record,) = worker.ledger.paper_records()
    assert (record["venue"], record["status"], record["action"]) == (
        "OKX",
        "PENDING_RECONCILIATION" if delayed else "FILLED",
        "AUTO_ENTRY_OCO",
    )
    assert record["detail"]["signal_date"] == signal["signal_date"]
    (order,) = worker.ledger.list_oms_orders()
    assert order["state"] == "FILLED"
    assert order["cl_ord_id"] == record["detail"]["cl_ord_id"]
    assert _intent_state(worker.ledger, order["cl_ord_id"]) == "FILLED"
    assert ReplayableExecutionLedger(worker.ledger).snapshot_summary().fills_count == 1
    second = trader.run_cycle(scan_result=scan, push_webhooks=False)
    assert second["orders_sent"] == 0 and len(adapter.placed_orders) == 1
    if protected:
        assert second["status"] == "EXECUTED_OK", second
        report = worker.ledger.get_last_reconcile_report()
        assert report["status"] == "MATCHED"
        (coverage,) = report["coverage"]
        assert coverage["verified"] and coverage["protected"] == pytest.approx(
            sent["size"]
        )
        adapter.simulate_stop_execution(now)
        reconciler = PositionReconciler(worker.cfg, worker.ledger, adapter)
        assert reconciler.reconcile(push_wechat=False)["status"] == "MATCHED"
        closed = worker.ledger.get_position(mirror["position_id"])
        assert closed["status"] == "CLOSED"
        assert closed["exit_price"] == signal["stop_price"]
        expected_net = (
            (closed["exit_price"] - mirror["avg_entry_price"]) * mirror["quantity"]
            - 0.8
            - 0.12
        )
        assert closed["realized_pnl"] == pytest.approx(expected_net)
        assert reconciler.reconcile(push_wechat=False)["status"] == "MATCHED"
        assert len(worker.ledger.list_positions("CLOSED")) == 1
    else:
        assert second["status"] == "BLOCKED_KILL_SWITCH", second
        assert "PROTECTION_MISSING" in worker.ledger.get_kill_switch()["reason"]
        assert not worker.ledger.get_okx_auto_config()["enabled"]


@pytest.mark.parametrize(
    "evidence",
    [
        "missing",
        "empty",
        "incomplete",
        "wrong-config",
        "wrong-rule-version",
        "wrong-market",
        "string-coverage",
        "recovery",
    ],
)
def test_btc_rejects_incomplete_or_recovery_scan(tmp_path, evidence):
    worker, scan, signal, _ = _btc_breakout(tmp_path)
    if evidence == "missing":
        del scan["persisted_jobs"]
    elif evidence == "empty":
        scan["persisted_jobs"] = {}
    elif evidence == "incomplete":
        scan["persisted_jobs"]["BTC"]["is_complete_coverage"] = False
    elif evidence == "wrong-config":
        scan["persisted_jobs"]["BTC"]["config_hash"] = "obsolete-config"
    elif evidence == "wrong-rule-version":
        scan["persisted_jobs"]["BTC"]["rule_version"] = "obsolete-strategy"
    elif evidence == "wrong-market":
        scan["persisted_jobs"]["BTC"]["market"] = "US_STOCK"
    elif evidence == "string-coverage":
        scan["persisted_jobs"]["BTC"]["is_complete_coverage"] = "false"
    elif evidence == "recovery":
        scan["recovery_only"] = True

    adapter = _DemoGateway(signal["entry_price"], True, False)
    worker.ledger.save_okx_auto_config({"enabled": True, "allowed_markets": ["BTC"]})
    trader = OKXDemoAutoTrader(
        worker.cfg, worker.warehouse, worker.ledger, worker.scanner, adapter
    )
    run = trader.run_cycle(scan_result=scan, push_webhooks=False)
    assert run["orders_sent"] == 0, run
    assert not adapter.placed_orders
    assert not worker.ledger.list_oms_orders()
    assert not worker.ledger.list_positions("OPEN")
    replay = ReplayableExecutionLedger(worker.ledger).snapshot_summary()
    assert replay.intents_count == replay.fills_count == 0


@pytest.mark.parametrize(
    ("time_of_day", "quote_age_seconds", "expected"),
    [
        ("09:30:59", 1, "closed"),
        ("09:31:00", 1, "filled"),
        ("09:32:00", 60, "filled"),
        ("09:32:00", 61, "bad-quote"),
        ("09:32:00", -1, "bad-quote"),
        ("09:45:59", 1, "filled"),
        ("09:46:00", 1, "entry-ended"),
    ],
    ids=[
        "pre-open",
        "first-second",
        "quote-age-60",
        "quote-age-61",
        "quote-in-future",
        "last-second",
        "entry-ended",
    ],
)
def test_as01_entry_time_and_quote_age(
    tmp_path, monkeypatch, time_of_day, quote_age_seconds, expected
):
    worker, config_path = _worker(tmp_path, Market.A_SHARE)
    _seed_a_share(worker)
    auto, moment = _as01_clock(
        worker,
        config_path,
        tmp_path,
        monkeypatch,
        [42.0],
        quote_age_seconds=quote_age_seconds,
    )
    scan = _scan(worker, Market.A_SHARE, A_SCAN)
    assert [sig["symbol"] for sig in scan["entry_signals"] if sig["approved"]] == [
        A_STOCK
    ]
    moment[0] = pd.Timestamp(f"2026-12-24 {time_of_day}", tz="Asia/Shanghai")
    if expected == "bad-quote":
        with pytest.raises(RuntimeError, match="无法核验模拟行情"):
            auto.run()
        (event,) = worker.ledger.paper_records()
        assert (event["status"], event["symbol"]) == ("skipped", A_STOCK)
    elif expected == "closed":
        assert auto.run() == "CLOSED"
    elif expected == "entry-ended":
        assert auto.run() == "NO_ACTION"
    else:
        assert auto.run() == "CHECKED"
        (event,) = worker.ledger.paper_records()
        assert event["status"] == "filled"
        assert (
            event["detail"]["order"]["price_fetched_at"]
            == (moment[0] - pd.Timedelta(seconds=quote_age_seconds)).isoformat()
        )
        assert len(worker.ledger.list_positions("OPEN")) == 1
        (order,) = service.read_ledger_rows(auto.paper)
        assert order["order_id"] == event["detail"]["order"]["order_id"]
        return

    assert not worker.ledger.list_positions("OPEN")
    assert not service.read_ledger_rows(auto.paper)


class _PartialFillGateway(_DemoGateway):
    """Return successive cumulative reports for the same accepted order."""

    def __init__(self, price):
        super().__init__(price, protected=True, delayed=True)
        self.cumulative = {"state": "live", "acc_fill_sz": 0, "avg_px": 0.0, "fee": 0.0}

    def publish(self, state, quantity, average, fee):
        self.fill_ready = quantity > 0
        self.cumulative = {
            "state": state,
            "acc_fill_sz": quantity,
            "avg_px": average,
            "fee": fee,
        }

    def get_order_detail(self, inst_id, ord_id=None, cl_ord_id=None):
        return {
            **super().get_order_detail(inst_id, ord_id, cl_ord_id),
            **self.cumulative,
        }

    def get_open_positions(self):
        return [
            {
                **position,
                "quantity": self.cumulative["acc_fill_sz"],
                "avg_price": self.cumulative["avg_px"],
            }
            for position in super().get_open_positions()
        ]

    def get_pending_algo_orders(self, inst_id=None, ord_type="conditional"):
        if not self.fill_ready:
            return []
        return [
            {**algo, "sz": str(self.cumulative["acc_fill_sz"])}
            for algo in super().get_pending_algo_orders(inst_id, ord_type)
        ]


def test_btc_partial_fill_vwap_cancel_remainder_and_repeated_report(tmp_path):
    worker, scan, signal, _ = _btc_breakout(tmp_path)
    adapter = _PartialFillGateway(signal["entry_price"])
    ledger = worker.ledger
    ledger.save_okx_auto_config({"enabled": True, "allowed_markets": ["BTC"]})
    trader = OKXDemoAutoTrader(
        worker.cfg, worker.warehouse, ledger, worker.scanner, adapter
    )
    assert trader.run_cycle(scan_result=scan, push_webhooks=False)["orders_sent"] == 1
    (order,) = ledger.list_oms_orders()
    assert order["requested_sz"] > 5
    client_id = order["cl_ord_id"]
    assert order["state"] == "PENDING_RECONCILIATION"
    assert not ledger.list_positions("OPEN")

    reconciler = PositionReconciler(worker.cfg, ledger, adapter)
    replay_ledger = ReplayableExecutionLedger(ledger)
    reconciler.recover_pending_entries()
    assert replay_ledger.snapshot_summary().fills_count == 0

    first_average = signal["entry_price"] - 10
    final_average = signal["entry_price"] - 4
    stages = [
        ("partially_filled", 2, first_average, -0.20, "PARTIALLY_FILLED", 1),
        ("partially_filled", 5, final_average, -0.50, "PARTIALLY_FILLED", 2),
        ("canceled", 5, final_average, -0.50, "PARTIALLY_FILLED_CANCELED", 2),
    ]
    position_ids = set()
    for state, quantity, average, fee, expected_state, expected_fill_events in stages:
        adapter.publish(state, quantity, average, fee)
        report = reconciler.reconcile(push_wechat=False)
        (coverage,) = report["coverage"]
        assert coverage["verified"]
        assert coverage["contracts"] == coverage["protected"] == quantity
        if state == "canceled":
            assert report["status"] == "MATCHED"
            assert not ledger.list_pending_oms_orders()
        else:
            assert {d["type"] for d in report["discrepancies"]} == {"PENDING_ORDER"}
            assert len(ledger.list_pending_oms_orders()) == 1

        (recorded_order,) = ledger.list_oms_orders()
        assert recorded_order["cl_ord_id"] == client_id
        assert recorded_order["state"] == expected_state
        assert recorded_order["filled_sz"] == quantity
        assert recorded_order["avg_fill_price"] == average
        assert recorded_order["fee_paid"] == pytest.approx(fee)
        assert _intent_state(ledger, client_id) == expected_state
        (position,) = ledger.list_positions("OPEN")
        position_ids.add(position["position_id"])
        assert position["quantity"] == pytest.approx(quantity * 0.01)
        assert position["avg_entry_price"] == average

        summary = replay_ledger.snapshot_summary()
        assert summary.intents_count == 1
        assert summary.fills_count == expected_fill_events
        (cycle,) = summary.cycles.values()
        assert float(cycle["open_qty"]) == quantity
        assert float(cycle["total_fees"]) == pytest.approx(fee, abs=1e-8, rel=0)
        assert len(adapter.placed_orders) == 1

        # The same cumulative response while pending and again after cancellation
        # preserves the same position, fee total and fill events.
        assert reconciler.reconcile(push_wechat=False)["status"] == report["status"]
        repeated = replay_ledger.snapshot_summary()
        assert repeated.fills_count == expected_fill_events
        assert repeated.cycles == summary.cycles
        assert ledger.get_oms_order(client_id)["state"] == expected_state

    assert len(position_ids) == 1
    assert set(adapter.query_ids) == {client_id}
    assert trader.run_cycle(scan_result=scan, push_webhooks=False)["orders_sent"] == 0
    assert len(adapter.placed_orders) == 1
    (cycle,) = replay_ledger.snapshot_summary().cycles.values()
    assert float(cycle["avg_entry"]) == pytest.approx(final_average, abs=0.005, rel=0)


def test_btc_unlisted_in_demo_records_skipped_without_order(tmp_path, monkeypatch):
    worker, scan, signal, _ = _btc_breakout(tmp_path)
    adapter = _DemoGateway(signal["entry_price"], True, False)
    monkeypatch.setattr(
        adapter, "discover_instruments", lambda _targets: {"mapped_watchlist": []}
    )
    worker.ledger.save_okx_auto_config({"enabled": True, "allowed_markets": ["BTC"]})
    trader = OKXDemoAutoTrader(
        worker.cfg, worker.warehouse, worker.ledger, worker.scanner, adapter
    )
    run = trader.run_cycle(scan_result=scan, push_webhooks=False)

    assert run["orders_sent"] == 0
    (event,) = worker.ledger.paper_records()
    assert event["action"] == "DEMO_VENUE_UNLISTED"
    assert event["status"] == "skipped"
    assert event["symbol"] == "BTC-USDT-SWAP"
    assert event["detail"]["signal_symbol"] == signal["symbol"]
    assert event["detail"]["market"] == "BTC"
    assert event["detail"]["signal_date"] == signal["signal_date"]
    assert event["detail"]["direction"] == signal["direction"]
    assert not adapter.placed_orders
    assert not worker.ledger.list_oms_orders()
    assert not worker.ledger.list_positions("OPEN")


@pytest.mark.parametrize("size, reason", [(0, "不足最小下单量"), (10**9, "超过单笔风险预算")])
def test_btc_size_skip_leaves_auditable_reason_without_order(tmp_path, monkeypatch, size, reason):
    worker, scan, signal, _ = _btc_breakout(tmp_path)
    adapter = _DemoGateway(signal["entry_price"], True, False)
    monkeypatch.setattr(adapter, "convert_base_qty_to_okx_sz", lambda *_: size)
    worker.ledger.save_okx_auto_config({"enabled": True, "allowed_markets": ["BTC"]})
    trader = OKXDemoAutoTrader(
        worker.cfg, worker.warehouse, worker.ledger, worker.scanner, adapter
    )
    run = trader.run_cycle(scan_result=scan, push_webhooks=False)
    assert run["orders_sent"] == 0
    (event,) = worker.ledger.paper_records()
    assert event["status"] == "skipped" and reason in event["reason"]
    assert event["detail"]["signal_date"] == signal["signal_date"]
    assert not adapter.placed_orders
    assert not worker.ledger.list_oms_orders()
