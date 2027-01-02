"""P4 实盘 MCP 服务单元测试（全程离线，使用合成行情）。

覆盖规划书 §14 P4 验收：

- **计划结构与回测 plan 对拍**：``compute_rebalance`` 与回测**同用**
  :meth:`ErcStrategy.plan_sells` / :meth:`ErcStrategy.plan_buys`，在相同
  ``total_value`` / ``current_values`` / ``current_amounts`` / ``prices`` 下整手数量一致；
- **写前回显**：``update_positions`` 回显 ``before`` / ``after`` / ``version``；
- **建仓草稿可用**：``init_account`` 整手折算正确并初始化账户与 ``live_start``。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
import pytest

from data.data_manager import DataManager, load_instruments
from engine.models import quantize_money
from mcp_server.config import LiveConfig
from mcp_server.server import create_server
from mcp_server.service import (
    CASH,
    MODE_BUYS_ONLY,
    MODE_ONE_SHOT,
    MODE_SELLS_ONLY,
    LiveService,
    build_rebalance_plan,
    compute_target_weights,
)
from strategy.rebalance import target_amount
from strategy.strategy import BOND, NONBOND, ErcStrategy, StrategyConfig
from sync.errors import SyncError

CODES = [BOND, *NONBOND]
WARMUP = 160
N_BACKTEST = 25
TOTAL_DAYS = WARMUP + N_BACKTEST
COMMISSION = 0.0003


# ============================ 合成行情缓存 ============================
def _dates() -> List[str]:
    return list(pd.bdate_range("2020-01-01", periods=TOTAL_DAYS).strftime("%Y-%m-%d"))


def _write_cache(tmp_path: Path, dates: List[str]) -> None:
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
    return LiveConfig(
        run_id="live", cache_dir=str(tmp_path), strategy=_strategy_config(),
        commission_rate=COMMISSION,
    )


def _prices() -> Dict[str, float]:
    return {code: float(10 + i) for i, code in enumerate(CODES)}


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
        update_response: Optional[Dict[str, Any]] = None,
        update_error: Optional[SyncError] = None,
        plan_error: Optional[SyncError] = None,
        run_error: Optional[SyncError] = None,
        state_write_error: Optional[SyncError] = None,
    ) -> None:
        self.state = dict(state or {})
        self.account = account
        self.positions = list(positions or [])
        self.state_error = state_error
        self.account_error = account_error
        self.positions_error = positions_error
        self.update_response = update_response
        self.update_error = update_error
        self.plan_error = plan_error
        self.run_error = run_error
        self.state_write_error = state_write_error

        self.puts: List[Dict[str, Any]] = []
        self.runs: List[Dict[str, Any]] = []
        self.plans: List[Dict[str, Any]] = []
        self.position_updates: List[Dict[str, Any]] = []

    def get_strategy_state(self, run_id: str) -> Dict[str, Any]:
        if self.state_error is not None:
            raise self.state_error
        return {"strategy_state": dict(self.state)}

    def put_strategy_state(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.state_write_error is not None:
            raise self.state_write_error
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

    def create_run(self, **kwargs: Any) -> Dict[str, Any]:
        if self.run_error is not None:
            raise self.run_error
        self.runs.append(dict(kwargs))
        return {"status": "ok", "run_id": kwargs.get("run_id")}

    def create_plan(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.plan_error is not None:
            raise self.plan_error
        self.plans.append(dict(payload))
        return {"status": "ok", "applied": True, "plan_id": payload.get("plan_id")}

    def update_positions(
        self, *, run_id: str, updates: List[Dict[str, Any]],
        note: Optional[str] = None, edit_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        self.position_updates.append(
            {"run_id": run_id, "updates": updates, "note": note, "edit_id": edit_id}
        )
        if self.update_error is not None:
            raise self.update_error
        return dict(self.update_response or {"status": "ok", "applied": True})


def _service(tmp_path: Path, ledger: FakeLedger) -> LiveService:
    return LiveService(
        _live_config(tmp_path), ledger,
        data_manager=DataManager(tmp_path), instruments=load_instruments(),
    )


def _held_portfolio(cash: float) -> Dict[str, Any]:
    """保证金/权重严重偏离的账户：债券超配 → 必触发（用于生成卖单）。"""
    amounts = {CODES[0]: 200_000, **{code: 100 for code in CODES[1:]}}
    prices = _prices()
    current_values = {code: amounts[code] * prices[code] for code in CODES}
    total_value = cash + sum(current_values.values())
    positions = [
        {"code": code, "quantity": amounts[code], "sellable": amounts[code],
         "cost_price": "0", "valuation_price": "0"}
        for code in CODES
    ]
    return {
        "amounts": amounts,
        "prices": prices,
        "current_values": current_values,
        "total_value": total_value,
        "account": {"cash": f"{cash:.2f}", "total_value": f"{total_value:.2f}",
                    "nav": "1", "version": 0},
        "positions": positions,
    }


# ============================ P4 对拍：计划结构与回测一致 ============================
def test_compute_rebalance_matches_backtest_plan_functions(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    live_start = dates[WARMUP]
    dm = DataManager(tmp_path)

    # 参考策略：与回测同款 plan_sells / plan_buys（实盘默认关闭交易过滤门，§6.3）
    ref = ErcStrategy(replace(_strategy_config(), enable_trade_filter=False))
    tw = compute_target_weights(dm, ref, live_start=live_start, as_of=dates[-1])

    pf = _held_portfolio(cash=10_000.0)
    prices, amounts = pf["prices"], pf["amounts"]
    current_values, total_value = pf["current_values"], pf["total_value"]

    # 参考：与回测一致的「先卖后买」，买基于 §6.2 预估可用现金
    sell_orders = ref.plan_sells(
        total_value=total_value, current_values=current_values,
        current_amounts=amounts, prices=prices,
    )
    est_cash = 10_000.0 + sum(o.quantity * o.price * (1 - COMMISSION) for o in sell_orders)
    buy_plan = ref.plan_buys(
        total_value=total_value, current_values=current_values,
        current_amounts=amounts, prices=prices, available_cash=est_cash,
    )

    ledger = FakeLedger(state={"live_start": live_start}, account=pf["account"],
                       positions=pf["positions"])
    service = _service(tmp_path, ledger)

    result = service.compute_rebalance(quotes=prices, mode=MODE_ONE_SHOT)

    assert result["ok"] is True and result["tool"] == "compute_rebalance"
    data = result["data"]
    assert data["triggered"] is True
    assert data["cov_source"] == "dynamic"
    assert Decimal(data["total_value"]) == quantize_money(total_value)
    assert Decimal(data["cash"]) == quantize_money(10_000.0)
    assert data["buy_factor"] == f"{buy_plan.factor:.6f}"
    assert Decimal(data["est_available_cash"]) == quantize_money(est_cash)

    # 卖单／买单：整手数量、方向与回测 plan 逐笔一致（§6.4 结构）
    assert [(o["code"], o["side"], o["quantity"]) for o in data["sell_orders"]] == \
        [(o.code, o.side, o.quantity) for o in sell_orders]
    assert [(o["code"], o["side"], o["quantity"]) for o in data["buy_orders"]] == \
        [(o.code, o.side, o.quantity) for o in buy_plan.orders]
    assert data["sell_orders"], "本用例应产生卖单"

    # est_amount 与 price 为格式化字符串（§6.4）
    for order in data["sell_orders"] + data["buy_orders"]:
        assert isinstance(order["price"], str) and isinstance(order["est_amount"], str)
        assert set(order) == {"code", "side", "quantity", "price", "est_amount"}

    # 目标权重与 P3 口径一致
    assert data["weights"] == pytest.approx(tw.weights)


def test_build_rebalance_plan_not_triggered_returns_no_orders():
    """当前权重贴近目标（无偏离）时不触发、不产生任何指令（与回测一致）。"""
    strategy = ErcStrategy(replace(_strategy_config(), enable_trade_filter=False))
    total_value = 1_000_000.0
    invest = strategy.config.invest_ratio
    # 构造使实际权重 == 目标权重 × invest_ratio 的组合 → 偏离 ≈ 0
    current_values = {code: total_value * invest * w for code, w in strategy.weights.items()}
    current_amounts = {}
    prices = {code: 10.0 for code in strategy.weights}

    plan = build_rebalance_plan(
        strategy, total_value=total_value, cash=0.0,
        current_values=current_values, current_amounts=current_amounts,
        prices=prices, mode=MODE_ONE_SHOT, commission_rate=COMMISSION,
    )

    assert plan.triggered is False
    assert plan.sell_orders == () and plan.buy_orders == ()


def test_compute_rebalance_modes_sells_only_and_buys_only(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    live_start = dates[WARMUP]
    pf = _held_portfolio(cash=10_000.0)

    def _run(mode: str) -> Dict[str, Any]:
        ledger = FakeLedger(state={"live_start": live_start}, account=pf["account"],
                           positions=pf["positions"])
        return _service(tmp_path, ledger).compute_rebalance(quotes=pf["prices"], mode=mode)["data"]

    sells_only = _run(MODE_SELLS_ONLY)
    buys_only = _run(MODE_BUYS_ONLY)

    assert sells_only["triggered"] is True and sells_only["sell_orders"]
    assert sells_only["buy_orders"] == []
    assert buys_only["sell_orders"] == []
    # buys_only 的可用现金＝当前现金（不含卖出预估），§6.2 模式 B 第二步
    assert Decimal(buys_only["est_available_cash"]) == quantize_money(10_000.0)


def test_compute_rebalance_persists_plan(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    pf = _held_portfolio(cash=10_000.0)
    ledger = FakeLedger(state={"live_start": dates[WARMUP]}, account=pf["account"],
                       positions=pf["positions"])

    result = _service(tmp_path, ledger).compute_rebalance(quotes=pf["prices"])

    assert result["ok"] is True
    assert len(ledger.plans) == 1  # §10.3 副作用：留档 rebalance_plans
    plan = ledger.plans[0]
    assert plan["plan_id"].startswith("live.") and plan["run_id"] == "live"
    assert plan["triggered"] is True
    assert json.loads(plan["plan_json"])["triggered"] is True


def test_compute_rebalance_plan_write_failure_is_warning(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    pf = _held_portfolio(cash=10_000.0)
    ledger = FakeLedger(
        state={"live_start": dates[WARMUP]}, account=pf["account"], positions=pf["positions"],
        plan_error=SyncError("HTTP 503", status=503),
    )

    result = _service(tmp_path, ledger).compute_rebalance(quotes=pf["prices"])

    assert result["ok"] is True and result["status"] == "degraded"
    assert result["warnings"][0]["code"] == "LEDGER_WRITE_FAILED"
    assert result["data"]["triggered"] is True  # 结果仍可用


def test_compute_rebalance_partial_quotes_warns_and_skips(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    pf = _held_portfolio(cash=10_000.0)
    quotes = dict(pf["prices"])
    missing = CODES[1]
    quotes.pop(missing)
    ledger = FakeLedger(state={"live_start": dates[WARMUP]}, account=pf["account"],
                       positions=pf["positions"])

    result = _service(tmp_path, ledger).compute_rebalance(quotes=quotes)

    assert result["ok"] is True and result["status"] == "degraded"
    warn = result["warnings"][0]
    assert warn["code"] == "QUOTE_PARTIAL" and warn["affected"] == [missing]
    codes = {o["code"] for o in result["data"]["sell_orders"] + result["data"]["buy_orders"]}
    assert missing not in codes  # 取价失败的标的不生成任何指令


def test_compute_rebalance_all_quotes_unavailable(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    pf = _held_portfolio(cash=10_000.0)
    ledger = FakeLedger(state={"live_start": dates[WARMUP]}, account=pf["account"],
                       positions=pf["positions"])

    result = _service(tmp_path, ledger).compute_rebalance(quotes={})

    assert result["ok"] is False
    assert result["error"]["code"] == "QUOTE_ALL_UNAVAILABLE"
    assert result["error"]["retryable"] is True
    assert ledger.plans == []  # 无副作用


def test_compute_rebalance_invalid_mode(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    pf = _held_portfolio(cash=10_000.0)
    ledger = FakeLedger(state={"live_start": dates[WARMUP]}, account=pf["account"],
                       positions=pf["positions"])

    result = _service(tmp_path, ledger).compute_rebalance(quotes=pf["prices"], mode="bogus")

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_ARGUMENT"


def test_compute_rebalance_ledger_unreachable(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    ledger = FakeLedger(state={"live_start": dates[WARMUP]},
                       account_error=SyncError("connect timeout"))

    result = _service(tmp_path, ledger).compute_rebalance(quotes=_prices())

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_UNREACHABLE" and result["error"]["retryable"] is True


# ============================ update_positions（§10.4） ============================
def test_update_positions_success_echoes_before_after(tmp_path):
    _write_cache(tmp_path, _dates())
    response = {
        "status": "ok", "applied": True, "edit_id": "req-1:159915.XSHE",
        "version": 12,
        "before": {NONBOND[4]: 1100, CASH: "52110.00"},
        "after": {NONBOND[4]: 1500, CASH: "52310.00"},
    }
    ledger = FakeLedger(update_response=response)

    result = _service(tmp_path, ledger).update_positions(
        [{"code": NONBOND[4], "quantity": 1500}, {"code": CASH, "quantity": "52310.00"}],
        note="1月5日成交回填",
    )

    assert result["ok"] is True and result["tool"] == "update_positions"
    data = result["data"]
    assert data["version"] == 12
    assert data["before"] == {NONBOND[4]: 1100, CASH: "52110.00"}
    assert data["after"] == {NONBOND[4]: 1500, CASH: "52310.00"}
    # 规范化：持仓为整数、CASH 为数字字符串；note 透传
    sent = ledger.position_updates[0]
    assert sent["run_id"] == "live" and sent["note"] == "1月5日成交回填"
    assert sent["updates"] == [
        {"code": NONBOND[4], "quantity": 1500},
        {"code": CASH, "quantity": "52310.00"},
    ]


def test_update_positions_rejected_400_not_retryable(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(update_error=SyncError("HTTP 400 invalid_quantity", status=400))

    result = _service(tmp_path, ledger).update_positions([{"code": NONBOND[4], "quantity": 1500}])

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_WRITE_REJECTED"
    assert result["error"]["retryable"] is False
    assert result["error"]["category"] == "ledger_write"


def test_update_positions_version_conflict_retryable(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(update_error=SyncError("HTTP 409 conflict", status=409))

    result = _service(tmp_path, ledger).update_positions([{"code": NONBOND[4], "quantity": 1500}])

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_VERSION_CONFLICT"
    assert result["error"]["retryable"] is True


def test_update_positions_write_failed_retryable(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(update_error=SyncError("connect timeout"))

    result = _service(tmp_path, ledger).update_positions([{"code": NONBOND[4], "quantity": 1500}])

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_WRITE_FAILED" and result["error"]["retryable"] is True


def test_update_positions_auth_failed(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(update_error=SyncError("HTTP 401", status=401))

    result = _service(tmp_path, ledger).update_positions([{"code": NONBOND[4], "quantity": 1500}])

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_AUTH_FAILED" and result["error"]["retryable"] is False


@pytest.mark.parametrize("updates", [
    [],
    [{"code": "12345", "quantity": 100}],            # 非聚宽代码
    [{"code": NONBOND[4], "quantity": -100}],        # 负数量
    [{"code": NONBOND[4], "quantity": 1.5}],         # 非整数
    [{"code": CASH, "quantity": "abc"}],             # 现金非数字
    [{"code": NONBOND[4], "quantity": 100},
     {"code": NONBOND[4], "quantity": 200}],         # 重复 code
])
def test_update_positions_invalid_argument(tmp_path, updates):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger()

    result = _service(tmp_path, ledger).update_positions(updates)

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_ARGUMENT"
    assert ledger.position_updates == []  # 本地校验拦截，未触达 Worker


# ============================ init_account（§10.5） ============================
def test_init_account_draft_and_side_effects(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    live_start = dates[WARMUP]
    dm = DataManager(tmp_path)
    prices = _prices()

    ref = ErcStrategy(replace(_strategy_config(), enable_trade_filter=False))
    tw = compute_target_weights(dm, ref, live_start=live_start, as_of=live_start)

    ledger = FakeLedger(state={})
    result = _service(tmp_path, ledger).init_account("1000000.00", live_start, quotes=prices)

    assert result["ok"] is True and result["tool"] == "init_account"
    data = result["data"]
    assert data["run_id"] == "live"
    assert data["initial_cash"] == "1000000.00"
    assert data["live_start"] == live_start
    assert data["weights"] == pytest.approx(tw.weights)

    edits = data["portfolio_edits"]
    assert edits[0] == {"code": CASH, "old_quantity": "0", "new_quantity": "1000000.00"}
    # 每个标的的草稿数量 == 目标市值整手向下取整
    by_code = {e["code"]: e["new_quantity"] for e in edits}
    target_total = 1_000_000.0 * ref.config.invest_ratio
    for code in CODES:
        expect = target_amount(target_total * tw.weights[code], prices[code], ref.config.lot_size) or 0
        assert by_code.get(code) == expect
        if expect > 0:
            assert expect % ref.config.lot_size == 0

    # §10.5 副作用：建账户（写入初始本金） + 初始化 live_start
    assert ledger.runs and ledger.runs[0]["initial_cash"] == "1000000.00"
    assert ledger.runs[0]["start_date"] == live_start
    assert ledger.puts[-1]["live_start"] == live_start


def test_init_account_partial_quotes_warns(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    prices = _prices()
    missing = CODES[2]
    prices.pop(missing)
    ledger = FakeLedger(state={})

    result = _service(tmp_path, ledger).init_account("1000000.00", dates[WARMUP], quotes=prices)

    assert result["ok"] is True and result["status"] == "degraded"
    assert result["warnings"][0]["affected"] == [missing]
    by_code = {e["code"]: e["new_quantity"] for e in result["data"]["portfolio_edits"]}
    assert missing not in by_code  # 无价 → 0 股，不入草稿


def test_init_account_invalid_live_start(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(state={})

    result = _service(tmp_path, ledger).init_account("1000000.00", "2099-01-01", quotes=_prices())

    assert result["ok"] is False and result["error"]["code"] == "INVALID_ARGUMENT"
    assert ledger.runs == []


def test_init_account_invalid_cash(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(state={})

    result = _service(tmp_path, ledger).init_account("abc", _dates()[WARMUP], quotes=_prices())

    assert result["ok"] is False and result["error"]["code"] == "INVALID_ARGUMENT"
    assert ledger.runs == []


def test_init_account_missing_calendar(tmp_path):
    ledger = FakeLedger(state={})

    result = _service(tmp_path, ledger).init_account("1000000.00", "2020-01-05", quotes=_prices())

    assert result["ok"] is False
    assert result["error"]["code"] == "CALENDAR_MISSING" and result["error"]["retryable"] is True


def test_init_account_run_write_failure(tmp_path):
    dates = _dates()
    _write_cache(tmp_path, dates)
    ledger = FakeLedger(state={}, run_error=SyncError("HTTP 503", status=503))

    result = _service(tmp_path, ledger).init_account("1000000.00", dates[WARMUP], quotes=_prices())

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_WRITE_FAILED" and result["error"]["retryable"] is True


# ============================ MCP 传输层注册 ============================
def test_create_server_registers_p4_tools(tmp_path):
    _write_cache(tmp_path, _dates())
    ledger = FakeLedger(
        account={"cash": "100.00", "total_value": "100.00", "nav": "1", "version": 0},
        positions=[],
        update_response={"status": "ok", "applied": True, "before": {}, "after": {}, "version": 1},
    )
    server = create_server(_live_config(tmp_path), service=_service(tmp_path, ledger))

    names = [t.name for t in asyncio.run(server.list_tools())]
    assert names == [
        "get_target_weights", "get_portfolio", "compute_rebalance",
        "update_positions", "init_account", "get_corporate_actions",
        "is_trading_day",
    ]

    res = asyncio.run(server.call_tool(
        "update_positions", {"updates": [{"code": CASH, "quantity": "100.00"}]}
    ))
    payload = json.loads(res.content[0].text)
    assert payload["ok"] is True and payload["tool"] == "update_positions"
    assert payload["data"]["version"] == 1
