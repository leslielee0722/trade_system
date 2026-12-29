"""Read-only market inputs, independent file state and summaries for forward simulation."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from quant_system.core.config import load_config

VERSION = "7.4"
STATE = "shadow.json"
logger = logging.getLogger(__name__)


def _json(obj):
    return json.dumps(
        obj, allow_nan=False, ensure_ascii=False, separators=(",", ":")
    ).encode()


def _commit(root, state):
    raw = _json(state)
    content = _json({"state": state, "sha256": hashlib.sha256(raw).hexdigest()})
    with tempfile.NamedTemporaryFile(dir=root, delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, root / STATE)
        (root / "initialized").touch(exist_ok=True)
        desc = os.open(root, os.O_RDONLY)
        try:
            os.fsync(desc)
        finally:
            os.close(desc)
    finally:
        tmp.unlink(missing_ok=True)


def _read(root):
    try:
        item = json.loads((root / STATE).read_bytes())
    except FileNotFoundError:
        if (root / "initialized").exists():
            raise ValueError("Missing prior simulation")
        return None
    s = item["state"]
    if (
        hashlib.sha256(_json(s)).hexdigest() != item["sha256"]
        or s["version"] != VERSION
        or s["mode"] != "shadow"
        or set(s["pools"]) != {"cn", "swaps"}
    ):
        raise ValueError("Damaged or incompatible simulation")
    return s


def _book(book):
    fields = (
        "id",
        "label",
        "currency",
        "initial",
        "equity",
        "drawdown_pct",
        "gross_pct",
        "halted",
        "as_of",
        "positions",
    )
    out = {k: book[k] for k in fields}
    if book.get("notice"):
        out["notice"] = book["notice"]
    out["signals"] = [
        {k: s[k] for k in ("market", "symbol", "action", "side", "reason")}
        for s in book["signals"]
    ]
    return out


def _public(state, version, now):
    result = {
        "version": VERSION,
        "mode": "shadow",
        "execution_version": version,
        "books": [],
        "as_of": None,
    }
    if state is None:
        return dict(
            result, status="waiting", message="等待首次行情校验与独立模拟开户。"
        )
    result["as_of"] = state["as_of"]
    age = now - datetime.fromisoformat(state["as_of"])
    cn, swaps = state["pools"]["cn"], state["pools"]["swaps"]
    msgs = []
    if cn:
        quality = cn["days"][-1]
        result["books"].append(_book(cn["book"]))
        msgs.append(
            f"沪深 {cn['date']}，{quality['history']} / {quality['universe']} 只具备所需历史，缺券拦截 {quality['denied_missing_borrow']} 只。"
        )
        if quality.get("stale_history"):
            msgs.append(
                f"{quality['stale_history']} 只缺前一交易日日档，未参与新开仓和追加。"
            )
    if swaps:
        result["books"].extend(_book(book) for book in swaps["books"])
        msgs.append(
            f"境外 {swaps['signal_day']} 收盘，{len(swaps['signals'])} 份合约已完成预热。"
        )
    status = "ready"
    if swaps and swaps.get("study_error"):
        status = "partial"
        msgs.append("美股对照更新未通过，暂停展示差额，原有模拟独立核算。")
    elif swaps and swaps.get("us_study"):
        from quant_system.strategies.pools74.paired import summary

        result["us_study"] = summary(swaps["us_study"])
    if swaps:
        from quant_system.strategies.pools74 import liquidity

        try:
            result["liquidity"] = liquidity.summary(swaps)
        except (TypeError, ValueError, KeyError, IndexError, OverflowError):
            # A diagnostic projection must not reset or interrupt either book.
            msgs.append("模拟成交容量暂无法核对，收益尚未通过成交量检查。")
    if swaps and (swaps.get("depth_error") or "depth_study" in swaps):
        from quant_system.strategies.pools74 import depth

        try:
            if (
                swaps.get("depth_error")
                or "swaps" in state["failed"]
                or swaps["depth_study"]["cursor"] != swaps["cursor"]
            ):
                raise ValueError("Unavailable depth study")
            result["depth_study"] = depth.summary(swaps["depth_study"])
        except (
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            OverflowError,
            AttributeError,
        ):
            result["depth_error"] = True
            msgs.append("限量前向对照本次延后，原有模拟独立核算。")
    if swaps and (swaps.get("combo_error") or "combo_study" in swaps):
        from quant_system.strategies.pools74 import combo

        try:
            if (
                swaps.get("combo_error")
                or "swaps" in state["failed"]
                or swaps["combo_study"]["cursor"] != swaps["cursor"]
            ):
                raise ValueError("Unavailable combined study")
            result["combo_study"] = combo.summary(swaps["combo_study"])
        except (
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            OverflowError,
            AttributeError,
        ):
            result["combo_error"] = True
            msgs.append("首仓与商品联合模拟本次延后，其他观察账独立更新。")
    if swaps and (swaps.get("capital_error") or "capital_study" in swaps):
        from quant_system.strategies.pools74 import capital

        try:
            if (
                swaps.get("capital_error")
                or "swaps" in state["failed"]
                or swaps["capital_study"]["cursor"] != swaps["cursor"]
            ):
                raise ValueError("Unavailable capital comparison")
            result["capital_study"] = capital.summary(swaps["capital_study"])
        except (
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            OverflowError,
            AttributeError,
        ):
            result["capital_error"] = True
            msgs.append("共池与分账本次未能同时对齐，暂不展示差额。")
    if swaps and (swaps.get("channel_error") or "channel_study" in swaps):
        from quant_system.strategies.pools74 import channels

        try:
            if (
                swaps.get("channel_error")
                or "swaps" in state["failed"]
                or swaps["channel_study"]["cursor"] != swaps["cursor"]
            ):
                raise ValueError("Unavailable channel comparison")
            result["channel_study"] = channels.summary(swaps["channel_study"])
        except (
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            OverflowError,
            AttributeError,
        ):
            result["channel_error"] = True
            msgs.append("滚仓层级对照本次未能对齐，保留旧记录，暂停展示差额。")
    if swaps and (swaps.get("budget_error") or "budget_study" in swaps):
        from quant_system.strategies.pools74 import budgets

        try:
            if (
                swaps.get("budget_error")
                or "swaps" in state["failed"]
                or swaps["budget_study"]["cursor"] != swaps["cursor"]
            ):
                raise ValueError("Unavailable budget comparison")
            result["budget_study"] = budgets.summary(swaps["budget_study"])
        except (
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            OverflowError,
            AttributeError,
        ):
            result["budget_error"] = True
            msgs.append("首仓预算对照本次未能对齐，保留旧记录，暂停展示差额。")
    if swaps and (swaps.get("permit_error") or "permit_study" in swaps):
        from quant_system.strategies.pools74 import permits

        try:
            if (
                swaps.get("permit_error")
                or "swaps" in state["failed"]
                or swaps["permit_study"]["cursor"] != swaps["cursor"]
            ):
                raise ValueError("Unavailable permit comparison")
            result["permit_study"] = permits.summary(swaps["permit_study"])
        except (
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            OverflowError,
            AttributeError,
        ):
            result["permit_error"] = True
            msgs.append("入场与确认对照本次未能对齐，保留旧记录，暂停展示差额。")
    if swaps and (swaps.get("minute_error") or "minute_study" in swaps):
        from quant_system.strategies.pools74 import minute

        try:
            if (
                swaps.get("minute_error")
                or "swaps" in state["failed"]
                or swaps["minute_study"]["cursor"] != swaps["cursor"]
            ):
                raise ValueError("Unavailable minute comparison")
            result["minute_study"] = minute.summary(swaps["minute_study"])
        except (
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            OverflowError,
            AttributeError,
        ):
            result["minute_error"] = True
            msgs.append("分钟成交对照未通过本次核验，保留上次记录并暂停展示。")
    if swaps and (swaps.get("allocation_error") or "allocation_study" in swaps):
        from quant_system.strategies.pools74 import allocation

        try:
            if (
                swaps.get("allocation_error")
                or "swaps" in state["failed"]
                or swaps["allocation_study"]["cursor"] != swaps["cursor"]
            ):
                raise ValueError("Unavailable allocation comparison")
            result["allocation_study"] = allocation.summary(swaps["allocation_study"])
        except (
            TypeError,
            ValueError,
            KeyError,
            IndexError,
            OverflowError,
            AttributeError,
        ):
            result["allocation_error"] = True
            msgs.append("三市资金对照未通过本次核验，保留上次记录并暂停展示。")
    if result.get("depth_study"):
        from quant_system.strategies.pools74 import observation

        try:
            timing = observation.report(state)
            if timing:
                result["add_observation"] = timing
                mins, sec = divmod(timing["after_close_seconds"], 60)
                msgs.append(
                    f"WU 已记录 {timing['count']} 笔 BTC 模拟追加。"
                    f"最近一次刷新截点距成交小时收盘 {mins} 分 {sec} 秒，"
                    "不代表真实订单延迟。"
                )
        except (
            TypeError,
            KeyError,
            ValueError,
            OverflowError,
            IndexError,
            AttributeError,
        ):
            msgs.append("模拟追加时点暂不可核对。")
    if state["failed"]:
        status = "partial" if len(state["failed"]) == 1 else "error"
        labels = "、".join({"cn": "沪深", "swaps": "境外"}[k] for k in state["failed"])
        msgs.insert(0, labels + "更新未通过，保留上次状态，等待行情及账务复核。")
    if age > timedelta(minutes=45) or age < timedelta(minutes=-1):
        status = "stale"
        msgs.insert(0, "后台模拟更新延迟，以下为历史记录。")
    return dict(result, status=status, message="".join(msgs))


def snapshot(cfg, now=None):
    """Only allow-listed simulation fields reach the interface."""
    now = now or datetime.now(UTC)
    try:
        return _public(
            _read(Path(cfg.system.data_dir) / "pools74"),
            cfg.framework.rule_version,
            now,
        )
    except (OSError, KeyError, TypeError, IndexError, ValueError, OverflowError):
        return {
            "version": VERSION,
            "mode": "shadow",
            "execution_version": cfg.framework.rule_version,
            "books": [],
            "as_of": None,
            "status": "error",
            "message": "模拟文件校验失败，暂停刷新，未重置账本。",
        }


def refresh(cfg, now=None):
    from quant_system.strategies.pools74 import forward, onshore

    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("Timezone required")
    now = now.astimezone(UTC)
    data = Path(cfg.system.data_dir)
    root = data / "pools74"
    root.mkdir(parents=True, exist_ok=True)
    with (root / "lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        previous = _read(root)
        if previous and now < datetime.fromisoformat(previous["as_of"]):
            raise ValueError("Out-of-order snapshot")
        pools = previous["pools"].copy() if previous else {"cn": None, "swaps": None}
        state = {
            "mode": "shadow",
            "version": VERSION,
            "as_of": now.isoformat(),
            "pools": pools,
            "failed": [],
        }
        for name, compute in (
            ("swaps", lambda: forward.advance(data, cfg, now, pools["swaps"])),
            ("cn", lambda: onshore.advance(data, now, pools["cn"])),
        ):
            try:
                next_pool = compute()
                _json(next_pool)
                pools[name] = next_pool
            except Exception as exc:  # noqa: BLE001 - preserve the other independent pool on a bad feed
                state["failed"].append(name)
                logger.warning("pools74 %s deferred (%s)", name, type(exc).__name__)
        # Refresh metadata must never change or invalidate deterministic accounts.
        from quant_system.strategies.pools74 import observation

        try:
            history = observation.observe(previous, pools.get("swaps"), now)
            if history:
                state["add_observations"] = history
        except (
            TypeError,
            KeyError,
            ValueError,
            OverflowError,
            IndexError,
            AttributeError,
        ):
            logger.warning("BTC shadow observation deferred")
            if previous and previous.get("add_observations"):
                state["add_observations"] = previous["add_observations"]
        result = _public(state, cfg.framework.rule_version, now)
        _commit(root, state)
        return result


def run_isolated(config_path=None):
    """Keep heavy scans out of the worker process. Never pass credentials to this job."""
    command = [sys.executable, "-m", "quant_system.live.pools74"]
    if config_path:
        command.append(str(config_path))
    env = {k: os.environ[k] for k in ("PATH", "TZ", "LANG") if k in os.environ}
    env.update(
        OPENBLAS_NUM_THREADS="1",
        OMP_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
        NUMEXPR_NUM_THREADS="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    try:
        p = subprocess.run(
            command, timeout=240, env=env, stdin=subprocess.DEVNULL, check=False
        )
        if p.returncode:
            logger.warning("pools74 isolated refresh deferred (%s)", p.returncode)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("pools74 isolated refresh unavailable (%s)", type(exc).__name__)


if __name__ == "__main__":
    view = refresh(load_config(sys.argv[1] if len(sys.argv) > 1 else None))
    print(view["status"], view["message"])
    sys.exit(0 if view["status"] == "ready" else 1)
