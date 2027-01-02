"""P5 Hermes 编排与通知单元测试（离线，全部外部依赖均为内存替身）。

覆盖规划书 §14 P5 验收「Hermes 编排 + 消息推送（含复权事件提醒）+ 用户回报闭环」：

- 通知模板①–⑤（§12.8）逐条渲染；
- 重试策略（§12.5 第二层：可重试错误 30s/60s/120s，至多 3 次；不可重试直接返回）；
- 日流程编排顺序（§4 ①–⑤）与失败通知；
- 回报闭环：写前回显（不写入）→ 确认后 ``update_positions`` → 写失败通知（模板④）。

**纸面演练**：全程不联网、不写账本（网关与推送均为替身）。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

import pytest

from hermes.config import HermesConfig, RetryPolicy
from hermes.dingtalk import ConsoleSender, DingTalkSender, PushError, build_sender
from hermes.gateway import ToolCallError, call_with_retry
from hermes.messages import (
    render_corporate_reminder,
    render_echo,
    render_failure,
    render_rebalance,
    render_report_ok,
    render_write_failure,
)
from hermes.orchestrator import _as_arguments, HermesOrchestrator

AT = datetime(2027, 1, 5, 10, 15)


# ============================ 替身 ============================
def ok(tool: str, data: Mapping[str, Any], warnings: Optional[List[dict]] = None) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "ok": True, "status": "degraded" if warnings else "success",
        "tool": tool, "as_of": "2027-01-05T10:15:00+08:00", "data": dict(data),
    }
    if warnings:
        out["warnings"] = list(warnings)
    return out


def fail(
    code: str, *, retryable: bool, message: str = "boom", hint: str = "稍后重试",
    category: str = "ledger_read",
) -> Dict[str, Any]:
    return {
        "ok": False, "status": "failed", "tool": "x", "as_of": "",
        "error": {"code": code, "category": category, "message": message,
                  "retryable": retryable, "affected": [], "hint": hint},
    }


class FakeGateway:
    """内存网关：按工具名返回预设结果；``responses`` 可为可调用对象以模拟序列。"""

    def __init__(self, responses: Mapping[str, Any]) -> None:
        self.responses = dict(responses)
        self.calls: List[tuple] = []

    def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        self.calls.append((name, dict(arguments)))
        value = self.responses.get(name)
        if value is None:
            raise ToolCallError(f"未预设工具 {name}")
        return value(name, arguments) if callable(value) else dict(value)

    def names(self) -> List[str]:
        return [name for name, _ in self.calls]


class FakeSender:
    def __init__(self) -> None:
        self.sent: List[str] = []

    def send(self, text: str) -> Dict[str, Any]:
        self.sent.append(text)
        return {"errcode": 0, "errmsg": "ok"}


class RecordingSleep:
    def __init__(self) -> None:
        self.delays: List[float] = []

    def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


# ============================ 模板①/②：调仓提示 ============================
def _plan_data(**overrides: Any) -> Dict[str, Any]:
    data = {
        "as_of": "2027-01-05T10:15:00+08:00",
        "cov_source": "dynamic",
        "weights": {"511260.XSHG": 0.2},
        "total_value": "200000.00",
        "cash": "10000.00",
        "max_deviation": "0.0612",
        "threshold": "0.05",
        "triggered": True,
        "est_available_cash": "10000.00",
        "buy_factor": "0.500000",
        "sell_orders": [
            {"code": "159915.XSHE", "side": "SELL", "quantity": 400,
             "price": "2.0300", "est_amount": "812.00"},
        ],
        "buy_orders": [
            {"code": "518880.XSHG", "side": "BUY", "quantity": 300,
             "price": "6.7300", "est_amount": "2019.00"},
        ],
    }
    data.update(overrides)
    return data


def test_render_rebalance_success_template():
    text = render_rebalance(ok("compute_rebalance", _plan_data()), at=AT)
    lines = text.splitlines()
    assert lines[0] == "✅ 调仓提示（2027-01-05 10:15，按当时实时价）"
    assert lines[1] == "触发：是 ｜ 最大偏离 6.1%（阈值 5.0%）"
    assert lines[2] == "卖出：159915 400 股 ≈ 812.00 元"
    assert lines[3] == "买入：518880 300 股 ≈ 2019.00 元"
    assert lines[4] == "预估可用现金：10000.00 元（已含卖出预估）"
    assert "⚠️" not in text


def test_render_rebalance_partial_success_marks_warnings():
    """§12.6：取价失败标 warning，通知必须醒目标注（模板②）。"""
    warnings = [{"code": "QUOTE_PARTIAL", "message": "159915.XSHE 取价失败，本次已跳过这些标的",
                 "affected": ["159915.XSHE"]}]
    data = _plan_data(sell_orders=[])
    text = render_rebalance(ok("compute_rebalance", data, warnings), at=AT)
    lines = text.splitlines()
    assert lines[0] == "⚠️ 调仓提示（含风险，请人工复核）（2027-01-05 10:15，按当时实时价）"
    assert lines[2] == "⚠️ 159915.XSHE 取价失败，本次已跳过这些标的（code: QUOTE_PARTIAL）"
    assert "卖出：无" in lines


def test_render_rebalance_multiple_orders_and_not_triggered():
    data = _plan_data(sell_orders=[
        {"code": "159915.XSHE", "side": "SELL", "quantity": 400, "price": "2.0300", "est_amount": "812.00"},
        {"code": "162719.XSHE", "side": "SELL", "quantity": 100, "price": "1.1000", "est_amount": "110.00"},
    ])
    text = render_rebalance(ok("compute_rebalance", data), at=AT)
    assert "卖出：\n- 159915 400 股 ≈ 812.00 元\n- 162719 100 股 ≈ 110.00 元" in text

    idle = render_rebalance(
        ok("compute_rebalance", _plan_data(triggered=False, sell_orders=[], buy_orders=[])), at=AT
    )
    assert "触发：否 ｜ 最大偏离 6.1%（阈值 5.0%）" in idle
    assert "本次未触发调仓，无需操作。" in idle
    assert "卖出" not in idle


# ============================ 模板③/④：失败 ============================
def test_render_failure_and_write_failure_templates():
    failure = fail("LEDGER_UNREACHABLE", retryable=True, message="账户不可达: 超时",
                   hint="稍后重试；若持续失败请检查 VPS 出网")
    text = render_failure("调仓计算失败，未产生任何交易建议", failure)
    assert text.splitlines() == [
        "❌ 调仓计算失败，未产生任何交易建议",
        "原因：账户不可达: 超时（code: LEDGER_UNREACHABLE）",
        "建议：稍后重试；若持续失败请检查 VPS 出网",
    ]

    written = render_write_failure(
        fail("LEDGER_WRITE_FAILED", retryable=True, message="写入超时",
             category="ledger_write")
    )
    assert written.splitlines() == [
        "❌ 持仓更新失败，数据库未变更，请重报或重试",
        "原因：写入超时（code: LEDGER_WRITE_FAILED）",
    ]


# ============================ 模板⑤：复权事件提醒 ============================
def _corporate_data() -> Dict[str, Any]:
    return {
        "as_of": "2027-01-06",
        "items": [
            {"code": "518880.XSHG", "kind": "dividend", "cash_per_share": "0.0500",
             "expected_qty": 300},
            {"code": "159941.XSHE", "kind": "split", "ratio": "1.5000",
             "expected_qty": 1500},
        ],
        "positions": [
            {"code": "159941.XSHE", "quantity": 1000, "sellable": 1000, "cost_price": "1.2340"},
            {"code": "511260.XSHG", "quantity": 1900, "sellable": 1900, "cost_price": "10.5200"},
            {"code": "CASH", "quantity": "5000.00"},
        ],
        "note": "请核对账本持仓与券商实际持仓是否一致；若份额不一致，可能发生了未识别的拆分，"
                "请用 update_positions 回填（含 CASH）。",
    }


def test_render_corporate_reminder_template():
    text = render_corporate_reminder(_corporate_data())
    assert text is not None
    lines = text.splitlines()
    assert lines[0] == "⚠️ 复权事件提醒（2027-01-06，需人工核对）"
    assert lines[1] == "【检测到的事件】"
    assert lines[2] == "- 518880.XSHG 现金分红 每份=0.0500：按持仓 300 份派现 15.00 元（现金 +15.00）"
    assert lines[3] == "- 159941.XSHE 份额拆分 比例=1.5000：份额 1000 → 1500 份"
    assert lines[4] == "【账本当前持仓（请与券商实际持仓逐项核对）】"
    assert lines[5] == (
        "- 159941.XSHE  1000 份    - 511260.XSHG  1900 份    - CASH  5000.00"
    )
    assert lines[-1] == "若未核对，本次调仓结果可能偏差（code: CORPORATE_ACTION_UNCONFIRMED）。"


def test_render_corporate_reminder_returns_none_without_events():
    assert render_corporate_reminder({"as_of": "2027-01-06", "items": [], "positions": []}) is None


# ============================ 写前回显与写入结果 ============================
def _portfolio_result(**overrides: Any) -> Dict[str, Any]:
    data = {
        "run_id": "live", "cash": "52110.00", "total_value": "100000.00",
        "nav": "1", "version": 12,
        "positions": [{"code": "159915.XSHE", "name": "创业板ETF", "quantity": 1100,
                       "sellable": 1100, "cost_price": "2.1203", "valuation_price": "2.0110"}],
    }
    data.update(overrides)
    return ok("get_portfolio", data)


def test_render_echo_shows_before_and_after():
    text = render_echo(_portfolio_result(), [
        {"code": "159915.XSHE", "quantity": 1500},
        {"code": "CASH", "quantity": "52310.00"},
    ])
    assert text.splitlines()[:3] == [
        "📝 持仓更新确认（请核对后确认，确认前不会写入账本）",
        "- 159915.XSHE：1100 → 1500",
        "- CASH：52110.00 → 52310.00",
    ]


def test_render_report_ok_and_duplicate():
    result = ok("update_positions", {
        "run_id": "live", "status": "ok", "applied": True, "edit_id": "e1", "version": 13,
        "before": {"159915.XSHE": 1100, "CASH": "52110.00"},
        "after": {"159915.XSHE": 1500, "CASH": "52310.00"},
    })
    text = render_report_ok(result)
    assert text.splitlines()[:3] == [
        "✅ 账本已更新（version 13）",
        "- 159915.XSHE：1100 → 1500",
        "- CASH：52110.00 → 52310.00",
    ]

    duplicate = render_report_ok(ok("update_positions", {
        "status": "duplicate", "applied": False, "version": 13,
    }))
    assert duplicate == "✅ 该笔持仓更新此前已提交（幂等，未重复写入）。"


# ============================ 重试策略（§12.5） ============================
def test_call_with_retry_retries_retryable_until_success():
    attempts = {"n": 0}

    def flaky(name: str, arguments: Mapping[str, Any]) -> Dict[str, Any]:
        attempts["n"] += 1
        if attempts["n"] < 3:
            return fail("LEDGER_UNREACHABLE", retryable=True)
        return ok(name, {"cash": "1.00"})

    gateway = FakeGateway({"get_portfolio": flaky})
    sleep = RecordingSleep()
    result = call_with_retry(gateway, "get_portfolio", {}, sleep=sleep)

    assert result["ok"] is True
    assert attempts["n"] == 3
    assert sleep.delays == [30.0, 60.0]  # §12.5：30s / 60s / 120s


def test_call_with_retry_stops_on_non_retryable():
    gateway = FakeGateway({"update_positions": fail("LEDGER_WRITE_REJECTED", retryable=False)})
    sleep = RecordingSleep()
    result = call_with_retry(gateway, "update_positions", {}, sleep=sleep)

    assert result["ok"] is False
    assert result["error"]["code"] == "LEDGER_WRITE_REJECTED"
    assert sleep.delays == [] and len(gateway.calls) == 1


def test_call_with_retry_exhausts_attempts():
    gateway = FakeGateway({"get_portfolio": fail("LEDGER_UNREACHABLE", retryable=True)})
    sleep = RecordingSleep()
    result = call_with_retry(gateway, "get_portfolio", {}, sleep=sleep)

    assert result["ok"] is False
    assert len(gateway.calls) == 4  # 首次 + 3 次重试
    assert sleep.delays == [30.0, 60.0, 120.0]


def test_call_with_retry_treats_transport_error_as_retryable():
    class BrokenGateway:
        def __init__(self) -> None:
            self.n = 0

        def call_tool(self, name: str, arguments: Mapping[str, Any]) -> Dict[str, Any]:
            self.n += 1
            if self.n == 1:
                raise ToolCallError("连接被拒绝")
            return ok(name, {"cash": "1.00"})

    gateway = BrokenGateway()
    result = call_with_retry(gateway, "get_portfolio", {}, sleep=RecordingSleep())

    assert result["ok"] is True and gateway.n == 2


def test_call_with_retry_custom_policy():
    gateway = FakeGateway({"get_portfolio": fail("LEDGER_UNREACHABLE", retryable=True)})
    sleep = RecordingSleep()
    call_with_retry(
        gateway, "get_portfolio", {},
        policy=RetryPolicy(attempts=1, delays=(5.0,)), sleep=sleep,
    )
    assert sleep.delays == [5.0] and len(gateway.calls) == 2


# ============================ 日流程编排（§4 ①–⑤） ============================
def _gateway_for_daily(corporate_items: Optional[List[dict]] = None,
                       plan: Optional[Dict[str, Any]] = None) -> FakeGateway:
    return FakeGateway({
        "get_corporate_actions": ok("get_corporate_actions", {
            "as_of": "2027-01-06", "items": corporate_items or [], "positions": [], "note": "",
        }),
        "get_target_weights": ok("get_target_weights", {
            "as_of": "2027-01-05", "weights": {"511260.XSHG": 0.2}, "bond": "511260.XSHG",
            "bond_weight": 0.2, "cov_source": "dynamic", "updated": False, "day_count": 41,
        }),
        "get_portfolio": _portfolio_result(),
        "compute_rebalance": plan or ok("compute_rebalance", _plan_data()),
    })


def test_run_daily_flow_order_and_pushes_rebalance_message():
    gateway = _gateway_for_daily()
    sender = FakeSender()

    result = HermesOrchestrator(gateway, sender, sleep=RecordingSleep()).run_daily_flow(at=AT)

    assert result["ok"] is True
    assert gateway.names() == [
        "get_corporate_actions", "get_target_weights", "get_portfolio", "compute_rebalance",
    ]
    # quotes 缺省 → 不传该参数（传空对象会被 MCP 视为「全部取价失败」）
    assert gateway.calls[3] == ("compute_rebalance", {})
    assert len(sender.sent) == 1
    assert sender.sent[0].startswith("✅ 调仓提示（2027-01-05 10:15")


def test_run_daily_flow_pushes_corporate_reminder_before_rebalance():
    gateway = _gateway_for_daily(corporate_items=_corporate_data()["items"])
    sender = FakeSender()

    result = HermesOrchestrator(gateway, sender, sleep=RecordingSleep()).run_daily_flow(at=AT)

    assert result["ok"] is True
    assert len(sender.sent) == 2
    assert sender.sent[0].startswith("⚠️ 复权事件提醒（2027-01-06，需人工核对）")
    assert sender.sent[1].startswith("✅ 调仓提示")


def test_run_daily_flow_passes_quotes_when_provided():
    gateway = _gateway_for_daily()
    HermesOrchestrator(gateway, FakeSender(), sleep=RecordingSleep()).run_daily_flow(
        quotes={"159915.XSHE": 2.03}, at=AT
    )
    assert gateway.calls[3] == ("compute_rebalance", {"quotes": {"159915.XSHE": 2.03}})


def test_run_daily_flow_stops_and_notifies_on_rebalance_failure():
    gateway = _gateway_for_daily(
        plan=fail("QUOTE_ALL_UNAVAILABLE", retryable=False, category="quote",
                  message="全部标的实时价获取失败", hint="检查出网与行情源")
    )
    sender = FakeSender()

    result = HermesOrchestrator(gateway, sender, sleep=RecordingSleep()).run_daily_flow(at=AT)

    assert result["ok"] is False
    assert len(sender.sent) == 1 and sender.sent[0].startswith("❌ 调仓计算失败，未产生任何交易建议")
    assert "code: QUOTE_ALL_UNAVAILABLE" in sender.sent[0]


def test_run_daily_flow_corporate_failure_does_not_block():
    """§3.5.4：复权检测失败不阻断调仓。"""
    gateway = _gateway_for_daily()
    gateway.responses["get_corporate_actions"] = fail("HISTORY_UNAVAILABLE", retryable=False)
    sender = FakeSender()

    result = HermesOrchestrator(gateway, sender, sleep=RecordingSleep()).run_daily_flow(at=AT)

    assert result["ok"] is True
    assert len(sender.sent) == 1 and sender.sent[0].startswith("✅ 调仓提示")


# ============================ 回报闭环（§4 ⑥⑦） ============================
def _report_gateway(update: Dict[str, Any]) -> FakeGateway:
    return FakeGateway({"get_portfolio": _portfolio_result(), "update_positions": update})


def test_report_positions_echoes_first_without_writing():
    gateway = _report_gateway(ok("update_positions", {}))
    sender = FakeSender()
    orchestrator = HermesOrchestrator(gateway, sender, sleep=RecordingSleep())

    result = orchestrator.report_positions([{"code": "159915.XSHE", "quantity": 1500}])

    assert result["status"] == "awaiting_confirmation"
    assert gateway.names() == ["get_portfolio"]  # 未经确认绝不写入
    assert sender.sent[0].startswith("📝 持仓更新确认")


def test_report_positions_writes_after_confirmation():
    gateway = _report_gateway(ok("update_positions", {
        "run_id": "live", "status": "ok", "applied": True, "edit_id": "e1", "version": 13,
        "before": {"159915.XSHE": 1100, "CASH": "52110.00"},
        "after": {"159915.XSHE": 1500, "CASH": "52310.00"},
    }))
    sender = FakeSender()

    result = HermesOrchestrator(gateway, sender, sleep=RecordingSleep()).report_positions(
        [{"code": "159915.XSHE", "quantity": 1500}, {"code": "CASH", "quantity": "52310.00"}],
        note="1月5日成交回填", edit_id="e1", confirmed=True,
    )

    assert result["ok"] is True
    assert gateway.calls[-1] == ("update_positions", {
        "updates": [{"code": "159915.XSHE", "quantity": 1500},
                    {"code": "CASH", "quantity": "52310.00"}],
        "note": "1月5日成交回填", "edit_id": "e1",
    })
    assert sender.sent[0].startswith("✅ 账本已更新（version 13）")


def test_report_positions_write_failure_uses_write_template():
    gateway = _report_gateway(fail("LEDGER_WRITE_FAILED", retryable=True, category="ledger_write",
                                   message="Worker 写入超时"))
    sender = FakeSender()

    result = HermesOrchestrator(gateway, sender, sleep=RecordingSleep()).report_positions(
        [{"code": "159915.XSHE", "quantity": 1500}], confirmed=True
    )

    assert result["ok"] is False
    assert sender.sent[0].splitlines() == [
        "❌ 持仓更新失败，数据库未变更，请重报或重试",
        "原因：Worker 写入超时（code: LEDGER_WRITE_FAILED）",
    ]


def test_report_positions_portfolio_failure_writes_nothing():
    gateway = FakeGateway({"get_portfolio": fail("LEDGER_UNREACHABLE", retryable=True,
                                                 message="账户不可达")})
    sender = FakeSender()

    result = HermesOrchestrator(gateway, sender, sleep=RecordingSleep()).report_positions(
        [{"code": "159915.XSHE", "quantity": 1500}], confirmed=True
    )

    assert result["ok"] is False
    # 可重试错误按 §12.5 重试（首次 + 3 次），但**绝不**写入账本
    assert gateway.names() == ["get_portfolio"] * 4
    assert "update_positions" not in gateway.names()


def test_as_arguments_omits_quotes_when_none():
    assert _as_arguments(None) == {}
    assert _as_arguments({"a": 1}) == {"quotes": {"a": 1}}


# ============================ 钉钉推送与配置 ============================
class FakeResponse:
    def __init__(self, status_code: int, payload: Dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self) -> Dict[str, Any]:
        return self._payload


class FakeSession:
    def __init__(self, response: FakeResponse) -> None:
        self.response = response
        self.calls: List[Dict[str, Any]] = []

    def post(self, url: str, json: Dict[str, Any], timeout: float) -> FakeResponse:
        self.calls.append({"url": url, "json": json, "timeout": timeout})
        return self.response


def test_dingtalk_sender_signs_and_posts():
    session = FakeSession(FakeResponse(200, {"errcode": 0, "errmsg": "ok"}))
    sender = DingTalkSender("https://oapi.dingtalk.com/robot/send?access_token=t",
                            "secret", session=session)

    payload = sender.send("hello")

    assert payload["errcode"] == 0
    call = session.calls[0]
    assert "timestamp=" in call["url"] and "sign=" in call["url"]
    assert call["json"] == {"msgtype": "text", "text": {"content": "hello"}}


def test_dingtalk_sender_raises_on_error_response():
    session = FakeSession(FakeResponse(200, {"errcode": 310000, "errmsg": "sign not match"}))
    sender = DingTalkSender("https://example.com/hook", session=session)

    with pytest.raises(PushError):
        sender.send("hello")


def test_build_sender_uses_console_when_unconfigured_or_dry_run(tmp_path: Path):
    assert isinstance(build_sender(HermesConfig()), ConsoleSender)
    assert isinstance(
        build_sender(HermesConfig(dingtalk_webhook="https://x", dry_run=True)), ConsoleSender
    )
    assert isinstance(
        build_sender(HermesConfig(dingtalk_webhook="https://x")), DingTalkSender
    )


def test_hermes_config_from_env():
    config = HermesConfig.from_env({
        "HERMES_MCP_SSE_URL": "http://10.0.0.1:8000/sse",
        "DINGTALK_WEBHOOK": "https://x/hook",
        "DINGTALK_SECRET": "s3cr3t",
        "HERMES_RETRY_ATTEMPTS": "2",
        "HERMES_RETRY_DELAYS": "1,2",
        "HERMES_DRY_RUN": "true",
    })

    assert config.mcp_sse_url == "http://10.0.0.1:8000/sse"
    assert config.push_configured is True and config.dingtalk_secret == "s3cr3t"
    assert config.retry.attempts == 2 and config.retry.delays == (1.0, 2.0)
    assert config.dry_run is True


def test_retry_policy_defaults_match_design():
    policy = RetryPolicy()
    assert policy.attempts == 3
    assert [policy.delay_for(i) for i in range(3)] == [30.0, 60.0, 120.0]
    assert policy.delay_for(9) == 120.0  # 超出列表沿用最后一个


def test_console_sender_records_messages():
    sender = ConsoleSender()
    sender.send("a")
    sender.send("b")
    assert sender.sent == ["a", "b"]
