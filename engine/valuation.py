"""收盘估值与每日快照（规划书 §12）。

每交易日收盘后以收盘价对持仓估值，生成每日快照并维护净值、累计收益、
峰值净值与最大回撤。回撤口径：``drawdown = 1 - nav / peak_nav``。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Mapping, Union

from engine.account import Account
from engine.models import ONE, ZERO, quantize_money, quantize_ratio


@dataclass(frozen=True)
class DailyValuation:
    """每日估值快照。"""

    trade_date: str
    cash: Decimal
    position_value: Decimal
    total_value: Decimal
    nav: Decimal
    daily_return: Decimal
    cumulative_return: Decimal
    peak_nav: Decimal
    drawdown: Decimal


class Valuator:
    """维护账户每日估值与回撤指标。"""

    def __init__(self, account: Account) -> None:
        self.account = account

    def mark_close(self, close_prices: Mapping[str, Decimal]) -> None:
        """以收盘价刷新持仓估值价（停牌等无价证券沿用上一估值价）。"""
        self.account.mark_to_market(close_prices)

    def snapshot(self, trade_date: Union[date, str]) -> DailyValuation:
        """生成当日快照，并更新账户的峰值净值与最大回撤。"""
        acc = self.account
        total = acc.total_value
        position_value = quantize_money(total - acc.cash)
        nav = quantize_ratio(acc.nav)

        prev_total = acc.prev_total_value if acc.prev_total_value is not None else acc.initial_cash
        daily_return = quantize_ratio(total / prev_total - ONE) if prev_total > ZERO else ZERO

        if nav > acc.peak_nav:
            acc.peak_nav = nav
        drawdown = quantize_ratio(ONE - nav / acc.peak_nav) if acc.peak_nav > ZERO else ZERO
        if drawdown > acc.max_drawdown:
            acc.max_drawdown = drawdown
        acc.prev_total_value = total

        return DailyValuation(
            trade_date=trade_date.isoformat() if isinstance(trade_date, date) else str(trade_date),
            cash=acc.cash,
            position_value=position_value,
            total_value=total,
            nav=nav,
            daily_return=daily_return,
            cumulative_return=quantize_ratio(nav - ONE),
            peak_nav=quantize_ratio(acc.peak_nav),
            drawdown=drawdown,
        )
