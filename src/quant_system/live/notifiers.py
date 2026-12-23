"""WeChat-only notification channels: WeCom bot (企业微信机器人) + ServerChan / PushPlus (个人微信直推)."""

from __future__ import annotations

import logging
from typing import Any

import requests

from quant_system.core.registry import notifier_registry
from quant_system.execution.base import Notifier

logger = logging.getLogger(__name__)


@notifier_registry.register("wecom")
class WeComNotifier(Notifier):
    """Sends markdown alerts via WeCom (企业微信) group bot webhook (receivable in personal WeChat via WeCom plugin)."""

    def __init__(self, webhook_url: str, timeout: int = 8) -> None:
        self.webhook_url = webhook_url.strip()
        self.timeout = timeout

    def send_card(self, title: str, markdown_body: str, level: str = "INFO") -> bool:
        if not self.webhook_url:
            return False
        payload = {
            "msgtype": "markdown",
            "markdown": {
                "content": f"### [{level}] {title}\n{markdown_body}",
            },
        }
        try:
            resp = requests.post(self.webhook_url, json=payload, timeout=self.timeout,allow_redirects=False)
            return resp.status_code == 200 and resp.json().get("errcode")==0
        except Exception as exc:
            logger.error("WeCom webhook failed: %s", type(exc).__name__)
            return False


@notifier_registry.register("serverchan")
class ServerChanNotifier(Notifier):
    """Sends personal WeChat alerts via ServerChan Turbo (Server酱 SendKey)."""

    def __init__(self, sendkey: str, timeout: int = 8) -> None:
        self.sendkey = sendkey.strip()
        self.timeout = timeout

    def endpoint(self) -> str:
        return f"https://sctapi.ftqq.com/{self.sendkey}.send"

    def send_card(self, title: str, markdown_body: str, level: str = "INFO") -> bool:
        if not self.sendkey:
            return False
        try:
            resp = requests.post(
                self.endpoint(),
                data={"title": f"[{level}] {title}"[:32], "desp": markdown_body},
                timeout=self.timeout,
            )
            return resp.status_code == 200 and resp.json().get("code")==0
        except Exception as exc:
            logger.error("ServerChan WeChat push failed: %s", type(exc).__name__)
            return False


@notifier_registry.register("pushplus")
class PushPlusNotifier(Notifier):
    """Sends personal WeChat alerts via PushPlus token."""

    def __init__(self, token: str, timeout: int = 8) -> None:
        self.token = token.strip()
        self.timeout = timeout

    def send_card(self, title: str, markdown_body: str, level: str = "INFO") -> bool:
        if not self.token:
            return False
        payload = {
            "token": self.token,
            "title": f"[{level}] {title}",
            "content": markdown_body,
            "template": "markdown",
        }
        try:
            resp = requests.post("https://www.pushplus.plus/send", json=payload, timeout=self.timeout)
            return resp.status_code == 200 and resp.json().get("code")==200
        except Exception as exc:
            logger.error("PushPlus WeChat push failed: %s", type(exc).__name__)
            return False


class NotificationDispatcher:
    """Dispatches formatted alerts exclusively to configured WeChat channels with Two-Tier P0 vs Routine noise control."""

    def __init__(self, webhook_cfg: dict[str, Any]) -> None:
        self.webhook_cfg = webhook_cfg

    def dispatch(
        self,
        title: str,
        markdown_body: str,
        level: str = "INFO",
        force: bool = False,
        *,
        is_battle_report: bool = False,
    ) -> list[str]:
        if not force and not self.webhook_cfg.get("enabled", False):
            return []
        lvl = (level or "INFO").upper()
        # Two-Tier Noise Control: when `quiet_routine_noise` is enabled, only P0 CRITICAL alerts
        # and scheduled twice-daily battle reports (or explicit force=True tests) push externally!
        if (
            not force
            and bool(self.webhook_cfg.get("quiet_routine_noise", False))
            and lvl not in {"CRITICAL", "ERROR"}
            and not is_battle_report
        ):
            return []
        delivered: list[str] = []
        wecom_url = str(self.webhook_cfg.get("wecom_url", "")).strip()
        serverchan_key = str(self.webhook_cfg.get("serverchan_key", "")).strip()
        pushplus_token = str(self.webhook_cfg.get("pushplus_token", "")).strip()

        if wecom_url and WeComNotifier(wecom_url).send_card(title, markdown_body, level):
            delivered.append("微信·企业微信机器人")
        if serverchan_key and ServerChanNotifier(serverchan_key).send_card(title, markdown_body, level):
            delivered.append("微信·Server酱")
        if pushplus_token and PushPlusNotifier(pushplus_token).send_card(title, markdown_body, level):
            delivered.append("微信·PushPlus")
        return delivered
