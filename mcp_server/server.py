"""MCP 传输层：注册实盘工具并启动服务（规划书 §10 / §14 P3）。

传输采用 **SSE / Streamable HTTP**（跨进程，部署于 VPS，由 Hermes 远程调用）：
本模块只做「注册 + 启动」，全部业务逻辑在 :mod:`mcp_server.service`。

启动：

    MCP_TRANSPORT=sse MCP_HOST=0.0.0.0 MCP_PORT=8000 \\
    CF_WORKER_BASE_URL=https://<worker> CF_WORKER_AUTH_TOKEN=<token> \\
    python -m mcp_server.server

工具注册的返回体统一为 §12.2 结构化结果，**永不抛异常穿透**（§12.1）。
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Union

from mcp.server.mcpserver import MCPServer

from mcp_server.config import LiveConfig
from mcp_server.service import LiveService
from sync.client import SyncClient
from sync.config import SyncConfig

logger = logging.getLogger("mcp.server")

INSTRUCTIONS = """ERC 半自动化实盘服务（程序算量、人工下单、账本在 D1）。

- get_target_weights：按日历现算目标权重（与回测同口径），并落库 strategy_state。
- get_portfolio：纯读 D1 账本（账户 + 持仓），供调仓计算与人工复核。
- compute_rebalance：按实时价与账本算调仓计划（与回测同用 plan_sells/plan_buys），并留档。
- update_positions：标的级数量更新（含伪标的 CASH）；**写前须先 get_portfolio 回显**。
- init_account：首次建仓草稿（整手折算），并初始化账户与 live_start。
- get_corporate_actions：检测当日复权事件（分红/拆分）+ 账本持仓快照，供人工与券商核对。
- is_trading_day：判定某日（缺省当日）是否交易日，并给出相邻交易日；供定时任务自我门控。

所有工具返回统一结构：成功 {ok:true, status, tool, as_of, data[, warnings]}；
失败 {ok:false, status:"failed", tool, as_of, error:{code, category, message, retryable, hint}}。
遇 ok:false 时请如实转达，不得杜撰调仓建议或谎报已落库。
"""


def build_sync_client(config: LiveConfig) -> SyncClient:
    """由实盘配置构造 Worker 客户端（认证 / 超时复用同步层）。"""
    return SyncClient(
        SyncConfig(
            enabled=config.worker_configured,
            base_url=config.worker_base_url,
            auth_token=config.worker_auth_token,
            timeout_seconds=config.timeout_seconds,
        )
    )


def build_service(config: LiveConfig, *, ledger: Optional[Any] = None) -> LiveService:
    """构造 :class:`LiveService`；``ledger`` 可注入以测试。"""
    return LiveService(config, ledger or build_sync_client(config))


def create_server(
    config: Optional[LiveConfig] = None,
    *,
    service: Optional[LiveService] = None,
) -> MCPServer:
    """创建并返回注册好工具的 MCP 服务实例。"""
    config = config or LiveConfig.from_env()
    service = service or build_service(config)

    server = MCPServer(name="erc-live", version="0.1.0", instructions=INSTRUCTIONS)

    @server.tool(
        name="get_target_weights",
        description="按交易日历现算目标权重（与回测同口径）；as_of 缺省为最近交易日。",
    )
    def get_target_weights(as_of: Optional[str] = None) -> Dict[str, Any]:
        return service.get_target_weights(as_of)

    @server.tool(
        name="get_portfolio",
        description="读取 D1 账本当前账户与持仓（纯读，经 Cloudflare Worker）。",
    )
    def get_portfolio() -> Dict[str, Any]:
        return service.get_portfolio()

    @server.tool(
        name="compute_rebalance",
        description=(
            "按实时价与账本计算调仓计划（§6 口径，与回测同用 plan_sells/plan_buys），并留档。"
            "mode：one_shot(默认)|sells_only|buys_only；quotes 缺省则自取实时价。"
        ),
    )
    def compute_rebalance(
        quotes: Optional[Dict[str, Any]] = None, mode: str = "one_shot"
    ) -> Dict[str, Any]:
        return service.compute_rebalance(quotes, mode)

    @server.tool(
        name="update_positions",
        description=(
            "标的级数量更新（含伪标的 CASH），写入 D1 账本（含现金）。"
            "调用前请先 get_portfolio 回显当前值并由用户确认。"
        ),
    )
    def update_positions(
        updates: List[Dict[str, Any]],
        note: Optional[str] = None,
        edit_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return service.update_positions(updates, note, edit_id)

    @server.tool(
        name="init_account",
        description=(
            "首次建仓：按初始本金与目标权重生成整手建仓草稿，"
            "并初始化账户（写入初始本金）与 strategy_state.live_start。"
        ),
    )
    def init_account(
        initial_cash: Union[str, float],
        live_start: str,
        quotes: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return service.init_account(initial_cash, live_start, quotes)

    @server.tool(
        name="get_corporate_actions",
        description=(
            "检测 ex_date（缺省当日）的复权事件（现金分红 / 份额拆分，§3.5），"
            "并返回账本当前持仓只读快照供人工与券商核对；纯读，不改动账本。"
        ),
    )
    def get_corporate_actions(ex_date: Optional[str] = None) -> Dict[str, Any]:
        return service.get_corporate_actions(ex_date)

    @server.tool(
        name="is_trading_day",
        description=(
            "判定 date（缺省当日，YYYY-MM-DD）是否为交易日，并返回 today/next_trading_day/"
            "prev_trading_day；纯读日历缓存，供定时任务在盘前自我门控（非交易日直接跳过）。"
        ),
    )
    def is_trading_day(date: Optional[str] = None) -> Dict[str, Any]:
        return service.is_trading_day(date)

    logger.info(
        "MCP 服务已注册工具: get_target_weights, get_portfolio, "
        "compute_rebalance, update_positions, init_account, get_corporate_actions, "
        "is_trading_day"
    )
    return server


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("MCP_LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    transport = os.environ.get("MCP_TRANSPORT", "sse").strip().lower()
    host = os.environ.get("MCP_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.environ.get("MCP_PORT", "8000") or 8000)

    config = LiveConfig.from_env()
    if not config.worker_configured:
        logger.warning(
            "未配置 CF_WORKER_BASE_URL / CF_WORKER_AUTH_TOKEN，"
            "工具将返回 LEDGER_* 失败；run_id=%s",
            config.run_id,
        )

    server = create_server(config)
    if transport == "stdio":
        server.run("stdio")
    elif transport == "streamable-http":
        logger.info("启动 streamable-http: http://%s:%d/mcp", host, port)
        server.run("streamable-http", host=host, port=port)
    else:
        logger.info("启动 SSE: http://%s:%d/sse", host, port)
        server.run("sse", host=host, port=port)


if __name__ == "__main__":
    main()
