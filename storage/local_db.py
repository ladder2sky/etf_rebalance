"""本地 SQLite 账本（规划书 §10）。

金额以 ``TEXT`` 保存 ``Decimal`` 字符串，数量以 ``INTEGER`` 保存，保证精度无损。
每笔成交的落库由 ``repositories.LocalStore.record_trade`` 在**单个事务**内完成：
写入成交、资金流水、更新现金、更新持仓、更新账户状态、写入 ``outbox_events``（pending）。
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Union

SCHEMA = """
CREATE TABLE IF NOT EXISTS local_runs (
    run_id           TEXT PRIMARY KEY,
    strategy_name    TEXT NOT NULL,
    strategy_version TEXT,
    start_date       TEXT,
    end_date         TEXT,
    initial_cash     TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'running',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_accounts (
    run_id       TEXT PRIMARY KEY REFERENCES local_runs(run_id),
    initial_cash TEXT NOT NULL,
    cash         TEXT NOT NULL,
    total_value  TEXT NOT NULL,
    nav          TEXT NOT NULL DEFAULT '1',
    peak_nav     TEXT NOT NULL DEFAULT '1',
    version      INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_positions (
    run_id          TEXT NOT NULL REFERENCES local_runs(run_id),
    code            TEXT NOT NULL,
    quantity        INTEGER NOT NULL,
    sellable        INTEGER NOT NULL,
    cost_price      TEXT NOT NULL,
    valuation_price TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (run_id, code)
);

CREATE TABLE IF NOT EXISTS local_trades (
    trade_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL REFERENCES local_runs(run_id),
    event_id    TEXT NOT NULL UNIQUE,
    trade_date  TEXT NOT NULL,
    code        TEXT NOT NULL,
    side        TEXT NOT NULL,
    quantity    INTEGER NOT NULL,
    base_price  TEXT NOT NULL,
    fill_price  TEXT NOT NULL,
    gross       TEXT NOT NULL,
    commission  TEXT NOT NULL,
    cash_change TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_cash_ledger (
    ledger_id     INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        TEXT NOT NULL REFERENCES local_runs(run_id),
    event_id      TEXT NOT NULL UNIQUE,
    trade_date    TEXT NOT NULL,
    amount        TEXT NOT NULL,
    balance_after TEXT NOT NULL,
    reason        TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_daily_assets (
    run_id            TEXT NOT NULL REFERENCES local_runs(run_id),
    trade_date        TEXT NOT NULL,
    cash              TEXT NOT NULL,
    position_value    TEXT NOT NULL,
    total_value       TEXT NOT NULL,
    nav               TEXT NOT NULL,
    daily_return      TEXT NOT NULL,
    cumulative_return TEXT NOT NULL,
    peak_nav          TEXT NOT NULL,
    drawdown          TEXT NOT NULL,
    PRIMARY KEY (run_id, trade_date)
);

CREATE TABLE IF NOT EXISTS local_rebalance_logs (
    run_id        TEXT NOT NULL REFERENCES local_runs(run_id),
    trade_date    TEXT NOT NULL,
    triggered     INTEGER NOT NULL,
    max_deviation TEXT,
    threshold     TEXT,
    detail_json   TEXT,
    created_at    TEXT NOT NULL,
    PRIMARY KEY (run_id, trade_date)
);

CREATE TABLE IF NOT EXISTS outbox_events (
    event_id    TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    event_type  TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    retry_count INTEGER NOT NULL DEFAULT 0,
    last_error  TEXT,
    created_at  TEXT NOT NULL,
    synced_at   TEXT
);
"""


class LocalDatabase:
    """本地 SQLite 连接，负责建表与事务边界。"""

    def __init__(self, db_path: Union[str, Path]) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """事务上下文：正常提交，异常回滚。"""
        try:
            yield self._conn
        except Exception:
            self._conn.rollback()
            raise
        else:
            self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "LocalDatabase":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()
