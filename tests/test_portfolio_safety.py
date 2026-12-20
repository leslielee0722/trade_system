"""Offline execution faults and portfolio invariants. Never connects to an exchange."""

from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

from quant_system.backtest.framework_engine import FrameworkPortfolioBacktester
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market
from quant_system.execution.okx_adapter import OKXCredentials, OKXExecutionAdapter
from quant_system.execution.okx_auto_trader import OKXDemoAutoTrader
from quant_system.execution.oms import PositionReconciler
from quant_system.live.ledger import PortfolioLedger

INST = "BTC-USDT-SWAP"


@pytest.fixture
def env(tmp_path):
    cfg = load_config("config/default.yaml")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)
    adapter = Mock(spec=OKXExecutionAdapter)
    adapter.creds = OKXCredentials("fake", "fake", "fake", simulated=True)
    adapter.get_open_positions.return_value = []
    adapter.get_pending_orders.return_value = []
    adapter.all_pending_algos.return_value = []
    adapter.get_instrument_spec.return_value = {"ct_val": 0.01}
    adapter.cancel_all_pending_orders.return_value = {}
    return cfg, ledger, adapter


@pytest.mark.parametrize(
    "overrides,covered",
    [
        ({"sz": "1"}, 1),
        ({"side": "buy"}, 0),
        ({"state": "canceled"}, 0),
        ({"slTriggerPx": "47999"}, 0),
        ({"slTriggerPx": "51000"}, 0),
        ({"tdMode": "isolated"}, 0),
        ({"posSide": "short"}, 0),
        ({"sz": "NaN"}, 0),
        ({"sz": "0", "closeFraction": "1"}, 10),
        ({}, 10),
    ],
)
def test_stop_requires_full_unique_active_protection(env, overrides, covered):
    cfg, book, exchange = env
    book.open_manual_position(Market.BTC, "BTC/USDT", Direction.LONG, 50000, 0.1, 48000)
    exchange.get_open_positions.return_value = [
        dict(
            inst_id=INST,
            direction="LONG",
            pos_side="long",
            mgn_mode="cross",
            quantity=10,
            avg_price=50000,
            mark_price=51000,
        )
    ]
    order = dict(
        instId=INST,
        algoId="1",
        state="live",
        side="sell",
        posSide="long",
        tdMode="cross",
        sz="10",
        slTriggerPx="48000",
        ordType="conditional",
    )
    order.update(overrides)
    exchange.get_pending_algo_orders.return_value = [order] * 10
    result = PositionReconciler(cfg, book, exchange).reconcile(push_wechat=False)
    assert result["coverage"][0]["protected"] == covered
    assert result["coverage"][0]["verified"] == (covered == 10)
    assert result["status"] == ("MATCHED" if covered == 10 else "MISMATCH")


@pytest.mark.parametrize(
    "fault", ["cancel", "regular", "algo", "initial", "requery", None]
)
def test_flatten_requires_confirmed_cancel_and_empty_exchange(env, fault):
    cfg, book, exchange = env
    if fault == "cancel":
        exchange.cancel_all_pending_orders.side_effect = [TimeoutError("cancel"), {}]
    elif fault == "regular":
        exchange.get_pending_orders.return_value = [{"ordId": "42"}]
    elif fault == "algo":
        exchange.all_pending_algos.return_value = [{"algoId": "42"}]
    elif fault == "initial":
        exchange.get_open_positions.side_effect = TimeoutError("initial")
    elif fault == "requery":
        exchange.get_open_positions.side_effect = [[], TimeoutError("requery"), []]
    result = OKXDemoAutoTrader(
        cfg, Mock(), book, Mock(), exchange
    ).emergency_flatten_all("test", False)
    assert result["status"] == ("FLATTEN_FAILED" if fault else "FLATTEN_CONFIRMED")
    assert book.get_last_flatten_report()["status"] == result["status"]
    assert book.get_kill_switch()["mode"] == (
        "EMERGENCY_FLATTEN" if fault else "BLOCK_NEW_ORDERS"
    )
    if fault in {"initial", "requery", "algo", "regular"}:
        assert result["remaining_positions_count"] is None


@pytest.mark.parametrize(
    "state,size,final",
    [
        ("filled", 10, "FILLED"),
        ("canceled", 3, "PARTIALLY_FILLED_CANCELED"),
    ],
)
def test_recover_cumulative_fill_once_across_restart(env, tmp_path, state, size, final):
    cfg, book, exchange = env
    book.create_oms_order(
        "entry",
        "BTC",
        "BTC/USDT",
        INST,
        "LONG",
        "limit",
        10,
        48000,
        2,
        True,
        ref_price=50000,
        ct_val=0.01,
        mirror_entry=True,
    )
    book.update_oms_order("entry", state="SUBMITTED", exchange_ord_id="123")
    partial = dict(
        state="partially_filled", acc_fill_sz=3, avg_px=50000, fee=1, cl_ord_id="entry"
    )
    exchange.get_order_detail.return_value = partial
    PositionReconciler(cfg, book, exchange).recover_pending_entries()
    book = PortfolioLedger(tmp_path / "ledger.db", cfg)
    rec = PositionReconciler(cfg, book, exchange)
    rec.recover_pending_entries()
    assert book.list_positions("OPEN")[0]["quantity"] == pytest.approx(0.03)
    price = 50100 if size == 10 else 50000
    exchange.get_order_detail.return_value = {
        **partial,
        "state": state,
        "acc_fill_sz": size,
        "avg_px": price,
    }
    rec.recover_pending_entries()
    rec.recover_pending_entries()
    book.update_oms_order("entry", state="SUBMITTED")
    assert book.get_oms_order("entry")["state"] == final
    assert not book.list_pending_oms_orders()
    (pos,) = book.list_positions("OPEN")
    assert pos["quantity"] == pytest.approx(size * 0.01)
    assert pos["avg_entry_price"] == price
    account = next(a for a in book.get_market_accounts() if a["market"] == "BTC")
    assert account["active_cash"] == pytest.approx(
        account["initial_capital"] - price * size * 0.01 / 2
    )
    exchange.place_confirmed_order.assert_not_called()


def test_created_order_reserves_market_slot(env):
    cfg, book, _ = env
    cfg.markets[Market.US_STOCK].max_open_positions = 1
    book.create_oms_order(
        "one", "US_STOCK", "AAPL", "AAPL-USDT-SWAP", "LONG", "limit", 1, 90, 2, True
    )
    with pytest.raises(ValueError, match="名额"):
        book.create_oms_order(
            "two", "US_STOCK", "MSFT", "MSFT-USDT-SWAP", "LONG", "limit", 1, 90, 2, True
        )


@pytest.mark.parametrize("algo,limit", [(True, 10), (False, 20)])
def test_cancellation_batches_require_individual_ack(env, algo, limit):
    adapter = OKXExecutionAdapter(env[2].creds)
    key = "algoId" if algo else "ordId"
    orders = [{"instId": INST, key: str(i)} for i in range(limit + 1)]

    def cancel(*args, body_obj, **kwargs):
        return {"data": [{**r, "sCode": "0"} for r in body_obj]}

    adapter._request = Mock(side_effect=cancel)
    assert adapter._cancel_batches(orders, algo=algo) == [o[key] for o in orders]
    assert [len(c.kwargs["body_obj"]) for c in adapter._request.call_args_list] == [
        limit,
        1,
    ]
    adapter._request = Mock(return_value={"data": []})
    with pytest.raises(RuntimeError, match="撤单"):
        adapter._cancel_batches(orders, algo=algo)


def test_backtest_same_bar_competition_is_independent_of_symbol_order():
    cfg = load_config("config/tony_safe_paper.yaml")
    market = Market.US_STOCK
    cfg.markets[market].max_open_positions = 1
    close = np.r_[np.linspace(100, 130, 140), np.linspace(127, 100, 10)]
    bars = pd.DataFrame(
        dict(
            open=close - 0.1,
            high=close + 0.1,
            low=close - 0.2,
            close=close,
            volume=1000,
        ),
        index=pd.date_range("2024-01-01", periods=len(close)),
    )
    symbols = ["MSFT", "AAPL", "NVDA"]

    def replay(order):
        return FrameworkPortfolioBacktester(cfg).run(
            {market: {sym: bars for sym in order}}
        )

    a, b = replay(symbols), replay(reversed(symbols))
    assert a.trades and a.trades == b.trades
    assert a.trades[0].symbol == "AAPL"
    pd.testing.assert_frame_equal(a.equity_curve, b.equity_curve)
    assert a.market_curves[market]["open_symbols"].max() == 1
    assert a.global_summary.max_effective_leverage == round(
        a.equity_curve.gross_leverage.max(), 3
    )
    assert a.global_summary.liquidation_count is None


def test_transport_error_keeps_order_frozen_without_retry(env):
    from quant_system.execution.oms import OrderManagementSystem

    cfg, book, exchange = env
    exchange.place_confirmed_order.side_effect = ConnectionResetError(
        "connection reset"
    )
    oms = OrderManagementSystem(cfg, book, exchange)
    args = dict(
        market=Market.BTC,
        symbol="BTC/USDT",
        inst_id=INST,
        direction=Direction.LONG,
        size=2,
        stop_loss_price=48000,
        ref_price=50000,
        ct_val=0.01,
        idempotency_nonce="fixed",
    )
    with pytest.raises(ConnectionResetError):
        oms.submit_okx_order(**args)
    assert book.list_pending_oms_orders()[0]["state"] == "UNKNOWN_NEED_CHECK"
    assert oms.submit_okx_order(**args)["status"] == "IDEMPOTENT_REPLAY"
    exchange.place_confirmed_order.assert_called_once()


@pytest.mark.parametrize(
    "row", [{}, {"tickSz": "0.1", "lotSz": "1", "minSz": "1", "lever": "10"}]
)
def test_missing_contract_face_value_cannot_be_assumed(env, row):
    adapter = OKXExecutionAdapter(env[2].creds)
    adapter._request = Mock(return_value={"data": [row]})
    with pytest.raises(ValueError, match="规格"):
        adapter.get_instrument_spec(INST)


def test_manual_stop_api_checks_environment_and_replaces_only_verified_stop(
    env, tmp_path, monkeypatch
):
    import yaml
    from fastapi.testclient import TestClient
    from quant_system.api.server import create_app

    cfg, _, _ = env
    for key in (
        "DASHBOARD_USER",
        "DASHBOARD_PASSWORD",
        "OKX_API_KEY",
        "OKX_API_SECRET",
        "OKX_PASSPHRASE",
    ):
        monkeypatch.delenv(key, raising=False)
    cfg.system.data_dir = str(tmp_path / "data")
    cfg.system.reports_dir = str(tmp_path / "reports")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")))
    credentials = tmp_path / ".env"
    credentials.write_text(
        "OKX_API_KEY=fake\nOKX_API_SECRET=fake\nOKX_PASSPHRASE=fake\nOKX_SIMULATED=true\n"
    )
    calls = []

    def replace(
        self, inst_id, direction, total_size, new_stop_loss_price, mgn_mode, pos_side
    ):
        calls.append((inst_id, direction, total_size, new_stop_loss_price))
        if len(calls) > 1:
            raise TimeoutError("not verified")
        return {"stop_loss_price": "48500.1"}

    monkeypatch.setattr(OKXExecutionAdapter, "replace_position_stop_loss", replace)
    client = TestClient(create_app(path, enable_scheduler=False, env_path=credentials))
    url = "/api/okx/positions/stop"
    body = {
        "inst_id": INST,
        "direction": "LONG",
        "size": 10,
        "new_stop_price": 48500.11,
        "simulated": True,
    }
    assert client.post(url, json={**body, "simulated": False}).status_code == 409
    result = client.post(url, json=body)
    assert result.status_code == 200
    assert float(result.json()["new_stop_price"]) == 48500.1
    assert calls == [(INST, Direction.LONG, 10, 48500.11)]
    assert client.post(url, json=body).status_code == 502
    assert client.get("/api/okx/reconcile").json()["status"] == "UNKNOWN"


def test_managed_stops_survive_unverified_replacement(env):
    adapter = OKXExecutionAdapter(env[2].creds)
    adapter.get_instrument_spec = Mock(
        return_value={"tick_sz_str": "0.1", "lot_sz_str": "0.01"}
    )
    adapter.get_open_positions = Mock(
        return_value=[
            dict(
                inst_id=INST,
                direction="LONG",
                pos_side="long",
                mgn_mode="cross",
                quantity=10,
                mark_price=50000,
            )
        ]
    )
    old = dict(
        instId=INST,
        algoId="old",
        algoClOrdId="QSL123",
        slTriggerPx="48000",
        side="sell",
        posSide="long",
        tdMode="cross",
    )
    adapter.get_pending_algo_orders = Mock(return_value=[old])
    adapter._request = Mock(return_value={"data": [{"sCode": "0", "algoId": "new"}]})
    with pytest.raises(RuntimeError, match="保留原保护"):
        adapter.replace_position_stop_loss(
            INST, Direction.LONG, 10, 48500, "cross", "long"
        )
    adapter._request.assert_called_once()
    assert adapter._request.call_args.args[1].endswith("/order-algo")
    with pytest.raises(RuntimeError, match="数量不符"):
        adapter.replace_position_stop_loss(
            INST, Direction.LONG, 5, 48500, "cross", "long"
        )
    adapter._request.assert_called_once()
