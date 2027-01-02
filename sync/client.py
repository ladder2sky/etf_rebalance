"""Worker REST 客户端（规划书 §11.2 / §11.5）。

只负责 HTTP 调用与错误转换；幂等由 event_id / run_id 唯一约束在 D1 侧保证。
认证：``Authorization: Bearer <token>``。
"""

from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Sequence

import requests

from sync.config import SyncConfig
from sync.errors import SyncError


class SyncClient:
    """调用 Cloudflare Worker 同步 API。"""

    def __init__(self, config: SyncConfig, session: Optional[requests.Session] = None) -> None:
        self.config = config
        self.base_url = config.base_url.rstrip("/")
        self._session = session or requests.Session()

    # ---------- 基础请求 ----------
    def _headers(self) -> Dict[str, str]:
        headers = {"content-type": "application/json", "accept": "application/json"}
        if self.config.auth_token:
            headers["authorization"] = f"Bearer {self.config.auth_token}"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        json_body: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            response = self._session.request(
                method,
                url,
                headers=self._headers(),
                params=dict(params) if params else None,
                json=dict(json_body) if json_body is not None else None,
                timeout=self.config.timeout_seconds,
            )
        except requests.RequestException as exc:  # 连接/超时/SSL 等
            raise SyncError(f"网络错误: {exc}") from exc

        if response.status_code >= 400:
            payload: Any
            try:
                payload = response.json()
            except ValueError:
                payload = {"raw": response.text[:200]}
            code = payload.get("error") if isinstance(payload, dict) else None
            message = payload.get("message") if isinstance(payload, dict) else None
            raise SyncError(
                f"HTTP {response.status_code}" + (f" {code}: {message}" if code or message else ""),
                status=response.status_code,
                payload=payload,
            )

        if response.status_code == 204 or not response.content:
            return {}
        try:
            return response.json()
        except ValueError:
            return {}

    # ---------- 端点 ----------
    def create_run(
        self,
        *,
        run_id: str,
        initial_cash: Any,
        strategy_name: Optional[str] = None,
        strategy_version: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        body = {
            "run_id": run_id,
            "initial_cash": str(initial_cash),
            "strategy_name": strategy_name or "erc_etf",
            "strategy_version": strategy_version,
            "start_date": start_date,
            "end_date": end_date,
        }
        return self._request("POST", "/api/v1/runs", json_body=body)

    def sync_trade(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/api/v1/trades", json_body=payload)

    def sync_daily_asset(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/api/v1/daily-assets", json_body=payload)

    def sync_rebalance_log(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/api/v1/rebalance-logs", json_body=payload)

    def complete_run(self, run_id: str) -> Dict[str, Any]:
        return self._request("POST", f"/api/v1/runs/{run_id}/complete")

    def fail_run(self, run_id: str, message: Optional[str] = None) -> Dict[str, Any]:
        return self._request("POST", f"/api/v1/runs/{run_id}/fail", json_body={"message": message})

    # ---------- 查询（对照/校验用） ----------
    def get_run(self, run_id: str) -> Dict[str, Any]:
        return self._request("GET", f"/api/v1/runs/{run_id}")

    def get_account(self, run_id: str) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/account", params={"run_id": run_id})

    def get_positions(self, run_id: str) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/positions", params={"run_id": run_id})

    def get_daily_assets(self, run_id: str) -> Dict[str, Any]:
        return self._request("GET", "/api/v1/daily-assets", params={"run_id": run_id})

    # ---------- 实盘策略状态（规划书 §10.1 / §7.2） ----------
    def get_strategy_state(self, run_id: str) -> Dict[str, Any]:
        """读 ``strategy_state``（day_count / live_start / cov_source / weights）。"""
        return self._request("GET", "/api/v1/strategy-state", params={"run_id": run_id})

    def put_strategy_state(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """部分更新 ``strategy_state``（未提供的字段沿用旧值）。"""
        return self._request("POST", "/api/v1/strategy-state", json_body=payload)

    # ---------- 实盘账本写入（规划书 §8.1 / §10.4） ----------
    def update_positions(
        self,
        *,
        run_id: str,
        updates: Sequence[Mapping[str, Any]],
        note: Optional[str] = None,
        edit_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """标的级数量更新（含伪标的 ``CASH``）；单事务 + 审计（§8.1）。"""
        body: Dict[str, Any] = {"run_id": run_id, "updates": [dict(u) for u in updates]}
        if note is not None:
            body["note"] = note
        if edit_id is not None:
            body["edit_id"] = edit_id
        return self._request("POST", "/api/v1/positions/update", json_body=body)

    def create_plan(self, payload: Mapping[str, Any]) -> Dict[str, Any]:
        """留存完整调仓计划 JSON（``plan_id`` 主键，重复即幂等，§7.2）。"""
        return self._request("POST", "/api/v1/plans", json_body=payload)
