"""以本地 outbox 为准的同步投递服务（规划书 §10）。

投递规则：

- 只投递 ``local_rebalance`` 本地库中 ``status='pending'`` 的事件；
- 成功（Worker 返回 2xx）后标记 ``synced`` 并写入 ``synced_at``；
- 失败按 ``retry_backoff_seconds`` 退避重试，达到 ``max_retries`` 后：
  ``pause_backtest_on_sync_failure=true`` 则抛出 :class:`SyncError`（暂停回测），
  否则记录错误并继续；
- **绝不**删除未确认同步的事件，也**绝不**因同步失败重放本地成交。
"""

from __future__ import annotations

import logging
import time
from typing import Callable, Optional

from storage.repositories import LocalStore, OutboxEvent
from sync.client import SyncClient
from sync.config import SyncConfig
from sync.errors import SyncError

logger = logging.getLogger("sync")


class SyncService:
    """将本地 outbox 事件投递到 Worker。"""

    def __init__(
        self,
        store: LocalStore,
        client: SyncClient,
        config: SyncConfig,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.store = store
        self.client = client
        self.config = config
        self._sleep = sleep

    # ---------- 对外入口 ----------
    def flush_pending(self) -> int:
        """投递全部待同步事件，返回本次成功投递的条数。"""
        delivered = 0
        for event in self.store.pending_events():
            try:
                self._deliver(event)
            except SyncError as exc:
                if self.config.pause_backtest_on_sync_failure:
                    raise
                logger.error("[同步] 事件 %s 同步失败，保留待重试: %s", event.event_id, exc)
                continue
            delivered += 1
        return delivered

    def complete_run(self, run_id: str) -> None:
        """标记回测完成（终态，尽力重试）。"""
        self._call_with_retry(lambda: self.client.complete_run(run_id), f"完成 run={run_id}")

    def fail_run(self, run_id: str, message: Optional[str] = None) -> None:
        """标记回测失败（终态，尽力重试）。"""
        self._call_with_retry(lambda: self.client.fail_run(run_id, message), f"标记失败 run={run_id}")

    # ---------- 内部 ----------
    def _deliver(self, event: OutboxEvent) -> None:
        budget = max(1, int(self.config.max_retries))
        attempt = 0
        while True:
            try:
                self._dispatch(event)
            except SyncError as exc:
                attempt += 1
                self.store.record_sync_failure(event.event_id, str(exc))
                if attempt >= budget:
                    logger.error("[同步] 事件 %s 重试 %d 次仍失败: %s", event.event_id, attempt, exc)
                    raise
                self._sleep(self._backoff(attempt))
            else:
                self.store.mark_synced(event.event_id)
                logger.info("[同步] 事件 %s (%s) 已同步", event.event_id, event.event_type)
                return

    def _call_with_retry(self, fn: Callable[[], object], what: str) -> None:
        budget = max(1, int(self.config.max_retries))
        attempt = 0
        while True:
            try:
                fn()
            except SyncError as exc:
                attempt += 1
                if attempt >= budget:
                    logger.error("[同步] %s 失败: %s", what, exc)
                    raise
                self._sleep(self._backoff(attempt))
            else:
                return

    def _backoff(self, attempt: int) -> float:
        seq = self.config.retry_backoff_seconds
        if not seq:
            return 0.0
        return float(seq[min(attempt - 1, len(seq) - 1)])

    def _dispatch(self, event: OutboxEvent) -> None:
        kind = event.event_type
        payload = event.payload
        if kind == "run":
            self.client.create_run(**payload)
        elif kind == "trade":
            self.client.sync_trade(payload)
        elif kind == "daily_asset":
            self.client.sync_daily_asset(payload)
        elif kind == "rebalance_log":
            self.client.sync_rebalance_log(payload)
        else:
            raise SyncError(f"未知 outbox 事件类型: {kind}")
