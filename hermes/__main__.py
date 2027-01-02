"""Hermes 命令行入口（§14 P5 纸面演练）。

    python -m hermes daily [--quotes quotes.json] [--ex-date 2027-01-06] [--at "2027-01-06 10:15"]
    python -m hermes corporate [--ex-date 2027-01-06]
    python -m hermes report --updates '[{"code":"159915.XSHE","quantity":1500}]' [--note 备注] [--confirm]

推送使用 ``DINGTALK_WEBHOOK``；未配置或 `--dry-run` 时通知只打印到控制台。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from dataclasses import replace
from datetime import datetime
from typing import Any, Dict, List, Optional

from hermes.config import HermesConfig
from hermes.dingtalk import build_sender
from hermes.gateway import MCPSSEGateway
from hermes.orchestrator import HermesOrchestrator


def _read_quotes(path: Optional[str]) -> Optional[Dict[str, Any]]:
    if not path:
        return None
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _parse_at(text: Optional[str]) -> Optional[datetime]:
    if not text:
        return None
    return datetime.strptime(text, "%Y-%m-%d %H:%M")


def _parse_updates(text: str) -> List[Dict[str, Any]]:
    payload = json.loads(text)
    if not isinstance(payload, list):
        raise SystemExit("--updates 须为 JSON 数组，如 '[{\"code\": \"159915.XSHE\", \"quantity\": 1500}]'")
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="hermes", description="ERC 半自动实盘编排（Hermes）")
    parser.add_argument("--dry-run", action="store_true", help="只打印通知，不真正推送钉钉")
    sub = parser.add_subparsers(dest="command", required=True)

    daily = sub.add_parser("daily", help="交易日全流程：复权检测 → 目标权重 → 持仓 → 调仓计划 → 推送")
    daily.add_argument("--quotes", help="实时价 JSON 文件（缺省由 MCP 自取）")
    daily.add_argument("--ex-date", help="复权事件检测日（YYYY-MM-DD，缺省当日）")
    daily.add_argument("--at", help='推送时间戳，如 "2027-01-06 10:15"')

    corporate = sub.add_parser("corporate", help="仅复权事件检测 + 账本持仓快照")
    corporate.add_argument("--ex-date", help="检测日（YYYY-MM-DD，缺省当日）")

    report = sub.add_parser("report", help="用户回报：写前回显 → 确认后回填账本")
    report.add_argument("--updates", required=True, help="JSON 数组，如 '[{\"code\": \"159915.XSHE\", \"quantity\": 1500}]'")
    report.add_argument("--note", help="备注（写入 portfolio_edits 审计）")
    report.add_argument("--edit-id", help="幂等键（重复提交安全）")
    report.add_argument("--confirm", action="store_true", help="用户已确认，执行写入")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=os.environ.get("HERMES_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)

    config = HermesConfig.from_env()
    if args.dry_run:
        config = replace(config, dry_run=True)
    orchestrator = HermesOrchestrator(
        MCPSSEGateway(config.mcp_sse_url, timeout_seconds=config.mcp_timeout_seconds),
        build_sender(config),
        policy=config.retry,
    )

    if args.command == "daily":
        result = orchestrator.run_daily_flow(
            quotes=_read_quotes(args.quotes), at=_parse_at(args.at), ex_date=args.ex_date
        )
    elif args.command == "corporate":
        result = orchestrator.check_corporate_actions(ex_date=args.ex_date)
    else:
        result = orchestrator.report_positions(
            _parse_updates(args.updates),
            note=args.note,
            edit_id=args.edit_id,
            confirmed=args.confirm,
        )

    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
