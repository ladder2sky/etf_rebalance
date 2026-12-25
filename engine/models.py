"""核心数据模型与集中式精度处理。

精度约定（集中实现，禁止各模块各自处理，见规划书 §2.9 / §9.3）：
- 金额：``Decimal``，量化到「分」（0.01），``ROUND_HALF_UP``。
- 价格：``Decimal``，量化到 4 位小数，``ROUND_HALF_UP``。
- 比率（净值/收益率/回撤）：``Decimal``，量化到 8 位小数。
- 数量：``int``，整手（默认 100 份）向下取整。

滑点口径：按规划书 §16 D1 确认，采用**比例 0.2%**（买 ``×(1+slippage)``、卖 ``×(1-slippage)``），
不使用聚宽 ``FixedSlippage`` 的固定价差口径。
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum
from typing import Optional, Union

MONEY_QUANT = Decimal("0.01")
PRICE_QUANT = Decimal("0.0001")
RATIO_QUANT = Decimal("0.00000001")
LOT_SIZE = 100

ZERO = Decimal("0")
ONE = Decimal("1")


def to_decimal(value: Union[int, float, str, Decimal]) -> Decimal:
    """安全转换为 ``Decimal``；``float`` 先经 ``str`` 以避免二进制误差。"""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(value)


def quantize_money(value: Union[int, float, str, Decimal]) -> Decimal:
    return to_decimal(value).quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


def quantize_price(value: Union[int, float, str, Decimal]) -> Decimal:
    return to_decimal(value).quantize(PRICE_QUANT, rounding=ROUND_HALF_UP)


def quantize_ratio(value: Union[int, float, str, Decimal]) -> Decimal:
    return to_decimal(value).quantize(RATIO_QUANT, rounding=ROUND_HALF_UP)


def floor_lot(quantity: int, lot_size: int = LOT_SIZE) -> int:
    """向下取整到整手倍数（非正数返回 0）。"""
    if quantity <= 0 or lot_size <= 0:
        return 0
    return int(quantity // lot_size) * lot_size


def target_amount_by_value(
    target_value: Union[int, float, str, Decimal],
    price: Union[int, float, str, Decimal],
    lot_size: int = LOT_SIZE,
) -> Optional[int]:
    """按目标市值与参考价计算目标份额（整手向下取整）。

    与源策略 ``_target_amount`` 等价：

    - ``price`` 无效（None/<=0）→ 返回 ``None``；
    - ``target_value <= 1e-6`` → 返回 ``0``；
    - 否则 ``int(target_value / price / lot_size) * lot_size``。
    """
    if price is None:
        return None
    p = to_decimal(price)
    if p <= ZERO:
        return None
    tv = to_decimal(target_value)
    if tv <= Decimal("0.000001"):
        return 0
    return int(tv / p / lot_size) * lot_size


def compute_commission(
    gross: Union[int, float, str, Decimal],
    commission_rate: Union[int, float, str, Decimal] = Decimal("0.0003"),
    min_commission: Union[int, float, str, Decimal] = Decimal("5.0"),
) -> Decimal:
    """佣金 = max(成交金额 × 佣金率, 最低佣金)，量化到分。"""
    raw = to_decimal(gross) * to_decimal(commission_rate)
    fee = max(raw, to_decimal(min_commission))
    return quantize_money(fee)


class TradeSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


class RejectReason(str, Enum):
    """未成交原因。规划书 §9.3 列出的最小集合 + 回测所需的补充原因。"""

    MISSING_OPEN_PRICE = "MISSING_OPEN_PRICE"
    ZERO_AMOUNT = "ZERO_AMOUNT"
    LOT_SIZE = "LOT_SIZE"
    SUSPENDED = "SUSPENDED"
    LIMIT_UP = "LIMIT_UP"
    LIMIT_DOWN = "LIMIT_DOWN"
    INSUFFICIENT_CASH = "INSUFFICIENT_CASH"
    INSUFFICIENT_POSITION = "INSUFFICIENT_POSITION"
    ADV_LIMIT = "ADV_LIMIT"
    MISSING_LIMIT_PRICE = "MISSING_LIMIT_PRICE"


@dataclass(frozen=True)
class TradeConfig:
    """交易成本与规则配置，取值来自策略基准（§2.2）。"""

    commission_rate: Decimal = Decimal("0.0003")
    min_commission: Decimal = Decimal("5.0")
    slippage: Decimal = Decimal("0.002")
    lot_size: int = LOT_SIZE

    def __post_init__(self) -> None:
        object.__setattr__(self, "commission_rate", to_decimal(self.commission_rate))
        object.__setattr__(self, "min_commission", to_decimal(self.min_commission))
        object.__setattr__(self, "slippage", to_decimal(self.slippage))


@dataclass(frozen=True)
class TradeState:
    """当日交易状态（来自数据层）。

    ``paused`` 为 ``None`` 表示状态未知；``high_limit``/``low_limit`` 为 ``None``
    表示涨跌停价不可用。无法确认时由 Broker 保守拒绝交易。
    """

    paused: Optional[bool] = False
    high_limit: Optional[Decimal] = None
    low_limit: Optional[Decimal] = None


@dataclass(frozen=True)
class Fill:
    """一笔模拟成交。

    ``base_price`` 与 ``fill_price`` 分开保存：前者为成交基准价（当日开盘价），
    后者为含滑点的模拟成交价，便于还原成本（规划书 §4 / §9.3）。
    """

    code: str
    side: TradeSide
    quantity: int
    base_price: Decimal
    fill_price: Decimal
    gross: Decimal
    commission: Decimal
    cash_change: Decimal

    @property
    def is_buy(self) -> bool:
        return self.side is TradeSide.BUY


@dataclass(frozen=True)
class Rejection:
    """一笔被拒绝的委托，含明确原因。"""

    code: str
    side: TradeSide
    reason: RejectReason
    detail: str = ""


OrderResult = Union[Fill, Rejection]
