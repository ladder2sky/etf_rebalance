"""策略生命周期协调 —— 组合 ERC、协方差与再平衡，只产出信号与目标持仓。

对应聚宽源码的三段生命周期：

1. ``initialize``：构建静态协方差与初始目标权重；
2. ``update_cov_if_needed``（``before_open``）：按周期更新动态协方差与权重；
3. ``check_and_rebalance``（``10:15``）：判断偏离并生成先卖后买的交易计划。

本模块**不**处理 HTTP、D1 或实际现金记账；成交由 ``engine`` 层完成。因此再平衡被拆成
两个可分别调用的步骤（与源码的"先提交卖单、再按卖出后可用现金买入"一致）：

- :meth:`ErcStrategy.plan_sells` —— 触发后第一步；
- :meth:`ErcStrategy.plan_buys` —— 由调用方在卖单成交、账户刷新后调用，
  并传入卖出后的 ``available_cash``（源码即在此处重新读取可用资金）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Mapping, Optional, Sequence, Tuple

from strategy.covariance import CovarianceProvider
from strategy.erc import build_static_cov
from strategy.rebalance import (
    BuyPlan,
    PlannedOrder,
    build_buy_plan,
    build_sell_orders,
    is_rebalance_triggered,
    max_deviation,
)

# ============================ 源码常量（默认口径） ============================
BOND = "511260.XSHG"
BOND_WEIGHT = 0.20
NONBOND: Tuple[str, ...] = (
    "518880.XSHG",  # 黄金
    "159985.XSHE",  # 豆粕
    "159941.XSHE",  # 纳指
    "159980.XSHE",  # 有色
    "159915.XSHE",  # 创业板
    "162719.XSHE",  # 石油LOF
    "515220.XSHG",  # 煤炭
)

VOL_NB: Tuple[float, ...] = (
    0.130074, 0.213570, 0.234574, 0.213395, 0.347430, 0.349355, 0.382337,
)

CORR_NB: Tuple[Tuple[float, ...], ...] = (
    (1.0000, 0.0928, -0.0471, 0.1977, -0.0068, 0.0981, 0.0899),
    (0.0928, 1.0000, 0.0607, 0.2493, 0.0248, 0.2357, 0.1676),
    (-0.0471, 0.0607, 1.0000, 0.2823, 0.3164, 0.2602, 0.1759),
    (0.1977, 0.2493, 0.2823, 1.0000, 0.2326, 0.3908, 0.3850),
    (-0.0068, 0.0248, 0.3164, 0.2326, 1.0000, 0.1130, 0.1871),
    (0.0981, 0.2357, 0.2602, 0.3908, 0.1130, 1.0000, 0.2463),
    (0.0899, 0.1676, 0.1759, 0.3850, 0.1871, 0.2463, 1.0000),
)

REBAL_THRESHOLD = 0.05
INVEST_RATIO = 0.995
COV_MODE = "dynamic"
COV_LOOKBACK = 250
COV_MIN_OBS = 120
COV_UPDATE_DAYS = 20
SHRINKAGE = 0.20
ENABLE_TRADE_FILTER = True
ADV_LOOKBACK = 20
MAX_TRADE_ADV_RATIO = 0.10
LOT_SIZE = 100


@dataclass(frozen=True)
class StrategyConfig:
    """策略参数；默认值即聚宽源码口径。可用 :meth:`from_mapping` 载入 ``config/strategy.yaml``。"""

    bond: str = BOND
    bond_weight: float = BOND_WEIGHT
    nonbond: Tuple[str, ...] = NONBOND
    vol_nb: Tuple[float, ...] = VOL_NB
    corr_nb: Tuple[Tuple[float, ...], ...] = CORR_NB
    rebalance_threshold: float = REBAL_THRESHOLD
    invest_ratio: float = INVEST_RATIO
    cov_mode: str = COV_MODE
    cov_lookback: int = COV_LOOKBACK
    cov_min_obs: int = COV_MIN_OBS
    cov_update_days: int = COV_UPDATE_DAYS
    shrinkage: float = SHRINKAGE
    enable_trade_filter: bool = ENABLE_TRADE_FILTER
    adv_window: int = ADV_LOOKBACK
    max_trade_adv_ratio: float = MAX_TRADE_ADV_RATIO
    lot_size: int = LOT_SIZE

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, object]) -> "StrategyConfig":
        """从 ``config/strategy.yaml`` 的 ``strategy`` 段构造（键名与规划书 §13 对齐）。"""
        s = mapping.get("strategy", mapping)
        fixed = s.get("fixed_asset", {})  # type: ignore[union-attr]
        reb = s.get("rebalance", {})  # type: ignore[union-attr]
        cov = s.get("covariance", {})  # type: ignore[union-attr]
        trd = s.get("trading", {})  # type: ignore[union-attr]
        return cls(
            bond=str(fixed.get("code", BOND)),
            bond_weight=float(fixed.get("weight", BOND_WEIGHT)),
            nonbond=tuple(s.get("erc_assets", NONBOND)),  # type: ignore[union-attr]
            rebalance_threshold=float(reb.get("threshold", REBAL_THRESHOLD)),
            invest_ratio=float(reb.get("invest_ratio", INVEST_RATIO)),
            cov_mode=str(cov.get("mode", COV_MODE)),
            cov_lookback=int(cov.get("lookback", COV_LOOKBACK)),
            cov_min_obs=int(cov.get("min_samples", COV_MIN_OBS)),
            cov_update_days=int(cov.get("update_interval", COV_UPDATE_DAYS)),
            shrinkage=float(cov.get("shrinkage", SHRINKAGE)),
            adv_window=int(trd.get("adv_window", ADV_LOOKBACK)),
            max_trade_adv_ratio=float(trd.get("adv_limit", MAX_TRADE_ADV_RATIO)),
            lot_size=int(trd.get("lot_size", LOT_SIZE)),
        )


class ErcStrategy:
    """ERC + 阈值再平衡的协调器；持有协方差状态与目标权重。"""

    def __init__(self, config: Optional[StrategyConfig] = None) -> None:
        self.config = config or StrategyConfig()
        static_cov = build_static_cov(self.config.vol_nb, self.config.corr_nb)
        self._provider = CovarianceProvider(
            nonbond=self.config.nonbond,
            bond=self.config.bond,
            bond_weight=self.config.bond_weight,
            static_cov=static_cov,
            mode=self.config.cov_mode,
            update_interval=self.config.cov_update_days,
            shrinkage=self.config.shrinkage,
            min_obs=self.config.cov_min_obs,
        )

    # ---------- 状态查询 ----------
    @property
    def weights(self) -> Dict[str, float]:
        """当前目标权重（投资组合内部口径，含债券）。"""
        return self._provider.weights

    @property
    def cov(self) -> list[list[float]]:
        return self._provider.cov

    @property
    def cov_source(self) -> str:
        return self._provider.source

    @property
    def day_count(self) -> int:
        return self._provider.day_count

    # ---------- 1) before_open：协方差更新 ----------
    def update_covariance(self, prices: Optional[Mapping[str, Sequence[float]]] = None) -> Optional[str]:
        """每个交易日开盘前调用一次（源码 ``update_cov_if_needed``）。

        ``prices`` 为已对齐的前复权收盘价 ``{code: 序列}``，仅更新日需要；
        返回更新后的来源，未更新返回 ``None``。
        """
        return self._provider.update_cov_if_needed(prices)

    # ---------- 2) 再平衡判断 ----------
    def should_rebalance(
        self, total_value: float, current_values: Mapping[str, float]
    ) -> Tuple[bool, float]:
        """返回 ``(是否触发, 最大权重偏离)``（账户总资产口径，与源码一致）。"""
        if total_value <= 0:
            return False, 0.0
        dev = max_deviation(self.weights, current_values, total_value, self.config.invest_ratio)
        return is_rebalance_triggered(dev, self.config.rebalance_threshold), dev

    # ---------- 2a) 先卖 ----------
    def plan_sells(
        self,
        *,
        total_value: float,
        current_values: Mapping[str, float],
        current_amounts: Mapping[str, int],
        prices: Mapping[str, Optional[float]],
        can_sell=None,
        adv: Optional[Mapping[str, Optional[float]]] = None,
    ) -> Tuple[PlannedOrder, ...]:
        """触发后第一步：生成卖单（源码卖出循环）。"""
        return build_sell_orders(
            weights=self.weights,
            total_value=total_value,
            current_values=current_values,
            current_amounts=current_amounts,
            prices=prices,
            invest_ratio=self.config.invest_ratio,
            lot_size=self.config.lot_size,
            enable_trade_filter=self.config.enable_trade_filter,
            can_sell=can_sell,
            adv=adv,
            adv_ratio=self.config.max_trade_adv_ratio,
        )

    # ---------- 2b) 后买 ----------
    def plan_buys(
        self,
        *,
        total_value: float,
        current_values: Mapping[str, float],
        current_amounts: Mapping[str, int],
        prices: Mapping[str, Optional[float]],
        available_cash: float,
        can_buy=None,
        adv: Optional[Mapping[str, Optional[float]]] = None,
    ) -> BuyPlan:
        """第二步：卖单成交、账户刷新后调用；``available_cash`` 为卖出后可用现金。"""
        return build_buy_plan(
            weights=self.weights,
            total_value=total_value,
            available_cash=available_cash,
            current_values=current_values,
            current_amounts=current_amounts,
            prices=prices,
            invest_ratio=self.config.invest_ratio,
            lot_size=self.config.lot_size,
            enable_trade_filter=self.config.enable_trade_filter,
            can_buy=can_buy,
            adv=adv,
            adv_ratio=self.config.max_trade_adv_ratio,
        )
