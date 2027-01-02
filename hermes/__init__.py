"""Hermes 编排层（规划书 §2.1 / §4 / §12.5 / §12.8）。

Hermes 只做**编排与通知**，不重算策略口径：

1. 按 §4 顺序调用 MCP 工具（复权检测 → 目标权重 → 持仓 → 调仓计划）；
2. 按 §12.8 模板渲染通知并经**钉钉**推送（§13 决策 #17）；
3. 按 §12.5 对 ``retryable`` 错误重试（30s / 60s / 120s，至多 3 次）；
4. 用户回报闭环：写前回显（``get_portfolio``）→ 用户确认 → ``update_positions``（§4 ⑥⑦）。
"""

from hermes.config import HermesConfig, RetryPolicy
from hermes.dingtalk import ConsoleSender, DingTalkSender, PushError, build_sender
from hermes.gateway import MCPSSEGateway, ToolCallError, ToolGateway, call_with_retry
from hermes.orchestrator import HermesOrchestrator

__all__ = [
    "ConsoleSender",
    "DingTalkSender",
    "HermesConfig",
    "HermesOrchestrator",
    "MCPSSEGateway",
    "PushError",
    "RetryPolicy",
    "ToolCallError",
    "ToolGateway",
    "build_sender",
    "call_with_retry",
]
