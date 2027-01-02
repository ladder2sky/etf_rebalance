"""P3 实盘 MCP 服务单元测试（全程离线，使用合成行情）。

覆盖规划书 §14 P3 验收：「权重落库与回测同口径（对拍）」——即
:func:`mcp_server.service.compute_target_weights` 的逐日重放结果必须与
``engine.backtest.run_backtest`` 在相同 ``day_count`` 下的策略权重**数值一致**。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
import pytest

from data.data_manager import DataManager, load_instruments
from engine.backtest import BacktestConfig, run_backtest
from mcp_server.config import LiveConfig
from mcp_server.server import create_server
from mcp_server.service import LiveService, TargetWeights, compute_target_weights
from storage.local_db import LocalDatabase
from storage.repositories import LocalStore
from strategy.strategy import BOND, NONBOND, ErcStrategy, StrategyConfig
from sync.errors import SyncError

CODES = [BOND, *NONBOND]
WARMUP = 160
N_BACKTEST = 25  # > cov_update_days(20)，确保至少发生两次协方差更新
TOTAL_DAYS = WARMUP + N_BACKTEST
TOL = 1e-9


# ============================ 合成行情缓存 ============================
def _dates():
    return list(pd.bdate_range("2020-01-01", periods=TOTAL_DAYS).strftime("%Y-%m-%d"))


def _write_cache(tmp_path: Path, dates) -> None:
    """写入合成行情与交易日历（全部证券在全部交易日均有行情）。"""
    daily = tmp_path / "daily"
    daily.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(7)
    for k, code in enumerate(CODES):
        base = 10.0 + k
        rets = rng.normal(0.0004, 0.013, len(dates))
        close = base * np.cumprod(1.0 + rets)
        open_ = close * (1.0 + rng.normal(0.0, 0.002, len(dates)))
        pre_close = np.concatenate([[base], close[:-1]])
        pd.DataFrame({
            "date": list(dates),
            "open": open_,
            "high": np.maximum(open_, close) * 1.002,
            "low": np.minimum(open_, close) * 0.998,
            "close": close,
            "pre_close": pre_close,
            "volume": 1e6,
            "amount": 1e7,
            "adj_factor": 1.0,
            "close_adj": close,
        }).to_parquet(daily / f"{code}.parquet", index=False)

    pd.DataFrame({
        "cal_date": [d.replace("-", "") for d in dates],
        "is_open": [1] * len(dates),
    }).to_parquet(tmp_path / "calendar.parquet", index=False)


def _strategy_config() -> StrategyConfig:
    return StrategyConfig()


def _live_config(tmp_path: Path) -> LiveConfig:
    return LiveConfig(run_id="live", cache_dir=str(tmp_path), strategy=_strategy_config())


def _assert_weights_close(a: Dict[str, float], b: Dict[str, float], tol: float = TOL) -> None:
    assert set(a) == set(b), (set(a) ^ set(b))
    for code, value in a.items():
        assert abs(value - b[code]) <= tol, (code, value, b[code])


def _backtest_weights_by_day(tmp_path: Path) -> Dict[str, Dict[str, float]]:
    """跑一次回测，从 rebalance_logs 抽出每个交易日收盘后的策略权重。"""
    db = LocalDatabase(":memory:")
    try:
        store = LocalStore(db)
        cfg = BacktestConfig(
            start_date=_dates()[WARMUP],
            end_date=_dates()[-1],
            warmup_trading_days=WARMUP,
            initial_cash=1_000_000,
            parquet_dir=str(tmp_path),
            local_db=None,
        )
        run_backtest(cfg, strategy_config=_strategy_config(), store=store, run_id="parity", verbose=False)
        rows = db.connection.execute(
            "SELECT trade_date, detail_json FROM local_rebalance_logs ORDER BY trade_date"
        ).fetchall()
    finally:
        db.close()

    out: Dict[str, Dict[str, float]] = {}
    for row in rows:
        detail = json.loads(row["detail_json"])
        out[row["trade_date"]] = {code: float(w) for code, w in detail["weights"].items()}
    return out


# ============================ P3 对拍（核心验收） ============================
def test_target_weights_match_backtest_every_day(tmp_path):
    """逐日对拍：compute_target_weights 与回测在相同 day_count 下权重一致。"""
    dates = _dates()
    _write_cache(tmp_path, dates)
    live_start = dates[WARMUP]
    backtest_weights = _backtest_weights_by_day(tmp_path)
    assert len(backtest_weights) == N_BACKTEST

    dm = DataManager(tmp_path)
    for idx, day in enumerate(dates[WARMUP:], start=1):
        tw = compute_target_weights(dm, ErcStrategy(_strategy_config()), live_start=live_start, as_of=day)
        assert tw.as_of == day
        assert tw.day_count == idx
        _assert_weights_close(tw.weights, backtest_weights[day])
        # 更新日：day_count == 1 或 20 的倍数
        assert tw.updated == (idx == 1 or idx % 20 == 0)
        assert tw.cov_source == "dynamic"


def test_target_weights_covariance_updates_on_schedule(tmp_path):
    """协方差仅在 day_count==1 与 20 的倍数时更新；非更新日沿用上次权重。"""
    dates = _dates()
    _write_cache(tmp_path, dates)
    live_start = dates[WARMUP]
    dm = DataManager(tmp_path)

    day1 = compute_target_weights(dm, ErcStrategy(_strategy_config()), live_start=live_start, as_of=dates[WARMUP])
    day2 = compute_target_weights(dm, ErcStrategy(_strategy_config()), live_start=live_start, as_of=dates[WARMUP + 1])
    assert day1.updated is True and day2.updated is False
    _assert_weights_close(day1.weights, day2.weights)  # 非更新日权重不变


def test_target_weights_without_live_days_raises(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    dm = DataManager(tmp_path)
    with pytest.raises(ValueError):
        compute_target_weights(dm, ErcStrategy(_strategy_config()), live_start="2099-01-01", as_of=dates[-1])


# ============================ 假账本 ============================
class FakeLedger:
    """内存版 Worker 客户端；可对指定方法注入 ``SyncError``。"""

    def __init__(
        self,
        *,
        state: Optional[Dict[str, Any]] = None,
        account: Optional[Dict[str, Any]] = None,
        positions: Optional[List[Dict[str, Any]]] = None,
        state_error: Optional[SyncError] = None,
        account_error: Optional[SyncError] = None,
        positions_error: Optional[SyncError] = None,
    ) -> None:
        self.state = dict(state or {})
        self.account = account
        self.positions = list(positions or [])
        self.state_error = state_error
        self.account_error = account_error
        self.positions_error = positions_error
        self.puts: List[Dict[str, Any]] = []

    def get_strategy_state(self, run_id: str) -> Dict[str, Any]:
        if self.state_error is not None:
            raise self.state_error
        return {"strategy_state": dict(self.state)}

    def put_strategy_state(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.puts.append(dict(payload))
        self.state.update({k: v for k, v in payload.items() if k != "run_id"})
        return {"strategy_state": dict(self.state)}

    def get_account(self, run_id: str) -> Dict[str, Any]:
        if self.account_error is not None:
            raise self.account_error
        return {"account": self.account}

    def get_positions(self, run_id: str) -> Dict[str, Any]:
        if self.positions_error is not None:
            raise self.positions_error
        return {"positions": list(self.positions)}


def _service(tmp_path: Path, ledger: FakeLedger) -> LiveService:
    return LiveService(
        _live_config(tmp_path), ledger, data_manager=DataManager(tmp_path), instruments=load_instruments()
    )


# ============================ get_target_weights ============================
def test_get_target_weights_success_and_persists(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    live_start = dates[WARMUP]
    ledger = FakeLedger(state={"live_start": live_start})
    service = _service(tmp_path, ledger)

    result = service.get_target_weights()

    assert result["ok"] is True and result["status"] == "success"
    assert result["tool"] == "get_target_weights"
    data = result["data"]
    assert data["as_of"] == dates[-1]
    assert data["day_count"] == N_BACKTEST
    assert data["bond"] == BOND and data["bond_weight"] == 0.20
    assert data["cov_source"] == "dynamic" and data["updated"] is False
    assert "warnings" not in result

    # 与纯函数对拍
    tw: TargetWeights = compute_target_weights(
        DataManager(tmp_path), ErcStrategy(_strategy_config()), live_start=live_start, as_of=dates[-1]
    )
    _assert_weights_close(data["weights"], tw.weights)

    # §10.1 副作用：落库 strategy_state
    assert len(ledger.puts) == 1
    put = ledger.puts[0]
    assert put["run_id"] == "live"
    assert put["day_count"] == N_BACKTEST
    assert put["cov_source"] == "dynamic"
    assert json.loads(put["weights_json"]) == pytest.approx(tw.weights)
    assert "last_update_date" not in put  # 非更新日不写 last_update_date


def test_get_target_weights_writes_last_update_date_on_update_day(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    live_start = dates[WARMUP]
    ledger = FakeLedger(state={"live_start": live_start})
    service = _service(tmp_path, ledger)

    result = service.get_target_weights(as_of=dates[WARMUP + 19])  # day_count == 20 → 更新日

    assert result["ok"] is True
    assert result["data"]["day_count"] == 20 and result["data"]["updated"] is True
    assert ledger.puts[0]["last_update_date"] == dates[WARMUP + 19]
    assert ledger.puts[0]["day_count"] == 20


def test_get_target_weights_missing_live_start(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(state={})
    service = _service(tmp_path, ledger)

    result = service.get_target_weights()

    assert result["ok"] is False and result["status"] == "failed"
    assert result["error"]["code"] == "LIVE_START_MISSING"
    assert result["error"]["category"] == "state"
    assert result["error"]["retryable"] is False
    assert ledger.puts == []  # 无副作用


def test_get_target_weights_invalid_live_start(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(state={"live_start": "2099-01-01"})
    service = _service(tmp_path, ledger)

    result = service.get_target_weights()

    assert result["ok"] is False
    assert result["error"]["code"] == "HISTORY_UNAVAILABLE"
    assert ledger.puts == []


def test_get_target_weights_state_read_auth_failure(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(state_error=SyncError("401 unauthorized", status=401))
    service = _service(tmp_path, ledger)

    result = service.get_target_weights()

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_AUTH_FAILED"
    assert result["error"]["retryable"] is False


def test_get_target_weights_state_read_failure_is_retryable(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(state_error=SyncError("network down"))
    service = _service(tmp_path, ledger)

    result = service.get_target_weights()

    assert result["ok"] is False
    assert result["error"]["code"] == "STATE_READ_FAILED" and result["error"]["retryable"] is True


def test_get_target_weights_state_write_failure_is_retryable(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)

    class WriteFailLedger(FakeLedger):
        def put_strategy_state(self, payload):
            raise SyncError("HTTP 503", status=503)

    ledger = WriteFailLedger(state={"live_start": dates[WARMUP]})
    service = _service(tmp_path, ledger)

    result = service.get_target_weights()

    assert result["ok"] is False
    assert result["error"]["code"] == "STATE_WRITE_FAILED" and result["error"]["retryable"] is True


def test_get_target_weights_missing_calendar(tmp_path):
    ledger = FakeLedger(state={"live_start": "2020-01-01"})
    service = _service(tmp_path, ledger)

    result = service.get_target_weights()

    assert result["ok"] is False
    assert result["error"]["code"] == "CALENDAR_MISSING" and result["error"]["retryable"] is True


def test_get_target_weights_missing_history(tmp_path):
    _write_cache(tmp_path, _dates())
    for f in (tmp_path / "daily").glob("*.parquet"):  # 删除行情，保留日历
        f.unlink()
    ledger = FakeLedger(state={"live_start": _dates()[WARMUP]})
    service = _service(tmp_path, ledger)

    result = service.get_target_weights()

    assert result["ok"] is False
    assert result["error"]["code"] == "HISTORY_UNAVAILABLE"


# ============================ get_portfolio ============================
def test_get_portfolio_success_filters_cash_and_maps_names(tmp_path):
    _write_cache(tmp_path, _dates())
    names = {i.jq_code: i.name for i in load_instruments()}
    ledger = FakeLedger(
        account={"cash": "52110.00", "total_value": "105000.00", "nav": "1.05", "version": 12},
        positions=[
            {"code": "CASH", "quantity": "52110.00", "sellable": 0,
             "cost_price": "0", "valuation_price": "1"},
            {"code": NONBOND[4], "quantity": 1100, "sellable": 1100,
             "cost_price": "2.1203", "valuation_price": "2.0110"},
        ],
    )
    service = _service(tmp_path, ledger)

    result = service.get_portfolio()

    assert result["ok"] is True and result["tool"] == "get_portfolio"
    data = result["data"]
    assert data["run_id"] == "live"
    assert data["cash"] == "52110.00" and data["total_value"] == "105000.00"
    assert data["nav"] == "1.05" and data["version"] == 12
    assert len(data["positions"]) == 1  # CASH 被过滤
    pos = data["positions"][0]
    assert pos["code"] == NONBOND[4] and pos["name"] == names[NONBOND[4]]
    assert pos["quantity"] == 1100 and pos["sellable"] == 1100
    assert pos["cost_price"] == "2.1203" and pos["valuation_price"] == "2.0110"


def test_get_portfolio_missing_account(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(account=None)
    service = _service(tmp_path, ledger)

    result = service.get_portfolio()

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_QUERY_FAILED" and result["error"]["retryable"] is False


def test_get_portfolio_unreachable_is_retryable(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(account_error=SyncError("connect timeout"))
    service = _service(tmp_path, ledger)

    result = service.get_portfolio()

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_UNREACHABLE" and result["error"]["retryable"] is True


def test_get_portfolio_auth_failure_not_retryable(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(account_error=SyncError("401", status=401))
    service = _service(tmp_path, ledger)

    result = service.get_portfolio()

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_AUTH_FAILED" and result["error"]["retryable"] is False


def test_get_portfolio_positions_failure(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(
        account={"cash": "0", "total_value": "0", "nav": "1", "version": 0},
        positions_error=SyncError("HTTP 500", status=500),
    )
    service = _service(tmp_path, ledger)

    result = service.get_portfolio()

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_UNREACHABLE" and result["error"]["retryable"] is True


# ============================ is_trading_day ============================
def test_is_trading_day_open_and_neighbors(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    service = _service(tmp_path, FakeLedger())

    day = dates[3]
    data = service.is_trading_day(day)["data"]
    assert data["date"] == day
    assert data["is_trading_day"] is True
    assert data["prev_trading_day"] == dates[2]
    assert data["next_trading_day"] == dates[4]
    assert data["calendar_range"] == [dates[0], dates[-1]]


def test_is_trading_day_weekend_is_false(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    service = _service(tmp_path, FakeLedger())

    # 2020-01-04 为周六：在日历覆盖范围内但非交易日
    result = service.is_trading_day("2020-01-04")
    assert result["ok"] is True and result["status"] == "success"
    assert result["data"]["is_trading_day"] is False


def test_is_trading_day_out_of_range_degrades(tmp_path):
    _write_cache(tmp_path, _dates())
    service = _service(tmp_path, FakeLedger())

    result = service.is_trading_day("2099-01-01")
    assert result["ok"] is True and result["status"] == "degraded"
    assert result["data"]["is_trading_day"] is None
    assert result["warnings"][0]["code"] == "CALENDAR_OUT_OF_RANGE"


def test_is_trading_day_invalid_argument(tmp_path):
    _write_cache(tmp_path, _dates())
    service = _service(tmp_path, FakeLedger())

    result = service.is_trading_day("2020/01/01")
    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_ARGUMENT"


def test_is_trading_day_missing_calendar(tmp_path):
    service = _service(tmp_path, FakeLedger())

    result = service.is_trading_day()
    assert result["ok"] is False
    assert result["error"]["code"] == "CALENDAR_MISSING"
    assert result["error"]["retryable"] is True


# ============================ MCP 传输层注册 ============================
def test_create_server_registers_tools_and_returns_structured_json(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(
        account={"cash": "100.00", "total_value": "100.00", "nav": "1", "version": 0},
        positions=[],
    )
    server = create_server(_live_config(tmp_path), service=_service(tmp_path, ledger))

    names = [t.name for t in asyncio.run(server.list_tools())]
    assert names == [
        "get_target_weights",
        "get_portfolio",
        "compute_rebalance",
        "update_positions",
        "init_account",
        "get_corporate_actions",
        "is_trading_day",
    ]

    res = asyncio.run(server.call_tool("get_portfolio", {}))
    payload = json.loads(res.content[0].text)
    assert payload["ok"] is True and payload["tool"] == "get_portfolio"
    assert payload["data"]["cash"] == "100.00"
