"""ERC（等风险贡献）权重求解 —— 忠实迁移聚宽源码 ``_erc_weights``。

算法：Gauss-Seidel 式定点迭代，就地更新（就地更新顺序影响收敛路径，必须保持）。
上限 100000 次迭代，收敛阈值 1e-15，最终归一化使权重和为 1。
"""

from __future__ import annotations

from typing import Dict, Sequence

MAX_ITER = 100000
TOLERANCE = 1e-15


def erc_weights(cov: Sequence[Sequence[float]]) -> list[float]:
    """由协方差矩阵求 ERC 权重（与源码逐行一致）。"""
    n = len(cov)
    w = [1.0 / n] * n

    for _ in range(MAX_ITER):
        c = 0.0
        for i in range(n):
            s = 0.0
            for j in range(n):
                s += cov[i][j] * w[j]
            c += w[i] * s
        c = c / n

        old = list(w)
        for i in range(n):
            a = cov[i][i]
            s = 0.0
            for j in range(n):
                s += cov[i][j] * w[j]
            b = s - a * w[i]
            w[i] = (-b + (b * b + 4.0 * a * c) ** 0.5) / (2.0 * a)

        delta = 0.0
        for i in range(n):
            d = w[i] - old[i]
            if d < 0:
                d = -d
            if d > delta:
                delta = d
        if delta < TOLERANCE:
            break

    s = sum(w)
    return [x / s for x in w]


def build_static_cov(vol: Sequence[float], corr: Sequence[Sequence[float]]) -> list[list[float]]:
    """静态协方差：``cov[i][j] = vol[i] * corr[i][j] * vol[j]``（源码 ``_build_static_cov``）。"""
    n = len(vol)
    cov = []
    for i in range(n):
        row = []
        for j in range(n):
            row.append(vol[i] * corr[i][j] * vol[j])
        cov.append(row)
    return cov


def cov_to_weights(
    cov: Sequence[Sequence[float]],
    nonbond: Sequence[str],
    bond: str | None = None,
    bond_weight: float = 0.20,
) -> Dict[str, float]:
    """把协方差转成目标权重：债券固定 ``bond_weight``，非债 ERC 缩放至 ``1-bond_weight``。"""
    w_nb = erc_weights(cov)
    weights: Dict[str, float] = {}
    if bond is not None:
        weights[bond] = bond_weight
    for i in range(len(nonbond)):
        weights[nonbond[i]] = (1.0 - bond_weight) * w_nb[i]
    return weights


def risk_contributions(cov: Sequence[Sequence[float]], w: Sequence[float]) -> list[float]:
    """各资产风险贡献 ``RC_i = w_i * (Cw)_i``（仅用于测试/诊断，不改变策略）。"""
    n = len(w)
    out = []
    for i in range(n):
        s = 0.0
        for j in range(n):
            s += cov[i][j] * w[j]
        out.append(w[i] * s)
    return out
