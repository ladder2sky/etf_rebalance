"""复权事件（分红 / 拆分）检测单元测试（离线，构造本地 parquet 缓存）。

判定规则须与回测 ``engine/backtest.py:build_corporate_events`` 一致（§3.5.2）。
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from data.data_manager import DataManager
from live.corporate import (
    DIVIDEND,
    SPLIT,
    build_corporate_items,
    detect_corporate_actions,
    detect_for_date,
    positions_snapshot,
)

BOND = "511260.XSHG"
GOLD = "518880.XSHG"
NDX = "159941.XSHE"

DATES = ["2021-01-04", "2021-01-05", "2021-01-06", "2021-01-07"]


def _write(tmp_path: Path, code: str, adj: list, div: dict | None = None) -> DataManager:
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
        "close_adj": [c * a for c, a in zip([10.1] * len(DATES), adj)],
    }).to_parquet(daily / f"{code}.parquet", index=False)

    if div:
        dividends = tmp_path / "dividends"
        dividends.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({
            "ex_date": list(div.keys()),
            "div_cash": list(div.values()),
        }).to_parquet(dividends / f"{code}.parquet", index=False)
    return DataManager(tmp_path)


# ============================ 分红（除息） ============================
def test_dividend_detected_from_fund_div(tmp_path):
    """有实施记录 → dividend；即使当日因子未变也可盘前判定（§4）。"""
    dm = _write(tmp_path, GOLD, [1.0, 1.0, 1.0, 1.0], div={"2021-01-06": 0.05})
    action = detect_for_date(dm, GOLD, "2021-01-06")
    assert action is not None
    assert action.kind == DIVIDEND
    assert action.cash_per_share == 0.05
    assert action.ratio is None


def test_dividend_detected_on_factor_change_day(tmp_path):
    dm = _write(tmp_path, GOLD, [1.0, 1.0, 0.98, 0.98], div={"2021-01-06": 0.05})
    action = detect_for_date(dm, GOLD, "2021-01-06")
    assert action.kind == DIVIDEND and action.cash_per_share == 0.05


# ============================ 拆分（除权） ============================
def test_split_detected_from_adj_factor(tmp_path):
    """无分红记录但因子变化 → split，比例 = f_curr / f_prev（§3.5.2）。"""
    dm = _write(tmp_path, NDX, [1.0, 1.0, 1.5, 1.5])
    action = detect_for_date(dm, NDX, "2021-01-06")
    assert action is not None
    assert action.kind == SPLIT
    assert abs(action.ratio - 1.5) < 1e-12
    assert action.cash_per_share is None


def test_ratio_matches_backtest_rule(tmp_path):
    """与回测 ``build_corporate_events`` 判定逐项一致。"""
    from engine.backtest import build_corporate_events

    dm = _write(tmp_path, NDX, [1.0, 1.0, 1.5, 1.5])
    events = build_corporate_events(dm, [NDX])
    assert events[NDX]["2021-01-06"] == {"kind": "split", "ratio": 1.5}
    assert detect_for_date(dm, NDX, "2021-01-06").ratio == events[NDX]["2021-01-06"]["ratio"]


def test_no_event_when_factor_unchanged(tmp_path):
    dm = _write(tmp_path, BOND, [1.0, 1.0, 1.0, 1.0])
    assert detect_for_date(dm, BOND, "2021-01-06") is None
    assert detect_corporate_actions(dm, [BOND], "2021-01-06") == []


def test_first_day_never_split(tmp_path):
    dm = _write(tmp_path, BOND, [1.2, 1.2, 1.2, 1.2])
    assert detect_for_date(dm, BOND, "2021-01-04") is None


def test_missing_cache_is_skipped(tmp_path):
    dm = DataManager(tmp_path)
    assert detect_corporate_actions(dm, [BOND], "2021-01-06") == []


def test_detect_multiple_codes(tmp_path):
    _write(tmp_path, GOLD, [1.0, 1.0, 1.0, 1.0], div={"2021-01-06": 0.05})
    _write(tmp_path, NDX, [1.0, 1.0, 1.5, 1.5])
    dm = DataManager(tmp_path)
    actions = detect_corporate_actions(dm, [BOND, GOLD, NDX], "2021-01-06")
    kinds = {a.code: a.kind for a in actions}
    assert kinds == {GOLD: DIVIDEND, NDX: SPLIT}


# ============================ 输出项与快照 ============================
def test_build_items_dividend_and_split(tmp_path):
    _write(tmp_path, GOLD, [1.0, 1.0, 1.0, 1.0], div={"2021-01-06": 0.05})
    _write(tmp_path, NDX, [1.0, 1.0, 1.5, 1.5])
    dm = DataManager(tmp_path)
    actions = detect_corporate_actions(dm, [GOLD, NDX], "2021-01-06")
    items = build_corporate_items(actions, {GOLD: 300, NDX: 1000})
    by_code = {i["code"]: i for i in items}
    assert by_code[GOLD] == {
        "code": GOLD, "kind": DIVIDEND, "cash_per_share": "0.0500", "expected_qty": 300,
    }
    assert by_code[NDX] == {
        "code": NDX, "kind": SPLIT, "ratio": "1.5000", "expected_qty": 1500,
    }


def test_build_items_zero_holding(tmp_path):
    _write(tmp_path, NDX, [1.0, 1.0, 1.5, 1.5])
    dm = DataManager(tmp_path)
    actions = detect_corporate_actions(dm, [NDX], "2021-01-06")
    items = build_corporate_items(actions, {})
    assert items[0]["expected_qty"] == 0


def test_positions_snapshot_includes_cash():
    snap = positions_snapshot({
        NDX: {"quantity": 1000, "sellable": 1000, "cost_price": "1.2340"},
        "CASH": {"quantity": "5000.00"},
    })
    by_code = {s["code"]: s for s in snap}
    assert by_code[NDX] == {
        "code": NDX, "quantity": 1000, "sellable": 1000, "cost_price": "1.2340",
    }
    assert by_code["CASH"] == {"code": "CASH", "quantity": "5000.00"}
