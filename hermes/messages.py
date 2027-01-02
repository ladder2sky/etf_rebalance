"""Hermes 通知模板渲染（§12.8 模板①–⑤）。

纯函数：输入工具的结构化返回，输出**可直接推送的文本**，便于单测与复用。
模板编号与设计文档 §12.8 一一对应：

① 成功 / ② 部分成功（降级）/ ③ 失败 / ④ 写库失败 / ⑤ 复权事件提醒。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Sequence

CASH = "CASH"


def short_code(code: Any) -> str:
    """聚宽代码 → 6 位代码（通知里更易读）。"""
    return str(code).split(".")[0]


def _pct(value: Any) -> str:
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return str(value)


def _stamp(at: Optional[datetime] = None) -> str:
    moment = at or datetime.now()
    return f"（{moment:%Y-%m-%d %H:%M}，按当时实时价）"


def _orders(label: str, orders: Sequence[Mapping[str, Any]]) -> list:
    if not orders:
        return [f"{label}：无"]
    if len(orders) == 1:
        order = orders[0]
        return [
            f"{label}：{short_code(order.get('code'))} {order.get('quantity')} 股 "
            f"≈ {order.get('est_amount')} 元"
        ]
    lines = [f"{label}："]
    lines.extend(
        f"- {short_code(o.get('code'))} {o.get('quantity')} 股 ≈ {o.get('est_amount')} 元"
        for o in orders
    )
    return lines


def render_rebalance(plan_result: Mapping[str, Any], *, at: Optional[datetime] = None) -> str:
    """§12.8 模板①（成功）/ ②（部分成功或降级）。"""
    data: Dict[str, Any] = dict(plan_result.get("data") or {})
    warnings = list(plan_result.get("warnings") or [])
    when = _stamp(at)

    lines = [
        f"⚠️ 调仓提示（含风险，请人工复核）{when}"
        if warnings
        else f"✅ 调仓提示{when}",
        f"触发：{'是' if data.get('triggered') else '否'} ｜ "
        f"最大偏离 {_pct(data.get('max_deviation'))}（阈值 {_pct(data.get('threshold'))}）",
    ]
    for warning in warnings:
        lines.append(f"⚠️ {warning.get('message', '')}（code: {warning.get('code', '')}）")

    if not data.get("triggered"):
        lines.append("本次未触发调仓，无需操作。")
        return "\n".join(lines)

    lines.extend(_orders("卖出", data.get("sell_orders") or []))
    lines.extend(_orders("买入", data.get("buy_orders") or []))
    lines.append(f"预估可用现金：{data.get('est_available_cash', '')} 元（已含卖出预估）")
    return "\n".join(lines)


def render_failure(title: str, result: Mapping[str, Any]) -> str:
    """§12.8 模板③：失败通知（原因 + 建议）。"""
    error = dict(result.get("error") or {})
    return "\n".join([
        f"❌ {title}",
        f"原因：{error.get('message', '')}（code: {error.get('code', '')}）",
        f"建议：{error.get('hint') or '稍后重试'}",
    ])


def render_write_failure(result: Mapping[str, Any]) -> str:
    """§12.8 模板④：写库失败——必须明确「数据库未变更」（§12.7）。"""
    error = dict(result.get("error") or {})
    return "\n".join([
        "❌ 持仓更新失败，数据库未变更，请重报或重试",
        f"原因：{error.get('message', '')}（code: {error.get('code', '')}）",
    ])


def _position_line(positions: Sequence[Mapping[str, Any]]) -> str:
    parts = []
    for pos in positions:
        code = pos.get("code")
        if code == CASH:
            parts.append(f"- CASH  {pos.get('quantity')}")
        else:
            parts.append(f"- {code}  {pos.get('quantity')} 份")
    return "    ".join(parts)


def render_corporate_reminder(data: Mapping[str, Any]) -> Optional[str]:
    """§12.8 模板⑤：复权事件提醒；无事件时返回 ``None``（不推送）。"""
    items = list(data.get("items") or [])
    if not items:
        return None

    quantities = {
        str(p.get("code")): p.get("quantity") for p in data.get("positions") or []
    }
    lines = [
        f"⚠️ 复权事件提醒（{data.get('as_of', '')}，需人工核对）",
        "【检测到的事件】",
    ]
    for item in items:
        code = str(item.get("code", ""))
        if item.get("kind") == "dividend":
            per_share = float(item.get("cash_per_share") or 0.0)
            qty = int(item.get("expected_qty") or 0)
            cash = per_share * qty
            lines.append(
                f"- {code} 现金分红 每份={per_share:.4f}："
                f"按持仓 {qty} 份派现 {cash:.2f} 元（现金 +{cash:.2f}）"
            )
        else:
            ratio = float(item.get("ratio") or 0.0)
            held = quantities.get(code)
            before = f"{int(held)} → " if isinstance(held, int) else ""
            lines.append(
                f"- {code} 份额拆分 比例={ratio:.4f}："
                f"份额 {before}{int(item.get('expected_qty') or 0)} 份"
            )

    lines.append("【账本当前持仓（请与券商实际持仓逐项核对）】")
    lines.append(_position_line(data.get("positions") or []))
    if data.get("note"):
        lines.append(str(data["note"]))
    lines.append("若未核对，本次调仓结果可能偏差（code: CORPORATE_ACTION_UNCONFIRMED）。")
    return "\n".join(lines)


def _before_map(portfolio: Mapping[str, Any]) -> Dict[str, Any]:
    """账本当前值（写前回显用）：证券取持仓数量，``CASH`` 取账户现金。"""
    before: Dict[str, Any] = {CASH: portfolio.get("cash", "")}
    for pos in portfolio.get("positions") or []:
        before[str(pos.get("code"))] = pos.get("quantity")
    return before


def render_echo(portfolio_result: Mapping[str, Any], updates: Sequence[Mapping[str, Any]]) -> str:
    """写前回显（§4 ⑥ / §10.4）：先展示「当前值 → 新值」，用户确认后才写入。"""
    before = _before_map(dict(portfolio_result.get("data") or {}))
    lines = ["📝 持仓更新确认（请核对后确认，确认前不会写入账本）"]
    for update in updates:
        code = str(update.get("code"))
        old = before.get(code, 0)
        lines.append(f"- {code}：{old} → {update.get('quantity')}")
    lines.append("确认无误请回复「确认」；如有出入请直接给出正确数量。")
    return "\n".join(lines)


def render_report_ok(result: Mapping[str, Any]) -> str:
    """写前回显通过后的写入成功通知（§12.7 幂等）。"""
    data: Dict[str, Any] = dict(result.get("data") or {})
    if str(data.get("status")) == "duplicate" or data.get("applied") is False:
        return "✅ 该笔持仓更新此前已提交（幂等，未重复写入）。"

    lines = [f"✅ 账本已更新（version {data.get('version', '')}）"]
    before = dict(data.get("before") or {})
    after = dict(data.get("after") or {})
    for code, value in after.items():
        lines.append(f"- {code}：{before.get(code, 0)} → {value}")
    lines.append("如需对账请再次查询持仓（get_portfolio）。")
    return "\n".join(lines)
