"""Isolated manual account state. No exchange writes in this module."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from quant_system.core.models import Market
from quant_system.execution.okx_adapter import OKXCredentials
from quant_system.execution.settlement import FORCED_EXIT_LOCKS
from quant_system.live.ledger import PortfolioLedger
from quant_system.risk.account_risk import key_version_fingerprint


class AccountBlocked(ValueError):
    """Safe, operator-facing reason to stop a live request."""


def live_credentials(store):
    values = store._read_map()

    names = ("OKX_LIVE_API_KEY", "OKX_LIVE_API_SECRET", "OKX_LIVE_PASSPHRASE")
    # Never combine a partly rotated file with the previous process environment.
    origin = values if any(k in values for k in names) else os.environ

    def get(name):
        return (origin.get("OKX_LIVE_" + name) or "").strip()

    creds = OKXCredentials(
        get("API_KEY"),
        get("API_SECRET"),
        get("PASSPHRASE"),
        simulated=False,
        td_mode="isolated",
        max_leverage=1,
    )
    if not creds.is_configured or creds.api_key == store.load_okx().api_key:
        return None
    return creds


def live_book(cfg, creds, *, read_only=False):
    # Independent, stricter risk profile. Never promote or edit the worker's paper config.
    profile = cfg.model_copy(deep=True)
    profile.system.environment = "live"
    folder = Path(cfg.system.data_dir) / "okx_manual" / key_version_fingerprint(creds.api_key)
    if folder.parent.is_symlink() or folder.is_symlink() or (folder / "ledger.db").is_symlink():
        raise ValueError("拒绝链接到其他实盘账本")
    if not read_only:
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        folder.chmod(0o700)
    profile.system.data_dir = str(folder)
    if Market.A_SHARE in profile.markets:
        profile.markets[Market.A_SHARE].enabled = False
    fw = profile.framework
    fw.initial_risk_pct = min(fw.initial_risk_pct, 0.015)
    fw.market_initial_risk_pct = {m: min(v, 0.015) for m, v in fw.market_initial_risk_pct.items()}
    fw.max_portfolio_risk_pct = min(fw.max_portfolio_risk_pct, 0.10)
    fw.drawdown_halt_pct = min(fw.drawdown_halt_pct, 0.25)
    profile.assert_exchange_allowed(simulated=False)
    book = PortfolioLedger(folder / "ledger.db", profile, read_only=read_only)
    if read_only:
        return book
    with book._connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS live_confirmations (
            ticket TEXT PRIMARY KEY, owner TEXT NOT NULL, expires REAL NOT NULL,
            payload TEXT NOT NULL, state TEXT NOT NULL, result TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS live_events (
            id INTEGER PRIMARY KEY, recorded_at REAL NOT NULL,
            name TEXT NOT NULL, actor TEXT NOT NULL, client_id TEXT, detail TEXT NOT NULL)""")
        # Pre-upgrade latches retain their reason and receive an unguessable generation.
        conn.execute("""UPDATE app_kv SET value_json=json_set(value_json, '$.lock_id',lower(hex(randomblob(16))))
             WHERE key='kill_switch' AND json_extract(value_json, '$.active')=1
             AND json_extract(value_json,'$.lock_id') IS NULL""")
    book.db_path.chmod(0o600)
    return book


@contextmanager
def manual_release_window(root):
    """A release takes the exclusive side. The read-only supervisor remains available."""
    path = Path(root) / ".manual-live-release.lock"
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, 0o600), "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AccountBlocked("系统发布维护中，请稍后重新预检") from exc
        yield


@contextmanager
def account_lock(book):
    """Serialize the worker and all API processes, including after a process dies."""
    # A key rotation must not let another process acquire a second execution lock.
    with (book.db_path.parents[2] / ".manual-live.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AccountBlocked("实盘正在核对或提交，请稍后再试") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def event(book, name, actor, client_id=None, **detail):
    with book._connect() as conn:
        conn.execute(
            "INSERT INTO live_events(recorded_at,name,actor,client_id,detail) VALUES(?,?,?,?,?)",
            (
                time.time(),
                name,
                actor,
                client_id,
                json.dumps(detail, ensure_ascii=False, allow_nan=False),
            ),
        )


def get_state(book, key):
    with book._connect() as conn:
        row = conn.execute("SELECT value_json FROM app_kv WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else {}


def save_state(book, key, value):
    with book._connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO app_kv(key,value_json,updated_at) VALUES(?,?,?)",
            (key, json.dumps(value, allow_nan=False), datetime.now(timezone.utc).isoformat()),
        )


def access_warning(identity):
    permissions = set(identity["permission"].replace(" ", "").split(","))
    if "trade" not in permissions:
        return "当前密钥没有交易权限"
    if "withdraw" in permissions:
        return "交易密钥含提币权限，禁止新增仓位"
    if identity.get("level") not in {"2", "3"}:
        return "请核对账户模式，当前仅支持可逐仓交易的合约或跨币种保证金账户"
    if identity.get("auto_loan") is not False:
        return "需确认 OKX 自动借币已关闭，系统不会更改账户设置"
    if identity.get("role") != "0":
        return "需使用可核实的普通交易账户，不支持带单或跟单账户"
    return ""


def own_funds(balance, identity):
    """Return the user's deployable USDT, excluding borrowing and third-party risk."""
    if balance.get("simulated") is not False:
        raise AccountBlocked("实盘余额环境不符")
    rows = balance.get("details") or []
    wallets = [row for row in rows if row.get("ccy") == "USDT"]
    if len(wallets) != 1:
        raise AccountBlocked("缺少唯一可核实的 USDT 账户余额")
    wallet = wallets[0]
    if identity.get("level") == "3" and wallet.get("liability") is None:
        raise AccountBlocked("跨币种账户的 USDT 负债无法核实")
    for row in rows:
        if row.get("liability") not in (0, None) or row.get("borrow_frozen") != 0:
            raise AccountBlocked("账户有负债或借币冻结额度，暂停新增实盘仓位")
        if row.get("strategy_equity") != 0:
            raise AccountBlocked("账户存在其他交易机器人占用的资金，请核对专用账户")
    amounts = [wallet.get(k) for k in ("avail_bal", "cash_bal", "eq", "eq_usd")]
    if not all(type(n) in (int, float) and math.isfinite(n) and n > 0 for n in amounts):
        raise AccountBlocked("实盘自有 USDT 可用额、现金余额或权益无法核实")
    return wallet, min(amounts[:3])


def checked_account(book, adapter, *, trading=False, opening=False):
    identity = adapter.get_live_account()
    account = identity.get("account")
    if not account or identity.get("mode") not in {"net_mode", "long_short_mode"}:
        raise AccountBlocked("无法核验实盘账户或持仓模式")
    prior = get_state(book, "live_identity")
    if prior and prior["account"] != account:
        raise AccountBlocked("账户身份发生变化，请核对密钥及原账本")
    permissions = set(identity["permission"].replace(" ", "").split(","))
    if trading and "trade" not in permissions:
        raise AccountBlocked("当前密钥没有交易权限")
    if opening and (warning := access_warning(identity)):
        raise AccountBlocked(warning)
    if not prior:
        save_state(book, "live_identity", {"account": account})
    return identity


def ticket_digest(ticket):
    return hashlib.sha256(ticket.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class LiveLimits:
    max_notional_usdt: float = 100
    max_loss_usdt: float = 2
    max_total_usdt: float = 250
    max_daily_entries: int = 3
    max_daily_drawdown_pct: float = 3

    @classmethod
    def read(cls, store):
        values = store._read_map()
        result = {}
        for name, default in asdict(cls()).items():
            key = "OKX_LIVE_" + name.upper()
            raw = values.get(key, os.getenv(key, ""))
            try:
                n = float(raw) if raw.strip() else default
                if not math.isfinite(n) or n <= 0:
                    raise ValueError
                if name == "max_daily_entries":
                    if int(n) != n or n > 1000:
                        raise ValueError
                    n = int(n)
                if name == "max_daily_drawdown_pct" and n > 100:
                    raise ValueError
            except (ValueError, OverflowError) as exc:
                raise AccountBlocked(f"实盘限额 {key} 无效，禁止新开仓") from exc
            result[name] = n
        return cls(**result)

    def public(self):
        return asdict(self)


def prior_accounts(book, today):
    """Fail closed on unreconciled old keys. A rotated key cannot reset today's risk budget."""
    from quant_system.ops.live_backup import books, has_exposure

    identity = get_state(book, "live_identity")
    peak = 0
    global_peak = 0
    count = 0
    try:
        for path in books(book.db_path.parents[2]).values():
            if path == book.db_path:
                continue
            with closing(
                sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
            ) as db:
                db.execute("BEGIN")
                if has_exposure(db):
                    raise AccountBlocked("旧密钥账本仍有持仓或未决委托，请先完成核对")
                prior = {
                    key: json.loads(data)
                    for key, data in db.execute(
                        """SELECT key,value_json FROM app_kv WHERE key IN
                       ('live_identity','kill_switch','live_daily','global_hwm')"""
                    )
                }
                if prior.get("kill_switch", {}).get("active"):
                    raise AccountBlocked("旧密钥账本仍处于风险锁定中，换密钥不能解除限制")
                if prior.get("live_identity") and identity and prior["live_identity"] != identity:
                    continue
                session = prior.get("live_daily", {})
                if session.get("day", "") > today:
                    raise AccountBlocked("旧账本日期异常，请检查系统时间")
                prior_peak = float(prior.get("global_hwm", {}).get("high_water_mark", 0))
                if not math.isfinite(prior_peak) or prior_peak < 0:
                    raise ValueError("旧累计权益异常")
                global_peak = max(global_peak, prior_peak)
                if session.get("day") == today:
                    if not math.isfinite(session["peak"]) or session["peak"] <= 0:
                        raise ValueError("旧日内权益异常")
                    peak = max(peak, session["peak"])
                count += db.execute(COUNT_ENTRIES, (today + "T00:00:00Z",)).fetchone()[0]
    except AccountBlocked:
        raise
    except (OSError, sqlite3.Error, ValueError, KeyError) as exc:
        raise AccountBlocked("无法验证历史实盘账本，禁止新增仓位") from exc
    return count, peak, global_peak


COUNT_ENTRIES = """SELECT COUNT(*) FROM oms_orders
    WHERE simulated=0 AND source='MANUAL_OKX' AND created_at>=?
    AND state NOT IN ('CANCELED','REJECTED')"""


def risk_snapshot(book):
    """Report today's actual order count, even before the first monitor tick after a fill."""
    today = datetime.now(timezone.utc).date().isoformat()
    session = get_state(book, "live_daily")
    if session.get("day") != today:
        session = {"day": today}
    count, _, _ = prior_accounts(book, today)
    with book._connect() as conn:
        session["entries"] = count + conn.execute(COUNT_ENTRIES, (today + "T00:00:00Z",)).fetchone()[0]
    return session


def drawdown_lock(book, daily, limits):
    if daily.get("drawdown_pct", 0) >= limits.max_daily_drawdown_pct:
        return "实盘日内回撤已达上限"
    if book.get_global_hwm()["drawdown_pct"] >= book.config.framework.drawdown_halt_pct * 100:
        return "实盘账户触发累计回撤限制"
    return ""


def daily_risk(book, equity, *, now=None):
    """UTC session. An account withdrawal also counts as a drop until reviewed."""
    moment = now or datetime.now(timezone.utc)
    today = moment.astimezone(timezone.utc).date().isoformat()
    if not math.isfinite(equity) or equity <= 0:
        raise AccountBlocked("实盘权益无效")
    old = get_state(book, "live_daily")
    if old.get("day", "") > today:
        raise AccountBlocked("账本日期异常，请检查系统时间")
    past_count, past_peak, historical_hwm = prior_accounts(book, today)
    peak = max(equity, past_peak, old.get("peak", 0) if old.get("day") == today else 0)
    with book._connect() as conn:
        count = past_count + conn.execute(COUNT_ENTRIES, (today + "T00:00:00Z",)).fetchone()[0]
    risk = {
        "day": today,
        "peak": peak,
        "equity": equity,
        "entries": count,
        "drawdown_pct": max(0, round((1 - equity / peak) * 100, 10)),
        "checked_at": time.time(),
    }
    book.update_global_hwm(equity, minimum_hwm=historical_hwm)
    save_state(book, "live_daily", risk)
    return risk


def venue_pending(book):
    """Unresolved real requests not covered by the normal OMS order list."""
    with book._connect() as conn:
        rows = conn.execute("""SELECT c.state, c.result, json_extract(c.payload,'$.order.position_id') AS position_id,
                              json_extract(c.payload,'$.order.action') AS action
            FROM live_confirmations c LEFT JOIN oms_orders o ON c.result=o.cl_ord_id
            LEFT JOIN exchange_closures x ON x.position_id=json_extract(c.payload,'$.order.position_id')
            WHERE c.state IN ('SENDING','REDUCE_SUBMITTED','UNKNOWN')
            AND (x.event_key IS NULL OR json_extract(c.payload,'$.version')=2)
            AND (o.state IS NULL OR o.state NOT IN
               ('FILLED','CANCELED','REJECTED','PARTIALLY_FILLED_CANCELED'))""")
        return [dict(row) for row in rows]


def monitor_status(state, *, now, commit, config, configured):
    """Stable, non-sensitive monitor verdict for API, Worker and release gates."""
    if not isinstance(state, dict):
        return "UNKNOWN"
    status = state.get("status")
    if status is not None and not isinstance(status, str):
        return "UNKNOWN"
    if status in {None, "WAITING", "NOT_CONFIGURED"}:
        return "WAITING" if configured else "NOT_CONFIGURED"
    if status != "MATCHED":
        return (
            status
            if status
            in {"MISMATCH", "ENVIRONMENT_BLOCKED", "PENDING_RECONCILIATION", "ORPHANED_BOOK", "BUSY"}
            else "UNKNOWN"
        )
    at = state.get("at")
    if type(at) not in {float, int} or not (0 <= now - at <= 120):
        return "STALE"
    if not commit or not config or state.get("commit") != commit or state.get("config") != config:
        return "VERSION_MISMATCH"
    if state.get("issues") != []:
        return "MISMATCH"
    return "MATCHED"


def monitor_fresh(book, source):
    return (
        monitor_status(
            get_state(book, "live_monitor"),
            now=time.time(),
            commit=os.getenv("DEPLOYMENT_COMMIT", "local"),
            config=source.config.config_hash(),
            configured=True,
        )
        == "MATCHED"
    )


def face_matches(position, entry, proof):
    """Bind contracts to the actual base quantity. A default face of 1 is unsafe for BTC."""
    face = entry.get("ct_val")
    return (
        type(face) in (float, int)
        and math.isfinite(face)
        and face > 0
        and proof.get("ct_val") == face
        and math.isclose(position["quantity"], entry["filled_sz"] * face, rel_tol=1e-10)
    )


def holdings_verified(book):
    """A check of the previously flat account is not evidence for a new position."""
    positions = book.list_positions(status="OPEN")
    if not positions:
        return True
    report = book.get_last_reconcile_report() or {}
    coverage = report.get("coverage") or []
    if (
        report.get("status") != "MATCHED"
        or report.get("simulated") is not False
        or report.get("discrepancies") != []
        or len(coverage) != len(positions)
    ):
        return False
    by_id = {p.get("position_id"): p for p in coverage}
    for position in positions:
        proof = by_id.get(position["position_id"])
        entry = book.linked_entry(position["position_id"])
        if (
            not proof
            or not entry
            or proof.get("verified") is not True
            or proof.get("inst_id") != entry["inst_id"]
            or proof.get("direction") != position["direction"]
            or not face_matches(position, entry, proof)
            or proof.get("leverage") != 1
            or proof.get("contracts") != entry["filled_sz"]
            or proof.get("protected") != entry["filled_sz"]
            or entry["filled_sz"] <= 0
        ):
            return False
    return True


def dashboard_watch(source, store, *, operator=False):
    """One read-only, account-free badge for embedded and dedicated schedulers alike."""
    try:
        creds = live_credentials(store)
        if not creds:
            from quant_system.ops.live_backup import has_active_books

            return {
                "status": "ORPHANED_BOOK" if has_active_books(source.db_path.parent) else "NOT_CONFIGURED"
            }
        book = live_book(source.config, creds, read_only=True)
        if not book.db_path.is_file():
            return {"status": "WAITING"}
        state = get_state(book, "live_monitor")
        status = monitor_status(
            state,
            now=time.time(),
            commit=os.getenv("DEPLOYMENT_COMMIT", "local"),
            config=source.config.config_hash(),
            configured=True,
        )
        lock = book.get_kill_switch()
        if operator and lock["active"] and lock.get("incident") in FORCED_EXIT_LOCKS:
            # Later flat polls are normal after a forced exit. Keep the incident visible
            # until the operator has completed a new reconciliation and explicit resume.
            return {"status": lock["incident"]}
        if status == "MATCHED":
            if lock["active"]:
                status = "PAUSED"
            elif venue_pending(book) or book.list_pending_oms_orders():
                status = "PENDING_RECONCILIATION"
            elif not holdings_verified(book):
                status = "PROTECTION_PENDING"
            elif state.get("access"):
                status = "ACCESS_BLOCKED"
        return {"status": status}
    except Exception:
        return {"status": "UNKNOWN"}
