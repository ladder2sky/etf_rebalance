"""持仓模型（规划书 §9.2）。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from engine.models import ZERO, quantize_money, quantize_price


@dataclass
class Position:
    """单只证券的持仓。

    - ``cost_price``：**含买入费用**的加权平均成本价；
    - ``valuation_price``：最近一次估值价（通常为收盘价），用于市值计算；
    - ``sellable``：可卖数量。回测场景下单笔卖出即成交（已确认结论 #9），因此
      ``sellable`` 恒等于 ``quantity``。
    """

    code: str
    quantity: int = 0
    cost_price: Decimal = ZERO
    valuation_price: Decimal = ZERO
    sellable: int = 0

    @property
    def market_value(self) -> Decimal:
        """持仓市值 = 估值价 × 数量，量化到分。"""
        return quantize_money(self.valuation_price * self.quantity)

    @property
    def cost_value(self) -> Decimal:
        """持仓成本 = 成本价 × 数量，量化到分。"""
        return quantize_money(self.cost_price * self.quantity)

    def apply_buy(self, quantity: int, fill_price: Decimal, commission: Decimal) -> None:
        """买入登记：更新加权平均成本、数量与可卖数量。"""
        new_qty = self.quantity + quantity
        added_cost = fill_price * quantity + commission
        total_cost = self.cost_price * self.quantity + added_cost
        self.cost_price = (
            (total_cost / new_qty).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            if new_qty > 0
            else ZERO
        )
        self.quantity = new_qty
        self.sellable = new_qty
        if self.valuation_price == ZERO:
            self.valuation_price = quantize_price(fill_price)

    def apply_sell(self, quantity: int) -> None:
        """卖出登记：减少数量与可卖数量；清仓时重置成本价。"""
        self.quantity -= quantity
        if self.quantity <= 0:
            self.quantity = 0
            self.cost_price = ZERO
        self.sellable = self.quantity

    def apply_split(self, ratio: Decimal) -> None:
        """份额拆分：数量按比例放大；成本价与估值价按比例缩小，保持市值不变。

        ``ratio`` 由复权因子变化推算（``f_curr / f_prev``，例如 1 拆 4 即 4.0）。
        """
        if ratio <= ZERO or self.quantity <= 0:
            return
        new_qty = int((Decimal(self.quantity) * ratio).to_integral_value(rounding=ROUND_HALF_UP))
        self.quantity = new_qty
        self.sellable = new_qty
        if self.cost_price > ZERO:
            self.cost_price = (self.cost_price / ratio).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
        if self.valuation_price > ZERO:
            self.valuation_price = quantize_price(self.valuation_price / ratio)
