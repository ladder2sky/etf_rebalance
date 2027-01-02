"""实盘 MCP 服务（规划书 §10 / §14 P3–P4）。

- :mod:`mcp_server.config`：实盘配置（run_id / Worker 地址 / 缓存目录 / 策略口径）；
- :mod:`mcp_server.service`：工具核心逻辑（结构化返回，永不抛异常穿透）；
- :mod:`mcp_server.server`：MCP 传输层（SSE / Streamable HTTP），注册工具。

部署：MCP 服务运行于 VPS，Hermes 通过 SSE/HTTP 远程调用；账本读写统一经
Cloudflare Worker（D1）完成。
"""

from __future__ import annotations

__all__ = ["config", "service", "server"]
