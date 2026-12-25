"""Actual ptrade engine and disk storage, synthetic market data only."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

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

    monkeypatch.setattr(paper.DataSource, "spot", get_spot)
    ds.spot(["600036"])
    with paper.store.state_lock(cfg):
        assert ds.spot(["600036"]).iloc[0]["float_mv"] == 1e10
