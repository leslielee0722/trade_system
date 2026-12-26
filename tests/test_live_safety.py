"""Synthetic authenticated drills for the manual OKX desk. All exchange traffic is intercepted."""

import json
import sqlite3
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

import pandas as pd
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_manual_live import LIVE, OP, READER, preview, selection
from test_manual_live import desk as desk
from test_manual_live import unmonitored_desk as unmonitored_desk

from quant_system.execution.live_account import (
    AccountBlocked,
    LiveLimits,
    account_lock,
    daily_risk,
    get_state,
    live_book,
    live_credentials,
    save_state,
)
from quant_system.execution.live_authority import (
    LiveBlocked,
    LivePermit,
    confirmed_submission,
    live_headers,
)
from quant_system.execution.live_supervision import watch_live_account
from quant_system.execution.okx_adapter import OKXExecutionAdapter
from quant_system.ops.live_backup import books
from quant_system.ops.offsite_backup import (
    create_encrypted_state_bundle,
    verify_encrypted_backup_restore,
)


def info(c):
    response = c.get(LIVE, auth=OP)
    assert response.status_code == 200, response.text
    return response.json()


def submit(c, approval):
    return c.post(LIVE + "/confirm", json=approval, auth=OP)


def opened(c):
    body = selection(c)
    response = submit(c, preview(c, body))
    assert response.status_code == 200 and response.json()["status"] == "FILLED", response.text
    return {**body, "action": "CLOSE"}


def watch(worker, fake):
    return watch_live_account(worker.ledger, worker.env_store, adapter_factory=lambda _: fake)


def config(worker, key, value):
    with worker.env_store.env_path.open("a") as handle:
        handle.write(f"OKX_LIVE_{key}={value}\n")


def test_two_windows_and_overlapping_confirm_do_not_replay(desk):
    c, worker, fake, app = desk
    body = selection(c)
    first, second = (preview(c, body) for _ in range(2))
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = [r.status_code for r in pool.map(lambda msg: submit(c, msg), [first, second, first])]
    assert sorted(results) == [200, 409, 409]
    for approval in [first, second]:
        assert submit(c, approval).status_code == 409
    assert len(fake.placed_orders) == len(info(c)["orders"]) == 1
    assert len([r for r in info(c)["confirmations"] if r["state"] == "FILLED"]) == 1
    assert not worker.ledger.list_oms_orders()


def test_cookie_bound_preview_and_no_secrets_in_validation_errors(desk):
    c, worker, fake, app = desk
    with TestClient(app) as other:
        for client in [c, other]:
            assert (
                client.post("/api/auth/login", json={"username": OP[0], "password": OP[1]}).status_code
                == 200
            )
        body = selection(c)
        approval = preview(c, body)
        assert other.post(LIVE + "/confirm", json=approval).status_code == 409
        assert other.post(LIVE + "/cancel", json={"ticket": approval["ticket"]}).status_code == 409
        response = c.post(LIVE + "/confirm", json={**approval, "unexpected": approval["ticket"]})
        assert response.status_code == 422 and approval["ticket"] not in response.text
        assert (
            c.post(
                LIVE + "/confirm", headers={"origin": "https://irrelevant.example"}, json=approval
            ).status_code
            == 403
        )
        book = live_book(worker.cfg, fake.creds)
        with book._connect() as db:
            assert approval["ticket"] not in repr(
                [tuple(r) for r in db.execute("SELECT * FROM live_confirmations")]
            )
        assert c.post("/api/auth/logout").status_code == 200
        assert c.post(LIVE + "/confirm", json=approval).status_code == 401
        assert not fake.placed_orders
    reader = c.get(LIVE, auth=READER).json()
    assert not reader["operator"] and not reader.get("account") and not reader["events"]
    assert c.post(LIVE + "/pause", auth=READER).status_code == 403


def test_pause_revokes_open_not_paper_or_reductions_and_resume_is_cas(desk):
    c, worker, fake, _ = desk
    approval = preview(c, selection(c))
    assert c.post(LIVE + "/pause", auth=OP).status_code == 200
    assert submit(c, approval).status_code == 409
    first = info(c)["lock"]["lock_id"]
    assert not fake.placed_orders and not worker.ledger.get_kill_switch()["active"]
    assert c.post(LIVE + "/pause", auth=OP).status_code == 200

    def resume(key):
        return c.post(LIVE + "/resume", auth=OP, json={"confirmation": "恢复实盘开仓", "lock_id": key})

    assert resume(first).status_code == 409
    second = info(c)["lock"]["lock_id"]
    assert second != first
    assert resume(second).status_code == 200
    assert resume(second).status_code == 409
    assert submit(c, approval).status_code == 409
    close = opened(c)
    assert c.post(LIVE + "/pause", auth=OP).status_code == 200
    worker.ledger.set_kill_switch(True, "paper test")
    config(worker, "MAX_LOSS_USDT", "bad")
    assert submit(c, preview(c, close)).json()["status"] == "REDUCE_SUBMITTED"
    assert len(fake.closes) == 1
    assert info(c)["lock"]["active"]


@pytest.mark.parametrize(
    "change",
    [
        "uid",
        "withdraw",
        "read_only",
        "unsupported_mode",
        "leverage",
        "bid",
        "category",
        "face",
        "depth",
        "stale_mark",
        "stop",
        "cash",
        "limits",
        "deploy",
        "untracked_order",
        "untracked_algo",
    ],
)
def test_changes_between_preview_and_confirm_are_rechecked(desk, monkeypatch, change):
    c, worker, fake, _ = desk
    assert c.post("/api/auth/login", json={"username": OP[0], "password": OP[1]}).status_code == 200
    approval = preview(c, selection(c))
    inst = "BTC-USDT-SWAP"
    original = fake.get_live_account()
    spec = fake.get_instrument_spec(inst)
    book = fake.get_orderbook_top(inst)
    if change in {"uid", "withdraw", "read_only", "unsupported_mode"}:
        changes = {
            "uid": {"account": "new"},
            "withdraw": {"permission": "read_only,trade,withdraw"},
            "read_only": {"permission": "read_only"},
            "unsupported_mode": {"level": "4"},
        }
        monkeypatch.setattr(fake, "get_live_account", lambda: {**original, **changes[change]})
    elif change in {"category", "face"}:
        monkeypatch.setattr(
            fake,
            "get_instrument_spec",
            lambda *_: {**spec, **({"ct_val_ccy": "ETH"} if change == "face" else {"category": "3"})},
        )
    elif change in {"bid", "depth"}:
        book.update({"bid1": fake.price / 2} if change == "bid" else {"asks": [(fake.price, 0.001)]})
        monkeypatch.setattr(fake, "get_orderbook_top", lambda *args, **kw: book)
    elif change in {"stale_mark", "stop"}:
        mark = fake.get_mark_quote(inst)
        mark.update({"ts": int(time.time() * 1000) - 20000} if change == "stale_mark" else {"price": 1})
        monkeypatch.setattr(fake, "get_mark_quote", lambda *_: mark)
    elif change == "cash":
        bal = fake.get_account_balance()
        monkeypatch.setattr(fake, "get_account_balance", lambda: {**bal, "details": []})
    elif change == "limits":
        config(worker, "MAX_DAILY_ENTRIES", "2")
    elif change == "leverage":
        monkeypatch.setattr(fake, "get_live_account", lambda: {**original, "mode": "long_short_mode"})
    elif change == "deploy":
        monkeypatch.setenv("DEPLOYMENT_COMMIT", "next-release")
    elif change == "untracked_order":
        monkeypatch.setattr(fake, "get_pending_orders", lambda *_: [{"clOrdId": "outside"}])
    else:
        monkeypatch.setattr(fake, "all_pending_algos", lambda *_: [{"instId": inst}])
    result = submit(c, approval)
    assert result.status_code == 409, result.text
    assert not fake.placed_orders and not fake.closes


@pytest.mark.parametrize(
    "key,raw",
    [
        ("MAX_NOTIONAL_USDT", "1"),
        ("MAX_LOSS_USDT", "0.0001"),
        ("MAX_TOTAL_USDT", "1"),
        ("MAX_DAILY_ENTRIES", "1.5"),
        ("MAX_DAILY_DRAWDOWN_PCT", "inf"),
        ("MAX_LOSS_USDT", "NaN"),
        ("MAX_TOTAL_USDT", "-1"),
        ("MAX_DAILY_DRAWDOWN_PCT", "0"),
    ],
)
def test_small_or_invalid_hard_limits_block_opening(desk, key, raw):
    c, worker, fake, _ = desk
    config(worker, key, raw)
    response = c.post(LIVE + "/preview", auth=OP, json=selection(c))
    assert response.status_code == 409, response.text
    assert not fake.placed_orders


def test_daily_peak_is_monotone_and_old_clock_blocks(unmonitored_desk):
    _, worker, fake, _ = unmonitored_desk
    book = live_book(worker.cfg, fake.creds)
    now = datetime.now(timezone.utc)
    assert daily_risk(book, 100, now=now)["peak"] == 100
    assert daily_risk(book, 97, now=now)["drawdown_pct"] == 3
    assert daily_risk(book, 98, now=now)["peak"] == 100
    assert daily_risk(book, 94, now=now + timedelta(days=1))["drawdown_pct"] == 0
    with pytest.raises(AccountBlocked):
        daily_risk(book, 98, now=now)


def test_rotated_key_cannot_hide_unsettled_positions_or_reset_daily_risk(desk):
    c, worker, fake, _ = desk
    opened(c)
    other = live_book(worker.cfg, replace(fake.creds, api_key="new-key"))
    with pytest.raises(AccountBlocked, match="未决委托"):
        daily_risk(other, 100)
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1))
    assert watch(worker, fake)["status"] == "MATCHED"
    assert daily_risk(other, 100)["entries"] == 1
    assert daily_risk(other, 100)["peak"] > 100
    assert c.post(LIVE + "/pause", auth=OP).status_code == 200
    with pytest.raises(AccountBlocked, match="风险锁"):
        daily_risk(other, 100)


def test_worker_is_read_only_and_recovers_interrupted_dispatch_once(desk, monkeypatch):
    c, worker, fake, _ = desk
    approval = preview(c, selection(c))
    fake.fill_ready = False
    assert submit(c, approval).json()["status"] == "PENDING_RECONCILIATION"
    book = live_book(worker.cfg, fake.creds)
    with book._connect() as db:
        db.execute("UPDATE live_confirmations SET state='SENDING'")
        db.execute("UPDATE oms_orders SET state='CREATED',exchange_ord_id=NULL")
        db.execute("UPDATE strategy_intents SET state='SENDING'")

    def no_write(*args, **kwargs):
        pytest.fail("worker attempted an exchange write")

    for fn in [
        "place_confirmed_order",
        "close_okx_position",
        "set_leverage",
        "cancel_all_pending_orders",
        "replace_position_stop_loss",
    ]:
        monkeypatch.setattr(fake, fn, no_write, raising=False)
    with account_lock(book):
        assert watch(worker, fake)["status"] == "BUSY"
        assert submit(c, approval).status_code == 409
    assert watch(worker, fake)["status"] == "PENDING_RECONCILIATION"
    assert not book.list_positions(status="OPEN")
    fake.fill_ready = True
    for _ in range(2):
        assert watch(worker, fake)["status"] == "MATCHED"
        assert len(book.list_positions(status="OPEN")) == 1
        assert info(c)["confirmations"][0]["state"] == "FILLED"
        assert info(c)["positions"][0]["protection"]["verified"]
        assert submit(c, approval).status_code == 409
    with book._connect() as db:
        assert db.execute("SELECT COUNT(*) FROM order_fills").fetchone()[0] == 1
        assert db.execute("SELECT state FROM strategy_intents").fetchone()[0] == "FILLED"
    assert len(fake.placed_orders) == 1 and not worker.ledger.list_positions(status="OPEN")


def test_crash_before_dispatch_releases_unsent_intent_only(desk):
    c, worker, fake, _ = desk
    approval = preview(c, selection(c))
    fake.fill_ready = False
    submit(c, approval)
    book = live_book(worker.cfg, fake.creds)
    with book._connect() as db:
        db.execute("UPDATE live_confirmations SET state='VERIFYING'")
        db.execute("UPDATE oms_orders SET state='CREATED',exchange_ord_id=NULL")
        db.execute("UPDATE strategy_intents SET state='SENDING'")
    fake.placed_orders.clear()
    fake.query_ids.clear()
    assert watch(worker, fake)["status"] == "MATCHED"
    assert info(c)["confirmations"][0]["state"] == "BLOCKED"
    with book._connect() as db:
        assert db.execute("SELECT state FROM strategy_intents").fetchone()[0] == "REJECTED"
    assert not fake.query_ids and not book.list_pending_oms_orders()
    assert submit(c, approval).status_code == 409
    fake.fill_ready = True
    opened(c)
    assert len(fake.placed_orders) == 1


def test_unconfigured_worker_never_contacts_okx_or_creates_book(unmonitored_desk, monkeypatch):
    _, worker, fake, _ = unmonitored_desk
    for name in ["API_KEY", "API_SECRET", "PASSPHRASE"]:
        monkeypatch.delenv("OKX_LIVE_" + name, raising=False)
    worker.env_store.env_path.write_text("")
    job = worker.register_scheduled_jobs().get_job("manual_live_watch")
    assert job.max_instances == 1 and job.trigger.interval.total_seconds() == 45
    assert worker.run_live_watch() == {"status": "NOT_CONFIGURED"}
    assert not (Path(worker.cfg.system.data_dir) / "okx_manual").exists()
    monkeypatch.setenv("OKX_LIVE_API_SECRET", "old")
    monkeypatch.setenv("OKX_LIVE_PASSPHRASE", "old")
    config(worker, "API_KEY", "new")
    assert live_credentials(worker.env_store) is None
    assert watch(worker, fake)["status"] == "NOT_CONFIGURED"


def test_production_requires_recent_worker_from_this_release(unmonitored_desk, monkeypatch):
    c, worker, fake, _ = unmonitored_desk
    assert info(c)["blocked"] and info(c)["monitor_required"]
    monkeypatch.setenv("REQUIRE_DASHBOARD_AUTH", "1")
    monkeypatch.setenv("QUANT_ENABLE_SCHEDULER", "0")
    body = selection(c)
    assert c.post(LIVE + "/preview", json=body, auth=OP).status_code == 403
    assert c.post("/api/auth/login", json={"username": OP[0], "password": OP[1]}).status_code == 200
    assert info(c)["blocked"]
    assert c.post(LIVE + "/preview", json=body, auth=OP).status_code == 409
    state = watch(worker, fake)
    assert state["status"] == "MATCHED" and info(c)["monitor_fresh"]
    approval = preview(c, body)
    book = live_book(worker.cfg, fake.creds)
    for change in [
        {"at": time.time() - 121},
        {"at": time.time() + 10},
        {"config": "stale"},
        {"commit": "previous"},
    ]:
        save_state(book, "live_monitor", {**state, **change})
        assert not info(c)["monitor_fresh"]
        assert c.post(LIVE + "/preview", json=body, auth=OP).status_code == 409
    assert submit(c, approval).status_code == 409
    assert not fake.placed_orders


@pytest.mark.parametrize(
    "change",
    [
        "partial",
        "excess",
        "duplicate",
        "other_parent",
        "no_parent",
        "stop_moved",
        "added_tp",
        "limit",
        "last",
        "triggered",
        "missing",
        "opposite",
        "leverage",
        "liquidation",
        "crossed",
        "unavailable",
    ],
)
def test_protection_drift_freezes_only_live_ledger_and_never_auto_corrects(desk, monkeypatch, change):
    c, worker, fake, _ = desk
    opened(c)
    assert watch(worker, fake)["status"] == "MATCHED"
    (algo,) = fake.all_pending_algos()
    (pos,) = fake.get_open_positions()
    if change in {"leverage", "liquidation", "crossed"}:
        pos.update(
            {"leverage": 2}
            if change == "leverage"
            else {"liquidation_price": float(algo["slTriggerPx"])}
            if change == "liquidation"
            else {"mark_price": float(algo["slTriggerPx"])}
        )
        monkeypatch.setattr(fake, "get_open_positions", lambda: [pos])
    elif change == "unavailable":

        def fail(*args, **kwargs):
            raise TimeoutError("do-not-expose-example-passphrase")

        monkeypatch.setattr(fake, "all_pending_algos", fail)
    else:
        rows = {
            "partial": [{**algo, "sz": float(algo["sz"]) / 2}],
            "excess": [algo, {**algo, "algoId": "other"}],
            "duplicate": [algo, algo],
            "other_parent": [{**algo, "algoClOrdId": "SLOTHER"}],
            "no_parent": [{**algo, "algoClOrdId": ""}],
            "stop_moved": [{**algo, "slTriggerPx": float(algo["slTriggerPx"]) + 1}],
            "added_tp": [{**algo, "tpTriggerPx": "100000"}],
            "limit": [{**algo, "slOrdPx": "1"}],
            "last": [{**algo, "slTriggerPxType": "last"}],
            "triggered": [{**algo, "actualSz": "1"}],
            "missing": [],
            "opposite": [{**algo, "side": "buy"}],
        }[change]
        monkeypatch.setattr(fake, "all_pending_algos", lambda *_: rows)
    for _ in range(2):
        assert watch(worker, fake)["status"] in {"MISMATCH", "UNKNOWN"}
        status = info(c)
        assert status["blocked"] and status["lock"]["active"]
        assert not status["positions"][0]["protection"]["verified"]
        assert "do-not-expose" not in json.dumps(status)
    assert not worker.ledger.get_kill_switch()["active"]
    assert len(fake.placed_orders) == 1 and not fake.closes


@pytest.mark.parametrize(
    "reason,label", [("2", "EXCHANGE_CLOSE"), ("3", "EXCHANGE_LIQUIDATION"), ("5", "EXCHANGE_ADL")]
)
def test_closure_needs_trade_time_and_matching_financial_evidence(desk, reason, label):
    c, worker, fake, _ = desk
    opened(c)
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1))
    fill, history = fake.closure[0][0], fake.closure[1][0]
    fill.update(ts=fill["fillTime"] + 1800)
    history.update(type=reason)
    first = watch(worker, fake)
    status = info(c)
    assert not status["positions"] and status["closures"][0]["exit_reason"] == label
    assert status["closures"][0]["realized_pnl"] == pytest.approx(history["realizedPnl"])
    assert status["closures"][0]["gross"] == pytest.approx(history["pnl"])
    assert status["closures"][0]["entry_order_id"] == fill["ordId"]
    assert bool(status["lock"]["active"]) == (reason != "2")
    assert first["status"] == ("MATCHED" if reason == "2" else "MISMATCH")
    watch(worker, fake)
    assert len(info(c)["closures"]) == 1 and len(fake.placed_orders) == 1


def test_ambiguous_closure_or_stale_receipt_never_settles(desk):
    c, worker, fake, _ = desk
    opened(c)
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1))
    row = fake.closure[1][0]
    for patch in [
        {"uTime": fake.opened_ms - 1},
        {"posId": "REUSED"},
        {"type": "6"},
        {"type": "4"},
        {"openMaxPos": 11},
        {"fee": 900},
        {"mgnMode": "cross"},
        {"cTime": 1},
        {"posSide": "long"},
        {"uTime": (time.time() + 1000) * 1000},
        {"mgnMode": ""},
        {"instType": ""},
    ]:
        fake.closure[1][0] = {**row, **patch}
        assert watch(worker, fake)["status"] == "MISMATCH"
        assert len(info(c)["positions"]) == 1 and not info(c)["closures"]


def test_encrypted_backup_preserves_rotated_and_active_live_books_without_authorizations(desk, tmp_path):
    c, worker, fake, _ = desk
    data = Path(worker.cfg.system.data_dir)
    close = opened(c)
    assert watch(worker, fake)["status"] == "MATCHED"
    active = live_book(worker.cfg, fake.creds)
    ticket = preview(c, close)["ticket"]
    old = live_book(worker.cfg, replace(fake.creds, api_key="another-test-version"))
    old.set_kill_switch(True, "previous")
    funding = data / "okx_funding"
    funding.mkdir(exist_ok=True)
    pd.DataFrame(
        [
            {
                "inst_id": "BTC-USDT-SWAP",
                "funding_time_ms": 1798156800000,
                "funding_time_utc": pd.Timestamp("2026-12-25", tz="UTC"),
                "funding_rate": 0.0001,
            }
        ]
    ).to_parquet(funding / "synthetic.parquet", index=False)
    target = tmp_path / "bundles"
    assert c.post("/api/auth/login", json={"username": OP[0], "password": OP[1]}).status_code == 200
    with worker.ledger._connect() as db:
        assert db.execute("SELECT 1 FROM auth_sessions").fetchone()
    key = Fernet.generate_key()
    result = create_encrypted_state_bundle(data_dir=data, backup_dir=target, encrypt_key=key.decode())
    assert result["live_ledger_count"] == 2
    path = target / result["encrypted_file"]

    def verify():
        return verify_encrypted_backup_restore(
            bundle_path=path, encrypt_key=key.decode(), source_data_dir=data
        )

    check = verify()
    assert check["live_ledgers_verified"] and check["live_ledger_count"] == 2
    assert check["restore_integrity_verified"] and not check["dr_gate_passed"]
    with tarfile.open(fileobj=BytesIO(Fernet(key).decrypt(path.read_bytes())), mode="r:gz") as tgz:
        primary = tmp_path / "primary.db"
        primary.write_bytes(tgz.extractfile("ledger.db").read())
        with closing(sqlite3.connect(primary)) as db:
            assert not db.execute("SELECT 1 FROM auth_sessions").fetchone()
        content = tgz.extractfile("okx_manual/" + active.db_path.parent.name + "/ledger.db").read()
        assert not any(x.encode() in content for x in (fake.creds.api_key, fake.creds.api_secret, ticket))
        restored = tmp_path / "copy.db"
        restored.write_bytes(content)
        with closing(sqlite3.connect(restored)) as db:
            assert not db.execute("SELECT 1 FROM live_confirmations WHERE state='PREVIEW'").fetchone()
            assert not db.execute("SELECT 1 FROM app_kv WHERE key='live_monitor'").fetchone()
            assert db.execute("SELECT COUNT(*) FROM live_events").fetchone()[0] > 0
            assert db.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN'").fetchone()[0] == 1
    with active._connect() as db:
        assert db.execute("SELECT 1 FROM live_confirmations WHERE state='PREVIEW'").fetchone()
        db.execute("UPDATE positions SET quantity=quantity*2")
    changed = verify()
    assert not changed["live_ledgers_verified"] and not changed["restore_integrity_verified"]


def test_backup_refuses_linked_or_missing_live_ledgers(tmp_path):
    folder = tmp_path / "okx_manual" / "111111111111"
    folder.mkdir(parents=True)
    with pytest.raises(ValueError):
        books(tmp_path)
    (folder / "ledger.db").symlink_to(tmp_path / "fake.db")
    (tmp_path / "fake.db").touch()
    with pytest.raises(ValueError):
        books(tmp_path)


def test_exclusive_transport_authority_even_for_legacy_adapter_calls(desk, monkeypatch):
    from quant_system.execution import okx_adapter

    _, _, fake, _ = desk
    adapter = OKXExecutionAdapter(fake.creds)
    monkeypatch.setattr(
        okx_adapter.http_client, "request", lambda *args, **kw: pytest.fail("unexpected outbound request")
    )
    for path in [
        "trade/order",
        "trade/cancel-order",
        "trade/close-position",
        "trade/order-algo",
        "account/set-leverage",
    ]:
        with pytest.raises(LiveBlocked):
            adapter._request("POST", "/api/v5/" + path, body_obj={}, auth=True)
    with pytest.raises(LiveBlocked):
        adapter.close_okx_position("BTC-USDT-SWAP", mgn_mode="isolated")


@pytest.mark.parametrize("mode", ["net", "short", "long"])
def test_transport_permit_checks_exact_payload_expiry_and_single_post(mode):
    inst = "BTC-USDT-SWAP"
    order = {
        "inst_id": inst,
        "size": 1.2,
        "pos_side": mode,
        "direction": "SHORT" if mode == "short" else "LONG",
        "limit": 100,
        "stop": 105 if mode == "short" else 95,
    }
    adapter = object()
    for opening in [True, False]:
        checks = []
        sent = []
        order["action"] = "OPEN" if opening else "CLOSE"
        permit = LivePermit(
            adapter, order, "client", time.time() + 3, lambda: checks.append(1), lambda: sent.append(1)
        )
        common = {"instId": inst}
        if mode != "net":
            common["posSide"] = mode
        body = {
            **common,
            "tdMode": "isolated",
            "sz": "1.20",
            "clOrdId": "client",
            "side": "buy" if (mode != "short") == opening else "sell",
            "ordType": "fok" if opening else "market",
        }
        if opening:
            body.update(
                px="100",
                attachAlgoOrds=[
                    {
                        "attachAlgoClOrdId": "SLclient",
                        "slTriggerPxType": "mark",
                        "slTriggerPx": str(order["stop"]),
                        "slOrdPx": "-1",
                    }
                ],
            )
        elif mode == "net":
            body.update(reduceOnly=True)
        path = "/api/v5/trade/order"
        with confirmed_submission(permit):
            if opening:
                with pytest.raises(LiveBlocked):
                    live_headers(adapter, "POST", path, body, True)
                leverage = {**common, "lever": "1", "mgnMode": "isolated"}
                for wrong in [{"mgnMode": "cross"}, {"lever": "2"}]:
                    with pytest.raises(LiveBlocked):
                        live_headers(
                            adapter, "POST", "/api/v5/account/set-leverage", {**leverage, **wrong}, True
                        )
                assert live_headers(adapter, "POST", "/api/v5/account/set-leverage", leverage, True) == {}
                with pytest.raises(LiveBlocked):
                    live_headers(adapter, "POST", "/api/v5/account/set-leverage", leverage, True)
            with pytest.raises(LiveBlocked):
                live_headers(object(), "POST", path, body, True)
            for patch in [
                {"sz": "1.3"},
                {"sz": "NaN"},
                {"instId": "AAPL-USDT-SWAP"},
                {"tdMode": "cross"},
                {"clOrdId": "other"},
                {"side": "unknown"},
                {"px": "101"},
                {"attachAlgoOrds": []},
                {"reduceOnly": False},
                {"posSide": "both"},
            ]:
                with pytest.raises(LiveBlocked):
                    live_headers(adapter, "POST", path, {**body, **patch}, True)
            assert not sent
            headers = live_headers(adapter, "POST", path, body, True)
            assert len(sent) == 1 and len(checks) == (2 if opening else 1)
            assert 0 < int(headers["expTime"]) - time.time() * 1000 <= 3000
            with pytest.raises(LiveBlocked):
                live_headers(adapter, "POST", path, body, True)
        with pytest.raises(LiveBlocked):
            live_headers(adapter, "POST", path, body, True)
        expired = replace(permit, expires=time.time() - 1, dispatched=False)
        with confirmed_submission(expired), pytest.raises(LiveBlocked):
            live_headers(adapter, "POST", path, body, True)
        assert len(sent) == 1


def test_read_only_status_does_not_bootstrap_or_write_live_books(unmonitored_desk):
    from quant_system.execution.live_account import dashboard_watch

    c, worker, fake, _ = unmonitored_desk
    data = Path(worker.cfg.system.data_dir)
    for _ in range(2):
        s = info(c)
        assert s["blocked"] and not s["monitor_fresh"] and not s["lock"]["active"]
        assert dashboard_watch(worker.ledger, worker.env_store) == {"status": "WAITING"}
        assert not (data / "okx_manual").exists()
    assert watch(worker, fake)["status"] == "MATCHED"
    book = live_book(worker.cfg, fake.creds, read_only=True)
    with pytest.raises(sqlite3.OperationalError):
        save_state(book, "test", {"key": "unwritable"})
    with book._connect() as db:
        version = db.execute("PRAGMA data_version").fetchone()[0]
        assert info(c)["monitor_fresh"]
        assert dashboard_watch(worker.ledger, worker.env_store) == {"status": "MATCHED"}
        assert db.execute("PRAGMA data_version").fetchone()[0] == version


def test_account_with_exposure_does_not_disappear_when_credential_removed(desk):
    from quant_system.execution.live_account import dashboard_watch
    from quant_system.ops.live_backup import release_snapshot

    c, worker, fake, _ = desk
    opened(c)
    worker.env_store.env_path.write_text("OKX_LIVE_API_KEY=\n")
    assert watch(worker, fake) == {"status": "ORPHANED_BOOK"}
    assert dashboard_watch(worker.ledger, worker.env_store) == {"status": "ORPHANED_BOOK"}
    with pytest.raises(ValueError, match="实盘存在持仓"):
        release_snapshot(worker.cfg.system.data_dir)


def test_rotated_same_account_preserves_lifetime_drawdown(desk):
    from quant_system.execution.live_account import drawdown_lock

    _, worker, fake, _ = desk
    old = live_book(worker.cfg, fake.creds)
    other = live_book(worker.cfg, replace(fake.creds, api_key="other-test-version"))
    save_state(other, "live_identity", get_state(old, "live_identity"))
    hwm = old.get_global_hwm()["high_water_mark"]
    assert hwm > 0
    today = datetime.now(timezone.utc)
    daily = daily_risk(other, hwm * 0.5, now=today + timedelta(days=1))
    assert daily["drawdown_pct"] == 0
    assert other.get_global_hwm()["drawdown_pct"] == 50
    assert "累计" in drawdown_lock(other, daily, LiveLimits())


def test_deployment_lock_blocks_approvals_but_not_supervision_or_pause(desk):
    import fcntl

    from quant_system.ops.live_backup import release_snapshot

    c, worker, fake, _ = desk
    path = Path(worker.cfg.system.data_dir)
    original = release_snapshot(path)
    approval = preview(c, selection(c))
    with (path / ".manual-live-release.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = submit(c, approval)
        assert result.status_code == 409 and "发布维护" in result.text
        assert watch(worker, fake)["status"] == "MATCHED"
        assert c.post(LIVE + "/pause", auth=OP).status_code == 200
        assert info(c)["lock"]["active"]
        assert not fake.placed_orders
        assert original == release_snapshot(path)
    assert submit(c, approval).status_code == 409
    with live_book(worker.cfg, fake.creds)._connect() as db:
        db.execute(
            """INSERT INTO live_confirmations VALUES('frozen','operator',0,'{"order":{"action":"OPEN"}}','UNKNOWN','client')"""
        )
    with pytest.raises(ValueError, match="未决"):
        release_snapshot(path)


@pytest.mark.parametrize(
    "change,verdict,code",
    [
        ("healthy", "MATCHED", 0),
        ("missing", "WAITING", 2),
        ("old", "STALE", 1),
        ("future", "STALE", 1),
        ("mismatch", "MISMATCH", 1),
        ("unknown", "UNKNOWN", 1),
        ("release", "VERSION_MISMATCH", 1),
        ("config", "VERSION_MISMATCH", 1),
        ("issues", "MISMATCH", 1),
        ("partial", "PENDING_RECONCILIATION", 1),
        ("damaged", "UNKNOWN", 1),
    ],
)
def test_live_supervision_cannot_be_exempted_by_paper_calendar_gaps(tmp_path, change, verdict, code):
    from quant_system.live.worker import read_worker_heartbeat
    from quant_system.ops.release_guard import (
        _seed_release_test_ledger,
        evaluate_release_worker_gate,
    )

    now = datetime(2026, 12, 24, 5, 10, tzinfo=timezone.utc)
    commit = "fe951624eb0a"
    ld, cfg, gaps = _seed_release_test_ledger(
        tmp_path, commit=commit, now=now, reconcile_status="MATCHED", reconcile_age_sec=20
    )
    state = {
        "at": now.timestamp() - 10,
        "config": cfg.config_hash(),
        "status": "MATCHED",
        "commit": commit,
        "issues": [],
        "internal": "synthetic-private-account-do-not-return",
    }
    state.update(
        {
            "old": {"at": now.timestamp() - 121},
            "future": {"at": now.timestamp() + 1},
            "mismatch": {"status": "MISMATCH"},
            "unknown": {"status": "UNEXPECTED"},
            "release": {"commit": "previous"},
            "config": {"config": "wrong"},
            "issues": {"issues": ["MISSING_STOP"]},
            "partial": {"status": "PENDING_RECONCILIATION"},
            "damaged": {"status": ["invalid"]},
        }.get(change, {})
    )
    hb = get_state(ld, "worker_heartbeat")
    if change != "missing":
        hb["live_watch"] = state
    save_state(ld, "worker_heartbeat", hb)
    info = read_worker_heartbeat(ld, manual_live_configured=True, expected_commit=commit, now_utc=now)
    assert info["live_watch"] == {"status": verdict}
    assert "synthetic-private" not in json.dumps(info)
    result = evaluate_release_worker_gate(
        info,
        expected_commit=commit,
        expected_config_identity=cfg.config_identity(commit),
        preexisting_gap_triplets=gaps,
        okx_configured=True,
        manual_live_configured=True,
    )
    assert result["exit_code"] == code, result
    if code:
        assert not result["allowed"] and result["block_code"] == "MANUAL_LIVE_MONITOR_NOT_READY"
    else:
        assert result["allowed"] and result["manual_live_monitor"] == "MATCHED"


def test_incomplete_or_inconsistent_opening_fills_never_close_an_account(desk):
    c, worker, fake, _ = desk
    opened(c)
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1))
    fill = fake.closure[0][0]
    for patch in [
        {"posSide": "long"},
        {"fillTime": None},
        {"fillTime": fake.opened_ms - 61_000},
        {"clOrdId": ""},
        {"tradeId": ""},
        {"feeCcy": "EUR"},
        {"fillPx": 1},
        {"fee": 0.12},
        {"fillSz": 1e6},
        {"side": "sell"},
        {"instType": "SPOT"},
    ]:
        fake.closure[0][0] = {**fill, **patch}
        assert watch(worker, fake)["status"] == "MISMATCH"
        assert not info(c)["closures"]
    fake.closure[0][0] = fill
    assert watch(worker, fake)["status"] == "MATCHED"
    assert len(info(c)["closures"]) == 1 and info(c)["lock"]["active"]


def test_paper_settings_preserve_live_config_and_never_accept_same_account(desk):
    c, worker, fake, _ = desk
    path = worker.env_store.env_path
    original = (
        path.read_bytes() + b'# Preserve unrelated settings, comment and quotes\nUNRELATED="demo"\n'
    )
    path.write_bytes(original)
    initial = path.stat()
    for value in [
        fake.creds.api_key,
        "first\u2028second",
        "first\vsecond",
        "first\nsecond",
        "first\x00second",
    ]:
        with pytest.raises(ValueError):
            worker.env_store.save_okx({"api_key": value})
        assert path.read_bytes() == original
    current = worker.env_store.save_okx({"api_key": "mock-paper", "simulated": True})
    assert current.simulated and current.api_key == "mock-paper" and path.stat().st_ino == initial.st_ino
    assert path.read_bytes().startswith(original)
    assert path.stat().st_mode & 0o077 == 0
    assert live_credentials(worker.env_store) == fake.creds
    assert fake.creds.api_key not in repr(fake.creds) and fake.creds.api_secret not in repr(fake.creds)
    assert info(c)["configured"]


def test_direct_auth_cannot_fall_back_after_logout_or_cross_origin(desk, monkeypatch):
    c, worker, fake, _ = desk
    monkeypatch.setenv("REQUIRE_DASHBOARD_AUTH", "1")
    assert c.post("/api/auth/login", json={"username": OP[0], "password": OP[1]}).status_code == 200
    body = selection(c)
    approval = preview(c, body)
    assert (
        c.post(
            LIVE + "/confirm", auth=OP, json=approval, headers={"sec-fetch-site": "same-site"}
        ).status_code
        == 403
    )
    worker.ledger.revoke_all_auth_sessions()
    assert submit(c, approval).status_code == 403
    assert not fake.placed_orders and not fake.closes


@pytest.mark.parametrize(
    "field,value",
    [
        ("opened_at_ms", "1567890111222"),
        ("venue_position_id", "POS-FIXTURE-2"),
        ("opened_at_ms", ""),
        ("venue_position_id", ""),
        ("avg_price", 1.0),
    ],
)
def test_same_side_and_size_does_not_authorize_a_reopened_position(desk, monkeypatch, field, value):
    c, worker, fake, _ = desk
    close = opened(c)
    proof = preview(c, close)
    current = fake.get_open_positions()
    monkeypatch.setattr(fake, "get_open_positions", lambda: [{**current[0], field: value}])
    assert submit(c, proof).status_code == 409
    assert c.post(LIVE + "/preview", json=close, auth=OP).status_code == 409
    assert watch(worker, fake)["status"] == "MISMATCH"
    assert info(c)["lock"]["active"] and len(info(c)["positions"]) == 1
    assert not fake.closes and len(fake.placed_orders) == 1


def test_proven_open_can_use_its_historical_fills_after_the_venue_window(desk):
    c, worker, fake, _ = desk
    opened(c)
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=1))
    fake.closure[0].clear()
    assert watch(worker, fake)["status"] == "MATCHED"
    assert not info(c)["positions"] and info(c)["closures"][0]["entry_trade_ids"] == ["OPEN-1"]


@pytest.mark.parametrize(
    "fault", ["lag", "missing_raw", "wrong_client", "wrong_order", "wrong_price", "wrong_fee", "canceled"]
)
def test_closed_position_requires_its_own_final_manual_receipt(desk, monkeypatch, fault):
    from quant_system.ops.live_backup import has_active_books

    c, worker, fake, _ = desk
    body = opened(c)
    assert submit(c, preview(c, body)).json()["status"] == "REDUCE_SUBMITTED"
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC"))
    real = fake.get_order_detail
    if fault == "canceled":
        fake.bills[-1].update(ordId="EXCHANGE-STOP", clOrdId="")

    def alter(*args, **kwargs):
        d = real(*args, **kwargs)
        if fault == "lag":
            raise TimeoutError
        if fault == "missing_raw":
            d.pop("raw")
        if fault == "wrong_client":
            d["raw"]["clOrdId"] = "STANDBY"
        if fault == "wrong_order":
            d["order_id"] = d["raw"]["ordId"] = "DEMO-1"
        if fault == "wrong_price":
            d["avg_px"] = d["raw"]["avgPx"] = 50001.0
        if fault == "wrong_fee":
            d["fee"] = 0.1
            d["raw"]["fee"] = -0.1
        if fault == "canceled":
            d.update(state="canceled", fee=0, avg_px=0, acc_fill_sz=0)
            d["raw"].update(state="canceled", fee=0, avgPx="", accFillSz="0")
        return d

    with monkeypatch.context() as patch:
        patch.setattr(fake, "get_order_detail", alter)
        report = watch(worker, fake)
        status = info(c)
        assert len(status["closures"]) == 1 and not status["positions"]
        assert status["confirmations"][0]["state"] == (
            "CANCELED" if fault == "canceled" else "CLOSE_UNVERIFIED"
        )
        if fault == "canceled":
            assert report["status"] == "MATCHED"
            assert not has_active_books(Path(worker.cfg.system.data_dir))
        else:
            assert status["blocked"] and has_active_books(Path(worker.cfg.system.data_dir))
            if fault in {"wrong_price", "wrong_fee"}:
                assert report["status"] == "MISMATCH" and status["lock"]["active"]
                assert "CLOSE_RECEIPT_MISMATCH" in report["issues"]
            else:
                assert report["status"] == "PENDING_RECONCILIATION"
    if fault in {"lag", "missing_raw", "wrong_client", "wrong_order"}:
        assert watch(worker, fake)["status"] == "MATCHED"
        assert info(c)["confirmations"][0]["state"] == "CLOSED"
        assert not has_active_books(Path(worker.cfg.system.data_dir))
    assert len(fake.closes) == 1 and len(info(c)["closures"]) == 1


@pytest.mark.parametrize("fx", [0.96, 1.0, 1.05])
def test_usdt_conversion_uses_real_dollar_equity_and_remaining_budget(desk, monkeypatch, fx):
    c, worker, fake, _ = desk
    book = live_book(worker.cfg, fake.creds)
    book.update_global_hwm(20000, minimum_hwm=(20000 - 0.42) / 0.75)
    row = fake.get_account_balance()
    row["details"][0].update(eq_usd=20000 * fx)
    monkeypatch.setattr(fake, "get_account_balance", lambda: row)
    body = selection(c)
    response = c.post(LIVE + "/preview", json=body, auth=OP)
    assert response.status_code == 200, response.text
    assert response.json()["risk_fx_usd"] == max(1, fx)
    assert response.json()["loss_cap"] == pytest.approx(0.42 / max(1, fx))
    previously = preview(c, body)
    book.update_global_hwm(20000, minimum_hwm=(20000 - 0.1) / 0.75)
    assert book.get_global_hwm()["drawdown_pct"] < 25
    assert submit(c, previously).status_code == 409 and not fake.placed_orders
    assert "剩余累计回撤" in c.post(LIVE + "/preview", json=body, auth=OP).text


@pytest.mark.parametrize(
    "problem", ["duplicate", "missing", "invalid_units", "invalid_usd", "missing_ccy"]
)
def test_bad_usdt_valuation_cannot_open(desk, monkeypatch, problem):
    c, worker, fake, _ = desk
    body = selection(c)
    ticket = preview(c, body)
    b = fake.get_account_balance()
    wallet = b["details"][0]
    if problem == "duplicate":
        b["details"].append(wallet)
    if problem == "missing":
        wallet.pop("eq_usd")
    if problem == "invalid_units":
        wallet.update(eq=0)
    if problem == "invalid_usd":
        wallet.update(eq_usd=float("nan"))
    if problem == "missing_ccy":
        wallet.update(ccy="BTC")
    monkeypatch.setattr(fake, "get_account_balance", lambda: b)
    assert submit(c, ticket).status_code == 409
    assert not fake.placed_orders


def test_deployed_manual_approval_requires_secure_transport_and_active_browser(desk, monkeypatch):
    c, worker, fake, app = desk
    monkeypatch.setenv("REQUIRE_DASHBOARD_AUTH", "1")
    body = selection(c)
    creds = {"username": OP[0], "password": OP[1]}
    with TestClient(app, base_url="http://testserver") as plain:
        assert plain.post("/api/auth/login", json=creds).status_code == 200
        assert plain.post(LIVE + "/preview", json=body).status_code == 403
        assert (
            plain.post(LIVE + "/preview", json=body, headers={"x-forwarded-proto": "https"}).status_code
            == 403
        )
    login = c.post("/api/auth/login", json=creds)
    assert login.status_code == 200 and "secure" in login.headers["set-cookie"].lower()
    approval = preview(c, body)
    assert (
        c.post(LIVE + "/confirm", json=approval, headers={"origin": "http://testserver"}).status_code
        == 403
    )
    assert not fake.placed_orders
    assert (
        c.post(LIVE + "/confirm", json=approval, headers={"origin": "https://testserver"}).status_code
        == 200
    )
    assert len(fake.placed_orders) == 1


def test_live_scrubber_handles_quotes_escaped_quotes_cookies_and_headers():
    from quant_system.api.security import redact_secrets

    lines = [
        'OKX_LIVE_PASSPHRASE="dummy masked words, sentinel"',
        "OKX_LIVE_API_SECRET='sentinel words with spaces'",
        "OKX_LIVE_API_KEY=sentinel",
        json.dumps({"ticket": 'embedded "quotes", sentinel', "status": "ok"}),
        "Cookie: qsys_session=sentinel; SameSite=Strict",
        "Authorization: Bearer sentinel",
        "Authorization: Basic sentinel",
        "{'OK-ACCESS-SIGN': 'sentinel', 'OK-ACCESS-KEY': 'sentinel'}",
        'QUANT_BACKUP_FERNET_KEY="sentinel=="',
        'DASHBOARD_READONLY_PASSWORD="truncated sentinel',
    ]
    text = redact_secrets("\n".join(lines))
    assert "sentinel" not in text and "status" in text and text.count("[REDACTED]") >= len(lines)


@pytest.mark.parametrize(
    "attribute,value,hint",
    [
        ("auto_loan", True, "自动借币"),
        ("auto_loan", None, "自动借币"),
        ("auto_loan", "false", "自动借币"),
        ("role", "1", "带单"),
        ("role", "2", "跟单"),
        ("role", "", "普通交易账户"),
    ],
)
def test_account_restriction_no_open_keeps_manual_exit_and_stop_checks(
    desk, monkeypatch, attribute, value, hint
):
    from quant_system.execution.live_account import dashboard_watch

    c, worker, fake, _ = desk
    body = selection(c)
    identity = fake.get_live_account()
    open_preview = preview(c, body)
    monkeypatch.setattr(fake, "get_live_account", lambda: {**identity, attribute: value})
    assert submit(c, open_preview).status_code == 409
    assert hint in c.post(LIVE + "/preview", auth=OP, json=body).text
    assert not fake.placed_orders
    monkeypatch.setattr(fake, "get_live_account", lambda: identity)
    close = opened(c)
    monkeypatch.setattr(fake, "get_live_account", lambda: {**identity, attribute: value})
    state = watch(worker, fake)
    assert state["status"] == "MATCHED" and hint in state["access"]
    assert dashboard_watch(worker.ledger, worker.env_store)["status"] == "ACCESS_BLOCKED"
    desk_state = info(c)
    assert desk_state["blocked"] and any(hint in s for s in desk_state["blockers"])
    assert desk_state["positions"][0]["protection"]["verified"]
    assert not fake.closes
    assert submit(c, preview(c, close)).json()["status"] == "REDUCE_SUBMITTED"
    assert len(fake.placed_orders) == len(fake.closes) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("cash_bal", 0.0001),
        ("cash_bal", None),
        ("cash_bal", float("inf")),
        ("cash_bal", True),
        ("liability", -1),
        ("liability", 1),
        ("liability", None),
        ("borrow_frozen", 1),
        ("strategy_equity", 1),
        ("eq", 0.0001),
    ],
)
def test_cash_and_borrowing_limits_apply_after_preview(desk, monkeypatch, field, value):
    c, worker, fake, _ = desk
    identity = {**fake.get_live_account(), "level": "3"}
    monkeypatch.setattr(fake, "get_live_account", lambda: identity)
    body = selection(c)
    approval = preview(c, body)
    balance = fake.get_account_balance()
    balance["details"][0][field] = value
    monkeypatch.setattr(fake, "get_account_balance", lambda: balance)
    assert submit(c, approval).status_code == 409
    assert c.post(LIVE + "/preview", json=body, auth=OP).status_code == 409
    assert not fake.placed_orders
    if field == "liability":
        assert watch(worker, fake)["access"]
        assert info(c)["blocked"]


def test_budget_uses_lower_of_cash_balance_and_available_without_other_currencies(desk, monkeypatch):
    c, worker, fake, _ = desk
    body = selection(c)
    balance = fake.get_account_balance()
    wallet = balance["details"][0]
    wallet.update(cash_bal=120, eq_usd=125, eq=125)
    balance["details"].append(
        {"ccy": "BTC", "eq_usd": 19875, "liability": 0, "borrow_frozen": 0, "strategy_equity": 0}
    )
    monkeypatch.setattr(fake, "get_account_balance", lambda: balance)
    response = c.post(LIVE + "/preview", auth=OP, json=body)
    assert response.status_code == 200, response.text
    ticket = response.json()
    assert ticket["available"] == 120
    assert ticket["risk_equity"] == 125
    assert ticket["loss_cap"] <= 125 * 0.015
    assert not fake.placed_orders


def test_operator_candidate_hint_uses_fresh_local_evidence_without_tickets(desk, monkeypatch):
    c, worker, fake, _ = desk
    book = live_book(worker.cfg, fake.creds, read_only=True)
    signal = info(c)["signals"][0]
    assert signal["signal_deadline"] > time.time()
    assert not signal["restriction"]
    body = selection(c)
    with monkeypatch.context() as isolated:

        def no_venue(*args, **kwargs):
            pytest.fail("dashboard reads must not query private OKX endpoints")

        isolated.setattr(fake, "get_account_balance", no_venue)
        isolated.setattr(OKXExecutionAdapter, "_request", no_venue)
        with book._connect() as db:
            version = db.execute("PRAGMA data_version").fetchone()[0]
            for url in ("/api/dashboard", "/api/snapshot"):
                for user in (READER, OP):
                    data = c.get(url, auth=user).json()["manual_live_monitor"]
                    expected = {"status": "MATCHED"}
                    if user == OP:
                        expected["candidate_count"] = 1
                    assert data == expected
            assert db.execute("PRAGMA data_version").fetchone()[0] == version
            assert not db.execute("SELECT 1 FROM live_confirmations").fetchone()
    worker.ledger.set_market_halt("BTC", True)
    assert "candidate_count" not in c.get("/api/snapshot", auth=OP).json()["manual_live_monitor"]
    assert "风险锁" in info(c)["signals"][0]["restriction"]
    assert c.post(LIVE + "/preview", json=body, auth=OP).status_code == 409
    worker.ledger.set_market_halt("BTC", False)
    assert c.get("/api/snapshot", auth=OP).json()["manual_live_monitor"]["candidate_count"] == 1
    assert not fake.placed_orders
    opened(c)
    assert "candidate_count" not in c.get("/api/snapshot", auth=OP).json()["manual_live_monitor"]


def test_signal_deadline_shortens_ticket_and_cannot_be_extended(desk, monkeypatch):
    from quant_system.api import live_checks

    c, worker, fake, _ = desk
    body = selection(c)
    real_candidates = live_checks.candidates
    boundary = time.time() + 12
    monkeypatch.setattr(
        live_checks,
        "candidates",
        lambda ledger: ({**s, "signal_deadline": boundary} for s in real_candidates(ledger)),
    )
    t = c.post(LIVE + "/preview", json=body, auth=OP).json()
    assert t["expires"] == t["signal_deadline"] == boundary
    monkeypatch.setattr(time, "time", lambda: boundary)
    assert submit(c, {"ticket": t["ticket"], "confirmation": "确认实盘下单"}).status_code == 409
    assert c.post(LIVE + "/preview", json=body, auth=OP).status_code == 409
    assert not fake.placed_orders


def test_blocked_access_never_prompts_and_does_not_change_account(desk, monkeypatch):
    c, worker, fake, _ = desk
    identity = {**fake.get_live_account(), "auto_loan": True}
    monkeypatch.setattr(fake, "get_live_account", lambda: identity)
    assert watch(worker, fake)["status"] == "MATCHED"
    assert c.get("/api/snapshot", auth=OP).json()["manual_live_monitor"] == {"status": "ACCESS_BLOCKED"}
    assert info(c)["blocked"]
    assert c.post(LIVE + "/pause", auth=OP).status_code == 200
    lock_id = info(c)["lock"]["lock_id"]
    assert (
        c.post(
            LIVE + "/resume", auth=OP, json={"lock_id": lock_id, "confirmation": "恢复实盘开仓"}
        ).status_code
        == 409
    )
    assert info(c)["lock"]["active"] and not fake.placed_orders


@pytest.mark.parametrize("fault", ["bad_json", "bad_date", "nan", "malformed", "type", "wrong_source"])
def test_bad_signal_feed_blocks_open_but_does_not_hide_or_lock_owned_position(desk, fault):
    c, worker, fake, _ = desk
    exit_body = opened(c)
    with worker.ledger._connect() as db:
        sql, param = {
            "bad_json": ("signal_json=?", "{"),
            "bad_date": ("last_bar_date=?", "1970-01-01"),
            "nan": ("signal_json=json_set(signal_json,'$.entry_price',?)", float("inf")),
            "malformed": ("signal_json=json_set(signal_json,'$.reason',json(?))", "[]"),
            "type": ("signal_json=?", "true"),
            "wrong_source": ("job_id=?", "unrelated"),
        }[fault]
        assert (
            db.execute(
                f"UPDATE scan_symbol_results SET {sql} WHERE status='SIGNAL_APPROVED'", (param,)
            ).rowcount
            == 1
        )
    # Pending protection takes priority over an unrelated broken signal feed.
    summary = c.get("/api/snapshot", auth=OP).json()["manual_live_monitor"]
    assert summary == {"status": "PROTECTION_PENDING"}
    # The immediate fill check is distinct from the next full account reconciliation.
    prior = info(c)
    assert prior["blocked"] and len(prior["positions"]) == 1
    assert watch(worker, fake)["status"] == "MATCHED"
    assert c.get("/api/snapshot", auth=OP).json()["manual_live_monitor"] == {
        "status": "SIGNAL_UNAVAILABLE"
    }
    latest = info(c)
    assert latest["blocked"] and not latest["signals"] and latest["monitor_fresh"]
    assert any("信号数据" in msg for msg in latest["blockers"])
    assert len(latest["positions"]) == 1 and latest["positions"][0]["protection"]["verified"]
    assert not fake.closes
    assert submit(c, preview(c, exit_body)).json()["status"] == "REDUCE_SUBMITTED"
    assert len(fake.closes) == len(fake.placed_orders) == 1


@pytest.mark.parametrize(
    "tamper",
    [
        {"protected": 0.001},
        {"leverage": 2},
        {"contracts": 22},
        {"position_id": "replacement"},
        {"verified": False},
        {"direction": "SHORT"},
        {"inst_id": "XAU-USDT-SWAP"},
    ],
)
def test_account_badge_does_not_reuse_empty_or_conflicting_proof(desk, tamper):
    from fastapi import HTTPException

    from quant_system.api.live_checks import verify_open_locks
    from quant_system.core.models import Market
    from quant_system.execution.live_account import dashboard_watch, holdings_verified

    c, worker, fake, _ = desk
    book = live_book(worker.cfg, fake.creds)
    opened(c)
    assert not holdings_verified(book)
    assert info(c)["blocked"]
    assert dashboard_watch(worker.ledger, worker.env_store)["status"] == "PROTECTION_PENDING"
    assert watch(worker, fake)["status"] == "MATCHED"
    assert holdings_verified(book)
    assert not info(c)["blocked"]
    report = book.get_last_reconcile_report()
    report["coverage"][0].update(tamper)
    book.save_reconcile_report(report)
    assert not holdings_verified(book)
    assert info(c)["blocked"]
    assert dashboard_watch(worker.ledger, worker.env_store)["status"] == "PROTECTION_PENDING"
    with pytest.raises(HTTPException) as error:
        verify_open_locks(worker.ledger, book, Market.BTC)
    assert error.value.status_code == 409
    assert watch(worker, fake)["status"] == "MATCHED"
    assert holdings_verified(book) and not info(c)["blocked"]
    assert not fake.closes


@pytest.mark.parametrize(
    "exit_type,penalty,expected",
    [
        ("2", "-0.003", "EXCHANGE_LIQUIDATION_PENALTY"),
        ("3", "0", "EXCHANGE_LIQUIDATION"),
        ("5", "0", "EXCHANGE_ADL"),
    ],
)
def test_forced_exit_is_durably_frozen_at_settlement_before_any_followup(
    desk, exit_type, penalty, expected
):
    from quant_system.api.live_overview import dashboard_live
    from quant_system.execution.settlement import recover_closures

    c, worker, fake, _ = desk
    opened(c)
    book = live_book(worker.cfg, fake.creds)
    positions = book.list_positions(status="OPEN")
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC"))
    row = fake.closure[1][0]
    row.update(type=exit_type, liqPenalty=penalty, realizedPnl=row["realizedPnl"] + float(penalty))
    # Simulate termination immediately after commit, before report creation or the next GET.
    receipts = recover_closures(book, fake, positions, [], manual_live=True)
    assert len(receipts) == 1 and receipts[0]["reason"] == expected
    fresh = live_book(worker.cfg, fake.creds)
    lock = fresh.get_kill_switch()
    assert lock["active"] and lock["mode"] == "BLOCK_NEW_ORDERS" and lock["lock_id"]
    assert not fresh.list_positions(status="OPEN")
    assert not worker.ledger.get_kill_switch()["active"]
    assert not recover_closures(fresh, fake, positions, [], manual_live=True)
    watch(worker, fake)
    state = info(c)
    assert state["blocked"] and state["lock"]["lock_id"] == lock["lock_id"]
    assert len(state["closures"]) == 1 and state["closures"][0]["penalty"] == float(penalty)
    assert dashboard_live(worker.ledger, worker.env_store, operator=True) == {"status": expected}
    assert dashboard_live(worker.ledger, worker.env_store, operator=False) == {"status": "PAUSED"}
    assert c.post(LIVE + "/pause", auth=OP).status_code == 200
    assert dashboard_live(worker.ledger, worker.env_store, operator=True) == {"status": expected}
    assert info(c)["lock"]["lock_id"] != lock["lock_id"]
    assert sum(ev["name"] == "FROZEN" for ev in state["events"]) == 1
    assert sum(ev["name"] == "CLOSED" for ev in state["events"]) == 1
    assert len(fake.placed_orders) == 1 and not fake.closes


def test_penalty_survives_ordinary_last_close_and_invalidates_old_resume(desk):
    c, worker, fake, _ = desk
    opened(c)
    assert c.post(LIVE + "/pause", auth=OP).status_code == 200
    old = info(c)["lock"]["lock_id"]
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC"))
    row = fake.closure[1][0]
    row.update(type="2", liqPenalty="-0.00000001", realizedPnl=row["realizedPnl"] - 1e-8)
    first = watch(worker, fake)
    assert first["status"] == "MISMATCH" and "EXCHANGE_LIQUIDATION_PENALTY" in first["issues"]
    state = info(c)
    assert state["lock"]["active"] and state["lock"]["lock_id"] != old
    assert "强平" in state["lock"]["reason"]
    assert state["closures"][0]["exit_reason"] == "EXCHANGE_LIQUIDATION_PENALTY"
    assert state["closures"][0]["realized_pnl"] == pytest.approx(row["realizedPnl"], abs=1e-12)
    assert watch(worker, fake)["status"] == "MATCHED"
    assert (
        c.post(
            LIVE + "/resume", auth=OP, json={"confirmation": "恢复实盘开仓", "lock_id": old}
        ).status_code
        == 409
    )
    assert info(c)["lock"]["active"]
    assert (
        c.post(
            LIVE + "/resume",
            auth=OP,
            json={"confirmation": "恢复实盘开仓", "lock_id": state["lock"]["lock_id"]},
        ).status_code
        == 200
    )
    assert not info(c)["lock"]["active"] and not info(c)["lock"].get("incident")
    assert len(fake.placed_orders) == 1 and not fake.closes


def test_interrupted_forced_exit_rolls_back_closed_state_if_lock_cannot_be_saved(desk):
    from quant_system.execution.settlement import recover_closures

    c, worker, fake, _ = desk
    opened(c)
    book = live_book(worker.cfg, fake.creds)
    original = book.list_positions(status="OPEN")
    cash = book.get_market_accounts()
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC"))
    fake.closure[1][0].update(type="3")
    with book._connect() as db:
        db.execute("""CREATE TRIGGER no_lock BEFORE INSERT ON app_kv WHEN NEW.key='kill_switch'
                      BEGIN SELECT RAISE(ABORT,'freeze unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="freeze unavailable"):
        recover_closures(book, fake, original, [], manual_live=True)
    assert book.list_positions(status="OPEN") == original and book.get_market_accounts() == cash
    assert not info(c)["closures"]
    with book._connect() as db:
        db.execute("DROP TRIGGER no_lock")
    assert watch(worker, fake)["status"] == "MISMATCH"
    assert info(c)["lock"]["active"] and len(info(c)["closures"]) == 1


def test_still_open_liquidation_evidence_invalidates_apparently_identical_holding(desk, monkeypatch):
    c, worker, fake, _ = desk
    close = opened(c)
    original = fake.get_open_positions()[0]
    assert watch(worker, fake)["status"] == "MATCHED"
    approval = preview(c, close)
    monkeypatch.setattr(fake, "get_open_positions", lambda: [{**original, "liquidation_penalty": -0.01}])
    assert submit(c, approval).status_code == 409
    assert watch(worker, fake)["status"] == "MISMATCH"
    state = info(c)
    assert state["lock"]["active"] and not state["positions"][0]["protection"]["verified"]
    assert not state["closures"] and not fake.closes and len(fake.placed_orders) == 1


@pytest.mark.parametrize("fault", ["partial", "price", "gross", "settlement", "trigger", "nonfinite"])
def test_unsupported_or_financially_inconsistent_exits_never_settle(desk, fault):
    c, worker, fake, _ = desk
    opened(c)
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC"))
    history = fake.closure[1][0]
    if fault == "partial":
        history.update(type="4", liqPenalty=-0.01, realizedPnl=history["realizedPnl"] - 0.01)
    elif fault == "price":
        history["closeAvgPx"] += 700
    elif fault == "gross":
        history.update(pnl=history["pnl"] + 1, realizedPnl=history["realizedPnl"] + 1)
    elif fault == "settlement":
        history.update(settledPnl=1, realizedPnl=history["realizedPnl"] + 1)
    elif fault == "trigger":
        history["triggerPx"] = "1100"
    else:
        history["liqPenalty"] = "nan"
    assert watch(worker, fake)["status"] == "MISMATCH"
    state = info(c)
    assert state["lock"]["active"] and not state["closures"] and len(state["positions"]) == 1
    assert not fake.closes and len(fake.placed_orders) == 1


@pytest.mark.parametrize("source", ["receipt", "report", "venue"])
def test_legacy_unit_face_cannot_mark_btc_protected_or_close_it(desk, monkeypatch, source):
    from quant_system.execution.live_account import holdings_verified

    c, worker, fake, _ = desk
    close = opened(c)
    book = live_book(worker.cfg, fake.creds)
    assert watch(worker, fake)["status"] == "MATCHED"
    assert holdings_verified(book)
    assert book.list_oms_orders()[0]["ct_val"] == 0.01
    if source == "receipt":
        with book._connect() as db:
            db.execute("UPDATE oms_orders SET ct_val=1")
    elif source == "report":
        report = book.get_last_reconcile_report()
        report["coverage"][0]["ct_val"] = 1
        book.save_reconcile_report(report)
    else:
        spec = fake.get_instrument_spec("BTC-USDT-SWAP")
        monkeypatch.setattr(fake, "get_instrument_spec", lambda *a: {**spec, "ct_val": 1})
    if source != "venue":
        assert not holdings_verified(book)
        assert info(c)["blocked"] and not info(c)["positions"][0]["protection"]["verified"]
    if source != "report":
        assert watch(worker, fake)["status"] == "MISMATCH"
        assert info(c)["lock"]["active"]
        assert c.post(LIVE + "/preview", auth=OP, json=close).status_code == 409
    else:
        assert watch(worker, fake)["status"] == "MATCHED" and holdings_verified(book)
    assert not fake.closes and len(fake.placed_orders) == 1


@pytest.mark.parametrize(
    "fault",
    [
        "unavailable",
        "empty",
        "missing_funding",
        "missing_exit",
        "reused_bill",
        "wrong_order",
        "entry_trade",
        "wrong_exit_fill",
        "exit_size",
        "exit_fee",
        "exit_average",
        "funding",
        "liquidation",
        "adl",
        "wrong_symbol",
        "wrong_mode",
        "nan",
        "account_change",
    ],
)
def test_ordinary_close_waits_for_independent_bills_and_keeps_risk_lock(desk, fault):
    c, worker, fake, _ = desk
    opened(c)
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC"))
    originals = [dict(x) for x in fake.bills]
    first, funding, last = fake.bills
    bad = {
        "entry_trade": (first, {"tradeId": "different"}),
        "wrong_order": (first, {"ordId": "other"}),
        "reused_bill": (last, {"billId": first["billId"]}),
        "wrong_exit_fill": (last, {"tradeId": first["tradeId"]}),
        "exit_size": (last, {"sz": last["sz"] * 2}),
        "exit_fee": (last, {"fee": -0.9}),
        "exit_average": (last, {"px": last["px"] + 1}),
        "funding": (funding, {"pnl": -1}),
        "liquidation": (last, {"type": "5", "subType": "100"}),
        "adl": (last, {"type": "9", "subType": "125"}),
        "wrong_symbol": (last, {"instId": "XAU-USDT-SWAP"}),
        "wrong_mode": (last, {"mgnMode": "cross"}),
        "nan": (last, {"fee": "nan"}),
        "account_change": (last, {"ccy": "USDC"}),
    }
    if fault in bad:
        row, edits = bad[fault]
        row.update(edits)
    elif fault == "empty":
        fake.bills = []
    elif fault == "unavailable":
        fake.bills = None
    elif fault == "missing_funding":
        fake.bills.remove(funding)
    else:
        fake.bills.remove(last)
    result = watch(worker, fake)
    assert result["status"] == "MISMATCH"
    issue = "UNEXPECTED_FORCED_BILL" if fault in {"liquidation", "adl"} else "CLOSURE_BILLS_UNVERIFIED"
    assert issue in result["issues"]
    state = info(c)
    assert not state["closures"] and state["lock"]["active"] and len(state["positions"]) == 1
    fake.bills = originals
    assert watch(worker, fake)["status"] == "MATCHED"
    status = info(c)
    assert status["lock"]["active"] and not status["positions"]
    assert len(status["closures"]) == 1 and status["closures"][0]["bill_count"] == 3
    assert len(fake.placed_orders) == 1 and not fake.closes


@pytest.mark.parametrize(
    "other", ["venue", "client", "stop", "split_orders", "split_fills", "cancel_conflict"]
)
def test_identical_exit_prices_do_not_prove_a_manual_order(desk, monkeypatch, other):
    c, worker, fake, _ = desk
    body = opened(c)
    assert submit(c, preview(c, body)).json()["status"] == "REDUCE_SUBMITTED"
    fake.simulate_stop_execution(pd.Timestamp.now(tz="UTC"))
    last = fake.bills[-1]
    if other in {"split_orders", "split_fills"}:
        last.update(sz=last["sz"] / 2, pnl=last["pnl"] / 2, fee=last["fee"] / 2)
        second = {**last, "tradeId": "EXIT-2", "billId": "104"}
        if other == "split_orders":
            second.update(ordId="OTHER-CLOSE", clOrdId="")
        fake.bills.append(second)
    elif other == "venue":
        last["ordId"] = "OTHER-CLOSE"
    elif other == "client":
        last["clOrdId"] = "OTHER-CLIENT"
    elif other == "stop":
        last.update(ordId="STOP", clOrdId="")
    else:
        detail = fake.get_order_detail

        def cancel(*args, **kwargs):
            row = detail(*args, **kwargs)
            row.update(state="canceled", acc_fill_sz=0, avg_px=0, fee=0)
            row["raw"].update(state="canceled", accFillSz="0", avgPx="", fee="0")
            return row

        monkeypatch.setattr(fake, "get_order_detail", cancel)
    for _ in range(2):
        verdict = watch(worker, fake)
        desk_state = info(c)
        assert not desk_state["positions"] and len(desk_state["closures"]) == 1
        assert len(fake.closes) == 1
        if other == "split_fills":
            assert verdict["status"] == "MATCHED"
            assert desk_state["confirmations"][0]["state"] == "CLOSED"
            assert desk_state["closures"][0]["exit_trade_ids"] == ["EXIT-1", "EXIT-2"]
        else:
            assert verdict["status"] == "MISMATCH"
            assert "CLOSE_RECEIPT_MISMATCH" in verdict["issues"]
            assert desk_state["lock"]["active"]
            assert desk_state["confirmations"][0]["state"] != "CLOSED"


@pytest.mark.parametrize("response", ["ok", "duplicate", "missing", "invalid", "too_many"])
def test_live_bill_window_pages_once_per_cursor_and_rejects_incomplete_data(monkeypatch, response):
    from quant_system.execution.okx_adapter import OKXCredentials

    adapter = OKXExecutionAdapter(OKXCredentials("test", "test", "test", simulated=False))
    calls = []

    def request(method, path, params, auth):
        assert method == "GET" and auth and path == "/api/v5/account/bills-archive"
        assert params["instType"] == "SWAP" and params["instId"] == "BTC-USDT-SWAP"
        assert params["begin"] == "95000" and params["end"] == "140000"
        assert params.get("after") == (str(10000 - len(calls) * 100) if calls else None)
        base = 10000 - len(calls) * 100
        calls.append(params)
        if len(calls) == 1 or response == "too_many":
            return {"data": [{"billId": str(base - i)} for i in range(1, 101)]}
        if response == "invalid":
            return {"data": None}
        if response == "missing":
            return {"data": [{}]}
        return {"data": [{"billId": str(base if response == "duplicate" else base - 1)}]}

    monkeypatch.setattr(adapter, "_request", request)
    if response == "ok":
        assert len(adapter.get_exit_bills("BTC-USDT-SWAP", 100000, 110000)) == 101
    else:
        with pytest.raises(ValueError):
            adapter.get_exit_bills("BTC-USDT-SWAP", 100000, 110000)
    assert len(calls) == (8 if response == "too_many" else 2)
