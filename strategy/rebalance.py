"""再平衡判断与目标数量/交易计划 —— 迁移聚宽源码 ``check_and_rebalance`` 纯逻辑。

保持源码顺序与口径：

- 偏离口径：``|实际权重 - 目标权重 × INVEST_RATIO|``，阈值 ``REBAL_THRESHOLD``；
- 触发后才生成交易计划，方案外不打印理论买卖计划；
- **先卖后买**：卖单基于触发时的持仓；买单基于卖出后的持仓与可用现金；
- 资金缩放：``可用现金 > 原始买入缺口`` 时按 ``factor`` 等比例缩放；
- 整手取整：``int(value / price / lot) * lot``；
- 交易过滤与流动性限额（ADV）参与目标数量计算。

已确认口径：D2 —— 买入可支配现金 ``= available_cash``（**已去除源码的 ×0.99**），
现金约束以 ``INVEST_RATIO`` 为准。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, Mapping, Optional, Sequence, Tuple

BUY = "BUY"
SELL = "SELL"
EPS = 1e-9

TradeGate = Callable[[str], bool]


def target_amount(
    target_value: float,
    price: Optional[float],
    lot_size: int = 100,
) -> Optional[int]:
    """按整手规则计算目标份额（源码 ``_target_amount``）。价格无效返回 ``None``。"""
    if price is None or price <= 0:
        return None
    if target_value <= 1e-6:
        return 0
    return int(target_value / price / lot_size) * lot_size


def liquidity_cap(
    target_value: float,
    current_value: float,
    adv: Optional[float],
    max_ratio: float,
    enabled: bool = True,
) -> float:
    """流动性限额（源码 ``_liquidity_cap``）。ADV 不可用时保守返回当前值（不扩大交易）。"""
    if not enabled:
        return target_value
    delta = target_value - current_value
    if abs(delta) < EPS:
        return target_value
    if adv is None:
        return current_value
    max_delta = adv * max_ratio
    if abs(delta) > max_delta:
        if delta > 0:
            return current_value + max_delta
        return max(0.0, current_value - max_delta)
    return target_value


def max_deviation(
    weights: Mapping[str, float],
    current_values: Mapping[str, float],
    total_value: float,
    invest_ratio: float,
) -> float:
    """最大权重偏离（账户总资产口径）。"""
    if total_value <= 0:
        return 0.0
    max_dev = 0.0
    for code, target_weight in weights.items():
        actual_weight = current_values.get(code, 0.0) / total_value
        dev = abs(actual_weight - target_weight * invest_ratio)
        if dev > max_dev:
            max_dev = dev
    return max_dev


def is_rebalance_triggered(max_dev: float, threshold: float) -> bool:
    """源码判断：``max_dev < threshold`` 不调仓（严格小于）。"""
    return max_dev >= threshold


@dataclass(frozen=True)
class PlannedOrder:
    """一笔计划委托（尚未执行）。"""

    code: str
    side: str
    target_amount: int
    quantity: int
    price: float
    target_value: float
    est_amount: float


@dataclass(frozen=True)
class BuyPlan:
    """买入计划及资金缩放诊断。"""

    orders: Tuple[PlannedOrder, ...]
    factor: float
    raw_buy_need: float
    spendable_cash: float
    has_gap: bool


def build_sell_orders(
    *,
    weights: Mapping[str, float],
    total_value: float,
    current_values: Mapping[str, float],
    current_amounts: Mapping[str, int],
    prices: Mapping[str, Optional[float]],
    invest_ratio: float,
    lot_size: int = 100,
    enable_trade_filter: bool = True,
    can_sell: Optional[TradeGate] = None,
    adv: Optional[Mapping[str, Optional[float]]] = None,
    adv_ratio: float = 0.10,
) -> Tuple[PlannedOrder, ...]:
    """第一步：计算卖单（源码卖出循环）。"""
    target_total = total_value * invest_ratio
    orders: list[PlannedOrder] = []

    for code, target_weight in weights.items():
        current_value = current_values.get(code, 0.0)
        current_amount = current_amounts.get(code, 0)
        target_value = target_total * target_weight

        if current_value <= target_value or current_amount <= 0:
            continue
        if enable_trade_filter and can_sell is not None and not can_sell(code):
            continue

        capped = liquidity_cap(
            target_value, current_value,
            adv.get(code) if adv is not None else None,
            adv_ratio, enable_trade_filter,
        )
        if capped >= current_value:
            continue

        ta = target_amount(capped, prices.get(code), lot_size)
        if ta is None:
            continue

        qty = max(0, current_amount - ta)
        if qty <= 0:
            continue

        orders.append(PlannedOrder(code, SELL, ta, qty, prices[code], capped, qty * prices[code]))

    return tuple(orders)


def build_buy_plan(
    *,
    weights: Mapping[str, float],
    total_value: float,
    available_cash: float,
    current_values: Mapping[str, float],
    current_amounts: Mapping[str, int],
    prices: Mapping[str, Optional[float]],
    invest_ratio: float,
    lot_size: int = 100,
    enable_trade_filter: bool = True,
    can_buy: Optional[TradeGate] = None,
    adv: Optional[Mapping[str, Optional[float]]] = None,
    adv_ratio: float = 0.10,
) -> BuyPlan:
    """第二步：卖出后按可用现金计算买单与缩放系数（源码买入循环）。"""
    target_total = total_value * invest_ratio
    candidates: list[Tuple[str, float, float]] = []
    has_gap = False

    for code, target_weight in weights.items():
        current_value = current_values.get(code, 0.0)
        target_value = target_total * target_weight

        if current_value >= target_value:
            continue
        has_gap = True
        if enable_trade_filter and can_buy is not None and not can_buy(code):
            continue

        capped = liquidity_cap(
            target_value, current_value,
            adv.get(code) if adv is not None else None,
            adv_ratio, enable_trade_filter,
        )
        if capped > current_value:
            candidates.append((code, current_value, capped))

    raw_buy_need = sum(capped - cur for _, cur, capped in candidates)
    spendable_cash = max(0.0, available_cash)  # D2：去除源码 available_cash × 0.99

    if not candidates:
        return BuyPlan((), 1.0, raw_buy_need, spendable_cash, has_gap)
    if spendable_cash <= 1.0:
        return BuyPlan((), 1.0, raw_buy_need, spendable_cash, has_gap)

    factor = 1.0
    if raw_buy_need > spendable_cash:
        factor = spendable_cash / raw_buy_need

    orders: list[PlannedOrder] = []
    for code, current_value, capped in candidates:
        scaled_target = current_value + (capped - current_value) * factor
        current_amount = current_amounts.get(code, 0)
        ta = target_amount(scaled_target, prices.get(code), lot_size)
        if ta is None:
            continue
        qty = ta - current_amount
        if qty <= 0:
            continue
        orders.append(PlannedOrder(code, BUY, ta, qty, prices[code], scaled_target, qty * prices[code]))

    return BuyPlan(tuple(orders), factor, raw_buy_need, spendable_cash, has_gap)
