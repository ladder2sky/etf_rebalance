"""半自动化实盘端点集成测试（设计文档 §8 / §14 P2）。

对**已运行的** Worker 发起真实 HTTP 调用，默认跳过；需同时设置：

- ``LIVE_WORKER_BASE_URL``（如 ``http://127.0.0.1:8787``，本地 ``wrangler dev``）；
- ``LIVE_WORKER_AUTH_TOKEN``（与 Worker 的 ``WORKER_AUTH_TOKEN`` 一致）。

覆盖：认证、`positions/update` 单事务与幂等、`strategy-state` 部分更新、
`plans` 幂等、`corporate-actions` 登记/确认闭环、以及校验失败时**不产生任何写入**。

本地运行（先在 ``cloudflare/`` 下启动 ``npx wrangler dev --var WORKER_AUTH_TOKEN:devtoken``）：:

    $env:LIVE_WORKER_BASE_URL="http://127.0.0.1:8787"
    $env:LIVE_WORKER_AUTH_TOKEN="devtoken"
    uv run pytest tests/integration/test_live_endpoints.py -q
"""

from __future__ import annotations

import os
import uuid

import pytest
import requests

BASE_URL = os.environ.get("LIVE_WORKER_BASE_URL", "").rstrip("/")
TOKEN = os.environ.get("LIVE_WORKER_AUTH_TOKEN", "")

pytestmark = pytest.mark.skipif(
    not (BASE_URL and TOKEN),
    reason="需设置 LIVE_WORKER_BASE_URL / LIVE_WORKER_AUTH_TOKEN",
)

TIMEOUT = 15.0


def _headers(token: str | None = TOKEN) -> dict:
    return {"authorization": f"Bearer {token}"} if token else {}


def _post(path: str, payload: dict, token: str | None = TOKEN) -> requests.Response:
    return requests.post(f"{BASE_URL}{path}", json=payload, headers=_headers(token), timeout=TIMEOUT)


def _get(path: str, params: dict | None = None, token: str | None = TOKEN) -> requests.Response:
    return requests.get(f"{BASE_URL}{path}", params=params, headers=_headers(token), timeout=TIMEOUT)


@pytest.fixture(scope="module")
def run_id() -> str:
    rid = f"live-itest-{uuid.uuid4().hex[:10]}"
    resp = _post("/api/v1/runs", {
        "run_id": rid, "initial_cash": "1000000.00",
        "strategy_name": "erc_etf", "strategy_version": "0.1.0",
    })
    assert resp.status_code == 200, resp.text
    return rid


# ============================ 认证 ============================
def test_requires_bearer_token():
    resp = requests.get(f"{BASE_URL}/api/v1/positions", params={"run_id": "live"}, timeout=TIMEOUT)
    assert resp.status_code == 401

    bad = _get("/api/v1/positions", {"run_id": "live"}, token="wrong-token")
    assert bad.status_code == 401


# ============================ positions/update ============================
def test_positions_update_writes_and_returns_before_after(run_id):
    resp = _post("/api/v1/positions/update", {
        "run_id": run_id,
        "updates": [
            {"code": "159915.XSHE", "quantity": 1500},
            {"code": "511260.XSHG", "quantity": 1900},
            {"code": "CASH", "quantity": "52310.00"},
        ],
        "edit_id": f"edit-{uuid.uuid4().hex[:8]}",
        "note": "集成测试回填",
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok" and body["applied"] is True
    assert body["before"]["159915.XSHE"] == 0
    assert body["before"]["CASH"] == "1000000.00"
    assert body["after"]["159915.XSHE"] == 1500
    assert body["after"]["CASH"] == "52310.00"
    assert body["version"] == 1

    account = _get("/api/v1/account", {"run_id": run_id}).json()["account"]
    assert account["cash"] == "52310.00"
    assert account["version"] == 1

    positions = {p["code"]: p for p in _get("/api/v1/positions", {"run_id": run_id}).json()["positions"]}
    assert positions["159915.XSHE"]["quantity"] == 1500
    assert positions["159915.XSHE"]["sellable"] == 1500  # 半自动默认 sellable = quantity


def test_positions_update_is_idempotent(run_id):
    edit_id = f"edit-{uuid.uuid4().hex[:8]}"
    payload = {"run_id": run_id, "updates": [{"code": "518880.XSHG", "quantity": 300}], "edit_id": edit_id}

    first = _post("/api/v1/positions/update", payload)
    assert first.json()["status"] == "ok"

    second = _post("/api/v1/positions/update", payload)
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate" and second.json()["applied"] is False

    # 重复提交不重复记账、版本号不变
    account = _get("/api/v1/account", {"run_id": run_id}).json()["account"]
    assert account["version"] == first.json()["version"]


def test_positions_update_updates_existing_position(run_id):
    resp = _post("/api/v1/positions/update", {
        "run_id": run_id,
        "updates": [{"code": "159915.XSHE", "quantity": 1100}],
        "edit_id": f"edit-{uuid.uuid4().hex[:8]}",
    })
    assert resp.json()["before"]["159915.XSHE"] == 1500
    assert resp.json()["after"]["159915.XSHE"] == 1100


@pytest.mark.parametrize("updates", [
    [{"code": "159915.SZ", "quantity": 100}],        # 非聚宽代码
    [{"code": "159915.XSHE", "quantity": -1}],       # 负数量
    [{"code": "159915.XSHE", "quantity": 1.5}],      # 非整数
    [{"code": "CASH", "quantity": "abc"}],           # 现金非数值
    [{"code": "CASH", "quantity": -5}],              # 负现金
    [{"code": "159915.XSHE", "quantity": 100},
     {"code": "159915.XSHE", "quantity": 200}],      # 重复标的
])
def test_positions_update_rejects_invalid(run_id, updates):
    resp = _post("/api/v1/positions/update", {"run_id": run_id, "updates": updates})
    assert resp.status_code == 400, resp.text


def test_positions_update_is_all_or_nothing(run_id):
    """含非法项时整批拒绝，不得产生任何部分写入（单事务语义，§12.7）。"""
    before = {p["code"]: p["quantity"] for p in _get("/api/v1/positions", {"run_id": run_id}).json()["positions"]}
    version_before = _get("/api/v1/account", {"run_id": run_id}).json()["account"]["version"]

    resp = _post("/api/v1/positions/update", {
        "run_id": run_id,
        "updates": [
            {"code": "515220.XSHG", "quantity": 800},   # 合法
            {"code": "NOT_A_CODE", "quantity": 100},    # 非法 → 整批拒绝
        ],
    })
    assert resp.status_code == 400

    after = {p["code"]: p["quantity"] for p in _get("/api/v1/positions", {"run_id": run_id}).json()["positions"]}
    assert "515220.XSHG" not in after
    assert after == before
    assert _get("/api/v1/account", {"run_id": run_id}).json()["account"]["version"] == version_before


# ============================ strategy-state ============================
def test_strategy_state_partial_upsert(run_id):
    created = _post("/api/v1/strategy-state", {
        "run_id": run_id, "day_count": 1, "live_start": "2027-01-05",
        "cov_source": "dynamic", "weights_json": {"511260.XSHG": 0.20},
    })
    assert created.status_code == 200, created.text
    state = created.json()["strategy_state"]
    assert state["day_count"] == 1 and state["live_start"] == "2027-01-05"
    assert state["cov_source"] == "dynamic"

    # 只更新 day_count，其余字段沿用旧值
    updated = _post("/api/v1/strategy-state", {"run_id": run_id, "day_count": 21})
    state = updated.json()["strategy_state"]
    assert state["day_count"] == 21
    assert state["live_start"] == "2027-01-05"
    assert state["cov_source"] == "dynamic"
    assert state["weights_json"] == '{"511260.XSHG":0.2}'

    fetched = _get("/api/v1/strategy-state", {"run_id": run_id}).json()["strategy_state"]
    assert fetched["day_count"] == 21
    assert fetched["last_update_date"] is None


def test_strategy_state_unknown_run_returns_null():
    fetched = _get("/api/v1/strategy-state", {"run_id": f"nope-{uuid.uuid4().hex[:8]}"})
    assert fetched.status_code == 200
    assert fetched.json()["strategy_state"] is None


@pytest.mark.parametrize("payload", [
    {"run_id": "live", "day_count": -1},
    {"run_id": "live", "live_start": "2027/01/05"},
    {"run_id": "live", "last_update_date": "20270105"},
])
def test_strategy_state_rejects_invalid(payload):
    assert _post("/api/v1/strategy-state", payload).status_code == 400


# ============================ plans ============================
def test_plan_is_idempotent(run_id):
    plan_id = f"plan-{uuid.uuid4().hex[:10]}"
    payload = {
        "plan_id": plan_id, "run_id": run_id, "as_of": "2027-01-05T10:15:32+08:00",
        "triggered": True, "max_deviation": "0.0612",
        "plan_json": {"sell_orders": [], "buy_orders": []},
    }
    first = _post("/api/v1/plans", payload)
    assert first.status_code == 200 and first.json()["applied"] is True

    second = _post("/api/v1/plans", payload)
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate" and second.json()["applied"] is False


def test_plan_rejects_invalid():
    assert _post("/api/v1/plans", {"run_id": "live", "as_of": "x", "plan_json": {}}).status_code == 400
    assert _post("/api/v1/plans", {
        "plan_id": "p1", "run_id": "live", "as_of": "", "plan_json": {},
    }).status_code == 400


# ============================ corporate-actions ============================
def test_corporate_actions_register_and_confirm(run_id):
    registered = _post("/api/v1/corporate-actions", {
        "run_id": run_id,
        "actions": [
            {"code": "518880.XSHG", "ex_date": "2027-01-06", "kind": "dividend",
             "cash_per_share": "0.0500", "expected_qty": 300},
            {"code": "159941.XSHE", "ex_date": "2027-01-06", "kind": "split",
             "ratio": "1.5000", "expected_qty": 1500},
        ],
    })
    assert registered.status_code == 200, registered.text
    assert registered.json()["registered"] == 2

    rows = _get("/api/v1/corporate-actions", {"run_id": run_id, "ex_date": "2027-01-06"}).json()["corporate_actions"]
    by_code = {r["code"]: r for r in rows}
    assert by_code["518880.XSHG"]["kind"] == "dividend"
    assert by_code["518880.XSHG"]["cash_per_share"] == "0.0500"
    assert by_code["518880.XSHG"]["status"] == "pending"
    assert by_code["159941.XSHE"]["ratio"] == "1.5000"

    # 重复登记幂等：不产生第二行
    _post("/api/v1/corporate-actions", {
        "run_id": run_id,
        "actions": [{"code": "518880.XSHG", "ex_date": "2027-01-06", "kind": "dividend",
                     "cash_per_share": "0.0500", "expected_qty": 300}],
    })
    rows = _get("/api/v1/corporate-actions", {"run_id": run_id, "ex_date": "2027-01-06"}).json()["corporate_actions"]
    assert len(rows) == 2

    # 确认闭环
    confirmed = _post("/api/v1/corporate-actions", {
        "run_id": run_id, "confirm": [{"code": "518880.XSHG", "ex_date": "2027-01-06"}],
    })
    assert confirmed.status_code == 200 and confirmed.json()["confirmed"] == 1

    rows = {r["code"]: r for r in _get(
        "/api/v1/corporate-actions", {"run_id": run_id, "ex_date": "2027-01-06"},
    ).json()["corporate_actions"]}
    assert rows["518880.XSHG"]["status"] == "confirmed"
    assert rows["518880.XSHG"]["confirmed_at"] is not None
    assert rows["159941.XSHE"]["status"] == "pending"


def test_corporate_actions_rejects_invalid():
    assert _post("/api/v1/corporate-actions", {
        "run_id": "live",
        "actions": [{"code": "518880.XSHG", "ex_date": "2027-01-06", "kind": "unknown"}],
    }).status_code == 400
    assert _post("/api/v1/corporate-actions", {
        "run_id": "live",
        "actions": [{"code": "518880.XSHG", "ex_date": "2027-01-06", "kind": "split"}],
    }).status_code == 400
    assert _post("/api/v1/corporate-actions", {"run_id": "live"}).status_code == 400
