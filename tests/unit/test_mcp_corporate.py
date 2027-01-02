"""``get_corporate_actions`` 工具单元测试（规划书 §10.6 / §3.5 / §12.6）。

覆盖：复权事件（分红/拆分）检测并入 ``items``、账本持仓只读快照、缺省 ``ex_date`` 为当日、
参数校验，以及**账本不可达时的部分成功**（``positions`` 置空 + warning，``items`` 照常返回）。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from data.data_manager import DataManager, load_instruments
from live.corporate import CORPORATE_ACTION_NOTE
from mcp_server.config import LiveConfig
from mcp_server.server import create_server
from mcp_server.service import CASH, LiveService
from strategy.strategy import BOND, NONBOND, StrategyConfig
from sync.errors import SyncError

GOLD = NONBOND[0]   # 518880.XSHG
NDX = NONBOND[2]    # 159941.XSHE
DATES = ["2021-01-04", "2021-01-05", "2021-01-06", "2021-01-07"]


# ============================ 合成缓存与假账本 ============================
def _write_daily(tmp_path: Path, code: str, adj: List[float]) -> None:
    daily = tmp_path / "daily"
    daily.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({
        "date": DATES,
        "open": [10.0] * len(DATES),
        "high": [10.5] * len(DATES),
        "low": [9.5] * len(DATES),
        "close": [10.1] * len(DATES),
        "pre_close": [10.0] * len(DATES),
        "volume": [1e5] * len(DATES),
        "amount": [1e6] * len(DATES),
        "adj_factor": adj,
        "close_adj": [10.1 * a for a in adj],
    }).to_parquet(daily / f"{code}.parquet", index=False)


def _write_dividends(tmp_path: Path, code: str, ex_date: str, div_cash: float) -> None:
    dividends = tmp_path / "dividends"
    dividends.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"ex_date": [ex_date], "div_cash": [div_cash]}).to_parquet(
        dividends / f"{code}.parquet", index=False
    )


class FakeLedger:
    def __init__(
        self,
        positions: Optional[List[Dict[str, Any]]] = None,
        error: Optional[SyncError] = None,
    ) -> None:
        self.positions = list(positions or [])
        self.error = error

    def get_positions(self, run_id: str) -> Dict[str, Any]:
        if self.error is not None:
            raise self.error
        return {"positions": list(self.positions)}


def _rows() -> List[Dict[str, Any]]:
    return [
        {"code": NDX, "quantity": 1000, "sellable": 1000, "cost_price": "1.2340",
         "valuation_price": "1.2000"},
        {"code": BOND, "quantity": 1900, "sellable": 1900, "cost_price": "10.5200",
         "valuation_price": "10.6000"},
        {"code": CASH, "quantity": "5000.00"},
    ]


def _service(tmp_path: Path, ledger: FakeLedger) -> LiveService:
    config = LiveConfig(run_id="live", cache_dir=str(tmp_path), strategy=StrategyConfig())
    return LiveService(config, ledger, data_manager=DataManager(tmp_path),
                       instruments=load_instruments())


# ============================ 检测 + 快照 ============================
def test_get_corporate_actions_returns_items_and_positions_snapshot(tmp_path):
    """§10.6：``items`` 为检测结果，``positions`` 为账本只读快照（含 CASH）。"""
    _write_dividends(tmp_path, GOLD, "2021-01-06", 0.05)
    _write_daily(tmp_path, GOLD, [1.0] * len(DATES))
    _write_daily(tmp_path, NDX, [1.0, 1.0, 1.5, 1.5])  # 因子变化 → 份额拆分

    result = _service(tmp_path, FakeLedger(_rows())).get_corporate_actions("2021-01-06")

    assert result["ok"] is True and result["tool"] == "get_corporate_actions"
    assert "warnings" not in result
    data = result["data"]
    assert set(data) == {"as_of", "items", "positions", "note"}
    assert data["as_of"] == "2021-01-06"
    assert data["note"] == CORPORATE_ACTION_NOTE

    by_code = {i["code"]: i for i in data["items"]}
    assert by_code[GOLD] == {"code": GOLD, "kind": "dividend",
                             "cash_per_share": "0.0500", "expected_qty": 0}  # 未持有 → 派现基数 0
    assert by_code[NDX] == {"code": NDX, "kind": "split", "ratio": "1.5000",
                            "expected_qty": 1500}

    snap = {p["code"]: p for p in data["positions"]}
    assert snap[NDX] == {"code": NDX, "quantity": 1000, "sellable": 1000,
                         "cost_price": "1.2340"}
    assert snap[CASH] == {"code": CASH, "quantity": "5000.00"}


def test_get_corporate_actions_defaults_to_today(tmp_path):
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    _write_dividends(tmp_path, GOLD, today, 0.05)

    result = _service(tmp_path, FakeLedger([{"code": GOLD, "quantity": 300,
                                             "sellable": 300, "cost_price": "5.0000"}])
                      ).get_corporate_actions()

    assert result["ok"] is True
    data = result["data"]
    assert data["as_of"] == today
    assert data["items"] == [{"code": GOLD, "kind": "dividend",
                              "cash_per_share": "0.0500", "expected_qty": 300}]


def test_get_corporate_actions_empty_items_without_event(tmp_path):
    _write_daily(tmp_path, BOND, [1.0] * len(DATES))

    result = _service(tmp_path, FakeLedger(_rows())).get_corporate_actions("2021-01-06")

    assert result["ok"] is True
    assert result["data"]["items"] == []
    assert len(result["data"]["positions"]) == 3


def test_get_corporate_actions_invalid_date(tmp_path):
    result = _service(tmp_path, FakeLedger(_rows())).get_corporate_actions("2021/01/06")

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_ARGUMENT"
    assert result["error"]["retryable"] is False


def test_get_corporate_actions_degrades_when_ledger_unreachable(tmp_path):
    """§12.6：账本侧可部分成功——``items`` 照常返回，``positions`` 置空并附 warning。"""
    _write_dividends(tmp_path, GOLD, "2021-01-06", 0.05)
    ledger = FakeLedger(error=SyncError("connect timeout"))

    result = _service(tmp_path, ledger).get_corporate_actions("2021-01-06")

    assert result["ok"] is True and result["status"] == "degraded"
    assert result["data"]["items"], "行情侧检测结果不受账本失败影响"
    assert result["data"]["positions"] == []
    assert result["warnings"][0]["code"] == "LEDGER_UNREACHABLE"


def test_get_corporate_actions_ledger_auth_failed_warning(tmp_path):
    ledger = FakeLedger(error=SyncError("HTTP 401", status=401))

    result = _service(tmp_path, ledger).get_corporate_actions("2021-01-06")

    assert result["ok"] is True
    assert result["warnings"][0]["code"] == "LEDGER_AUTH_FAILED"


# ============================ MCP 传输层 ============================
def test_create_server_registers_get_corporate_actions(tmp_path):
    service = _service(tmp_path, FakeLedger(_rows()))
    server = create_server(
        LiveConfig(run_id="live", cache_dir=str(tmp_path), strategy=StrategyConfig()),
        service=service,
    )

    names = [t.name for t in asyncio.run(server.list_tools())]
    assert "get_corporate_actions" in names

    res = asyncio.run(server.call_tool("get_corporate_actions", {"ex_date": "2021-01-06"}))
    payload = json.loads(res.content[0].text)
    assert payload["ok"] is True
    assert payload["data"]["as_of"] == "2021-01-06"
