"""同步层（规划书 §10 / §11）。

本地回测通过 Cloudflare Worker 将账目同步到 D1：

- :class:`SyncConfig` —— ``config/backtest.yaml`` 的 ``sync`` 段 + 环境变量；
- :class:`SyncClient` —— 调用 Worker REST API（Bearer Token 认证）；
- :class:`SyncService` —— 以本地 outbox 为准的投递：退避重试、成功标记 ``synced``、
  失败保留事件（重启可恢复），不重复执行本地成交。
"""

from sync.client import SyncClient
from sync.config import SyncConfig
from sync.errors import SyncError
from sync.service import SyncService

__all__ = ["SyncClient", "SyncConfig", "SyncError", "SyncService"]
