"""协方差计算 —— 迁移聚宽源码静态协方差与动态协方差。

动态协方差（源码 ``update_cov_if_needed``）：

- 按周期更新：第 1 个交易日强制更新（D3），此后每 ``update_interval`` 个交易日；
- 使用前复权收盘价的对数比例收益（``pct_change``），样本协方差年化 ``×252``；
- 向对角矩阵收缩 ``cov = (1-λ)·cov + λ·diag(cov)``，λ=``SHRINKAGE``；
- 任一步失败均**回退静态协方差与静态 ERC 权重**。
"""

from __future__ import annotations

from typing import Dict, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

from strategy.erc import build_static_cov, cov_to_weights

ANNUALIZATION = 252.0


class CovarianceError(ValueError):
    """动态协方差不可用（样本不足或数值异常），触发静态回退。"""


def is_update_day(day_count: int, update_interval: int) -> bool:
    """是否为协方差更新日：第 1 日强制更新，其后每 ``update_interval`` 日一次。"""
    return day_count == 1 or day_count % update_interval == 0


def dynamic_covariance(
    prices: Mapping[str, Sequence[float]],
    *,
    min_obs: int = 120,
    shrinkage: float = 0.20,
    annualization: float = ANNUALIZATION,
) -> list[list[float]]:
    """由（已按日期对齐的）前复权收盘价序列计算动态协方差。

    ``prices``：``{code: 收盘价序列}``，所有序列须等长且按同一交易日对齐。
    样本数不足或数值异常时抛出 :class:`CovarianceError`。
    """
    codes = list(prices.keys())
    frame = pd.DataFrame({code: pd.to_numeric(pd.Series(list(prices[code])), errors="coerce") for code in codes})

    for code in codes:
        if frame[code].notna().sum() < min_obs + 1:
            raise CovarianceError(f"动态协方差数据不足: {code}")

    px = frame.dropna(how="any")
    if len(px) < min_obs + 1:
        raise CovarianceError(f"价格对齐后观测不足: {len(px)}")

    ret = px.pct_change().replace([np.inf, -np.inf], np.nan).dropna(how="any")
    if len(ret) < min_obs:
        raise CovarianceError(f"收益率有效样本不足: {len(ret)}")

    cov = ret.cov().values * annualization
    if not np.all(np.isfinite(cov)):
        raise CovarianceError("协方差矩阵包含非有限数值")
    if np.any(np.diag(cov) <= 0):
        raise CovarianceError("协方差矩阵存在非正方差")

    if shrinkage > 0:
        diag = np.diag(np.diag(cov))
        cov = (1.0 - shrinkage) * cov + shrinkage * diag

    return cov.tolist()


class CovarianceProvider:
    """维护协方差状态与目标权重，按周期尝试更新，失败回退静态。"""

    def __init__(
        self,
        *,
        nonbond: Sequence[str],
        bond: Optional[str],
        bond_weight: float,
        static_cov: Sequence[Sequence[float]],
        mode: str = "dynamic",
        update_interval: int = 20,
        shrinkage: float = 0.20,
        min_obs: int = 120,
    ) -> None:
        self.nonbond = list(nonbond)
        self.bond = bond
        self.bond_weight = bond_weight
        self.static_cov = [list(row) for row in static_cov]
        self.mode = mode
        self.update_interval = update_interval
        self.shrinkage = shrinkage
        self.min_obs = min_obs

        self.day_count = 0
        self._cov = self.static_cov
        self._source = "static"
        self._weights = cov_to_weights(self.static_cov, self.nonbond, self.bond, self.bond_weight)

    @classmethod
    def from_vol_corr(
        cls,
        *,
        nonbond: Sequence[str],
        bond: Optional[str],
        bond_weight: float,
        vol: Sequence[float],
        corr: Sequence[Sequence[float]],
        **kwargs,
    ) -> "CovarianceProvider":
        return cls(
            nonbond=nonbond,
            bond=bond,
            bond_weight=bond_weight,
            static_cov=build_static_cov(vol, corr),
            **kwargs,
        )

    # ---------- 查询 ----------
    @property
    def weights(self) -> Dict[str, float]:
        return dict(self._weights)

    @property
    def cov(self) -> list[list[float]]:
        return [list(row) for row in self._cov]

    @property
    def source(self) -> str:
        return self._source

    # ---------- 周期更新 ----------
    def update_cov_if_needed(self, prices: Optional[Mapping[str, Sequence[float]]]) -> Optional[str]:
        """每个交易日开盘前调用一次。

        - ``mode != 'dynamic'``：不做任何事，也不推进计数（与源码一致）；
        - 非更新日：仅推进计数；
        - 更新日：尝试计算动态协方差与权重，失败回退静态。

        返回本次更新后的 ``cov_source``；未发生更新时返回 ``None``。
        """
        if self.mode != "dynamic":
            return None

        self.day_count += 1
        if not is_update_day(self.day_count, self.update_interval):
            return None

        try:
            if prices is None:
                raise CovarianceError("未提供动态协方差所需价格")
            cov = dynamic_covariance(prices, min_obs=self.min_obs, shrinkage=self.shrinkage)
            new_weights = cov_to_weights(cov, self.nonbond, self.bond, self.bond_weight)
            if not all(np.isfinite(v) and v >= 0 for v in new_weights.values()):
                raise CovarianceError("ERC 权重计算结果异常")
            self._cov = cov
            self._weights = new_weights
            self._source = "dynamic"
        except Exception as exc:  # noqa: BLE001 - 任何失败均回退静态（与源码一致）
            self._cov = self.static_cov
            self._weights = cov_to_weights(self.static_cov, self.nonbond, self.bond, self.bond_weight)
            self._source = f"static_fallback: {exc}"

        return self._source
