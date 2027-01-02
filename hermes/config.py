"""Hermes 编排层配置（§12.5 重试 / §13 决策 #17 钉钉）。

配置来源：环境变量 > 内置默认。密钥（``DINGTALK_SECRET``）只从环境变量读取，不写入源码。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping, Optional, Tuple

DEFAULT_MCP_SSE_URL = "http://127.0.0.1:8000/sse"

#: §12.5 第二层：可重试错误的重试间隔（秒）——「至多再试 3 次，间隔 30s / 60s / 120s」。
DEFAULT_RETRY_DELAYS: Tuple[float, ...] = (30.0, 60.0, 120.0)


@dataclass(frozen=True)
class RetryPolicy:
    """可重试错误的重试策略（§12.5）。"""

    attempts: int = 3
    delays: Tuple[float, ...] = DEFAULT_RETRY_DELAYS

    def delay_for(self, attempt: int) -> float:
        """第 ``attempt`` 次重试（从 0 计）前等待的秒数；超出列表则沿用最后一个。"""
        if not self.delays:
            return 0.0
        return float(self.delays[min(attempt, len(self.delays) - 1)])


@dataclass(frozen=True)
class HermesConfig:
    """Hermes 运行配置。"""

    mcp_sse_url: str = DEFAULT_MCP_SSE_URL
    mcp_timeout_seconds: float = 30.0
    dingtalk_webhook: str = ""
    dingtalk_secret: str = ""
    push_timeout_seconds: float = 10.0
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    #: 纸面演练：不真正推送（改用控制台），便于 P5 全流程演练（§14）。
    dry_run: bool = False

    @property
    def push_configured(self) -> bool:
        """是否已配置钉钉推送。"""
        return bool(self.dingtalk_webhook)

    @classmethod
    def from_env(
        cls, env: Optional[Mapping[str, str]] = None
    ) -> "HermesConfig":
        source = dict(os.environ if env is None else env)

        def _get(key: str, default: str = "") -> str:
            value = source.get(key)
            return default if value is None else str(value)

        raw_delays = _get("HERMES_RETRY_DELAYS").strip()
        delays = (
            tuple(float(x) for x in raw_delays.split(",") if x.strip())
            if raw_delays
            else DEFAULT_RETRY_DELAYS
        )
        return cls(
            mcp_sse_url=_get("HERMES_MCP_SSE_URL", DEFAULT_MCP_SSE_URL).strip()
            or DEFAULT_MCP_SSE_URL,
            mcp_timeout_seconds=float(_get("HERMES_MCP_TIMEOUT_SECONDS", "30") or 30.0),
            dingtalk_webhook=_get("DINGTALK_WEBHOOK").strip(),
            dingtalk_secret=_get("DINGTALK_SECRET").strip(),
            push_timeout_seconds=float(_get("HERMES_PUSH_TIMEOUT_SECONDS", "10") or 10.0),
            retry=RetryPolicy(
                attempts=int(_get("HERMES_RETRY_ATTEMPTS", "3") or 3),
                delays=delays,
            ),
            dry_run=_get("HERMES_DRY_RUN", "false").strip().lower()
            in ("1", "true", "yes", "on"),
        )
