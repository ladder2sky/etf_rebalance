"""MCP 工具调用通道 + 重试（§12.5 第 2 层）。

- :class:`MCPSSEGateway`：经 **SSE/HTTP** 远程调用 MCP 工具（§13 决策 #13），返回 §12.2 结构化结果；
- :func:`call_with_retry`：对 ``error.retryable`` 为真的失败重试（间隔 30s / 60s / 120s），
  不可重试错误直接返回，由编排层升级为人工通知（§12.4 / §12.5）。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable, Dict, Mapping, Optional, Protocol

from mcp.client.session import ClientSession
from mcp.client.sse import sse_client

from hermes.config import RetryPolicy

#: 传输层失败的统一错误码（不属于 §12.3 业务错误码，视为可重试）。
TRANSPORT_ERROR = "MCP_UNREACHABLE"


class ToolCallError(RuntimeError):
    """MCP 传输层调用失败（连接 / 协议 / 反序列化）。"""


class ToolGateway(Protocol):
    """工具调用通道（测试可注入内存实现）。"""

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        """调用工具并返回 §12.2 结构化结果字典。"""
        ...


def _parse_result(result: Any) -> Dict[str, Any]:
    """把 MCP ``CallToolResult`` 解析为结构化结果字典。"""
    if getattr(result, "isError", False):
        raise ToolCallError(f"工具返回错误: {_first_text(result)}")
    text = _first_text(result)
    if not text:
        raise ToolCallError("工具返回内容为空")
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ToolCallError(f"工具返回不是 JSON: {text[:200]}") from exc
    if not isinstance(payload, dict):
        raise ToolCallError(f"工具返回结构非法: {type(payload).__name__}")
    return payload


def _first_text(result: Any) -> str:
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if isinstance(text, str):
            return text
    return ""


class MCPSSEGateway:
    """经 SSE 调用远端 MCP 服务（每次调用建连，实现简单且与 SSE 语义一致）。"""

    def __init__(self, url: str, *, timeout_seconds: float = 30.0) -> None:
        self.url = url
        self.timeout_seconds = float(timeout_seconds)

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        return asyncio.run(self._call_tool(name, dict(arguments)))

    async def _call_tool(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        try:
            async with sse_client(
                self.url,
                timeout=self.timeout_seconds,
                sse_read_timeout=self.timeout_seconds,
            ) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    result = await session.call_tool(name, arguments)
        except ToolCallError:
            raise
        except Exception as exc:  # noqa: BLE001 - 连接/超时/协议错误统一包装
            raise ToolCallError(f"调用 {name} 失败: {exc}") from exc
        return _parse_result(result)


def _transport_failure(name: str, exc: Exception) -> Dict[str, Any]:
    return {
        "ok": False,
        "status": "failed",
        "tool": name,
        "as_of": "",
        "error": {
            "code": TRANSPORT_ERROR,
            "category": "internal",
            "message": f"MCP 调用失败: {exc}",
            "retryable": True,
            "affected": [],
            "hint": "检查 MCP 服务是否在线、SSE 地址与网络连通性",
        },
    }


def call_with_retry(
    gateway: ToolGateway,
    name: str,
    arguments: Optional[Mapping[str, Any]] = None,
    *,
    policy: Optional[RetryPolicy] = None,
    sleep: Callable[[float], None] = time.sleep,
    on_retry: Optional[Callable[[int, float, Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """调用工具；``retryable`` 失败按 §12.5 重试，最终仍失败则原样返回失败结构。"""
    policy = policy or RetryPolicy()
    args = dict(arguments or {})
    result: Dict[str, Any] = {}
    for attempt in range(policy.attempts + 1):
        try:
            result = gateway.call_tool(name, args)
        except ToolCallError as exc:
            result = _transport_failure(name, exc)

        if result.get("ok"):
            return result
        error = result.get("error") or {}
        if not error.get("retryable") or attempt >= policy.attempts:
            return result

        delay = policy.delay_for(attempt)
        if on_retry is not None:
            on_retry(attempt, delay, result)
        sleep(delay)
    return result
