"""本地账本仓储（规划书 §10）。

``record_trade`` 实现「同一事务内」落库的关键约束：
1. 写入成交；2. 写入资金流水；3. 更新现金/账户；4. 更新持仓；
5. 写入 ``outbox_events``（状态 ``pending``）；6. 提交。

同步（阶段 5）以 outbox 为准：``run`` / ``trade`` / ``daily_asset`` /
``rebalance_log`` 事件在各自本地写入的同一事务内入队，由
``sync.service.SyncService`` 按创建顺序投递并标记 ``synced``。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Union
from uuid import uuid4

from engine.account import Account
from engine.models import Fill
from engine.valuation import DailyValuation
from storage.local_db import LocalDatabase


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _date_str(value: Union[date, str]) -> str:
    return value.isoformat() if isinstance(value, date) else str(value)


@dataclass(frozen=True)
class OutboxEvent:
    """一条待同步事件。"""

    event_id: str
    run_id: str
    event_type: str
    payload: Dict[str, Any]
    status: str = "pending"
    retry_count: int = 0


def _enqueue_outbox(
    conn: sqlite3.Connection,
    *,
    event_id: str,
    run_id: str,
    event_type: str,
    payload: Dict[str, Any],
    now: str,
) -> None:
    """在同一事务内入队一条 outbox 事件（重复 event_id 覆盖，保持可重同步）。"""
    conn.execute(
        """INSERT OR REPLACE INTO outbox_events
           (event_id, run_id, event_type, payload_json, status, retry_count, created_at, synced_at)
           VALUES (?, ?, ?, ?, 'pending', 0, ?, NULL)""",
        (event_id, run_id, event_type, json.dumps(payload, ensure_ascii=False), now),
    )


class LocalStore:
    """本地账本的读写入口。"""

    def __init__(self, db: LocalDatabase) -> None:
        self.db = db

    # ---------- 回测与账户 ----------
    def create_run(
        self,
        *,
        run_id: str,
        initial_cash,
        strategy_name: str = "erc_etf",
        strategy_version: Optional[str] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> None:
        """创建一次回测及其全新账户（初始持仓为空，规划书 §2.7）。"""
        now = _now_iso()
        cash_str = str(initial_cash)
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO local_runs
                   (run_id, strategy_name, strategy_version, start_date, end_date,
                    initial_cash, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)""",
                (run_id, strategy_name, strategy_version, start_date, end_date, cash_str, now, now),
            )
            conn.execute(
                """INSERT INTO local_accounts
                   (run_id, initial_cash, cash, total_value, nav, peak_nav, version, updated_at)
                   VALUES (?, ?, ?, ?, '1', '1', 0, ?)""",
                (run_id, cash_str, cash_str, cash_str, now),
            )
            _enqueue_outbox(
                conn,
                event_id=f"run:{run_id}",
                run_id=run_id,
                event_type="run",
                payload={
                    "run_id": run_id,
                    "initial_cash": cash_str,
                    "strategy_name": strategy_name,
                    "strategy_version": strategy_version,
                    "start_date": start_date,
                    "end_date": end_date,
                },
                now=now,
            )

    # ---------- 成交落库（原子事务） ----------
    def record_trade(
        self,
        *,
        run_id: str,
        trade_date: Union[date, str],
        fill: Fill,
        account: Account,
        event_id: Optional[str] = None,
    ) -> str:
        """在单个事务内登记一笔成交及其派生状态，返回 ``event_id``。

        ``account`` 应为**已应用该成交之后**的账户状态（``Account.apply_fill`` 之后）。
        """
        event_id = event_id or uuid4().hex
        now = _now_iso()
        day = _date_str(trade_date)
        pos = account.get_position(fill.code)

        payload = {
            "event_id": event_id,
            "run_id": run_id,
            "event_type": "trade",
            "trade": {
                "trade_date": day,
                "code": fill.code,
                "side": fill.side.value,
                "quantity": fill.quantity,
                "base_price": str(fill.base_price),
                "fill_price": str(fill.fill_price),
                "gross": str(fill.gross),
                "commission": str(fill.commission),
                "cash_change": str(fill.cash_change),
            },
            "account_after": {
                "cash": str(account.cash),
                "total_value": str(account.total_value),
                "version": account.version,
            },
            "position_after": {
                "code": fill.code,
                "quantity": pos.quantity if pos is not None else 0,
                "sellable": pos.sellable if pos is not None else 0,
                "cost_price": str(pos.cost_price) if pos is not None else "0",
            },
        }

        with self.db.transaction() as conn:
            conn.execute(
                """INSERT INTO local_trades
                   (run_id, event_id, trade_date, code, side, quantity,
                    base_price, fill_price, gross, commission, cash_change, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id, event_id, day, fill.code, fill.side.value, fill.quantity,
                    str(fill.base_price), str(fill.fill_price), str(fill.gross),
                    str(fill.commission), str(fill.cash_change), now,
                ),
            )
            conn.execute(
                """INSERT INTO local_cash_ledger
                   (run_id, event_id, trade_date, amount, balance_after, reason, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (run_id, event_id, day, str(fill.cash_change), str(account.cash), fill.side.value, now),
            )
            conn.execute(
                """UPDATE local_accounts
                   SET cash = ?, total_value = ?, nav = ?, version = ?, updated_at = ?
                   WHERE run_id = ?""",
                (str(account.cash), str(account.total_value), str(account.nav), account.version, now, run_id),
            )
            conn.execute(
                """INSERT OR REPLACE INTO local_positions
                   (run_id, code, quantity, sellable, cost_price, valuation_price, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id, fill.code,
                    pos.quantity if pos is not None else 0,
                    pos.sellable if pos is not None else 0,
                    str(pos.cost_price) if pos is not None else "0",
                    str(pos.valuation_price) if pos is not None else "0",
                    now,
                ),
            )
            conn.execute(
                """INSERT INTO outbox_events
                   (event_id, run_id, event_type, payload_json, status, retry_count, created_at)
                   VALUES (?, ?, 'trade', ?, 'pending', 0, ?)""",
                (event_id, run_id, json.dumps(payload, ensure_ascii=False), now),
            )
        return event_id

    # ---------- 每日快照 ----------
    def save_daily_asset(self, *, run_id: str, valuation: DailyValuation) -> None:
        """写入/覆盖每日估值快照（唯一键 run_id + trade_date），并入队同步事件。"""
        now = _now_iso()
        day = _date_str(valuation.trade_date)
        payload = {
            "run_id": run_id,
            "trade_date": day,
            "cash": str(valuation.cash),
            "position_value": str(valuation.position_value),
            "total_value": str(valuation.total_value),
            "nav": str(valuation.nav),
            "daily_return": str(valuation.daily_return),
            "cumulative_return": str(valuation.cumulative_return),
            "peak_nav": str(valuation.peak_nav),
            "drawdown": str(valuation.drawdown),
        }
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO local_daily_assets
                   (run_id, trade_date, cash, position_value, total_value, nav,
                    daily_return, cumulative_return, peak_nav, drawdown)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id, day, str(valuation.cash),
                    str(valuation.position_value), str(valuation.total_value), str(valuation.nav),
                    str(valuation.daily_return), str(valuation.cumulative_return),
                    str(valuation.peak_nav), str(valuation.drawdown),
                ),
            )
            _enqueue_outbox(
                conn,
                event_id=f"daily:{run_id}:{day}",
                run_id=run_id,
                event_type="daily_asset",
                payload=payload,
                now=now,
            )

    # ---------- 调仓记录 ----------
    def record_rebalance_log(
        self,
        *,
        run_id: str,
        trade_date: Union[date, str],
        triggered: bool,
        max_deviation: Optional[float] = None,
        threshold: Optional[float] = None,
        detail: Optional[Dict[str, Any]] = None,
    ) -> None:
        """登记一次调仓判断结果，并入队同步事件（唯一键 run_id + trade_date）。"""
        now = _now_iso()
        day = _date_str(trade_date)
        with self.db.transaction() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO local_rebalance_logs
                   (run_id, trade_date, triggered, max_deviation, threshold, detail_json, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id, day, 1 if triggered else 0,
                    None if max_deviation is None else str(max_deviation),
                    None if threshold is None else str(threshold),
                    None if detail is None else json.dumps(detail, ensure_ascii=False),
                    now,
                ),
            )
            _enqueue_outbox(
                conn,
                event_id=f"rebal:{run_id}:{day}",
                run_id=run_id,
                event_type="rebalance_log",
                payload={
                    "run_id": run_id,
                    "trade_date": day,
                    "triggered": bool(triggered),
                    "max_deviation": None if max_deviation is None else str(max_deviation),
                    "threshold": None if threshold is None else str(threshold),
                    "detail_json": None if detail is None else json.dumps(detail, ensure_ascii=False),
                },
                now=now,
            )

    # ---------- Outbox 状态管理（规划书 §10） ----------
    def pending_events(self) -> List["OutboxEvent"]:
        """返回全部待同步事件，按创建顺序（``created_at``, ``rowid``）。"""
        rows = self.db.connection.execute(
            """SELECT event_id, run_id, event_type, payload_json, status, retry_count
               FROM outbox_events
               WHERE status = 'pending'
               ORDER BY created_at, rowid"""
        ).fetchall()
        return [
            OutboxEvent(
                event_id=row["event_id"],
                run_id=row["run_id"],
                event_type=row["event_type"],
                payload=json.loads(row["payload_json"]),
                status=row["status"],
                retry_count=row["retry_count"],
            )
            for row in rows
        ]

    def mark_synced(self, event_id: str) -> None:
        """把事件标记为已同步（仅在 Worker 确认成功后调用）。"""
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE outbox_events SET status = 'synced', synced_at = ? WHERE event_id = ?",
                (_now_iso(), event_id),
            )

    def record_sync_failure(self, event_id: str, error: str) -> None:
        """记录一次同步失败：递增 ``retry_count`` 并保存 ``last_error``（保留事件）。"""
        with self.db.transaction() as conn:
            conn.execute(
                """UPDATE outbox_events
                   SET retry_count = retry_count + 1, last_error = ?
                   WHERE event_id = ?""",
                (error, event_id),
            )
