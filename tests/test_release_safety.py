"""Regression coverage for session boundaries, settlement, risk and private operations."""

import runpy
import sqlite3
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from quant_system.api.server import create_app
from quant_system.backtest.inputs import load_inputs
from quant_system.core.config import load_config
from quant_system.core.models import Direction, Market, Timeframe
from quant_system.execution.okx_adapter import EnvSecretStore, OKXCredentials
from quant_system.execution.settlement import match_closure
from quant_system.live.daily_digest import DailyDigestReporter
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.market_clock import current_signal, latest_bar
from quant_system.live.operations import Operations
from quant_system.risk.exchange import account_drawdown, check_account


@pytest.fixture
def ledger(tmp_path):
    return PortfolioLedger(tmp_path / "ledger.db", load_config())


@pytest.mark.parametrize(
    "market,now,bar",
    [
        (Market.US_STOCK, "2026-11-27 17:59Z", "2026-11-25"),
        (Market.US_STOCK, "2026-11-27 18:00Z", "2026-11-27"),
        (Market.A_SHARE, "2026-10-02 11:00Z", "2026-09-30"),
        (Market.BTC, "2026-12-22 00:00Z", "2026-12-21"),
    ],
)
def test_completed_bars(market, now, bar):
    assert latest_bar(market, Timeframe.D1, pd.Timestamp(now)) == pd.Timestamp(bar)


def test_stale_signal_rejected(monkeypatch):
    # Pin a jointly closed XNYS / OKX session. A weekend can have no executable daily bar.
    moment = pd.Timestamp("2026-12-23 15:30Z")

    class Clock(pd.Timestamp):
        @classmethod
        def now(cls, tz=None):
            return moment.tz_convert(tz) if tz else moment.tz_localize(None)

    monkeypatch.setattr(pd, "Timestamp", Clock)
    day = latest_bar(Market.US_STOCK, Timeframe.D1, moment)
    assert day == pd.Timestamp("2026-12-22")
    assert current_signal({"signal_date": str(day)}, Market.US_STOCK, Timeframe.D1)
    assert not current_signal(
        {"signal_date": str(day - pd.Timedelta(days=15))}, Market.US_STOCK, Timeframe.D1
    )


def test_research_listing_and_benchmark():
    cfg = load_config("config/v2.8_frozen.yaml")
    wh = Mock()

    def bars(m, symbol, **kwargs):
        days = pd.date_range("2025-01-01", "2026-05-15")
        return pd.DataFrame({"close": 1}, index=days)

    wh.load_ohlcv.side_effect = bars
    result = load_inputs(cfg, wh, "2026-01-01", "2026-05-15", venue="demo")
    nvda = result.execution[Market.US_STOCK]["NVDA"]
    assert not nvda.loc["2026-04-07", "entry_eligible"]
    assert nvda.loc["2026-04-08", "entry_eligible"]
    wh.load_ohlcv.side_effect = lambda m, s, **k: (
        bars(m, s).drop(pd.Timestamp("2026-05-12")) if s == "000300.SH" else bars(m, s)
    )
    with pytest.raises(ValueError, match="基准不完整"):
        load_inputs(cfg, wh, "2026-01-01", "2026-05-15")


def test_receipt_requires_complete_evidence_and_is_idempotent(ledger):
    # Recreate the legacy short under the rules in force when it was opened.
    ledger.config.markets[Market.US_STOCK].allow_short = True
    pos = ledger.open_manual_position(
        Market.US_STOCK, "NVDA", Direction.SHORT, 100, 1, 105
    )
    pid = pos["position_id"]
    ledger.flag_exit(pid, "exit")
    inst = "NVDA-USDT-SWAP"
    order = dict(
        simulated=1,
        state="FILLED",
        mirror_position_id=pid,
        direction="SHORT",
        inst_id=inst,
        exchange_ord_id="123",
        filled_sz=10,
        ct_val=0.1,
    )
    fill = dict(
        instId=inst, ordId="123", tradeId="7", side="sell", fillSz="10", ts="1000"
    )
    row = dict(
        instId=inst,
        direction="short",
        cTime="1000",
        uTime="2000",
        posId="42",
        type="2",
        openMaxPos="10",
        closeTotalPos="10",
        openAvgPx="100",
        closeAvgPx="105",
        realizedPnl="-5.25",
        pnl="-5",
        fee="-.2",
        fundingFee="-.05",
        liqPenalty="0",
    )
    for bad in [
        dict(row, closeTotalPos="9"),
        dict(row, realizedPnl="-5"),
        dict(row, type="1"),
        dict(row, cTime="1001"),
    ]:
        assert match_closure(pos, order, [fill], [bad]) is None
    assert match_closure(pos, order, [fill, fill], [row]) is None
    assert match_closure(pos, dict(order, simulated=0), [fill], [row]) is None
    assert (
        match_closure(pos, order, [fill], [dict(row, type="3")]).reason
        == "EXCHANGE_LIQUIDATION"
    )
    receipt = match_closure(pos, order, [fill], [row])
    assert ledger.apply_closure(receipt)
    assert not ledger.apply_closure(receipt)
    assert not ledger.pending_exits()
    assert ledger.list_positions("CLOSED")[0]["realized_pnl"] == -5.25


def test_separate_peak_and_risk_budget(tmp_path):
    # F29: Preserve original v3.0 25% halt (700/1000 = 30% DD) & 3% per-trade cap (35 > 30) verbatim!
    ledger_v30 = PortfolioLedger(tmp_path / "ledger_v30.db", load_config("config/v3.0_four_market_frozen.yaml"))
    creds = OKXCredentials(api_key="demo", simulated=True)
    assert account_drawdown(ledger_v30, creds, 1000) == 0
    assert account_drawdown(ledger_v30, creds, 700) == pytest.approx(0.3)
    assert (
        account_drawdown(ledger_v30, OKXCredentials(api_key="demo", simulated=False), 700)
        == 0
    )
    args = (Market.BTC, "BTC/USDT", Direction.LONG)
    with pytest.raises(ValueError, match="回撤"):
        check_account(ledger_v30.config, ledger_v30, creds, 700, *args, 3)
    with pytest.raises(ValueError, match="风险限额"):
        check_account(ledger_v30.config, ledger_v30, creds, 1000, *args, 35)
    check_account(ledger_v30.config, ledger_v30, creds, 1000, *args, 5)

    # v3.2 rule-change boundary test: 35% halt (650/1000 = 35% blocks; 700/1000 = 30% allowed), 8% trade cap, 25% shared OKX cap & 20% free-margin floor
    ledger_v32 = PortfolioLedger(tmp_path / "ledger_v32.db", load_config("config/default.yaml"))
    assert account_drawdown(ledger_v32, creds, 1000) == 0
    check_account(ledger_v32.config, ledger_v32, creds, 700, *args, 5)
    with pytest.raises(ValueError, match="回撤"):
        check_account(ledger_v32.config, ledger_v32, creds, 650, *args, 5)
    with pytest.raises(ValueError, match="风险限额"):
        check_account(ledger_v32.config, ledger_v32, creds, 1000, *args, 90)
    with pytest.raises(ValueError, match="SHARED_MARGIN_INSUFFICIENT"):
        check_account(ledger_v32.config, ledger_v32, creds, 1000, *args, 10, avail_eq_usd=150.0)


def test_watch_failure_halts_auto_and_scan_lock_recovers(ledger, monkeypatch):
    env = Mock()
    env.load_okx.return_value = OKXCredentials(
        api_key="x", api_secret="s", passphrase="p"
    )
    ops = Operations(ledger.config, ledger, env)
    ledger.save_okx_auto_config({"enabled": True})
    monkeypatch.setattr(
        "quant_system.live.operations.OKXExecutionAdapter",
        Mock(side_effect=TimeoutError("private")),
    )
    ops.watch()
    assert ops.monitor["state"] == "UNKNOWN" and "private" not in str(ops.monitor)
    assert not ledger.get_okx_auto_config()["enabled"]
    scanner = Mock()
    with ops.scanning, pytest.raises(BlockingIOError):
        ops.scan(scanner)
    scanner.scan_all.side_effect = ValueError()
    with pytest.raises(ValueError):
        ops.scan(scanner)
    assert ops.scan_status["state"] == "FAILED" and not ops.scanning.locked()
    _, body = DailyDigestReporter(ledger.config, ledger).build_digest(
        {}, {}, {}, None, 0, 0
    )
    assert "自动交易关闭" in body and "运行正常" not in body


def test_secure_dashboard_and_redactions(tmp_path, monkeypatch):
    monkeypatch.setenv("REQUIRE_DASHBOARD_AUTH", "1")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "")

    def app():
        return create_app(env_path=tmp_path / ".env", enable_scheduler=False)

    with pytest.raises(RuntimeError, match="密码"):
        app()
    monkeypatch.setenv("DASHBOARD_USER", "test")
    monkeypatch.setenv("DASHBOARD_PASSWORD", "test-only")
    client = TestClient(app())
    assert client.get("/api/snapshot").status_code == 401
    client.auth = ("test", "test-only")
    assert (
        client.put(
            "/api/webhooks", json={}, headers={"Origin": "https://untrusted.example"}
        ).status_code
        == 403
    )
    assert (
        client.put(
            "/api/webhooks", json={"wecom_url": "http://example.org"}
        ).status_code
        == 422
    )
    body = client.put("/api/webhooks", json={"serverchan_key": "private-value"}).json()
    assert body["serverchan_key"] == "********"
    assert client.put("/api/webhooks", json=body).json() == body
    assert "private-value" not in client.get("/api/snapshot").text
    assert client.get("/api/research/latest").status_code == 404
    assert (
        client.post(
            "/api/okx/order-preview",
            json={
                "market": "BTC",
                "symbol": "BTC/USDT",
                "direction": "LONG",
                "stop_loss_price": 50,
                "inst_id": "NVDA-USDT-SWAP",
            },
        ).status_code
        == 422
    )


def test_preserve_masked_proxy(tmp_path):
    store = EnvSecretStore(tmp_path / ".env")
    store.save_okx({"proxy_url": "http://localhost:9999"})
    assert (
        store.save_okx({"proxy_url": "********"}).proxy_url == "http://localhost:9999"
    )
    with pytest.raises(ValueError):
        store.save_okx({"api_key": "a\nOKX_SIMULATED=false"})


def test_backup_includes_wal(ledger, tmp_path):
    backup = runpy.run_path(
        str(Path(__file__).parents[1] / "scripts" / "backup_ledger.py")
    )["backup"]
    target = tmp_path / "snapshot.db"
    with ledger._connect() as writer:
        writer.execute("INSERT INTO app_kv VALUES ('committed','1','now')")
        writer.commit()
        backup(ledger.db_path, target)
        with sqlite3.connect(target) as db:
            assert db.execute(
                "SELECT value_json FROM app_kv WHERE key='committed'"
            ).fetchone() == ("1",)
        assert target.stat().st_mode & 0o077 == 0
