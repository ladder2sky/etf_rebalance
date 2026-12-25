"""净值曲线与回撤图（规划书 §12）。

``matplotlib`` 为可选依赖：未安装时调用会抛出明确错误，由调用方决定是否跳过。
"""

from __future__ import annotations

from pathlib import Path
from typing import Union

from engine.backtest import BacktestResult


def plot_nav_curve(result: BacktestResult, path: Union[str, Path]) -> Path:
    """绘制净值曲线与回撤曲线并保存为图片。"""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    # 优先使用系统可用的中文字体，避免标题/标签出现方框
    matplotlib.rcParams["font.sans-serif"] = [
        "Microsoft YaHei", "SimHei", "SimSun", "DejaVu Sans",
    ]
    matplotlib.rcParams["axes.unicode_minus"] = False

    daily = result.daily
    if not daily:
        raise ValueError("无每日快照，无法绘制净值曲线")

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    dates = [v.trade_date for v in daily]
    navs = [float(v.nav) for v in daily]
    drawdowns = [-float(v.drawdown) for v in daily]
    x = list(range(len(dates)))

    fig, (ax1, ax2) = plt.subplots(
        2, 1, figsize=(12, 8), sharex=True, gridspec_kw={"height_ratios": [3, 1]}
    )
    ax1.plot(x, navs, color="#1f77b4", linewidth=1.4)
    ax1.axhline(1.0, color="#999999", linewidth=0.8, linestyle="--")
    ax1.set_title(f"净值曲线  {result.run_id}  {result.start_date} ~ {result.end_date}")
    ax1.set_ylabel("净值")
    ax1.grid(True, alpha=0.3)

    ax2.fill_between(x, drawdowns, 0, color="#d62728", alpha=0.4)
    ax2.set_ylabel("回撤")
    ax2.grid(True, alpha=0.3)

    step = max(1, len(dates) // 12)
    ticks = x[::step]
    ax2.set_xticks(ticks)
    ax2.set_xticklabels([dates[i] for i in ticks], rotation=45, ha="right")

    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)
    return path
