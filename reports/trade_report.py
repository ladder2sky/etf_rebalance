"""成交明细与调仓统计（规划书 §12）。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Dict, Union

import pandas as pd

from engine.backtest import BacktestResult


def trade_stats(result: BacktestResult) -> Dict[str, object]:
    """按证券汇总成交笔数与金额。"""
    by_code: Dict[str, Dict[str, object]] = {}
    for t in result.trades:
        entry = by_code.setdefault(t.code, {"buy_count": 0, "sell_count": 0, "gross": 0.0, "commission": 0.0})
        if t.side == "BUY":
            entry["buy_count"] += 1
        else:
            entry["sell_count"] += 1
        entry["gross"] += float(t.gross)
        entry["commission"] += float(t.commission)

    rejection_reasons = Counter(r.reason.value for _, r in result.rejections)
    return {
        "trade_count": len(result.trades),
        "rebalance_days": list(result.rebalance_days),
        "by_code": by_code,
        "rejection_reasons": dict(rejection_reasons),
    }


def write_trades_csv(result: BacktestResult, path: Union[str, Path]) -> Path:
    """导出成交明细（CSV）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    frame = result.trade_frame()
    if frame.empty:
        frame = pd.DataFrame(
            columns=["trade_date", "code", "side", "quantity", "base_price", "fill_price",
                     "gross", "commission", "cash_change", "slippage_cost"]
        )
    frame.to_csv(path, index=False, encoding="utf-8-sig")
    return path
