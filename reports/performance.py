"""绩效指标与净值明细导出（规划书 §12）。

指标口径：
- 年化收益率：``final_nav ** (252 / 交易日数) - 1``；
- 年化波动率：日收益率样本标准差 ``× sqrt(252)``；
- 夏普比率：``(年化收益率 - 无风险利率) / 年化波动率``，无风险利率默认为 0；
- 最大回撤：每日快照 ``drawdown`` 的最大值，口径 ``1 - nav / peak_nav``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Union

import numpy as np

from engine.backtest import BacktestResult

TRADING_DAYS_PER_YEAR = 252


def performance_summary(
    result: BacktestResult, *, risk_free_rate: float = 0.0
) -> Dict[str, object]:
    """汇总一次回测的核心绩效指标。"""
    daily = result.daily
    if not daily:
        return {}

    navs = np.array([float(v.nav) for v in daily], dtype=float)
    returns = np.array([float(v.daily_return) for v in daily], dtype=float)
    n = len(navs)
    final_nav = float(navs[-1])

    total_return = final_nav - 1.0
    years = n / TRADING_DAYS_PER_YEAR
    annualized_return = (final_nav ** (1.0 / years) - 1.0) if years > 0 and final_nav > 0 else 0.0
    annualized_vol = float(np.std(returns, ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR)) if n > 1 else 0.0
    sharpe = (annualized_return - risk_free_rate) / annualized_vol if annualized_vol > 0 else 0.0
    max_drawdown = float(max(float(v.drawdown) for v in daily))

    buy_count = sum(1 for t in result.trades if t.side == "BUY")
    sell_count = sum(1 for t in result.trades if t.side == "SELL")
    final_value = float(daily[-1].total_value)
    final_cash_ratio = float(daily[-1].cash) / final_value if final_value > 0 else 0.0

    return {
        "run_id": result.run_id,
        "start_date": result.start_date,
        "end_date": result.end_date,
        "initial_cash": str(result.initial_cash),
        "final_nav": round(final_nav, 6),
        "total_return": round(total_return, 6),
        "annualized_return": round(annualized_return, 6),
        "annualized_volatility": round(annualized_vol, 6),
        "sharpe_ratio": round(sharpe, 6),
        "risk_free_rate": risk_free_rate,
        "max_drawdown": round(max_drawdown, 6),
        "trading_days": n,
        "trade_count": len(result.trades),
        "buy_count": buy_count,
        "sell_count": sell_count,
        "rebalance_days": len(result.rebalance_days),
        "total_commission": str(result.total_commission),
        "total_slippage_cost": str(result.total_slippage),
        "final_cash_ratio": round(final_cash_ratio, 6),
    }


def write_daily_csv(result: BacktestResult, path: Union[str, Path]) -> Path:
    """导出每日净值明细（CSV）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame = result.daily_frame()
    frame.to_csv(path, index=False, encoding="utf-8-sig")
    return path
