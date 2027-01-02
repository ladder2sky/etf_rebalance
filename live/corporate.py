"""复权事件（现金分红 / 份额拆分）检测（设计文档 §3.5）。

术语：「**复权事件**」= 现金分红（除息）与份额拆分（除权）两类，二者都会改变复权因子。

判定规则**沿用回测**（``engine/backtest.py:build_corporate_events``）：

- 复权事件日 = 复权因子 ``adj_factor`` 发生变化之日（``f_prev → f_curr`` 且 ``f_curr ≠ f_prev``）；
- 该日 ``fund_div`` **有**实施记录 → ``dividend``（每份 ``div_cash`` 元）；
- 该日**无**分红记录但因子变化 → ``split``（比例 ``= f_curr / f_prev``）。

实盘增强（§4）：**分红可盘前判定**——只要 ``fund_div`` 的 ``ex_date`` 等于检测日即可识别，
无需等待当日 ``adj_factor``（当日因子须收盘后才有）；**拆分**仍依赖因子变化，故**晚一天**
（§13 决策 #21），由 ``get_corporate_actions`` 输出的账本持仓快照供人工比对兜底（#22）。

本模块只做**检测**，不修改任何账本；提醒与回填见 §3.5.4 / §12.8 模板⑤。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence

import pandas as pd

from data.data_manager import DataManager

DIVIDEND = "dividend"
SPLIT = "split"

#: 提醒文案（§10.6 / §12.8 模板⑤）：提示人工与券商核对、必要时用 update_positions 回填。
CORPORATE_ACTION_NOTE = (
    "请核对账本持仓与券商实际持仓是否一致；若份额不一致，可能发生了未识别的拆分，"
    "请用 update_positions 回填（含 CASH）。"
)


@dataclass(frozen=True)
class CorporateAction:
    """单只标的在某个复权事件日的事件。"""

    code: str
    ex_date: str
    kind: str  # dividend | split
    cash_per_share: Optional[float] = None  # dividend：每份派现（元）
    ratio: Optional[float] = None  # split：比例 = f_curr / f_prev


def _split_ratio_on(dm: DataManager, code: str, ex_date: str) -> Optional[float]:
    """若 ``ex_date`` 为复权因子变化日，返回拆分比例；否则 ``None``。"""
    try:
        df = dm.daily(code)
    except FileNotFoundError:
        return None
    df = df.sort_values("date").reset_index(drop=True)
    dates = df["date"].astype(str).tolist()
    if ex_date not in dates:
        return None
    i = dates.index(ex_date)
    if i == 0:
        return None
    adj = pd.to_numeric(df["adj_factor"], errors="coerce")
    f_prev, f_curr = adj.iloc[i - 1], adj.iloc[i]
    if pd.isna(f_prev) or pd.isna(f_curr) or f_prev <= 0 or f_curr == f_prev:
        return None
    return float(f_curr) / float(f_prev)


def detect_for_date(dm: DataManager, code: str, ex_date: str) -> Optional[CorporateAction]:
    """检测单只标的在 ``ex_date`` 的复权事件；无事件返回 ``None``。

    先查 ``fund_div`` 实施记录（**分红可盘前判定**），再退回复权因子变化判定（**拆分**）。
    """
    div = dm.dividend_map(code)
    if ex_date in div:
        return CorporateAction(code, ex_date, DIVIDEND, cash_per_share=float(div[ex_date]))
    ratio = _split_ratio_on(dm, code, ex_date)
    if ratio is not None:
        return CorporateAction(code, ex_date, SPLIT, ratio=ratio)
    return None


def detect_corporate_actions(
    dm: DataManager, codes: Sequence[str], ex_date: str
) -> List[CorporateAction]:
    """检测 ``codes`` 在 ``ex_date`` 的全部复权事件（无缓存文件的标的跳过）。"""
    actions: List[CorporateAction] = []
    for code in codes:
        action = detect_for_date(dm, code, ex_date)
        if action is not None:
            actions.append(action)
    return actions


def build_corporate_items(
    actions: Iterable[CorporateAction], positions: Mapping[str, int]
) -> List[dict]:
    """把检测到的事件与账本持仓合并为工具输出项（§10.6 的 ``items``）。

    ``expected_qty``：拆分＝按当前份额折算的建议份额（``quantity × ratio``，取整）；
    分红＝当前份额（派现基数）。
    """
    items: List[dict] = []
    for action in actions:
        qty = int(positions.get(action.code, 0) or 0)
        if action.kind == DIVIDEND:
            items.append({
                "code": action.code,
                "kind": DIVIDEND,
                "cash_per_share": f"{float(action.cash_per_share):.4f}",
                "expected_qty": qty,
            })
        else:
            expected = int(round(qty * float(action.ratio))) if qty > 0 else 0
            items.append({
                "code": action.code,
                "kind": SPLIT,
                "ratio": f"{float(action.ratio):.4f}",
                "expected_qty": expected,
            })
    return items


def positions_snapshot(positions: Mapping[str, dict]) -> List[dict]:
    """把账本持仓整理为工具输出的 ``positions`` 只读快照（§10.6），供人工与券商核对。

    ``positions`` 形如 ``{code: {"quantity": int, "sellable": int, "cost_price": str}}``；
    伪标的 ``CASH`` 的 ``quantity`` 为金额字符串。
    """
    snapshot: List[dict] = []
    for code, pos in positions.items():
        quantity = pos.get("quantity", 0)
        entry: Dict[str, object] = {"code": code}
        if code == "CASH":
            entry["quantity"] = str(quantity)
        else:
            entry["quantity"] = int(quantity)
            entry["sellable"] = int(pos.get("sellable", quantity))
            entry["cost_price"] = str(pos.get("cost_price", ""))
        snapshot.append(entry)
    return snapshot
