"""Hermes 日流程编排（§4 时序 / §12.5 重试 / §12.8 通知 / §4 ⑥⑦ 回报闭环）。

日流程（§4）：

    ① get_corporate_actions  → 复权事件提醒（模板⑤，有事件才推送）
    ② get_target_weights     → 目标权重（与回测同口径）
    ③ get_portfolio          → 账本现金 + 持仓
    ④ compute_rebalance      → 是否调仓 + 买卖计划
    ⑤ 推送「是否调仓 + 各标的买卖数量」（模板①/②，失败用③）

用户回报闭环（下单后）：

    ⑥ 写前回显（``get_portfolio``）→ 用户确认
    ⑦ ``update_positions`` 回填真实数量与现金

**不重算任何策略口径**：全部数值来自 MCP 工具的结构化返回。
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from hermes.config import RetryPolicy
from hermes.dingtalk import PushError, TextSender
from hermes.gateway import ToolGateway, call_with_retry
from hermes.messages import (
    render_corporate_reminder,
    render_echo,
    render_failure,
    render_rebalance,
    render_report_ok,
    render_write_failure,
)

logger = logging.getLogger("hermes.orchestrator")


def _as_arguments(quotes: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """``quotes`` 缺省时**不传该参数**（传空对象会被视为「全部标的取价失败」）。"""
    return {} if quotes is None else {"quotes": dict(quotes)}


class HermesOrchestrator:
    """把 MCP 工具串成日流程，并负责通知与回报闭环。"""

    def __init__(
        self,
        gateway: ToolGateway,
        sender: TextSender,
        *,
        policy: Optional[RetryPolicy] = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.gateway = gateway
        self.sender = sender
        self.policy = policy or RetryPolicy()
        self.sleep = sleep

    # ---------- 内部 ----------
    def _call(self, name: str, arguments: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        return call_with_retry(
            self.gateway, name, arguments, policy=self.policy, sleep=self.sleep
        )

    def _push(self, text: str) -> Dict[str, Any]:
        """推送并记录结果；推送失败不得中断流程（不阻断用户知情）。"""
        try:
            self.sender.send(text)
        except PushError as exc:
            logger.error("推送失败: %s", exc)
            return {"ok": False, "text": text, "error": str(exc)}
        return {"ok": True, "text": text, "error": None}

    # ---------- 日流程（§4 ①–⑤） ----------
    def check_corporate_actions(self, *, ex_date: Optional[str] = None) -> Dict[str, Any]:
        """① 复权事件检测 + 提醒推送（模板⑤）；无事件不推送，失败不阻断（§3.5.4）。"""
        arguments = {} if ex_date is None else {"ex_date": ex_date}
        result = self._call("get_corporate_actions", arguments)
        messages: List[Dict[str, Any]] = []
        if result.get("ok"):
            reminder = render_corporate_reminder(dict(result.get("data") or {}))
            if reminder:
                messages.append(self._push(reminder))
        else:
            logger.warning(
                "复权事件检测失败（不阻断调仓）: %s",
                (result.get("error") or {}).get("code"),
            )
        return {"ok": bool(result.get("ok")), "result": result, "messages": messages}

    def run_daily_flow(
        self,
        *,
        quotes: Optional[Mapping[str, Any]] = None,
        at: Optional[datetime] = None,
        ex_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        """执行一次交易日全流程，返回各步骤结果与已推送的通知文本。"""
        steps: Dict[str, Any] = {}
        messages: List[Dict[str, Any]] = []

        # ① 复权事件检测（不阻断后续步骤，§3.5.4）
        corporate = self.check_corporate_actions(ex_date=ex_date)
        steps["corporate_actions"] = corporate["result"]
        messages.extend(corporate["messages"])

        # ② 目标权重
        weights = self._call("get_target_weights", {})
        steps["target_weights"] = weights
        if not weights.get("ok"):
            messages.append(self._push(render_failure("目标权重计算失败", weights)))
            return {"ok": False, "steps": steps, "messages": messages}

        # ③ 账本
        portfolio = self._call("get_portfolio", {})
        steps["portfolio"] = portfolio
        if not portfolio.get("ok"):
            messages.append(self._push(render_failure("读取账本失败", portfolio)))
            return {"ok": False, "steps": steps, "messages": messages}

        # ④ 调仓计划
        plan = self._call("compute_rebalance", _as_arguments(quotes))
        steps["rebalance"] = plan
        if not plan.get("ok"):
            messages.append(
                self._push(render_failure("调仓计算失败，未产生任何交易建议", plan))
            )
            return {"ok": False, "steps": steps, "messages": messages}

        # ⑤ 调仓提示（模板①/②）
        messages.append(self._push(render_rebalance(plan, at=at)))
        return {"ok": True, "steps": steps, "messages": messages}

    # ---------- 用户回报闭环（§4 ⑥⑦） ----------
    def report_positions(
        self,
        updates: Sequence[Mapping[str, Any]],
        *,
        note: Optional[str] = None,
        edit_id: Optional[str] = None,
        confirmed: bool = False,
    ) -> Dict[str, Any]:
        """写前回显 → 用户确认 → 回填账本。

        ``confirmed=False``（默认）只回显当前值并等待用户确认，**不写入任何数据**；
        用户确认后再以 ``confirmed=True`` 调用完成 ``update_positions``（§10.4 / §12.7）。
        """
        updates = [dict(u) for u in updates]
        portfolio = self._call("get_portfolio", {})
        if not portfolio.get("ok"):
            text = render_failure("读取当前持仓失败，未做任何写入", portfolio)
            self._push(text)
            return {"ok": False, "status": "failed", "message": text, "portfolio": portfolio}

        echo = render_echo(portfolio, updates)
        if not confirmed:
            self._push(echo)
            return {
                "ok": True,
                "status": "awaiting_confirmation",
                "message": echo,
                "portfolio": portfolio,
            }

        arguments: Dict[str, Any] = {"updates": updates}
        if note:
            arguments["note"] = note
        if edit_id:
            arguments["edit_id"] = edit_id
        result = self._call("update_positions", arguments)

        text = render_report_ok(result) if result.get("ok") else render_write_failure(result)
        self._push(text)
        return {
            "ok": bool(result.get("ok")),
            "status": str(result.get("status", "failed")),
            "message": text,
            "result": result,
            "echo": echo,
        }
