"""ERC ETF/LOF 离线回测系统 —— 命令行入口（规划书 §6 / §13 / §15）。

用法示例::

    uv run python main.py --quiet
    uv run python main.py --start 2021-01-04 --end 2023-12-29

流程：加载配置 → 运行日线回测（本地落库）→ 输出绩效/成交/净值明细与图表。
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
from pathlib import Path
from typing import Optional, Sequence
from uuid import uuid4

import yaml
from dotenv import load_dotenv

from engine.backtest import BacktestConfig, build_trade_config, run_backtest
from reports.charts import plot_nav_curve
from reports.performance import performance_summary, write_daily_csv
from reports.trade_report import trade_stats, write_trades_csv
from storage.local_db import LocalDatabase
from storage.repositories import LocalStore
from strategy.strategy import StrategyConfig
from sync.client import SyncClient
from sync.config import SyncConfig
from sync.service import SyncService

STRATEGY_CONFIG = Path("config/strategy.yaml")
BACKTEST_CONFIG = Path("config/backtest.yaml")

logger = logging.getLogger("main")


def _load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="ERC ETF/LOF 离线回测")
    parser.add_argument("--strategy-config", default=str(STRATEGY_CONFIG))
    parser.add_argument("--backtest-config", default=str(BACKTEST_CONFIG))
    parser.add_argument("--start", help="覆盖回测开始日 YYYY-MM-DD")
    parser.add_argument("--end", help="覆盖回测结束日 YYYY-MM-DD")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--output-dir", default="reports/output")
    parser.add_argument("--no-db", action="store_true", help="不写本地 SQLite 账本")
    parser.add_argument("--quiet", action="store_true", help="关闭每日诊断日志")
    args = parser.parse_args(argv)

    load_dotenv()
    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )

    strategy_mapping = _load_yaml(Path(args.strategy_config))
    backtest_mapping = _load_yaml(Path(args.backtest_config))

    config = BacktestConfig.from_mapping(backtest_mapping, strategy_mapping)
    if args.start or args.end:
        config = dataclasses.replace(
            config, start_date=args.start or config.start_date, end_date=args.end or config.end_date
        )
    strat_cfg = StrategyConfig.from_mapping(strategy_mapping)
    trade_cfg = build_trade_config(strategy_mapping)

    db = None
    store = None
    if not args.no_db and config.local_db:
        db = LocalDatabase(config.local_db)
        store = LocalStore(db)

    # ---- 阶段 5：同步服务（默认关闭；由 config/backtest.yaml 的 sync 段 / 环境变量启用）----
    sync_cfg = SyncConfig.from_mapping(backtest_mapping, os.environ)
    sync_service: Optional[SyncService] = None
    if store is not None and sync_cfg.enabled:
        if not sync_cfg.configured:
            raise SystemExit(
                "sync.enabled=true 但缺少 CF_WORKER_BASE_URL 或 CF_WORKER_AUTH_TOKEN（见 .env）"
            )
        sync_service = SyncService(store, SyncClient(sync_cfg), sync_cfg)
        # 重启恢复：开始前先把上次遗留的 pending 事件补投（规划书 §10）。
        recovered = sync_service.flush_pending()
        logger.info("[同步] 启动前恢复待同步事件 %d 条，目标=%s", recovered, sync_cfg.base_url)

    run_id = args.run_id or uuid4().hex[:12]
    try:
        result = run_backtest(
            config,
            strategy_config=strat_cfg,
            trade_config=trade_cfg,
            store=store,
            sync_service=sync_service,
            run_id=run_id,
            verbose=not args.quiet,
        )
    except Exception as exc:  # 回测中断：标记远端失败，但不删除本地待同步事件
        if sync_service is not None:
            try:
                sync_service.fail_run(run_id, str(exc))
            except Exception as sync_exc:  # noqa: BLE001 - 终态标记失败不掩盖原始异常
                logger.error("[同步] 标记失败 run=%s 未成功: %s", run_id, sync_exc)
        raise
    else:
        if sync_service is not None:
            sync_service.complete_run(run_id)
    finally:
        if db is not None:
            db.close()

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    write_daily_csv(result, out_dir / f"{result.run_id}_daily.csv")
    write_trades_csv(result, out_dir / f"{result.run_id}_trades.csv")

    summary = performance_summary(result, risk_free_rate=config.risk_free_rate)
    stats = trade_stats(result)
    summary["trade_stats"] = stats
    (out_dir / f"{result.run_id}_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    try:
        chart = plot_nav_curve(result, out_dir / f"{result.run_id}_nav.png")
        print(f"净值曲线: {chart}")
    except Exception as exc:  # noqa: BLE001 - 图表为可选产出
        print(f"净值曲线生成跳过: {exc}")

    print(f"\n===== 绩效摘要 run_id={result.run_id} =====")
    for key in (
        "total_return", "annualized_return", "annualized_volatility", "sharpe_ratio",
        "max_drawdown", "trade_count", "buy_count", "sell_count", "rebalance_days",
        "total_commission", "total_slippage_cost", "final_cash_ratio",
    ):
        print(f"{key:>22}: {summary.get(key)}")
    print(f"输出目录: {out_dir.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
