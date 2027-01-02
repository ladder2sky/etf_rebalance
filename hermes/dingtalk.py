"""钉钉推送（§13 决策 #17）。

仅做「文本消息推送」：``POST {webhook}&timestamp=..&sign=..``（加签模式，密钥来自环境变量）。
未配置 webhook 或 `dry_run` 时改用 :class:`ConsoleSender`，便于纸面演练（§14 P5）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Protocol

import requests

from hermes.config import HermesConfig

logger = logging.getLogger("hermes.dingtalk")


class PushError(RuntimeError):
    """推送失败（网络 / 钉钉拒绝）。"""


class TextSender(Protocol):
    """文本推送通道。"""

    def send(self, text: str) -> Dict[str, Any]:
        ...


class DingTalkSender:
    """钉钉自定义机器人（加签）文本推送。"""

    def __init__(
        self,
        webhook: str,
        secret: str = "",
        *,
        timeout_seconds: float = 10.0,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.webhook = webhook
        self.secret = secret
        self.timeout_seconds = float(timeout_seconds)
        self._session = session or requests.Session()

    def _signed_url(self) -> str:
        if not self.secret:
            return self.webhook
        timestamp = str(round(time.time() * 1000))
        payload = f"{timestamp}\n{self.secret}".encode("utf-8")
        digest = hmac.new(self.secret.encode("utf-8"), payload, hashlib.sha256).digest()
        sign = urllib.parse.quote_plus(base64.b64encode(digest).decode("utf-8"))
        joiner = "&" if "?" in self.webhook else "?"
        return f"{self.webhook}{joiner}timestamp={timestamp}&sign={sign}"

    def send(self, text: str) -> Dict[str, Any]:
        body = {"msgtype": "text", "text": {"content": text}}
        try:
            response = self._session.post(
                self._signed_url(), json=body, timeout=self.timeout_seconds
            )
        except requests.RequestException as exc:
            raise PushError(f"钉钉推送网络错误: {exc}") from exc
        if response.status_code >= 400:
            raise PushError(f"钉钉推送 HTTP {response.status_code}: {response.text[:200]}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise PushError(f"钉钉推送返回非 JSON: {response.text[:200]}") from exc
        if int(payload.get("errcode", 0) or 0) != 0:
            raise PushError(f"钉钉推送被拒绝: {payload}")
        return payload


class ConsoleSender:
    """控制台/内存推送：用于 ``dry_run`` 与测试（记录已推送文本）。"""

    def __init__(self, sink: Optional[List[str]] = None) -> None:
        self.sent: List[str] = sink if sink is not None else []

    def send(self, text: str) -> Dict[str, Any]:
        self.sent.append(text)
        logger.info("（dry-run 推送）\n%s", text)
        return {"errcode": 0, "errmsg": "dry-run"}


def build_sender(config: HermesConfig) -> TextSender:
    """按配置选择推送通道：未配置或 ``dry_run`` 时走控制台。"""
    if config.dry_run or not config.push_configured:
        if not config.dry_run:
            logger.warning("未配置 DINGTALK_WEBHOOK，通知改为控制台输出")
        return ConsoleSender()
    return DingTalkSender(
        config.dingtalk_webhook,
        config.dingtalk_secret,
        timeout_seconds=config.push_timeout_seconds,
    )
