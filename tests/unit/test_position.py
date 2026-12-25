"""持仓模型测试。"""

from decimal import Decimal

from engine.position import Position


def test_apply_buy_updates_quantity_and_cost_with_commission():
    pos = Position(code="518880.XSHG")
    pos.apply_buy(quantity=1000, fill_price=Decimal("4.008"), commission=Decimal("5.00"))
    assert pos.quantity == 1000
    assert pos.sellable == 1000
    # 成本含买入费用: (1000*4.008 + 5) / 1000 = 4.013
    assert pos.cost_price == Decimal("4.0130")


def test_apply_buy_weighted_average_cost():
    pos = Position(code="X")
    pos.apply_buy(1000, Decimal("10.0000"), Decimal("5.00"))  # 成本 (10000+5)/1000=10.005
    pos.apply_buy(1000, Decimal("20.0000"), Decimal("5.00"))  # 追加 (20000+5)
    # 总成本 30010 / 2000 = 15.005
    assert pos.quantity == 2000
    assert pos.cost_price == Decimal("15.0050")


def test_apply_sell_reduces_and_resets_cost_on_close():
    pos = Position(code="X")
    pos.apply_buy(1000, Decimal("10.0000"), Decimal("5.00"))
    pos.apply_sell(400)
    assert pos.quantity == 600
    assert pos.sellable == 600
    pos.apply_sell(600)
    assert pos.quantity == 0
    assert pos.cost_price == Decimal("0")


def test_market_value_uses_valuation_price():
    pos = Position(code="X")
    pos.apply_buy(1000, Decimal("4.0000"), Decimal("5.00"))
    pos.valuation_price = Decimal("4.5000")
    assert pos.market_value == Decimal("4500.00")


def test_apply_split_multiplies_quantity_and_shrinks_cost():
    pos = Position(code="159941.XSHE")
    pos.apply_buy(1000, Decimal("2.0000"), Decimal("0.00"))
    pos.valuation_price = Decimal("2.4000")
    pos.apply_split(Decimal("4"))  # 1 拆 4
    assert pos.quantity == 4000
    assert pos.sellable == 4000
    assert pos.cost_price == Decimal("0.5000")          # 成本价按比例缩小
    assert pos.valuation_price == Decimal("0.6000")     # 估值价按比例缩小
    assert pos.market_value == Decimal("2400.00")       # 市值保持不变


def test_apply_split_noop_when_empty():
    pos = Position(code="X")
    pos.apply_split(Decimal("4"))
    assert pos.quantity == 0
    assert pos.cost_price == Decimal("0")
