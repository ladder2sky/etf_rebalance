"""账户模型测试。"""

from decimal import Decimal

from engine.account import Account
from engine.models import Fill, TradeSide


def _buy_fill(code, qty, fill_price, gross, commission):
    return Fill(
        code=code,
        side=TradeSide.BUY,
        quantity=qty,
        base_price=fill_price,
        fill_price=fill_price,
        gross=gross,
        commission=commission,
        cash_change=-(gross + commission),
    )


def test_initial_state():
    acc = Account(initial_cash=Decimal("1000000"))
    assert acc.cash == Decimal("1000000")
    assert acc.total_value == Decimal("1000000.00")
    assert acc.nav == Decimal("1")


def test_total_value_identity_after_buy():
    acc = Account(initial_cash=Decimal("1000000"))
    fill = _buy_fill("518880.XSHG", 1000, Decimal("4.0080"), Decimal("4008.00"), Decimal("5.00"))
    acc.apply_fill(fill)
    assert acc.cash == Decimal("995987.00")
    # 持仓估值价此时为成交价 4.008 -> 市值 4008.00
    assert acc.position_value == Decimal("4008.00")
    assert acc.total_value == Decimal("999995.00")
    assert acc.get_position("518880.XSHG").quantity == 1000
    assert acc.version == 1


def test_mark_to_market_updates_position_value():
    acc = Account(initial_cash=Decimal("1000000"))
    acc.apply_fill(_buy_fill("518880.XSHG", 1000, Decimal("4.0080"), Decimal("4008.00"), Decimal("5.00")))
    acc.mark_to_market({"518880.XSHG": Decimal("4.5000")})
    assert acc.position_value == Decimal("4500.00")
    assert acc.total_value == Decimal("1000487.00")


def test_apply_dividend_credits_cash():
    acc = Account(initial_cash=Decimal("1000000"))
    acc.apply_fill(_buy_fill("515220.XSHG", 1000, Decimal("2.0000"), Decimal("2000.00"), Decimal("5.00")))
    version = acc.version
    amount = acc.apply_dividend("515220.XSHG", Decimal("0.080"))
    assert amount == Decimal("80.00")
    assert acc.cash == Decimal("998075.00")   # 1000000 - 2005 + 80
    assert acc.get_position("515220.XSHG").quantity == 1000  # 分红不改变份额
    assert acc.version == version + 1


def test_apply_dividend_without_position_is_noop():
    acc = Account(initial_cash=Decimal("1000"))
    assert acc.apply_dividend("MISSING", Decimal("1.0")) == Decimal("0")
    assert acc.cash == Decimal("1000")


def test_apply_split_multiplies_holding_quantity():
    acc = Account(initial_cash=Decimal("1000000"))
    acc.apply_fill(_buy_fill("159941.XSHE", 1000, Decimal("2.0000"), Decimal("2000.00"), Decimal("0.00")))
    version = acc.version
    acc.apply_split("159941.XSHE", Decimal("4"))
    assert acc.get_position("159941.XSHE").quantity == 4000
    assert acc.version == version + 1
