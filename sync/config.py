"""同步配置（规划书 §13 ``sync`` 段 + 环境变量）。

配置来源优先级：环境变量 > ``config/backtest.yaml`` 的 ``sync`` 段 > 内置默认。
密钥（``CF_WORKER_AUTH_TOKEN``）仅来自环境变量 / ``.env``，不写入源码。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Optional, Sequence, Tuple

_TRUE = {"1", "true", "yes", "on", "y", "t"}

DEFAULT_BACKOFF: Tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)


def _as_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUE


def _as_backoff(value: object) -> Tuple[float, ...]:
    if value is None:
        return DEFAULT_BACKOFF
    if isinstance(value, (list, tuple)):
        seq: Sequence[object] = value
        parsed = tuple(float(x) for x in seq)
        return parsed or DEFAULT_BACKOFF
    return (float(value),)  # type: ignore[arg-type]


@dataclass(frozen=True)
class SyncConfig:
    """同步开关与重试策略。"""

    enabled: bool = False
    sync_after_each_trade: bool = False
    max_retries: int = 5
    retry_backoff_seconds: Tuple[float, ...] = DEFAULT_BACKOFF
    pause_backtest_on_sync_failure: bool = True
    base_url: str = ""
    auth_token: str = ""
    timeout_seconds: float = 10.0

    @property
    def configured(self) -> bool:
        """是否具备调用 Worker 所需的最小信息（地址 + Token）。"""
        return bool(self.base_url) and bool(self.auth_token)

    @classmethod
    def from_mapping(
        cls,
        backtest_mapping: Optional[Mapping[str, object]] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> "SyncConfig":
        env = dict(env or {})
        section = {}
        if backtest_mapping:
            section = backtest_mapping.get("sync", {}) or {}  # type: ignore[assignment]

        enabled = _as_bool(section.get("enabled", False))  # type: ignore[union-attr]
        if env.get("SYNC_ENABLED") is not None:
            enabled = _as_bool(env.get("SYNC_ENABLED"), enabled)

        return cls(
            enabled=enabled,
            sync_after_each_trade=_as_bool(section.get("sync_after_each_trade", False)),  # type: ignore[union-attr]
            max_retries=int(section.get("max_retries", 5)),  # type: ignore[union-attr]
            retry_backoff_seconds=_as_backoff(section.get("retry_backoff_seconds")),  # type: ignore[union-attr]
            pause_backtest_on_sync_failure=_as_bool(
                section.get("pause_backtest_on_sync_failure", True)  # type: ignore[union-attr]
            ),
            base_url=str(env.get("CF_WORKER_BASE_URL", section.get("base_url", "")) or "").strip(),  # type: ignore[union-attr]
            auth_token=str(env.get("CF_WORKER_AUTH_TOKEN", "") or "").strip(),
            timeout_seconds=float(
                env.get("CF_WORKER_TIMEOUT_SECONDS", section.get("timeout_seconds", 10.0))  # type: ignore[union-attr]
            ),
        )
