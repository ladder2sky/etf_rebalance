"""阶段 5 D1 集成测试（规划书 §14.2）。

对**真实** Cloudflare Worker + D1 发起调用，默认跳过；需同时满足：

- ``.env`` 提供 ``CF_WORKER_BASE_URL`` 与 ``CF_WORKER_AUTH_TOKEN``；
- 显式设置 ``RUN_D1_INTEGRATION=1``（避免日常测试误写远端）。

覆盖：创建回测、单笔交易、重复 event_id 不重复记账、账户/持仓一致、
每日快照 upsert 幂等。
"""

from __future__ import annotations

import os
import uuid

import pytest
from dotenv import load_dotenv

from sync.client import SyncClient
from sync.config import SyncConfig

load_dotenv()

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_D1_INTEGRATION") != "1"
    or not (os.environ.get("CF_WORKER_BASE_URL") and os.environ.get("CF_WORKER_AUTH_TOKEN")),
    reason="需 RUN_D1_INTEGRATION=1 且已配置 CF_WORKER_BASE_URL / CF_WORKER_AUTH_TOKEN",
)


def _client() -> SyncClient:
    return SyncClient(SyncConfig.from_mapping(None, os.environ))


def _unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def test_create_run_and_trade_idempotency():
    client = _client()
    run_id = _unique("itest")

    created = client.create_run(
        run_id=run_id, initial_cash="1000000",
        strategy_name="erc_etf", strategy_version="0.1.0",
        start_date="2021-01-04", end_date="2021-01-05",
    )
    assert created["status"] == "ok"
    # 重复创建同一 run 幂等，不报错
    assert client.create_run(run_id=run_id, initial_cash="1000000")["status"] == "ok"

    event_id = _unique("evt")
    trade = {
        "event_id": event_id,
        "run_id": run_id,
        "event_type": "trade",
        "trade": {
            "trade_date": "2021-01-05", "code": "518880.XSHG", "side": "BUY",
            "quantity": 1000, "base_price": "4.0000", "fill_price": "4.0080",
            "gross": "4000.00", "commission": "5.00", "cash_change": "-4005.00",
        },
        "account_after": {"cash": "995995.00", "total_value": "1000003.00", "version": 1},
        "position_after": {
            "code": "518880.XSHG", "quantity": 1000, "sellable": 0, "cost_price": "4.0080",
        },
    }
    first = client.sync_trade(trade)
    assert first["status"] == "ok" and first["applied"] is True

    # 关键：重复 event_id 必须幂等且不重复记账（§11.4）
    second = client.sync_trade(trade)
    assert second["status"] == "duplicate" and second["applied"] is False

    account = client.get_account(run_id)["account"]
    assert account["cash"] == "995995.00"
    assert account["version"] == 1

    positions = client.get_positions(run_id)["positions"]
    assert len(positions) == 1
    assert positions[0]["code"] == "518880.XSHG"
    assert positions[0]["quantity"] == 1000

    # 每日快照 upsert 幂等
    daily = {
        "run_id": run_id, "trade_date": "2021-01-05", "cash": "995995.00",
        "position_value": "4008.00", "total_value": "1000003.00", "nav": "1.000003",
        "daily_return": "0.000003", "cumulative_return": "0.000003",
        "peak_nav": "1.000003", "drawdown": "0",
    }
    client.sync_daily_asset(daily)
    client.sync_daily_asset(daily)          # 重复 upsert 不产生第二行
    days = client.get_daily_assets(run_id)["daily_assets"]
    assert len(days) == 1
    assert days[0]["nav"] == "1.000003"

    client.complete_run(run_id)
    run = client.get_run(run_id)["run"]
    assert run["status"] == "completed"
