"""账户模型（规划书 §9.1）。

核心恒等式：``total_value = cash + position_value``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Dict, Mapping, Optional

from engine.models import ONE, ZERO, Fill, TradeSide, quantize_money, quantize_price, to_decimal
from engine.position import Position


@dataclass
class Account:
    """本地回测账户：现金、持仓、净值与回撤。"""

    initial_cash: Decimal
    cash: Optional[Decimal] = None
    positions: Dict[str, Position] = field(default_factory=dict)
    version: int = 0
    peak_nav: Decimal = ONE
    max_drawdown: Decimal = ZERO
    prev_total_value: Optional[Decimal] = None

    def __post_init__(self) -> None:
        self.initial_cash = to_decimal(self.initial_cash)
        self.cash = self.initial_cash if self.cash is None else to_decimal(self.cash)
        if self.prev_total_value is None:
            self.prev_total_value = self.total_value

    # ---------- 查询 ----------
    def get_position(self, code: str) -> Optional[Position]:
        """返回持仓对象；不存在时返回 ``None``（只读，不创建）。"""
        return self.positions.get(code)

    def position(self, code: str) -> Position:
        """返回持仓对象，不存在时创建空持仓。"""
        pos = self.positions.get(code)
        if pos is None:
            pos = Position(code=code)
            self.positions[code] = pos
        return pos

    @property
    def position_value(self) -> Decimal:
        total = sum((p.market_value for p in self.positions.values()), ZERO)
        return quantize_money(total)

    @property
    def total_value(self) -> Decimal:
        return quantize_money(self.cash + self.position_value)

    @property
    def nav(self) -> Decimal:
        if self.initial_cash <= ZERO:
            return ONE
        return self.total_value / self.initial_cash

    # ---------- 状态变更 ----------
    def apply_fill(self, fill: Fill) -> None:
        """按一笔成交更新现金与持仓，并递增账户版本号。"""
        self.cash = quantize_money(self.cash + fill.cash_change)
        pos = self.position(fill.code)
        if fill.side is TradeSide.BUY:
            pos.apply_buy(fill.quantity, fill.fill_price, fill.commission)
        else:
            pos.apply_sell(fill.quantity)
        self.version += 1

    def mark_to_market(self, prices: Mapping[str, Decimal]) -> None:
        """以给定价格（通常为收盘价）刷新持仓估值价。"""
        for code, pos in self.positions.items():
            if pos.quantity > 0 and code in prices and prices[code] is not None:
                pos.valuation_price = quantize_price(prices[code])

    def apply_dividend(self, code: str, cash_per_share) -> Decimal:
        """现金分红派现：按当前持仓份额增加现金，返回派现金额（元）。"""
        pos = self.get_position(code)
        if pos is None or pos.quantity <= 0:
            return ZERO
        amount = quantize_money(to_decimal(cash_per_share) * pos.quantity)
        if amount > ZERO:
            self.cash = quantize_money(self.cash + amount)
            self.version += 1
        return amount

    def apply_split(self, code: str, ratio) -> None:
        """份额拆分：按比例放大持仓数量（成本价同步缩小），并递增账户版本号。"""
        pos = self.get_position(code)
        if pos is None or pos.quantity <= 0:
            return
        pos.apply_split(to_decimal(ratio))
        self.version += 1
