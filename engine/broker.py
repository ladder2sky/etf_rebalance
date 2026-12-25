"""模拟成交 Broker（规划书 §9.3）。

职责：输入目标数量、当前数量、开盘价、交易状态与账户状态，输出**模拟成交**
（``Fill``）或**明确未成交原因**（``Rejection``）。

本阶段（Phase 1）实现**单笔委托**的下单撮合与约束校验；组合级的「先卖后买」
与「资金缩放」属于策略层（Phase 2 rebalance），不在本模块。

价格口径（已确认结论 D1/D6）：统一以**当日开盘价**为成交基准价，滑点按**比例 0.2%**。
"""

from __future__ import annotations

from decimal import Decimal
from typing import Optional, Union

from engine.account import Account
from engine.models import (
    ZERO,
    Fill,
    OrderResult,
    RejectReason,
    Rejection,
    TradeConfig,
    TradeSide,
    TradeState,
    compute_commission,
    quantize_money,
    quantize_price,
    to_decimal,
)


class Broker:
    """按策略基准规则撮合单笔买卖。"""

    def __init__(self, config: Optional[TradeConfig] = None, enable_trade_filter: bool = True) -> None:
        self.config = config or TradeConfig()
        self.enable_trade_filter = enable_trade_filter

    def execute(
        self,
        *,
        code: str,
        target_amount: int,
        open_price: Union[int, float, str, Decimal, None],
        trade_state: TradeState,
        account: Account,
    ) -> OrderResult:
        """对单只证券执行到目标数量的委托。

        方向由 ``delta = target_amount - current_amount`` 决定：``delta > 0`` 买入、
        ``delta < 0`` 卖出、``delta == 0`` 不下单。目标数量应为整手倍数（由上游
        整手取整得到）。
        """
        pos = account.get_position(code)
        current_amount = pos.quantity if pos is not None else 0
        sellable = pos.sellable if pos is not None else 0

        if open_price is None:
            return Rejection(code, TradeSide.BUY, RejectReason.MISSING_OPEN_PRICE, "无有效开盘价")
        price = to_decimal(open_price)
        if price <= ZERO:
            return Rejection(code, TradeSide.BUY, RejectReason.MISSING_OPEN_PRICE, f"开盘价非正: {price}")

        delta = int(target_amount) - current_amount
        if delta == 0:
            return Rejection(code, TradeSide.BUY, RejectReason.ZERO_AMOUNT, "目标数量等于当前持仓")
        side = TradeSide.BUY if delta > 0 else TradeSide.SELL
        quantity = abs(delta)

        if quantity <= 0:
            return Rejection(code, side, RejectReason.ZERO_AMOUNT, "零数量订单")
        if quantity % self.config.lot_size != 0:
            return Rejection(code, side, RejectReason.LOT_SIZE, f"数量非整手: {quantity}")

        state_reject = self._check_trade_state(code, side, price, trade_state)
        if state_reject is not None:
            return state_reject

        base_price = quantize_price(price)
        slip = self.config.slippage
        if side is TradeSide.BUY:
            fill_price = quantize_price(price * (Decimal("1") + slip))
            gross = quantize_money(fill_price * quantity)
            commission = compute_commission(gross, self.config.commission_rate, self.config.min_commission)
            cash_change = quantize_money(-(gross + commission))
            if gross + commission > account.cash:
                return Rejection(
                    code, side, RejectReason.INSUFFICIENT_CASH,
                    f"需要 {quantize_money(gross + commission)} 可用 {account.cash}",
                )
            return Fill(code, side, quantity, base_price, fill_price, gross, commission, cash_change)

        # 卖出
        if quantity > sellable:
            return Rejection(
                code, side, RejectReason.INSUFFICIENT_POSITION,
                f"卖出 {quantity} 超过可卖 {sellable}",
            )
        fill_price = quantize_price(price * (Decimal("1") - slip))
        gross = quantize_money(fill_price * quantity)
        commission = compute_commission(gross, self.config.commission_rate, self.config.min_commission)
        cash_change = quantize_money(gross - commission)
        return Fill(code, side, quantity, base_price, fill_price, gross, commission, cash_change)

    def _check_trade_state(
        self,
        code: str,
        side: TradeSide,
        price: Decimal,
        trade_state: TradeState,
    ) -> Optional[Rejection]:
        """交易过滤：停牌与涨跌停。无法确认状态时保守拒绝。"""
        if not self.enable_trade_filter:
            return None

        if trade_state.paused is None:
            return Rejection(code, side, RejectReason.SUSPENDED, "无法确认停牌状态")
        if trade_state.paused:
            return Rejection(code, side, RejectReason.SUSPENDED, "标的停牌")

        if side is TradeSide.BUY:
            if trade_state.high_limit is None:
                return Rejection(code, side, RejectReason.MISSING_LIMIT_PRICE, "无法确认涨停价")
            if price >= to_decimal(trade_state.high_limit):
                return Rejection(code, side, RejectReason.LIMIT_UP, f"涨停 {price} >= {trade_state.high_limit}")
        else:
            if trade_state.low_limit is None:
                return Rejection(code, side, RejectReason.MISSING_LIMIT_PRICE, "无法确认跌停价")
            if price <= to_decimal(trade_state.low_limit):
                return Rejection(code, side, RejectReason.LIMIT_DOWN, f"跌停 {price} <= {trade_state.low_limit}")
        return None
