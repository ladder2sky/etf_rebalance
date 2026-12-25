"""精度与工具函数测试。"""

from decimal import Decimal

from engine.models import (
    LOT_SIZE,
    compute_commission,
    floor_lot,
    quantize_money,
    quantize_price,
    target_amount_by_value,
    to_decimal,
)


def test_to_decimal_from_float_avoids_binary_error():
    assert to_decimal(0.1) == Decimal("0.1")


def test_quantize_money_half_up():
    assert quantize_money(Decimal("1.005")) == Decimal("1.01")
    assert quantize_money(Decimal("1.004")) == Decimal("1.00")


def test_quantize_price_four_decimals():
    assert quantize_price(Decimal("4.00005")) == Decimal("4.0001")


def test_floor_lot():
    assert LOT_SIZE == 100
    assert floor_lot(150) == 100
    assert floor_lot(100) == 100
    assert floor_lot(99) == 0
    assert floor_lot(-5) == 0


def test_target_amount_by_value_truncates_to_lot():
    # 114000 / 3.0 = 38000 -> 38000 股（整手）
    assert target_amount_by_value(Decimal("114000"), Decimal("3.000")) == 38000
    # 不足一手 -> 0
    assert target_amount_by_value(Decimal("250"), Decimal("3.000")) == 0
    # 目标金额极小 -> 0
    assert target_amount_by_value(Decimal("0.0000001"), Decimal("3.000")) == 0
    # 价格无效 -> None
    assert target_amount_by_value(Decimal("1000"), Decimal("0")) is None
    assert target_amount_by_value(Decimal("1000"), None) is None


def test_compute_commission_uses_min_commission():
    # 小额：4008 * 0.0003 = 1.2024 < 5 -> 5.00
    assert compute_commission(Decimal("4008")) == Decimal("5.00")


def test_compute_commission_uses_rate_for_large_gross():
    # 400800 * 0.0003 = 120.24 > 5 -> 120.24
    assert compute_commission(Decimal("400800")) == Decimal("120.24")
