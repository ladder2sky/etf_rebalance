"""同步层异常。"""

from __future__ import annotations

from typing import Any, Optional


class SyncError(Exception):
    """同步调用失败（网络错误或 Worker 返回非 2xx）。"""

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        payload: Optional[Any] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.payload = payload
