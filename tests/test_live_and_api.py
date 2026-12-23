"""Tests for SQLite PortfolioLedger guardrails, Webhook formatters, and FastAPI endpoints."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from quant_system.api.server import create_app
from quant_system.core.config import load_config
from quant_system.core.models import ConvictionTier, Direction, Market, PolicyStance
from quant_system.live.ledger import PortfolioLedger
from quant_system.live.notifiers import ServerChanNotifier


def test_ledger_enforces_constitutional_guardrails(tmp_path: Path) -> None:
    cfg = load_config("config/v2.8_frozen.yaml")
    ledger = PortfolioLedger(tmp_path / "ledger.db", cfg)

    # 1. A-share SHORT strictly forbidden
    with pytest.raises(ValueError, match="forbids SHORT"):
        ledger.open_manual_position(Market.A_SHARE, "510300.SH", Direction.SHORT, 4.0, 1000.0, 4.2)

    # 2. Exceeding 15x leverage cap forbidden
    with pytest.raises(ValueError, match="exceeds"):
        ledger.open_manual_position(Market.BTC, "BTC/USDT", Direction.LONG, 80000.0, 0.1, 75000.0, leverage=16.0)

    # 3. Valid open + FORBID averaging down (浮亏加仓)
    pos = ledger.open_manual_position(
        Market.BTC, "BTC/USDT", Direction.LONG, 80000.0, 0.1, 76000.0, leverage=2.0, conviction_tier=ConvictionTier.HIGH
    )
    with pytest.raises(ValueError, match="NEVER add to a losing position"):
        ledger.pyramid_add_position(pos["position_id"], add_price=78000.0, add_quantity=0.05)

    # 4. Floating-profit pyramid add succeeds & enforces Tony 4:2:1 <= 0.50x base quantity
    with pytest.raises(ValueError, match="0.50x"):
        ledger.pyramid_add_position(pos["position_id"], add_price=84000.0, add_quantity=0.08)
    added = ledger.pyramid_add_position(pos["position_id"], add_price=84000.0, add_quantity=0.05, new_stop_price=80200.0)
    assert added["adds_count"] == 1
    assert added["stage"] == "CONFIRMED"
    assert abs(added["current_stop_price"] - 80200.0) < 1e-6

    # 5. Monotonic trailing stop cannot move backward
    with pytest.raises(ValueError, match="cannot be lowered"):
        ledger.update_position_stop(pos["position_id"], 79000.0)

    # 6. Policy switch & Profit Vault skim
    acct = ledger.set_policy_stance(Market.A_SHARE, PolicyStance.TAILWIND)
    assert acct["policy_switch"] == "TAILWIND"
    skimmed = ledger.skim_to_vault(Market.A_SHARE, 20000.0)
    assert abs(skimmed["vault_locked"] - 20000.0) < 1e-6

    # 7. Three consecutive losses trigger cooldown
    for i in range(3):
        p = ledger.open_manual_position(Market.US_STOCK, f"TEST{i}", Direction.LONG, 100.0, 10.0, 95.0)
        ledger.close_manual_position(p["position_id"], exit_price=95.0, exit_reason="INITIAL_STOP")
    us_acct = next(a for a in ledger.get_market_accounts() if a["market"] == "US_STOCK")
    assert us_acct["cooldown_until"] is not None


def test_wechat_notifier_and_fastapi_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)

    sc = ServerChanNotifier("SCT123456")
    assert sc.endpoint() == "https://sctapi.ftqq.com/SCT123456.send"

    app = create_app(enable_scheduler=False, env_path=tmp_path / ".env")
    client = TestClient(app)
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert "A_SHARE" in body["markets"]
    assert "TREND_BREAKOUT" in body["active_modules"]

    wh = client.get("/api/webhooks")
    assert wh.status_code == 200
    wh_keys = set(wh.json().keys())
    assert {"enabled", "wecom_url", "serverchan_key", "pushplus_token", "scan_interval_minutes"} <= wh_keys
    assert "feishu_url" not in wh_keys and "dingtalk_url" not in wh_keys

    logic_res = client.get("/api/system-logic")
    assert logic_res.status_code == 200
    logic = logic_res.json()
    assert len(logic["pipeline_layers"]) == 6
    assert len(logic["philosophy"]["constitution"]) == 6
    assert len(logic["markets_matrix"]) == 4
    assert {"A_SHARE", "US_STOCK", "COMMODITY", "BTC"} == {m["market"] for m in logic["markets_matrix"]}
    assert any(s["id"] == "TREND_BREAKOUT" and s["status"] == "ACTIVE" for s in logic["strategies_catalog"])
    assert len(logic["indicator_roles"]) == 5


def test_dashboard_basic_auth_protection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "DASHBOARD_USER=trader\nDASHBOARD_PASSWORD=Secret12#$\nAUTH_MAX_FAILURES=3\nAUTH_LOCKOUT_SECONDS=120\n",
        encoding="utf-8",
    )

    app = create_app(enable_scheduler=False, env_path=env_file)
    client = TestClient(app)

    # Health check stays open for Docker healthcheck, leaks ZERO internal metadata when unauth, & includes security headers
    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert health.headers.get("x-frame-options") == "DENY"
    assert health.headers.get("x-content-type-options") == "nosniff"
    assert "no-store" in (health.headers.get("cache-control") or "")
    assert "noindex" in (health.headers.get("x-robots-tag") or "")
    assert "frame-ancestors 'none'" in (health.headers.get("content-security-policy") or "")

    # Protected routes reject unauthenticated access (does not count toward brute-force lockout)
    unauth = client.get("/api/webhooks")
    assert unauth.status_code == 401
    assert "Basic" in unauth.headers.get("www-authenticate", "")

    # Valid credentials with special chars (#, $) succeed and Swagger docs are disabled
    good_token = base64.b64encode(b"trader:Secret12#$").decode("ascii")
    assert client.get("/api/webhooks", headers={"Authorization": f"Basic {good_token}"}).status_code == 200
    assert client.get("/docs", headers={"Authorization": f"Basic {good_token}"}).status_code == 404

    # Brute-force lockout after 3 bad attempts
    bad_token = base64.b64encode(b"trader:wrong").decode("ascii")
    assert client.get("/api/webhooks", headers={"Authorization": f"Basic {bad_token}"}).status_code == 401
    assert client.get("/api/webhooks", headers={"Authorization": f"Basic {bad_token}"}).status_code == 401
    locked = client.get("/api/webhooks", headers={"Authorization": f"Basic {bad_token}"})
    assert locked.status_code == 429
    assert int(locked.headers.get("retry-after", "0")) > 0
    # Even valid credentials are blocked during lockout window for that IP
    assert client.get("/api/webhooks", headers={"Authorization": f"Basic {good_token}"}).status_code == 429


def test_strict_zero_leak_login_gate_and_session_logout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "DASHBOARD_USER=owner\nDASHBOARD_PASSWORD=StrongPass!2026\nAUTH_MAX_FAILURES=3\nAUTH_LOCKOUT_SECONDS=120\n",
        encoding="utf-8",
    )

    app = create_app(enable_scheduler=False, env_path=env_file)
    client = TestClient(app)

    # 1. Unauthenticated browser GET / redirects cleanly to /login (NEVER serves React dashboard HTML!)
    r_root = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert r_root.status_code == 302
    assert r_root.headers.get("location") == "/login"

    # 2. Unauthenticated GET /login serves ONLY minimal standalone login HTML (zero strategy/dashboard leaks)
    r_login = client.get("/login")
    assert r_login.status_code == 200
    assert "私有系统安全登录" in r_login.text
    assert "/assets/" not in r_login.text
    assert "MA60" not in r_login.text

    # 3. Unauthenticated GET /assets/* (compiled JS/CSS bundles) and /api/* MUST return 401!
    assert client.get("/assets/index.js").status_code == 401
    assert client.get("/api/system-logic").status_code == 401
    assert client.get("/api/positions").status_code == 401
    assert client.get("/api/auth/status").json() == {"auth_enabled": True, "authenticated": False, "username": None}
    assert "Disallow: /" in client.get("/robots.txt").text

    # 4. Login via /api/auth/login issues HttpOnly SameSite=Strict session cookie
    r_auth = client.post("/api/auth/login", json={"username": "owner", "password": "StrongPass!2026"})
    assert r_auth.status_code == 200
    set_cookie = r_auth.headers.get("set-cookie", "")
    assert "qsys_session=" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=strict" in set_cookie.lower()
    saved_cookie = client.cookies.get("qsys_session")
    assert saved_cookie

    # 5. Authenticated session can access protected APIs & full health metadata
    assert client.get("/api/auth/status").json() == {"auth_enabled": True, "authenticated": True, "username": "owner"}
    assert client.get("/api/webhooks").status_code == 200
    assert "markets" in client.get("/api/health").json()

    # 6. Logout immediately revokes session server-side — even replaying the old cookie fails with 401!
    r_out = client.post("/api/auth/logout")
    assert r_out.status_code == 200
    assert client.get("/api/webhooks").status_code == 401
    client.cookies.set("qsys_session", saved_cookie)
    assert client.get("/api/webhooks").status_code == 401


def test_dashboard_funds_default_to_zero_without_okx_demo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DASHBOARD_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_PASSWORD", raising=False)
    monkeypatch.delenv("OKX_API_KEY", raising=False)
    monkeypatch.delenv("OKX_API_SECRET", raising=False)
    monkeypatch.delenv("OKX_PASSPHRASE", raising=False)

    env_file = tmp_path / ".env"
    env_file.write_text("OKX_SIMULATED=true\n", encoding="utf-8")

    app = create_app(enable_scheduler=False, env_path=env_file)
    client = TestClient(app)
    r = client.get("/api/dashboard")
    assert r.status_code == 200
    g = r.json()["global"]
    assert g["okx_demo_connected"] is False
    assert g["okx_demo_total_eq_usd"] == 0.0
    assert g["okx_demo_avail_usd"] == 0.0
    assert g["total_wealth_cny"] == 0.0
    assert g["active_equity_cny"] == 0.0
    for acct in g["accounts"]:
        assert acct["total_wealth"] == 0.0
        assert acct["active_equity"] == 0.0


