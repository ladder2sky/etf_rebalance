"""模拟成交 Broker 测试（规划书 §9.3 / §14.1）。"""

from decimal import Decimal

from engine.account import Account
from engine.broker import Broker
from engine.models import Fill, RejectReason, Rejection, TradeConfig, TradeState
from engine.position import Position

OPEN = Decimal("4.000")
BUY_STATE = TradeState(paused=False, high_limit=Decimal("4.400"), low_limit=Decimal("3.600"))


def _account(cash="1000000"):
    return Account(initial_cash=Decimal(cash))


def test_buy_fill_price_and_cost():
    acc = _account()
    result = Broker().execute(
        code="518880.XSHG", target_amount=1000, open_price=OPEN, trade_state=BUY_STATE, account=acc
    )
    assert isinstance(result, Fill)
    assert result.side.value == "BUY"
    assert result.quantity == 1000
    assert result.base_price == Decimal("4.0000")           # 基准价（开盘价）
    assert result.fill_price == Decimal("4.0080")           # 4.000 * 1.002
    assert result.gross == Decimal("4008.00")
    assert result.commission == Decimal("5.00")             # 最低佣金
    assert result.cash_change == Decimal("-4013.00")


def test_sell_fill_price_and_cost():
    acc = _account()
    pos = Position(code="518880.XSHG")
    pos.apply_buy(1000, Decimal("4.0000"), Decimal("5.00"))
    acc.positions["518880.XSHG"] = pos
    result = Broker().execute(
        code="518880.XSHG", target_amount=0, open_price=OPEN, trade_state=BUY_STATE, account=acc
    )
    assert isinstance(result, Fill)
    assert result.side.value == "SELL"
    assert result.quantity == 1000
    assert result.fill_price == Decimal("3.9920")           # 4.000 * 0.998
    assert result.gross == Decimal("3992.00")
    assert result.commission == Decimal("5.00")
    assert result.cash_change == Decimal("3987.00")


def test_commission_rate_for_large_gross():
    acc = _account()
    result = Broker().execute(
        code="518880.XSHG", target_amount=100000, open_price=OPEN, trade_state=BUY_STATE, account=acc
    )
    assert isinstance(result, Fill)
    assert result.gross == Decimal("400800.00")
    assert result.commission == Decimal("120.24")           # 400800 * 0.0003


def test_zero_delta_no_order():
    acc = _account()
    result = Broker().execute(
        code="518880.XSHG", target_amount=0, open_price=OPEN, trade_state=BUY_STATE, account=acc
    )
    assert isinstance(result, Rejection)
    assert result.reason is RejectReason.ZERO_AMOUNT


def test_missing_open_price():
    acc = _account()
    result = Broker().execute(
        code="518880.XSHG", target_amount=1000, open_price=None, trade_state=BUY_STATE, account=acc
    )
    assert isinstance(result, Rejection)
    assert result.reason is RejectReason.MISSING_OPEN_PRICE


def test_non_lot_target_rejected():
    acc = _account()
    result = Broker().execute(
        code="518880.XSHG", target_amount=150, open_price=OPEN, trade_state=BUY_STATE, account=acc
    )
    assert isinstance(result, Rejection)
    assert result.reason is RejectReason.LOT_SIZE


def test_suspended_rejected():
    acc = _account()
    state = TradeState(paused=True, high_limit=Decimal("4.400"), low_limit=Decimal("3.600"))
    result = Broker().execute(code="X", target_amount=1000, open_price=OPEN, trade_state=state, account=acc)
    assert isinstance(result, Rejection)
    assert result.reason is RejectReason.SUSPENDED


def test_limit_up_blocks_buy():
    acc = _account()
    state = TradeState(paused=False, high_limit=Decimal("4.000"), low_limit=Decimal("3.600"))
    result = Broker().execute(code="X", target_amount=1000, open_price=OPEN, trade_state=state, account=acc)
    assert isinstance(result, Rejection)
    assert result.reason is RejectReason.LIMIT_UP


def test_limit_down_blocks_sell():
    acc = _account()
    pos = Position(code="X")
    pos.apply_buy(1000, Decimal("4.0000"), Decimal("5.00"))
    acc.positions["X"] = pos
    state = TradeState(paused=False, high_limit=Decimal("4.400"), low_limit=Decimal("4.000"))
    result = Broker().execute(code="X", target_amount=0, open_price=OPEN, trade_state=state, account=acc)
    assert isinstance(result, Rejection)
    assert result.reason is RejectReason.LIMIT_DOWN


def test_insufficient_cash():
    acc = _account()
    result = Broker().execute(
        code="X", target_amount=1000000, open_price=OPEN, trade_state=BUY_STATE, account=acc
    )
    assert isinstance(result, Rejection)
    assert result.reason is RejectReason.INSUFFICIENT_CASH


def test_insufficient_position():
    acc = _account()
    acc.positions["X"] = Position(code="X", quantity=100, sellable=50)
    result = Broker().execute(code="X", target_amount=0, open_price=OPEN, trade_state=BUY_STATE, account=acc)
    assert isinstance(result, Rejection)
    assert result.reason is RejectReason.INSUFFICIENT_POSITION


def test_trade_filter_disabled_bypasses_state():
    acc = _account()
    state = TradeState(paused=True, high_limit=None, low_limit=None)
    result = Broker(enable_trade_filter=False).execute(
        code="X", target_amount=1000, open_price=OPEN, trade_state=state, account=acc
    )
    assert isinstance(result, Fill)


def test_trade_config_overrides():
    cfg = TradeConfig(commission_rate=Decimal("0.001"), min_commission=Decimal("0"), slippage=Decimal("0"))
    acc = _account()
    result = Broker(config=cfg).execute(
        code="X", target_amount=1000, open_price=OPEN, trade_state=BUY_STATE, account=acc
    )
    assert isinstance(result, Fill)
    assert result.fill_price == Decimal("4.0000")           # 无滑点
    assert result.commission == Decimal("4.00")             # 4000 * 0.001
