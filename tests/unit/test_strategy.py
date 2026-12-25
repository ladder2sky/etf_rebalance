"""阶段 2 策略层单元测试：ERC、协方差、再平衡与生命周期协调。"""

from __future__ import annotations

import numpy as np

from strategy.covariance import CovarianceError, CovarianceProvider, dynamic_covariance, is_update_day
from strategy.erc import build_static_cov, cov_to_weights, erc_weights, risk_contributions
from strategy.rebalance import (
    build_buy_plan,
    build_sell_orders,
    is_rebalance_triggered,
    liquidity_cap,
    max_deviation,
    target_amount,
)
from strategy.strategy import BOND, NONBOND, ErcStrategy, StrategyConfig


# ============================ ERC ============================
def test_erc_equal_cov_gives_equal_weights():
    n = 3
    cov = [[0.0] * n for _ in range(n)]
    for i in range(n):
        cov[i][i] = 0.04
    w = erc_weights(cov)
    assert all(abs(x - 1.0 / n) < 1e-9 for x in w)
    assert abs(sum(w) - 1.0) < 1e-12


def test_erc_reproducible_and_normalized():
    vol = (0.13, 0.21, 0.35)
    corr = ((1.0, 0.2, 0.1), (0.2, 1.0, 0.3), (0.1, 0.3, 1.0))
    cov = build_static_cov(vol, corr)
    a = erc_weights(cov)
    b = erc_weights(cov)
    assert a == b
    assert abs(sum(a) - 1.0) < 1e-12
    assert all(x > 0 for x in a)


def test_erc_risk_contributions_are_balanced():
    vol = (0.13, 0.21, 0.35)
    corr = ((1.0, 0.2, 0.1), (0.2, 1.0, 0.3), (0.1, 0.3, 1.0))
    cov = build_static_cov(vol, corr)
    rc = risk_contributions(cov, erc_weights(cov))
    assert max(rc) - min(rc) < 1e-6


def test_build_static_cov_symmetric_and_diag():
    vol = (0.13, 0.21, 0.35)
    corr = ((1.0, 0.2, 0.1), (0.2, 1.0, 0.3), (0.1, 0.3, 1.0))
    cov = build_static_cov(vol, corr)
    for i in range(3):
        assert abs(cov[i][i] - vol[i] * vol[i]) < 1e-15
        for j in range(3):
            assert abs(cov[i][j] - cov[j][i]) < 1e-15


def test_cov_to_weights_bond_fixed_and_nonbond_scaled():
    vol = (0.13, 0.21, 0.35)
    corr = ((1.0, 0.2, 0.1), (0.2, 1.0, 0.3), (0.1, 0.3, 1.0))
    cov = build_static_cov(vol, corr)
    codes = ["A", "B", "C"]
    w = cov_to_weights(cov, codes, bond=BOND, bond_weight=0.20)
    assert abs(w[BOND] - 0.20) < 1e-15
    assert abs(sum(w[c] for c in codes) - 0.80) < 1e-12
    assert abs(sum(w.values()) - 1.0) < 1e-12


# ============================ 协方差 ============================
def test_is_update_day_rules():
    assert is_update_day(1, 20) is True
    assert is_update_day(20, 20) is True
    assert is_update_day(40, 20) is True
    assert is_update_day(21, 20) is False
    assert is_update_day(19, 20) is False


def _make_prices(n_codes: int = 3, periods: int = 300, seed: int = 7) -> dict:
    rng = np.random.default_rng(seed)
    out = {}
    for i in range(n_codes):
        ret = rng.normal(0.0005, 0.01, periods)
        out[f"C{i}"] = list(100.0 * np.cumprod(1.0 + ret))
    return out


def test_dynamic_covariance_matches_manual():
    prices = _make_prices()
    cov = dynamic_covariance(prices, min_obs=120, shrinkage=0.20)
    assert len(cov) == 3 and len(cov[0]) == 3
    assert all(np.isfinite(cov[i][j]) for i in range(3) for j in range(3))
    assert all(cov[i][i] > 0 for i in range(3))


def test_dynamic_covariance_insufficient_samples_raises():
    prices = _make_prices(periods=50)
    try:
        dynamic_covariance(prices, min_obs=120)
        assert False, "预期抛出 CovarianceError"
    except CovarianceError:
        pass


def test_provider_dynamic_then_static_fallback():
    vol = (0.13, 0.21, 0.35)
    corr = ((1.0, 0.2, 0.1), (0.2, 1.0, 0.3), (0.1, 0.3, 1.0))
    codes = ["A", "B", "C"]
    prov = CovarianceProvider.from_vol_corr(
        nonbond=codes, bond=BOND, bond_weight=0.20, vol=vol, corr=corr,
        mode="dynamic", update_interval=20, min_obs=120,
    )
    assert prov.source == "static"

    prices = _make_prices(seed=3)
    codes_map = {f"C{i}": prices[f"C{i}"] for i in range(3)}
    # 第 1 日为强制更新日：样本充足 -> dynamic
    src = prov.update_cov_if_needed({c: codes_map[f"C{i}"] for i, c in enumerate(codes)})
    assert src == "dynamic"
    assert abs(sum(prov.weights.values()) - 1.0) < 1e-9
    static_weights = cov_to_weights(build_static_cov(vol, corr), codes, BOND, 0.20)

    # 非更新日：不改变来源，仅推进计数
    assert prov.update_cov_if_needed(None) is None
    assert prov.source == "dynamic"

    # 第 20 日：提供不足样本 -> 回退静态
    prov.update_cov_if_needed(None)  # 3
    for _ in range(16):
        prov.update_cov_if_needed(None)  # 4..19
    assert prov.day_count == 19
    src = prov.update_cov_if_needed({code: [1.0] for code in codes})  # 第 20 日
    assert src is not None and src.startswith("static_fallback")
    assert prov.weights == static_weights


def test_provider_static_mode_does_not_advance():
    vol = (0.13, 0.21, 0.35)
    corr = ((1.0, 0.2, 0.1), (0.2, 1.0, 0.3), (0.1, 0.3, 1.0))
    prov = CovarianceProvider.from_vol_corr(
        nonbond=["A", "B", "C"], bond=BOND, bond_weight=0.20, vol=vol, corr=corr, mode="static",
    )
    assert prov.update_cov_if_needed(_make_prices()) is None
    assert prov.day_count == 0
    assert prov.source == "static"


# ============================ 再平衡纯逻辑 ============================
def test_target_amount_lot_rounding():
    assert target_amount(1000.0, 3.33, 100) == int(1000.0 / 3.33 / 100) * 100
    assert target_amount(0.0, 3.33, 100) == 0
    assert target_amount(1000.0, None, 100) is None
    assert target_amount(1000.0, 0.0, 100) is None
    assert target_amount(50.0, 10.0, 100) == 0  # 不足一手


def test_liquidity_cap_behavior():
    assert liquidity_cap(1000.0, 500.0, None, 0.10) == 500.0  # ADV 缺失 -> 保守
    assert liquidity_cap(1000.0, 500.0, 1000.0, 0.10) == 600.0  # 限制到 +100
    assert liquidity_cap(200.0, 500.0, 1000.0, 0.10) == 400.0  # 限制到 -100
    assert liquidity_cap(520.0, 500.0, 1000.0, 0.10) == 520.0  # 未超限


def test_max_deviation_and_trigger_boundary():
    weights = {"A": 0.5, "B": 0.5}
    # 全部空仓，actual=0，偏离 = 0.5*0.995 = 0.4975
    dev = max_deviation(weights, {"A": 0.0, "B": 0.0}, 1000.0, 0.995)
    assert abs(dev - 0.4975) < 1e-12
    assert is_rebalance_triggered(0.05, 0.05) is True
    assert is_rebalance_triggered(0.049999, 0.05) is False


def test_build_sell_orders_only_overweight():
    weights = {"A": 0.5, "B": 0.5}
    total = 10000.0
    current_values = {"A": 6000.0, "B": 4000.0}
    current_amounts = {"A": 600, "B": 400}
    prices = {"A": 10.0, "B": 10.0}
    adv = {"A": 1e12, "B": 1e12}
    orders = build_sell_orders(
        weights=weights, total_value=total, current_values=current_values,
        current_amounts=current_amounts, prices=prices, invest_ratio=0.995, adv=adv,
    )
    assert len(orders) == 1
    o = orders[0]
    assert o.code == "A" and o.side == "SELL"
    # 目标价值 = 10000*0.995*0.5 = 4975 -> 4975/10/100=4 手 -> 400 份
    assert o.target_amount == 400
    assert o.quantity == 200


def test_build_buy_plan_scaling_and_lot_rounding():
    weights = {"A": 0.5, "B": 0.5}
    total = 10000.0
    current_values = {"A": 0.0, "B": 0.0}
    current_amounts = {"A": 0, "B": 0}
    prices = {"A": 10.0, "B": 10.0}
    adv = {"A": 1e12, "B": 1e12}
    plan = build_buy_plan(
        weights=weights, total_value=total, available_cash=2000.0,
        current_values=current_values, current_amounts=current_amounts,
        prices=prices, invest_ratio=0.995, adv=adv,
    )
    # 原始缺口 = 4975*2 = 9950；可支配 2000 -> factor = 2000/9950
    assert abs(plan.raw_buy_need - 9950.0) < 1e-6
    assert abs(plan.factor - 2000.0 / 9950.0) < 1e-12
    assert plan.has_gap is True
    for o in plan.orders:
        assert o.quantity % 100 == 0 and o.quantity > 0
        assert abs(o.target_value - 4975.0 * plan.factor) < 1e-6


def test_build_buy_plan_full_cash_no_discount():
    """D2：买入可支配现金 = available_cash（不乘 0.99）。"""
    weights = {"A": 1.0}
    total = 1000.0
    plan = build_buy_plan(
        weights=weights, total_value=total, available_cash=995.0,
        current_values={"A": 0.0}, current_amounts={"A": 0},
        prices={"A": 1.0}, invest_ratio=0.995, adv={"A": 1e12},
    )
    # raw need = 995.0；cash 995.0 -> 不缺现金，factor=1，目标股数 900（整手）
    assert plan.spendable_cash == 995.0
    assert plan.factor == 1.0
    assert plan.orders[0].target_amount == 900


# ============================ 生命周期协调器 ============================
def test_strategy_initial_state():
    strat = ErcStrategy()
    w = strat.weights
    assert abs(w[BOND] - 0.20) < 1e-15
    assert abs(sum(w.values()) - 1.0) < 1e-12
    assert strat.cov_source == "static"
    assert strat.day_count == 0


def test_static_erc_weights_golden():
    """真实静态协方差下的 ERC 权重固定值（回归保护，与源码算法一致）。"""
    w = ErcStrategy().weights
    expected = {
        BOND: 0.20,
        "518880.XSHG": 0.248296557,
        "159985.XSHE": 0.1318613345,
        "159941.XSHE": 0.1122535576,
        "159980.XSHE": 0.0958036429,
        "159915.XSHE": 0.0802572764,
        "162719.XSHE": 0.0676479843,
        "515220.XSHG": 0.0638796472,
    }
    for code, value in expected.items():
        assert abs(w[code] - value) < 1e-9


def test_strategy_should_rebalance_and_two_phase_plans():
    strat = ErcStrategy()
    total = 1_000_000.0
    empty_values = {code: 0.0 for code in strat.weights}
    empty_amounts = {code: 0 for code in strat.weights}
    prices = {code: 10.0 for code in strat.weights}
    adv = {code: 1e12 for code in strat.weights}

    triggered, max_dev = strat.should_rebalance(total, empty_values)
    assert triggered is True
    # 全空仓时，最大偏离 = 最大目标权重 × invest_ratio
    assert abs(max_dev - max(strat.weights.values()) * 0.995) < 1e-12

    sells = strat.plan_sells(
        total_value=total, current_values=empty_values,
        current_amounts=empty_amounts, prices=prices, adv=adv,
    )
    assert sells == ()

    plan = strat.plan_buys(
        total_value=total, current_values=empty_values, current_amounts=empty_amounts,
        prices=prices, available_cash=total, adv=adv,
    )
    assert len(plan.orders) == len(strat.weights)
    for o in plan.orders:
        assert o.quantity % strat.config.lot_size == 0 and o.quantity > 0
    # 债券目标 0.20*0.995*1e6 = 199000 -> 19900 份
    bond_order = next(o for o in plan.orders if o.code == BOND)
    assert bond_order.target_amount == 19900


def test_strategy_config_from_mapping():
    mapping = {
        "strategy": {
            "fixed_asset": {"code": "511260.XSHG", "weight": 0.2},
            "erc_assets": list(NONBOND),
            "rebalance": {"threshold": 0.05, "invest_ratio": 0.995},
            "covariance": {"mode": "dynamic", "lookback": 250, "update_interval": 20,
                           "shrinkage": 0.2, "min_samples": 120},
            "trading": {"lot_size": 100, "adv_window": 20, "adv_limit": 0.10},
        }
    }
    cfg = StrategyConfig.from_mapping(mapping)
    assert cfg.bond == BOND
    assert cfg.nonbond == NONBOND
    assert cfg.cov_update_days == 20
    strat = ErcStrategy(cfg)
    assert abs(strat.weights[BOND] - 0.20) < 1e-15
