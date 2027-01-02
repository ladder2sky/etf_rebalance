"""实盘 MCP 服务配置（规划书 §10 / §13）。

配置来源优先级：环境变量 > ``config/strategy.yaml`` 默认口径 > 内置默认。
密钥（``CF_WORKER_AUTH_TOKEN`` / ``TUSHARE_TOKEN``）仅来自环境变量，不写入源码。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

import yaml

from data.data_manager import DEFAULT_CACHE_DIR
from strategy.strategy import StrategyConfig

DEFAULT_RUN_ID = "live"
STRATEGY_PATH = Path("config/strategy.yaml")


def load_strategy_config(path: Path | str = STRATEGY_PATH) -> StrategyConfig:
    """从 ``config/strategy.yaml`` 载入策略口径；文件缺失时用内置默认值。"""
    p = Path(path)
    if not p.exists():
        return StrategyConfig()
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    return StrategyConfig.from_mapping(data)


@dataclass(frozen=True)
class LiveConfig:
    """实盘运行配置。"""

    run_id: str = DEFAULT_RUN_ID
    worker_base_url: str = ""
    worker_auth_token: str = ""
    timeout_seconds: float = 10.0
    cache_dir: str = str(DEFAULT_CACHE_DIR)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    #: §6.3：实盘默认关闭停牌/涨跌停与 ADV 流动性门（人工下单场景由用户自行判断）。
    enable_trade_filter: bool = False
    #: §6.2 预估可用现金用：``est_cash = cash + Σ(卖出手数 × 实时价 × (1 - 佣金率))``。
    commission_rate: float = 0.0003

    @property
    def worker_configured(self) -> bool:
        """是否具备调用 Worker 所需的最小信息（地址 + Token）。"""
        return bool(self.worker_base_url) and bool(self.worker_auth_token)

    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
        *,
        strategy_path: Optional[Path | str] = STRATEGY_PATH,
    ) -> "LiveConfig":
        source = dict(os.environ if env is None else env)

        def _get(key: str, default: str = "") -> str:
            value = source.get(key)
            return default if value is None else str(value)

        strategy = load_strategy_config(strategy_path) if strategy_path else StrategyConfig()
        return cls(
            run_id=_get("LIVE_RUN_ID", DEFAULT_RUN_ID).strip() or DEFAULT_RUN_ID,
            worker_base_url=_get("CF_WORKER_BASE_URL").strip(),
            worker_auth_token=_get("CF_WORKER_AUTH_TOKEN").strip(),
            timeout_seconds=float(_get("CF_WORKER_TIMEOUT_SECONDS", "10") or 10.0),
            cache_dir=_get("LIVE_CACHE_DIR", str(DEFAULT_CACHE_DIR)).strip() or str(DEFAULT_CACHE_DIR),
            strategy=strategy,
            enable_trade_filter=_get("LIVE_TRADE_FILTER", "false").strip().lower()
            in ("1", "true", "yes", "on"),
            commission_rate=float(_get("LIVE_COMMISSION_RATE", "0.0003") or 0.0003),
        )
